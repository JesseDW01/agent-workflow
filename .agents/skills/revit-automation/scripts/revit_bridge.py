#!/usr/bin/env python3
"""Client library + CLI for the Revit Agent Bridge v2 (live pyRevit session).

Stdlib only. Can be run directly or imported by revit_mcp_server.py.

CLI:
  python revit_bridge.py ping
  python revit_bridge.py health                         # HTTP-thread, works during dialogs
  python revit_bridge.py exec script.py [--tx "Name"] [--rollback] [--fresh] [--args '{"k":1}']
  python revit_bridge.py exec -c "result = doc.Title"
  python revit_bridge.py snapshot out.png [--view "Level 1"] [--px 1600]
  python revit_bridge.py status [job_id]
  python revit_bridge.py cancel <job_id>
  python revit_bridge.py port

Exit codes (CLI): 0 = ok, 1 = Revit-side error / dry-run commit failure, 2 = connection,
preflight or usage problem. JSON is printed to stdout (unless exec --raw).

Env:
  REVIT_BRIDGE_PORT     force port or comma-separated list (otherwise scans 48884..48893)
  REVIT_BRIDGE_TOKEN    override token (otherwise %APPDATA%\\pyRevit\\agent_bridge_token.txt)
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import glob
import json
import os
import shutil
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid

HOST = "127.0.0.1"
BASE_PORT = 48884
SCAN = 10
BRIDGE_VERSION_MIN = "2.0.0"

_TOKEN_CACHE = None
_LAST_GOOD_PORT = None
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class BridgeError(Exception):
    def __init__(self, message, exit_code=2):
        Exception.__init__(self, message)
        self.exit_code = exit_code


class BridgeTimeout(BridgeError):
    pass


def _norm_path(p):
    try:
        return os.path.normcase(os.path.normpath(os.path.abspath(p)))
    except Exception:
        return os.path.normcase(str(p or ""))


def token():
    global _TOKEN_CACHE
    tok = os.environ.get("REVIT_BRIDGE_TOKEN")
    if tok:
        return tok.strip()
    if _TOKEN_CACHE:
        return _TOKEN_CACHE
    path = os.path.join(os.environ.get("APPDATA", ""), "pyRevit", "agent_bridge_token.txt")
    try:
        with open(path) as f:
            _TOKEN_CACHE = f.read().strip()
        return _TOKEN_CACHE
    except OSError as ex:
        raise BridgeError(
            "Token file not found: %s. Is AgentBridge installed and Revit started since? "
            "(scripts/install_bridge.ps1) [%s]" % (path, ex))


def candidate_ports():
    env = os.environ.get("REVIT_BRIDGE_PORT")
    if env:
        out = []
        for part in env.split(","):
            part = part.strip()
            if part.isdigit():
                out.append(int(part))
        if out:
            return out
    return list(range(BASE_PORT, BASE_PORT + SCAN))


def port_hint():
    ports = candidate_ports()
    return ports[0] if len(ports) == 1 else None


def post(port, route, body, timeout=30.0, job_id=None):
    payload = dict(body or {})
    payload["token"] = token()
    headers = {"Content-Type": "application/json"}
    if job_id:
        headers["X-Agent-Job-Id"] = job_id
    req = urllib.request.Request(
        "http://%s:%d/agent/%s" % (HOST, port, route),
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        global _LAST_GOOD_PORT
        with _NO_PROXY_OPENER.open(req, timeout=timeout) as r:
            _LAST_GOOD_PORT = int(port)
            return json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            res = json.loads(raw)
            if isinstance(res, dict):
                res.setdefault("http_status", e.code)
            return res
        except ValueError:
            return {"ok": False, "error": "HTTP %d" % e.code, "body": raw,
                    "http_status": e.code}
    except urllib.error.URLError as e:
        reason = getattr(e, "reason", e)
        if isinstance(reason, (socket.timeout, TimeoutError)) or "timed out" in str(reason).lower():
            raise BridgeTimeout("Timeout contacting bridge on port %s: %s" % (port, reason))
        raise BridgeError("Connection failed on port %s: %s" % (port, reason))
    except (socket.timeout, TimeoutError) as e:
        raise BridgeTimeout("Timeout contacting bridge on port %s: %s" % (port, e))


def _known_ports_file():
    return os.path.join(os.environ.get("APPDATA", ""), "pyRevit", "agent_bridge_known_ports.json")


def _read_known_ports():
    try:
        with open(_known_ports_file(), encoding="utf-8") as f:
            d = json.load(f)
        return [int(p) for p in d.get("ports", [])]
    except Exception:
        return []


def _write_known_ports(ports):
    try:
        with open(_known_ports_file(), "w", encoding="utf-8") as f:
            json.dump({"ports": sorted(set(ports))}, f)
    except OSError:
        pass


def health(port=None, timeout=1.0, full=False):
    """HTTP-thread health: works while a modal dialog or long job blocks main thread.

    Fast mode probes only previously known ports (avoiding Windows' ~1.5s SYN-drop
    delay on unused port ranges). Falls back to a parallel full scan if none respond.
    """
    if port is not None:
        try:
            res = post(int(port), "health", {}, timeout=timeout)
            if isinstance(res, dict) and res.get("ok"):
                res = dict(res, port=int(port))
            return res
        except BridgeError as ex:
            return {"ok": False, "port": int(port), "error": str(ex)}

    env_single = candidate_ports()
    forced = os.environ.get("REVIT_BRIDGE_PORT")
    known = [] if forced or full else _read_known_ports()
    ports = known or env_single
    res = _probe_ports(ports, timeout)
    if res["ok"]:
        _write_known_ports([b["port"] for b in res["bridges"]])
        return res
    if not full and known:
        res = _probe_ports(env_single, timeout)
        if res["ok"]:
            _write_known_ports([b["port"] for b in res["bridges"]])
            return res
    return res


def _probe_ports(ports, timeout):

    def probe(p):
        try:
            res = post(p, "health", {}, timeout=min(timeout, 0.8))
            if isinstance(res, dict) and res.get("ok") and res.get("bridge_version"):
                return p, dict(res, port=p), None
            return p, None, "%d: %s" % (p, res.get("error") if isinstance(res, dict) else "bad response")
        except BridgeError as ex:
            return p, None, "%d: %s" % (p, ex)

    found, errors = [], []
    with ThreadPoolExecutor(max_workers=min(10, len(ports))) as ex_pool:
        for p, info, err in ex_pool.map(probe, ports):
            if info is not None:
                found.append(info)
            elif err:
                errors.append(err)
    found.sort(key=lambda b: b["port"])
    return {"ok": bool(found), "bridges": found,
            "errors": errors if not found else []}


def _match_doc(info, expected_doc=None, expected_doc_path=None):
    path = info.get("active_doc_path")
    title = info.get("active_doc")
    if expected_doc_path:
        if not path or _norm_path(path) != _norm_path(expected_doc_path):
            return False
    if expected_doc:
        if not title or expected_doc.lower() not in title.lower():
            return False
    return True


def discover(expected_doc=None, expected_doc_path=None, preflight=True,
             preflight_timeout=10.0, timeout=5.0):
    """Return (port, ping_info). Refuses to silently pick the wrong open document."""
    h = health(timeout=min(2.0, timeout))
    bridge_ports = [b["port"] for b in h.get("bridges", [])] if h.get("ok") else []

    # If port is pinned or a previously healthy port is still cached and not
    # preflighting, never scan or ping unnecessarily.
    if port_hint() is not None and not preflight:
        ph = port_hint()
        return ph, {"ok": True, "port": ph, "note": "port hint (unpinged)"}
    if not preflight and bridge_ports:
        for p in bridge_ports:
            mh = [b for b in h.get("bridges", []) if b["port"] == p][0]
            fake = {"active_doc_path": mh.get("last_doc_path"), "active_doc": mh.get("last_doc_title")}
            if _match_doc(fake, expected_doc, expected_doc_path):
                return p, {"ok": True, "port": p, "active_doc_path": mh.get("last_doc_path"),
                           "active_doc": mh.get("last_doc_title")}

    ports = bridge_ports or candidate_ports()
    # Fast path: try last known good bridge first.
    if _LAST_GOOD_PORT in ports and preflight and not (expected_doc_path or expected_doc):
        try:
            res = post(_LAST_GOOD_PORT, "ping", {}, timeout=preflight_timeout)
            if isinstance(res, dict) and res.get("ok"):
                return _LAST_GOOD_PORT, dict(res, port=_LAST_GOOD_PORT)
        except BridgeError:
            pass

    errors = []
    for p in ports:
        # Always verify document targeting via a fresh main-thread ping — the
        # cached last_doc_path in /health can be stale if the user just switched docs.
        try:
            res = post(p, "ping", {}, timeout=preflight_timeout if preflight else timeout)
            if not isinstance(res, dict) or not res.get("ok"):
                errors.append("%d: %s" % (p, (res or {}).get("error") if isinstance(res, dict) else "no response"))
                continue
            res = dict(res, port=p)
            if _match_doc(res, expected_doc, expected_doc_path):
                return p, res
            errors.append("%d: active doc '%s' (%s) does not match expected doc=%r path=%r"
                          % (p, res.get("active_doc"), res.get("active_doc_path"),
                             expected_doc, expected_doc_path))
        except BridgeTimeout:
            errors.append("%d: main thread did not answer ping within %.1fs (modal dialog, edit mode, busy, or server lock busy)"
                          % (p, preflight_timeout if preflight else timeout))
        except BridgeError as ex:
            errors.append("%d: %s" % (p, ex))

    raise BridgeError(
        "No matching responsive Agent Bridge found. " + "; ".join(errors)
        or "Is Revit open with pyRevit Routes enabled?")


def bridge_ping(port=None, expected_doc=None, expected_doc_path=None, timeout=10.0):
    if port is not None:
        try:
            res = post(int(port), "ping", {}, timeout=timeout)
            if isinstance(res, dict):
                res = dict(res, port=int(port))
            return res
        except BridgeError as ex:
            return {"ok": False, "port": int(port), "error": str(ex),
                    "timeout": isinstance(ex, BridgeTimeout)}
    p, info = discover(expected_doc=expected_doc, expected_doc_path=expected_doc_path,
                       preflight=True, preflight_timeout=timeout, timeout=timeout)
    return info


def bridge_exec(code, tx=None, rollback=False, fresh=False, args=None, timeout=300.0,
                job_id=None, expected_doc_path=None, expected_doc=None,
                transaction_group=None, port=None, preflight=True,
                preflight_timeout=10.0):
    job_id = str(job_id or uuid.uuid4().hex)
    resolved_port = int(port) if port is not None else None

    if preflight:
        try:
            if resolved_port is not None:
                pi = bridge_ping(port=resolved_port, timeout=preflight_timeout)
            else:
                pi = bridge_ping(port=None, expected_doc=expected_doc,
                                 expected_doc_path=expected_doc_path,
                                 timeout=preflight_timeout)
            if not pi.get("ok"):
                h = health(port=resolved_port) if resolved_port is not None else health()
                return {
                    "ok": False, "preflight_failed": True, "job_id": job_id,
                    "error": "Preflight ping failed; job was NOT sent/queued. %s"
                             % (pi.get("error") or "no response"),
                    "health": h,
                    "hint": "Close modal dialogs / press Esc, or use status to inspect running jobs.",
                }
            resolved_port = pi["port"]
            # Re-verify doc on pinned port
            if expected_doc_path or expected_doc:
                if not _match_doc(pi, expected_doc, expected_doc_path):
                    return {
                        "ok": False, "preflight_failed": True, "job_id": job_id,
                        "error": "Pinned port %s has active doc '%s' (%s), which does not match target"
                                 % (resolved_port, pi.get("active_doc"), pi.get("active_doc_path")),
                    }
        except BridgeError as ex:
            return {
                "ok": False, "preflight_failed": True, "job_id": job_id,
                "error": "Preflight failed; job was NOT queued: %s" % ex,
                "health": health(),
            }

    if resolved_port is None:
        try:
            p, _ = discover(expected_doc=expected_doc, expected_doc_path=expected_doc_path,
                            preflight=False, timeout=5.0)
            resolved_port = p
        except BridgeError as ex:
            return {"ok": False, "job_id": job_id, "error": str(ex)}

    body = {"code": code, "fresh": bool(fresh), "rollback": bool(rollback),
            "job_id": job_id}
    if tx:
        body["transaction"] = tx
    if transaction_group:
        body["transaction_group"] = transaction_group
    if args is not None:
        body["args"] = args
    if expected_doc_path:
        body["expected_doc_path"] = expected_doc_path
    if expected_doc:
        body["expected_doc"] = expected_doc

    try:
        res = post(resolved_port, "exec", body, timeout=timeout, job_id=job_id)
        if isinstance(res, dict):
            res.setdefault("job_id", job_id)
            res.setdefault("port", resolved_port)
            return res
        return {"ok": False, "job_id": job_id, "error": "Non-dict response from bridge"}
    except BridgeTimeout:
        st = bridge_status(job_id=job_id, port=resolved_port, timeout=5.0)
        return {
            "ok": False, "timed_out": True, "job_id": job_id, "port": resolved_port,
            "error": "Client timeout after %.1fs. Code may STILL BE QUEUED OR RUNNING in Revit. "
                     "Do NOT blindly re-send modifying code." % timeout,
            "job": st.get("job") if isinstance(st, dict) else None,
            "hint": "Use status/job_status with this job_id to get its eventual result, or cancel to stop queued/cooperative work.",
        }
    except BridgeError as ex:
        return {
            "ok": False, "transport_error": True, "job_id": job_id, "port": resolved_port,
            "error": "%s (connection may have dropped AFTER Revit received the job)" % ex,
            "hint": "Check job_status with job_id %s before retrying." % job_id,
        }


def _find_job_port(job_id, timeout=3.0):
    h = health(timeout=timeout)
    for b in h.get("bridges", []):
        p = b["port"]
        try:
            st = post(p, "job_status", {"job_id": job_id}, timeout=timeout)
            if isinstance(st, dict) and st.get("ok"):
                return p
        except BridgeError:
            pass
    return None


def bridge_status(job_id=None, port=None, limit=20, timeout=10.0):
    try:
        if port is not None:
            return post(int(port), "job_status", {"job_id": job_id, "limit": limit},
                        timeout=timeout)
        if job_id:
            found_port = _find_job_port(job_id, timeout=min(timeout, 4.0))
            if found_port is not None:
                return post(found_port, "job_status",
                            {"job_id": job_id, "limit": limit}, timeout=timeout)
            h = health()
            if h.get("ok"):
                return {"ok": False, "job_id": job_id,
                        "error": "Job not found on any reachable bridge (it may predate hot reload or have been pruned)"}
            return {"ok": False, "job_id": job_id, "error": "No reachable bridge"}
        # Aggregate recent jobs across bridges if port unspecified
        h = health()
        bridges = h.get("bridges", [])
        if len(bridges) == 1:
            return post(bridges[0]["port"], "job_status", {"limit": limit}, timeout=timeout)
        all_jobs = []
        for b in bridges:
            res = post(b["port"], "job_status", {"limit": limit}, timeout=timeout)
            for j in res.get("jobs", []) or []:
                j["port"] = b["port"]
                all_jobs.append(j)
        all_jobs.sort(key=lambda v: v.get("updated_at", 0), reverse=True)
        return {"ok": True, "jobs": all_jobs[:limit]}
    except BridgeError as ex:
        return {"ok": False, "job_id": job_id, "error": str(ex)}


def bridge_cancel(job_id, port=None, timeout=10.0):
    try:
        if port is None:
            port = _find_job_port(job_id, timeout=min(timeout, 4.0))
        if port is None:
            return {"ok": False, "job_id": job_id, "error": "Job not found on any reachable bridge"}
        return post(int(port), "job_cancel", {"job_id": job_id}, timeout=timeout)
    except BridgeError as ex:
        return {"ok": False, "job_id": job_id, "error": str(ex)}


SNAPSHOT_CODE = r'''
import os
v = doc.ActiveView
if args.get("view"):
    cands = [x for x in DB.FilteredElementCollector(doc).OfClass(DB.View)
             if not x.IsTemplate and x.Name == args["view"]]
    if not cands:
        raise Exception("View not found: %s" % args["view"])
    v = cands[0]
before = set(os.listdir(args["dir"]))
o = DB.ImageExportOptions()
o.ExportRange = DB.ExportRange.SetOfViews
from System.Collections.Generic import List
o.SetViewsAndSheets(List[DB.ElementId]([v.Id]))
o.FilePath = os.path.join(args["dir"], "snap")
o.ZoomType = DB.ZoomFitType.FitToPage
o.PixelSize = int(args["px"])
o.FitDirection = DB.FitDirectionType.Horizontal
o.HLRandWFViewsFileType = DB.ImageFileType.PNG
o.ShadowViewsFileType = DB.ImageFileType.PNG
o.ImageResolution = DB.ImageResolution.DPI_150
doc.ExportImage(o)
after = set(os.listdir(args["dir"]))
new_pngs = [os.path.join(args["dir"], f) for f in sorted(after - before) if f.lower().endswith(".png")]
scale = None
try:
    scale = v.Scale
except Exception:
    pass
result = {"view": v.Name, "view_id": int(v.Id.Value), "view_type": str(v.ViewType),
          "scale": scale, "files": new_pngs}
'''


def bridge_snapshot(out, view=None, px=1600, timeout=120.0, expected_doc_path=None,
                    expected_doc=None, port=None):
    d = tempfile.mkdtemp(prefix="revit_snap_")
    try:
        res = bridge_exec(
            SNAPSHOT_CODE, args={"dir": d, "px": int(px), "view": view},
            timeout=timeout, expected_doc_path=expected_doc_path,
            expected_doc=expected_doc, port=port, preflight=True)
        if not res.get("ok"):
            return res
        files = ((res.get("result") or {}).get("files")) or []
        if not files:
            files = sorted(glob.glob(os.path.join(d, "*.png")), key=os.path.getmtime)
        if not files:
            res["ok"] = False
            res["error"] = "ExportImage produced no PNG"
            return res
        os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
        shutil.move(files[0], os.path.abspath(out))
        res["image"] = os.path.abspath(out)
        res["bytes"] = os.path.getsize(res["image"])
        res["result"] = {k: v for k, v in (res.get("result") or {}).items() if k != "files"}
        return res
    finally:
        shutil.rmtree(d, ignore_errors=True)


def main():
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument("--port", type=int, help="Bridge port (otherwise auto-discover)")
    parent.add_argument("--doc-path", help="Require this exact active .rvt path")
    parent.add_argument("--doc", help="Require active document title containing this text")

    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("ping", parents=[parent]).add_argument("--timeout", type=float, default=10.0)
    sub.add_parser("health", parents=[parent]).add_argument("--timeout", type=float, default=2.0)
    sub.add_parser("port", parents=[parent])

    e = sub.add_parser("exec", parents=[parent])
    e.add_argument("file", nargs="?", help="Python file to run (IronPython 2.7), or '-' for stdin")
    e.add_argument("-c", "--code", help="inline code instead of a file")
    e.add_argument("--tx", help="wrap in a Transaction with this name")
    e.add_argument("--group", help="wrap in a TransactionGroup with this name (one Ctrl+Z step)")
    e.add_argument("--rollback", action="store_true",
                   help="dry run: always roll back (implies a transaction if --tx omitted)")
    e.add_argument("--fresh", action="store_true", help="reset the persistent namespace")
    e.add_argument("--args", help="JSON value exposed as `args`")
    e.add_argument("--timeout", type=float, default=300)
    e.add_argument("--preflight-timeout", type=float, default=10.0)
    e.add_argument("--queue", action="store_true",
                   help="skip preflight ping and queue job even if main thread is currently busy")
    e.add_argument("--raw", action="store_true", help="print Revit stdout only (no JSON)")

    s = sub.add_parser("snapshot", parents=[parent])
    s.add_argument("out", help="output .png path")
    s.add_argument("--view", help="view name (default: active view)")
    s.add_argument("--px", type=int, default=1600)
    s.add_argument("--timeout", type=float, default=120)

    st = sub.add_parser("status", parents=[parent])
    st.add_argument("job_id", nargs="?")
    st.add_argument("--limit", type=int, default=20)

    c = sub.add_parser("cancel", parents=[parent])
    c.add_argument("job_id")

    a = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    port = a.port
    try:
        if a.cmd == "health":
            res = health(port=port, timeout=a.timeout)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            sys.exit(0 if res.get("ok") else 2)

        if a.cmd == "status":
            res = bridge_status(job_id=a.job_id, port=port, limit=a.limit)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            sys.exit(0 if res.get("ok") else 1)

        if a.cmd == "cancel":
            res = bridge_cancel(a.job_id, port=port)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            sys.exit(0 if res.get("ok") else 1)

        if a.cmd == "port":
            p, _ = discover(expected_doc=a.doc, expected_doc_path=a.doc_path, preflight=False)
            print(p)
            sys.exit(0)

        if a.cmd == "ping":
            res = bridge_ping(port=port, expected_doc=a.doc,
                              expected_doc_path=a.doc_path, timeout=a.timeout)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            sys.exit(0 if res.get("ok") else (2 if res.get("timeout") else 1))

        if a.cmd == "exec":
            if a.code is not None:
                code = a.code
            elif a.file in (None, "-"):
                code = sys.stdin.read()
            else:
                with open(a.file, encoding="utf-8") as f:
                    code = f.read()
            try:
                jargs = json.loads(a.args) if a.args else None
            except ValueError as ex:
                raise BridgeError("--args must be valid JSON: %s" % ex)
            res = bridge_exec(
                code, tx=a.tx, rollback=a.rollback, fresh=a.fresh, args=jargs,
                timeout=a.timeout, expected_doc_path=a.doc_path, expected_doc=a.doc,
                transaction_group=a.group, port=port, preflight=not a.queue,
                preflight_timeout=a.preflight_timeout)
            if a.raw:
                sys.stdout.write(res.get("stdout") or "")
                if not res.get("ok"):
                    sys.stderr.write((res.get("traceback") or res.get("error") or "") + "\n")
            else:
                print(json.dumps(res, indent=2, ensure_ascii=False))
            sys.exit(0 if res.get("ok") else (2 if res.get("preflight_failed") else 1))

        if a.cmd == "snapshot":
            res = bridge_snapshot(a.out, view=a.view, px=a.px, timeout=a.timeout,
                                  expected_doc_path=a.doc_path, expected_doc=a.doc, port=a.port)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            sys.exit(0 if res.get("ok") else (2 if res.get("preflight_failed") else 1))
    except BridgeError as ex:
        print(json.dumps({"ok": False, "error": str(ex)}, indent=2, ensure_ascii=False))
        sys.exit(ex.exit_code)


if __name__ == "__main__":
    main()
