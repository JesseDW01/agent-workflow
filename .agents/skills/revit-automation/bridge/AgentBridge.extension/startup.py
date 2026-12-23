# -*- coding: utf-8 -*-
"""Agent Bridge v2 - lets a local agent run Python inside the LIVE Revit session.

Loaded by pyRevit at startup. Registers pyRevit Routes endpoints:

    POST http://127.0.0.1:<port>/agent/ping          (main thread via ExternalEvent)
    POST http://127.0.0.1:<port>/agent/exec          (main thread via ExternalEvent)
    POST http://127.0.0.1:<port>/agent/health        (HTTP thread: works during dialogs)
    POST http://127.0.0.1:<port>/agent/job_status    (HTTP thread: works during jobs)
    POST http://127.0.0.1:<port>/agent/job_cancel    (HTTP thread: queue/cooperative cancel)

pyRevit Routes 6.5 uses ONE static RequestHandler + ONE static ExternalEvent for all
requests on a ThreadingMixIn HTTP server. Concurrent requests overwrite each other's
request/handler and return each other's results. This module wraps
HttpRequestHandler._handle_route with a process-wide lock so main-thread routes
serialize safely. Only the three pure-Python HTTP-thread routes bypass that lock.

IronPython 2.7 - keep PY2/PY3 compatible (no f-strings, no annotations).
"""
import os
import sys
import json
import copy
import math
import time
import uuid
import threading
import traceback

from System import Guid, OperationCanceledException, AppDomain

from pyrevit import routes
from pyrevit.api import DB, UI
from pyrevit.routes.server import server as _routes_server

try:
    from StringIO import StringIO  # IronPython 2.7
except ImportError:
    from io import StringIO

BRIDGE_VERSION = "2.0.0"
API = routes.API("agent")

TOKEN_FILE = os.path.join(os.environ.get("APPDATA", ""), "pyRevit",
                          "agent_bridge_token.txt")

# Routes that run purely on the HTTP thread and never touch pyRevit REQUEST_HNDLR.
_HTTP_THREAD_ROUTES = ("/agent/health", "/agent/job_status", "/agent/job_cancel")

# Shared runtime state stored in the .NET AppDomain so it is identical across
# separate IronPython engines (pyRevit clean startup engines have separate module
# objects and therefore separate class attributes!).
def _get_runtime():
    ad = AppDomain.CurrentDomain
    rt = ad.GetData("RevitAgentBridge.RuntimeV2")
    if rt is None:
        rt = {
            "http_lock": threading.Lock(),
            "state_lock": threading.RLock(),
            "jobs": {},
            "session": {},
            "stats": {
                "active_job_id": None,
                "running_since": None,
                "last_main_thread_ok": None,
                "last_doc_path": None,
                "last_doc_title": None,
                "doc_key": None,
            },
        }
        ad.SetData("RevitAgentBridge.RuntimeV2", rt)
    return rt


RUNTIME = _get_runtime()
_SESSION = RUNTIME["session"]
_TX_STATE = {"depth": 0, "group_depth": 0}
_CURRENT = {"job_id": None, "failures": None, "doc": None}

MAX_JOBS_KEPT = 100
MAX_SAMPLE_IDS = 500
MAX_LIST_ITEMS = 500
MAX_STR_LEN = 100000

_INJECTED_NAMES = (
    "uiapp", "app", "uidoc", "doc", "DB", "UI", "Tx", "TxGroup", "args",
    "result", "failures", "check_cancelled",
)


# --------------------------------------------------------------------------
# small thread-safe state helpers (safe on HTTP threads)
# --------------------------------------------------------------------------
def _lock_state():
    RUNTIME["state_lock"].acquire()


def _unlock_state():
    RUNTIME["state_lock"].release()


def _now():
    return time.time()


def _prune_jobs_locked():
    jobs = RUNTIME["jobs"]
    if len(jobs) <= MAX_JOBS_KEPT:
        return
    terminal = []
    for k, v in jobs.items():
        if v.get("status") not in ("queued", "running"):
            terminal.append((v.get("updated_at", 0), k))
    terminal.sort()
    excess = len(jobs) - MAX_JOBS_KEPT
    for _, k in terminal[:max(0, excess)]:
        jobs.pop(k, None)


def _job_enqueue(job_id):
    if not job_id:
        return
    _lock_state()
    try:
        jobs = RUNTIME["jobs"]
        existing = jobs.get(job_id)
        if existing is None:
            t = _now()
            jobs[job_id] = {
                "job_id": job_id,
                "status": "queued",
                "created_at": t,
                "updated_at": t,
                "cancel_requested": False,
            }
        _prune_jobs_locked()
    finally:
        _unlock_state()


def _job_update(job_id, fields):
    if not job_id:
        return
    _lock_state()
    try:
        job = RUNTIME["jobs"].get(job_id)
        if job is None:
            job = {"job_id": job_id, "created_at": _now(),
                   "cancel_requested": False}
            RUNTIME["jobs"][job_id] = job
        job.update(fields)
        job["updated_at"] = _now()
        _prune_jobs_locked()
    finally:
        _unlock_state()


def _job_get_copy(job_id):
    _lock_state()
    try:
        job = RUNTIME["jobs"].get(job_id)
        return copy.deepcopy(job) if job is not None else None
    finally:
        _unlock_state()


def _job_cancel_requested(job_id):
    if not job_id:
        return False
    _lock_state()
    try:
        job = RUNTIME["jobs"].get(job_id)
        return bool(job and job.get("cancel_requested"))
    finally:
        _unlock_state()


def _check(request):
    data = request.data
    if isinstance(data, (bytes, str)) and not isinstance(data, dict):
        try:
            data = json.loads(data)
        except Exception:
            data = None
    if not isinstance(data, dict):
        return None, _deny("Body must be JSON with Content-Type: application/json", 400)
    tok = _load_or_create_token()
    if tok is None or data.get("token") != tok:
        return None, _deny("Bad or missing token", 401)
    return data, None


def _load_or_create_token():
    try:
        if os.path.exists(TOKEN_FILE):
            with open(TOKEN_FILE, "r") as f:
                tok = f.read().strip()
            if tok:
                return tok
        tok = Guid.NewGuid().ToString("N")
        with open(TOKEN_FILE, "w") as f:
            f.write(tok)
        return tok
    except Exception:
        return None


TOKEN = _load_or_create_token()


def _deny(msg, status=401):
    return routes.make_response({"ok": False, "error": msg}, status=status)


# --------------------------------------------------------------------------
# pyRevit shared-ExternalEvent concurrency fix
# --------------------------------------------------------------------------
def _install_http_serialization():
    # Patch BOTH the module-local class and the actual class used by the live
    # RoutesServer instance. At Revit startup extension startup.py runs BEFORE
    # routes.activate_server(), and clean engines load separate module classes.
    targets = [_routes_server.HttpRequestHandler]
    live_cls = None
    try:
        from pyrevit.coreutils import envvars
        srv = envvars.get_pyrevit_env_var(envvars.ROUTES_SERVER)
        if srv is not None and srv.server is not None:
            live_cls = srv.server.RequestHandlerClass
            if live_cls not in targets:
                targets.insert(0, live_cls)
    except Exception:
        pass

    for cls in targets:
        _patch_handler_class(cls)
    return live_cls is not None and getattr(live_cls, "_agent_bridge_patched_v2", False)


def _ensure_live_http_lock(attempt=0):
    """Ensure live RoutesServer class is patched; retry until server exists."""
    try:
        ok = _install_http_serialization()
        if not ok and attempt < 15:
            t = threading.Timer(2.0, _ensure_live_http_lock, args=[attempt + 1])
            t.daemon = True
            t.start()
    except Exception:
        pass


def _patch_handler_class(cls):
    if getattr(cls, "_agent_bridge_patched_v2", False):
        return False
    orig_handle_route = cls._handle_route

    def _wrapped_handle_route(self, method):
        path = (getattr(self, "path", "") or "").split("?")[0]
        is_agent_exec = (path == "/agent/exec")
        job_id = None
        if is_agent_exec:
            try:
                job_id = self.headers.get("X-Agent-Job-Id")
            except Exception:
                job_id = None
            if job_id:
                _job_enqueue(job_id)

        # Non-ExternalEvent pure-Python endpoints do not touch shared REQUEST_HNDLR.
        if path in _HTTP_THREAD_ROUTES:
            return orig_handle_route(self, method=method)

        lock = RUNTIME["http_lock"]
        lock.acquire()
        try:
            if is_agent_exec and job_id:
                existing = _job_get_copy(job_id)
                if existing and existing.get("cancel_requested"):
                    _job_update(job_id, {"status": "cancelled",
                                         "finished_at": _now()})
                    self._write_response({
                        "ok": False, "cancelled": True, "job_id": job_id,
                        "error": "Job cancelled before execution started",
                    })
                    return None
                # Idempotency: a completed job_id returns its cached result
                # instead of executing model changes a second time.
                if existing and existing.get("started_at") \
                        and existing.get("status") in ("completed", "failed"):
                    cached = copy.deepcopy(existing.get("response"))
                    if cached is None:
                        cached = {
                            "ok": existing.get("status") == "completed",
                            "job_id": job_id,
                            "result": existing.get("result"),
                            "error": existing.get("error"),
                            "transaction": existing.get("transaction"),
                        }
                    cached["duplicate_job"] = True
                    self._write_response(cached)
                    return None
            return orig_handle_route(self, method=method)
        finally:
            lock.release()

    cls._handle_route = _wrapped_handle_route
    cls._agent_bridge_patched_v2 = True
    return True


# --------------------------------------------------------------------------
# JSON-safe conversion
# --------------------------------------------------------------------------
def _elem_name(obj):
    try:
        return obj.Name
    except Exception:
        try:
            return DB.Element.Name.GetValue(obj)
        except Exception:
            return None


def _jsonable(obj, depth=0, max_items=MAX_LIST_ITEMS):
    if obj is None or isinstance(obj, (bool, int)):
        return obj
    try:
        if isinstance(obj, long):  # noqa: F821  (IronPython 2)
            return int(obj)
    except NameError:
        pass
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            return None
        return obj
    if isinstance(obj, (str, type(u""))):
        s = obj if isinstance(obj, type(u"")) else obj
        if len(s) > MAX_STR_LEN:
            return s[:MAX_STR_LEN] + u"... [truncated]"
        return s
    if isinstance(obj, DB.ElementId):
        return int(obj.Value)
    if isinstance(obj, DB.XYZ):
        return [float(obj.X), float(obj.Y), float(obj.Z)]
    if isinstance(obj, DB.Element):
        name = _elem_name(obj)
        cat = None
        try:
            cat = obj.Category.Name if obj.Category else None
        except Exception:
            pass
        uid = None
        try:
            uid = obj.UniqueId
        except Exception:
            pass
        return {
            "id": int(obj.Id.Value), "unique_id": uid, "name": name,
            "category": cat, "class": obj.GetType().Name,
        }
    if isinstance(obj, dict):
        out = {}
        keys = list(obj.keys())
        for k in keys[:max_items]:
            out[str(k)] = _jsonable(obj[k], depth + 1, max_items)
        if len(keys) > max_items:
            return {"items": out, "shown": len(out), "total": len(keys),
                    "truncated": True}
        return out
    if isinstance(obj, (list, tuple, set)):
        seq = list(obj)
        out = [_jsonable(v, depth + 1, max_items) for v in seq[:max_items]]
        if len(seq) > max_items:
            return {"items": out, "shown": len(out), "total": len(seq),
                    "truncated": True}
        return out
    if depth > 6:
        s = str(obj)
        return s[:1000]
    if hasattr(obj, "GetEnumerator"):
        it = None
        try:
            it = obj.GetEnumerator()
            out = []
            n = 0
            while n <= max_items and it.MoveNext():
                if n < max_items:
                    out.append(_jsonable(it.Current, depth + 1, max_items))
                n += 1
            if n > max_items:
                d = {"items": out, "shown": len(out), "truncated": True}
                try:
                    d["total"] = int(obj.Count)
                except Exception:
                    pass
                return d
            return out
        except Exception:
            pass
        finally:
            try:
                if it is not None and hasattr(it, "Dispose"):
                    it.Dispose()
            except Exception:
                pass
    s = str(obj)
    return s[:2000]


def _safe_jsonable(obj):
    try:
        return _jsonable(obj)
    except Exception as ex:
        return {"error": "result serialization failed: %s" % ex,
                "fallback": str(obj)[:2000]}


# --------------------------------------------------------------------------
# transactions, failures and change tracking
# --------------------------------------------------------------------------
class _SwallowWarnings(DB.IFailuresPreprocessor):
    """Deletes warnings and rolls back on errors so NO modal dialog appears."""

    def __init__(self, sink):
        self.sink = sink

    def PreprocessFailures(self, accessor):
        has_error = False
        for f in accessor.GetFailureMessages():
            sev = f.GetSeverity()
            try:
                self.sink.append("%s: %s" % (sev, f.GetDescriptionText()))
            except Exception:
                pass
            if sev == DB.FailureSeverity.Warning:
                accessor.DeleteWarning(f)
            else:
                has_error = True
        if has_error:
            return DB.FailureProcessingResult.ProceedWithRollBack
        return DB.FailureProcessingResult.Continue


def _attach_quiet(t, sink):
    opts = t.GetFailureHandlingOptions()
    opts.SetFailuresPreprocessor(_SwallowWarnings(sink))
    opts.SetClearAfterRollback(True)
    t.SetFailureHandlingOptions(opts)
    return t


class Tx(object):
    """Context manager for model changes with warning suppression.

    If a transaction is already open (e.g. from `execute --tx`), Tx joins that
    outer transaction as a scope marker instead of illegally nesting a new
    DB.Transaction. Exceptions propagate so the outer transaction rolls back.
    """

    def __init__(self, name, document=None):
        self.name = name
        self.doc = document if document is not None else _CURRENT.get("doc")
        self.t = None
        self.nested = False

    def __enter__(self):
        if _TX_STATE["depth"] > 0 or self.doc is None:
            if self.doc is None:
                raise Exception("No active document for transaction")
            self.nested = True
            _TX_STATE["depth"] += 1
            return self
        sink = _CURRENT.get("failures")
        if sink is None:
            sink = []
            _CURRENT["failures"] = sink
        self.t = _attach_quiet(DB.Transaction(self.doc, self.name), sink)
        self.t.Start()
        _TX_STATE["depth"] += 1
        return self.t

    def __exit__(self, exc_type, exc, tb):
        try:
            if self.nested:
                return False
            if exc_type is not None:
                if self.t is not None and self.t.HasStarted() and not self.t.HasEnded():
                    self.t.RollBack()
                return False
            status = self.t.Commit()
            if status != DB.TransactionStatus.Committed:
                sink = _CURRENT.get("failures") or []
                raise Exception("Transaction '%s' ended with status %s (failures: %s)"
                                % (self.name, status, list(sink)))
            return False
        finally:
            _TX_STATE["depth"] = max(0, _TX_STATE["depth"] - 1)


class TxGroup(object):
    """Context manager for TransactionGroup -> one Ctrl+Z undo step."""

    def __init__(self, name, document=None):
        self.name = name
        self.doc = document if document is not None else _CURRENT.get("doc")
        self.tg = None
        self.nested = False

    def __enter__(self):
        if _TX_STATE["group_depth"] > 0 or _TX_STATE["depth"] > 0:
            # Nested group, or already inside one outer transaction (which is
            # already a single undo step): join the outer scope.
            self.nested = True
            _TX_STATE["group_depth"] += 1
            return self
        self.tg = DB.TransactionGroup(self.doc, self.name)
        self.tg.Start()
        _TX_STATE["group_depth"] += 1
        return self.tg

    def __exit__(self, exc_type, exc, tb):
        try:
            if self.nested:
                return False
            if exc_type is not None:
                self.tg.RollBack()
            else:
                self.tg.Assimilate()
            return False
        finally:
            _TX_STATE["group_depth"] = max(0, _TX_STATE["group_depth"] - 1)


class _ChangeTracker(object):
    def __init__(self):
        self.counts = {"added": 0, "modified": 0, "deleted": 0}
        self.ids = {"added": set(), "modified": set(), "deleted": set()}

    def on_change(self, sender, args):
        try:
            pairs = (
                (args.GetAddedElementIds(), "added"),
                (args.GetModifiedElementIds(), "modified"),
                (args.GetDeletedElementIds(), "deleted"),
            )
            for coll, key in pairs:
                for eid in coll:
                    self.counts[key] += 1
                    if len(self.ids[key]) < MAX_SAMPLE_IDS:
                        self.ids[key].add(int(eid.Value))
        except Exception:
            pass

    def summary(self, capped=True):
        d = {}
        for k in ("added", "modified", "deleted"):
            vals = sorted(self.ids[k]) if capped else list(self.ids[k])
            d[k + "_count"] = self.counts[k]
            d[k] = vals
        d["sample_capped"] = True
        return d


class JobCancelledError(Exception):
    pass


def check_cancelled():
    """Call inside long loops to support cooperative cancellation."""
    jid = _CURRENT.get("job_id")
    if jid and _job_cancel_requested(jid):
        raise JobCancelledError("Agent job cancelled by user")


def _norm_path(p):
    try:
        return os.path.normcase(os.path.normpath(os.path.abspath(p)))
    except Exception:
        return str(p or "")


def _all_element_ids(doc):
    # Revit forbids extracting from an unfiltered collector; union the two
    # mutually-exclusive element kind filters to cover every element.
    s = set()
    for col in (DB.FilteredElementCollector(doc).WhereElementIsNotElementType(),
                DB.FilteredElementCollector(doc).WhereElementIsElementType()):
        for eid in col.ToElementIds():
            s.add(int(eid.Value))
    return s


# --------------------------------------------------------------------------
# routes
# --------------------------------------------------------------------------
@API.route("/ping", methods=["POST"])
def ping(request, uiapp):
    # Self-heal on main thread: ping preflights run before execs, so by the time
    # clients receive preflight, live server class lock is guaranteed installed.
    try:
        _install_http_serialization()
    except Exception:
        pass
    data, err = _check(request)
    if err:
        return err
    uidoc = uiapp.ActiveUIDocument
    doc = uidoc.Document if uidoc else None
    title = doc.Title if doc else None
    path = doc.PathName if doc else None
    st = RUNTIME["stats"]
    st["last_main_thread_ok"] = _now()
    st["last_doc_path"] = path
    st["last_doc_title"] = title
    return {
        "ok": True,
        "bridge_version": BRIDGE_VERSION,
        "pid": os.getpid(),
        "revit_version": uiapp.Application.VersionNumber,
        "revit_build": uiapp.Application.VersionBuild,
        "python": sys.version,
        "active_doc": title,
        "active_doc_path": path,
        "active_doc_is_workshared": bool(doc.IsWorkshared) if doc else None,
        "active_doc_is_modified": bool(doc.IsModified) if doc else None,
        "is_family_doc": doc.IsFamilyDocument if doc else None,
        "active_view": doc.ActiveView.Name if doc and doc.ActiveView else None,
        "open_docs": [d.Title for d in uiapp.Application.Documents],
        "session_vars": sorted(k for k in _SESSION.keys() if k not in _INJECTED_NAMES),
    }


@API.route("/health", methods=["POST"])
def health(request):
    """HTTP-thread health check: never queued behind Revit main-thread work."""
    data, err = _check(request)
    if err:
        return err
    st = RUNTIME["stats"]
    now = _now()
    active = st.get("active_job_id")
    running_since = st.get("running_since")
    queued = 0
    _lock_state()
    try:
        for j in RUNTIME["jobs"].values():
            if j.get("status") == "queued":
                queued += 1
    finally:
        _unlock_state()
    last_ok = st.get("last_main_thread_ok")
    return {
        "ok": True,
        "bridge_version": BRIDGE_VERSION,
        "pid": os.getpid(),
        "active_job_id": active,
        "running_since": running_since,
        "running_seconds": round(now - running_since, 3) if running_since else None,
        "queued_jobs": queued,
        "last_main_thread_ok": last_ok,
        "seconds_since_last_main_thread": round(now - last_ok, 3) if last_ok else None,
        "last_doc_path": st.get("last_doc_path"),
        "last_doc_title": st.get("last_doc_title"),
        "note": "HTTP-thread health. Does not verify main thread availability; use ping for that.",
    }


@API.route("/job_status", methods=["POST"])
def job_status(request):
    """HTTP-thread job lookup: responds while a job is queued or running."""
    data, err = _check(request)
    if err:
        return err
    job_id = data.get("job_id")
    if job_id:
        job = _job_get_copy(job_id)
        if job is None:
            return {"ok": False, "job_id": job_id, "error": "Unknown job_id"}
        return {"ok": True, "job": job}
    limit = int(data.get("limit") or 20)
    limit = max(1, min(limit, 100))
    _lock_state()
    try:
        vals = [copy.deepcopy(v) for v in RUNTIME["jobs"].values()]
    finally:
        _unlock_state()
    vals.sort(key=lambda v: v.get("updated_at", 0), reverse=True)
    out = []
    for v in vals[:limit]:
        v.pop("response", None)
        v.pop("result", None)
        out.append(v)
    return {"ok": True, "jobs": out}


@API.route("/job_cancel", methods=["POST"])
def job_cancel(request):
    """Cancel a queued job immediately or flag a running job for cooperative cancel."""
    data, err = _check(request)
    if err:
        return err
    job_id = data.get("job_id")
    if not job_id:
        return {"ok": False, "error": "Missing 'job_id'"}
    _lock_state()
    try:
        job = RUNTIME["jobs"].get(job_id)
        if job is None:
            return {"ok": False, "job_id": job_id, "error": "Unknown job_id"}
        status = job.get("status")
        if status in ("completed", "failed"):
            job["cancel_requested"] = True  # prevents any accidental re-run
            return {"ok": True, "job_id": job_id, "mode": "already_finished",
                    "status": status}
        job["cancel_requested"] = True
        if status == "queued":
            job["status"] = "cancelled"
            job["finished_at"] = _now()
            job["updated_at"] = _now()
            mode = "dequeued"
        else:
            mode = "cooperative"
        job["updated_at"] = _now()
        return {
            "ok": True, "job_id": job_id, "mode": mode, "status": job["status"],
            "hint": ("Job never ran." if mode == "dequeued" else
                     "Running code must call check_cancelled() to stop; outer transaction rolls back."),
        }
    finally:
        _unlock_state()


@API.route("/exec", methods=["POST"])
def execute(request, uiapp):
    """Run agent Python in the live session on Revit's main thread."""
    try:
        _install_http_serialization()
    except Exception:
        pass
    data, err = _check(request)
    if err:
        return err
    code = data.get("code")
    if not code:
        return _deny("Missing 'code'", 400)

    # Client supplies the same job_id in header and JSON body.
    job_id = str(data.get("job_id") or uuid.uuid4().hex)

    # Cancelled while queued (or duplicate job_id handled by HTTP wrapper)
    if _job_cancel_requested(job_id):
        res = {
            "ok": False, "cancelled": True, "job_id": job_id,
            "error": "Job cancelled before execution started",
            "transaction": None, "failures": [], "changes": None,
        }
        _job_update(job_id, {"status": "cancelled", "response": res})
        return res

    uidoc = uiapp.ActiveUIDocument
    doc = uidoc.Document if uidoc else None

    # Document targeting guard (checked on main thread before any transaction).
    expected_path = data.get("expected_doc_path")
    if expected_path:
        actual = doc.PathName if doc and doc.PathName else None
        if not actual or _norm_path(actual) != _norm_path(expected_path):
            res = {
                "ok": False, "job_id": job_id,
                "error": "Active document mismatch: expected %s, got %s"
                         % (expected_path, actual or "<none>"),
                "result": None, "transaction": None, "failures": [],
            }
            _job_update(job_id, {"status": "failed", "response": res})
            return res
    expected_doc = data.get("expected_doc")
    if expected_doc and (not doc or expected_doc.lower() not in doc.Title.lower()):
        res = {
            "ok": False, "job_id": job_id,
            "error": "Active document title '%s' does not contain expected '%s'"
                     % (doc.Title if doc else "<none>", expected_doc),
            "result": None, "transaction": None, "failures": [],
        }
        _job_update(job_id, {"status": "failed", "response": res})
        return res

    started = time.time()
    _job_update(job_id, {"status": "running", "started_at": _now(),
                         "cancel_requested": False})
    st = RUNTIME["stats"]
    st["active_job_id"] = job_id
    st["running_since"] = _now()

    failures = []
    namespace_reset = False
    doc_key = (_norm_path(doc.PathName) if doc and doc.PathName
               else ("title:" + doc.Title if doc else None))
    if data.get("fresh"):
        _SESSION.clear()
        namespace_reset = True
    elif st.get("namespace_doc_key") is not None and st.get("namespace_doc_key") != doc_key:
        # Never carry live Element objects across an open-document switch.
        _SESSION.clear()
        namespace_reset = True
    st["namespace_doc_key"] = doc_key
    st["last_doc_path"] = doc.PathName if doc and doc.PathName else None
    st["last_doc_title"] = doc.Title if doc else None

    _CURRENT.update({"job_id": job_id, "failures": failures, "doc": doc})
    _SESSION.update({
        "uiapp": uiapp, "app": uiapp.Application, "uidoc": uidoc, "doc": doc,
        "DB": DB, "UI": UI, "Tx": Tx, "TxGroup": TxGroup,
        "args": data.get("args"), "result": None, "failures": failures,
        "check_cancelled": check_cancelled, "__name__": "__agent__",
    })

    tx_name = data.get("transaction")
    dry_run = bool(data.get("rollback"))
    if dry_run and not tx_name:
        tx_name = "Agent dry run (rollback)"
    tx_group_name = data.get("transaction_group")

    before_ids = None
    after_ids = None
    if dry_run and tx_name and doc is not None:
        try:
            before_ids = _all_element_ids(doc)
        except Exception:
            before_ids = None

    changes = None
    tracker = None
    tracker_cb = None
    tracker_src = None
    t = None
    tg = None
    ok = True
    cancelled = False
    error = None
    tb = None
    tx_status = None
    result = None
    buf = StringIO()
    old_out, old_err = sys.stdout, sys.stderr

    try:
        # DocumentChanged is an event on Application (not Document/UIApplication).
        # Auxiliary tracking must NEVER block user code.
        if not dry_run:
            try:
                evt_src = uiapp.Application
                tracker = _ChangeTracker()
                tracker_cb = tracker.on_change
                evt_src.DocumentChanged += tracker_cb
                tracker_src = evt_src
            except Exception:
                tracker = None
                tracker_cb = None
                tracker_src = None

        if tx_group_name and doc is not None and _TX_STATE["group_depth"] == 0:
            tg = DB.TransactionGroup(doc, tx_group_name)
            tg.Start()

        if tx_name:
            if doc is None:
                raise Exception("No active document for transaction")
            t = _attach_quiet(DB.Transaction(doc, tx_name), failures)
            t.Start()
            _TX_STATE["depth"] += 1

        sys.stdout = sys.stderr = buf
        exec(compile(code, "<agent>", "exec"), _SESSION)
        sys.stdout, sys.stderr = old_out, old_err

        # Serialize result and dry-run ID diff BEFORE commit/rollback so
        # rolled-back Elements/IDs are still valid.
        result = _safe_jsonable(_SESSION.get("result"))
        dry_changes = None
        if dry_run and before_ids is not None:
            try:
                after_ids = _all_element_ids(doc)
                added = sorted(after_ids - before_ids)
                dry_changes = {
                    "added_count": len(added),
                    "added": added[:MAX_SAMPLE_IDS],
                    "modified_count": None,
                    "deleted_count": 0,
                    "note": "dry-run: added IDs preview before rollback; model unchanged",
                }
            except Exception as ex:
                dry_changes = {"note": "dry-run ID diff failed: %s" % ex}

        if dry_run and t is not None:
            t.RollBack()
            t = None
            tx_status = "RolledBack (dry run)"
        elif t is not None:
            status = t.Commit()
            t = None
            tx_status = str(status)
            if status != DB.TransactionStatus.Committed:
                ok = False
                error = "Transaction status: %s" % tx_status

        if tg is not None:
            if dry_run:
                tg.RollBack()
            else:
                tg.Assimilate()
            tg = None

        if dry_changes is not None:
            changes = dry_changes
    except BaseException as ex:  # noqa - .NET exceptions included
        sys.stdout, sys.stderr = old_out, old_err
        ok = False
        error = "%s: %s" % (type(ex).__name__, ex)
        tb = traceback.format_exc()
        cancelled = isinstance(ex, JobCancelledError) or isinstance(ex, OperationCanceledException)
        if result is None:
            result = _safe_jsonable(_SESSION.get("result"))
        if t is not None and t.HasStarted() and not t.HasEnded():
            t.RollBack()
            t = None
            tx_status = "RolledBack (cancelled)" if cancelled else "RolledBack (error)"
        if tg is not None:
            try:
                tg.RollBack()
            except Exception:
                pass
            tg = None
    finally:
        sys.stdout, sys.stderr = old_out, old_err
        if t is not None and t.HasStarted() and not t.HasEnded():
            try:
                t.RollBack()
            except Exception:
                pass
        if tracker_src is not None and tracker_cb is not None:
            try:
                tracker_src.DocumentChanged -= tracker_cb
            except Exception:
                pass
        _TX_STATE["depth"] = 0
        _TX_STATE["group_depth"] = 0
        st["active_job_id"] = None
        st["running_since"] = None
        st["last_main_thread_ok"] = _now()
        _CURRENT.update({"job_id": None, "failures": None, "doc": None})

    if changes is None and tracker is not None:
        changes = tracker.summary()

    seconds = round(time.time() - started, 3)
    response = {
        "ok": ok,
        "job_id": job_id,
        "stdout": buf.getvalue(),
        "result": result,
        "error": error,
        "traceback": tb,
        "transaction": tx_status,
        "dry_run": dry_run,
        "cancelled": cancelled,
        "namespace_reset": namespace_reset,
        "changes": changes,
        "failures": list(failures),
        "seconds": seconds,
        "active_doc": doc.Title if doc else None,
    }

    status_label = "completed" if ok else "failed"
    _job_update(job_id, {
        "status": status_label,
        "finished_at": _now(),
        "seconds": seconds,
        "ok": ok,
        "dry_run": dry_run,
        "transaction": tx_status,
        "error": error,
        "result": result,
        "response": response,
    })
    return response


# Install serialization after route definitions. If hot-reloaded inside an
# /agent/exec call, the outer old wrapper stays in place for this call only; the
# new wrapper is active for every subsequent HTTP request.
try:
    _ensure_live_http_lock()
except Exception as _patch_ex:
    sys.stderr.write("AgentBridge HTTP lock install failed: %s\n" % _patch_ex)
