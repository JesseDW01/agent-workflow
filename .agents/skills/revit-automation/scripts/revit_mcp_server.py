#!/usr/bin/env python3
"""Native MCP stdio server for the pyRevit Agent Bridge (zero third-party deps).

Exposes 5 compact tools backed by the SAME hardened live-Python bridge as
`revit_bridge.py` (not the legacy C# Roslyn socket plugin):

    status      - non-blocking HTTP health + recent/running job info
    exec        - run IronPython 2.7 in live Revit (tx, dry_run, doc pinning)
    job_status  - inspect queued/running/completed jobs (and recover after timeout)
    job_cancel  - dequeue a queued job or cooperatively cancel a running job
    snapshot    - render a view and return an MCP image block (inline PNG)

Wire protocol: MCP stdio (newline-delimited JSON-RPC 2.0; Content-Length input
framing is also accepted). Never writes non-JSON text to stdout.
"""
import base64
import json
import os
import sys
import tempfile
import threading
import time
import traceback
import uuid

# Keep the skill repository free of __pycache__ when invoked by MCP clients.
sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import revit_bridge as bridge  # noqa: E402

SERVER_NAME = "revit"
SERVER_VERSION = "1.0.0"
MAX_DEFAULT_TEXT_CHARS = 80000

INSTRUCTIONS = (
    "Live Autodesk Revit control through the pyRevit Agent Bridge (runs on Revit's "
    "main thread via ExternalEvent, IronPython 2.7 - NO f-strings). Prefer passing "
    "expected_doc_path. Use dry_run=true for risky writes (rolls back and previews added "
    "IDs). Transactions with warning suppression: transaction='English name'. For view "
    "switching, Save, ExportImage, OpenDocument run WITHOUT transaction/dry_run. "
    "On timeout do NOT retry blindly: use job_status(job_id) or job_cancel(job_id). "
    "Never open modal dialogs in code. Verify writes by reading values back in a separate "
    "exec and visually with snapshot."
)

TOOLS = [
    {
        "name": "status",
        "description": (
            "Get bridge health (HTTP-thread: works even during Revit modal dialogs or running jobs), "
            "and optionally inspect a specific job_id or recent jobs. Does not run Revit model code."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "Specific job ID to inspect (includes full stored result)"},
                "limit": {"type": "integer", "description": "Recent jobs to include when job_id omitted (default 20)"},
            },
        },
    },
    {
        "name": "exec",
        "description": (
            "Execute IronPython 2.7 code inside the live Revit session on the main thread. "
            "Namespace: doc, uidoc, uiapp, app, DB, UI, Tx('name'), TxGroup('name'), args, result, "
            "check_cancelled(). Assign `result` to return data. Internal lengths are feet "
            "(mm(v)=v/304.8). No f-strings, no modal dialogs. Pass dry_run=true with "
            "transaction to preview changes with automatic rollback. Omit transaction for "
            "view switching / doc.Save / ExportImage / OpenDocument."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "Inline IronPython 2.7 source code (or supply `file`)"},
                "file": {"type": "string", "description": "Path to a .py file to execute on the bridge"},
                "transaction": {"type": "string", "description": "Wrap in a named transaction (Ctrl+Z label, warnings suppressed)"},
                "transaction_group": {"type": "string", "description": "Wrap in a TransactionGroup so multiple inner Tx calls become one Ctrl+Z step"},
                "dry_run": {"type": "boolean", "default": False, "description": "Always roll back (implies a transaction) and preview added IDs before rollback"},
                "expected_doc_path": {"type": "string", "description": "Required full path of active .rvt; job refuses to run on a different model"},
                "args": {"description": "Any JSON value exposed as `args` inside the script"},
                "fresh": {"type": "boolean", "default": False, "description": "Reset persistent Python namespace before running"},
                "timeout_s": {"type": "number", "default": 120, "description": "Client wait timeout in seconds. Timeout never cancels; poll job_status with returned job_id"},
                "queue": {"type": "boolean", "default": False, "description": "Skip preflight main-thread ping and queue even if Revit is currently busy (default false)"},
                "max_output_chars": {"type": "integer", "description": "Cap text response size; full result remains available via job_status"},
            },
        },
    },
    {
        "name": "job_status",
        "description": "Get status and final stored result of a queued/running/finished job (safe while Revit main thread is busy or showing a dialog).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "Job ID returned by exec/snapshot"},
                "limit": {"type": "integer", "default": 20, "description": "Recent jobs when job_id omitted"},
            },
        },
    },
    {
        "name": "job_cancel",
        "description": "Cancel a queued job before it runs, or request cooperative cancellation of a running job (code must call check_cancelled()). Safe during dialogs.",
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "string", "description": "Job ID to cancel"}},
            "required": ["job_id"],
        },
    },
    {
        "name": "snapshot",
        "description": "Render a Revit view to PNG via ExportImage and return the image inline so you can visually verify the model. Run outside transactions.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "view": {"type": "string", "description": "Exact view name (default: current active view)"},
                "px": {"type": "integer", "default": 1600, "description": "Horizontal pixel size (256-4000)"},
                "out": {"type": "string", "description": "Optional output .png path (otherwise saved to temp and path returned)"},
                "expected_doc_path": {"type": "string", "description": "Optional expected active .rvt path"},
                "timeout_s": {"type": "number", "default": 120},
            },
        },
    },
]


def _text_result(payload, is_error=False, max_chars=MAX_DEFAULT_TEXT_CHARS):
    text = json.dumps(payload, ensure_ascii=False)
    if max_chars and len(text) > max_chars:
        jid = payload.get("job_id") if isinstance(payload, dict) else None
        preview = text[:max_chars]
        payload = {
            "ok": payload.get("ok") if isinstance(payload, dict) else None,
            "job_id": jid,
            "truncated": True,
            "message": "Response exceeded max_output_chars (%d). Use job_status(job_id=%r) for full stored result."
                       % (max_chars, jid),
            "preview": preview,
        }
        text = json.dumps(payload, ensure_ascii=False)
    return {
        "content": [{"type": "text", "text": text}],
        "isError": bool(is_error),
    }


def _default_snapshot_path():
    root = os.path.join(tempfile.gettempdir(), "revit_mcp_snaps")
    os.makedirs(root, exist_ok=True)
    # Keep at most 20 recent snapshots in this folder.
    try:
        pngs = [os.path.join(root, f) for f in os.listdir(root) if f.lower().endswith(".png")]
        pngs.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        for old in pngs[20:]:
            try:
                os.remove(old)
            except OSError:
                pass
    except OSError:
        pass
    return os.path.join(root, "snap_%s.png" % uuid.uuid4().hex[:10])


def call_tool(name, args):
    args = args or {}
    try:
        if name == "status":
            limit = int(args.get("limit") or 20)
            if args.get("job_id"):
                st = bridge.bridge_status(job_id=args["job_id"], limit=limit)
            else:
                st = bridge.bridge_status(limit=limit)
            h = bridge.health()
            # Keep health compact and avoid repeating cached notes per bridge
            bridges = []
            for b in h.get("bridges", []):
                b = dict(b)
                b.pop("note", None)
                bridges.append(b)
            return _text_result({
                "ok": bool(h.get("ok")),
                "http_thread_health": {"bridges": bridges},
                "job_info": st,
            }, is_error=not bool(h.get("ok")))

        if name == "job_status":
            res = bridge.bridge_status(job_id=args.get("job_id"),
                                       limit=int(args.get("limit") or 20))
            return _text_result(res, is_error=not res.get("ok"))

        if name == "job_cancel":
            if not args.get("job_id"):
                return _text_result({"ok": False, "error": "job_id is required"}, is_error=True)
            res = bridge.bridge_cancel(args["job_id"])
            return _text_result(res, is_error=not res.get("ok"))

        if name == "exec":
            code = args.get("code")
            if code is None and args.get("file"):
                path = os.path.abspath(args["file"])
                if not os.path.isfile(path):
                    return _text_result({"ok": False, "error": "Script file not found: %s" % path}, is_error=True)
                with open(path, encoding="utf-8") as f:
                    code = f.read()
            if not code:
                return _text_result({"ok": False, "error": "Provide `code` or `file`"}, is_error=True)
            res = bridge.bridge_exec(
                code=code,
                tx=args.get("transaction"),
                rollback=bool(args.get("dry_run")),
                fresh=bool(args.get("fresh")),
                args=args.get("args"),
                timeout=float(args.get("timeout_s") or 120),
                expected_doc_path=args.get("expected_doc_path"),
                transaction_group=args.get("transaction_group"),
                preflight=not bool(args.get("queue")),
            )
            return _text_result(res, is_error=not res.get("ok"),
                                max_chars=args.get("max_output_chars") or MAX_DEFAULT_TEXT_CHARS)

        if name == "snapshot":
            out = args.get("out") or _default_snapshot_path()
            px = int(args.get("px") or 1600)
            px = max(256, min(px, 4000))
            res = bridge.bridge_snapshot(
                out=out, view=args.get("view"), px=px,
                timeout=float(args.get("timeout_s") or 120),
                expected_doc_path=args.get("expected_doc_path"))
            if not res.get("ok"):
                return _text_result(res, is_error=True)
            with open(res["image"], "rb") as f:
                b64 = base64.b64encode(f.read()).decode("ascii")
            meta = {
                "ok": True, "image": res["image"], "bytes": res.get("bytes"),
                "view": (res.get("result") or {}).get("view"),
                "view_type": (res.get("result") or {}).get("view_type"),
                "seconds": res.get("seconds"), "job_id": res.get("job_id"),
            }
            return {
                "content": [
                    {"type": "image", "data": b64, "mimeType": "image/png"},
                    {"type": "text", "text": json.dumps(meta, ensure_ascii=False)},
                ],
                "isError": False,
            }

        return _text_result({"ok": False, "error": "Unknown tool: %s" % name}, is_error=True)
    except Exception as ex:
        return _text_result({"ok": False, "error": "%s: %s" % (type(ex).__name__, ex),
                             "traceback": traceback.format_exc(limit=5)}, is_error=True)


class McpStdioServer(object):
    def __init__(self, stdin=None, stdout=None):
        self.stdin = stdin or sys.stdin.buffer
        self.stdout = stdout or sys.stdout.buffer
        self._wlock = threading.Lock()

    def send(self, obj):
        data = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        with self._wlock:
            self.stdout.write(data + b"\n")
            self.stdout.flush()

    def reply(self, req_id, result=None, error=None):
        msg = {"jsonrpc": "2.0", "id": req_id}
        if error is not None:
            msg["error"] = error
        else:
            msg["result"] = result if result is not None else {}
        self.send(msg)

    def handle(self, req):
        if not isinstance(req, dict):
            return
        method = req.get("method")
        req_id = req.get("id")
        params = req.get("params") or {}

        if method == "initialize":
            pv = params.get("protocolVersion")
            self.reply(req_id, {
                "protocolVersion": pv if isinstance(pv, str) and pv else "2024-11-05",
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": INSTRUCTIONS,
            })
            return
        if method == "ping":
            self.reply(req_id, {})
            return
        if method == "tools/list":
            self.reply(req_id, {"tools": TOOLS})
            return
        if method == "tools/call":
            name = params.get("name")
            targs = params.get("arguments") or {}
            if name in ("exec", "snapshot"):
                # Run long tools in background threads so job_status/job_cancel on
                # stdin can still be processed while Revit is busy.
                t = threading.Thread(target=self._call_and_reply, args=(req_id, name, targs))
                t.daemon = True
                t.start()
            else:
                self._call_and_reply(req_id, name, targs)
            return
        # Notifications (no id) never get a response
        if req_id is None:
            return
        if method in ("resources/list", "prompts/list"):
            self.reply(req_id, {})
            return
        self.reply(req_id, error={"code": -32601, "message": "Method not found: %s" % method})

    def _call_and_reply(self, req_id, name, targs):
        try:
            res = call_tool(name, targs)
        except Exception as ex:
            res = _text_result({"ok": False, "error": str(ex)}, is_error=True)
        self.reply(req_id, res)

    def _read_message(self):
        line = self.stdin.readline()
        if not line:
            return None
        if line.strip() == b"":
            return self._read_message()
        if line.lower().startswith(b"content-length:"):
            length = int(line.split(b":", 1)[1].strip())
            while True:
                h = self.stdin.readline()
                if not h or h in (b"\r\n", b"\n"):
                    break
            body = self.stdin.read(length)
            return json.loads(body.decode("utf-8"))
        return json.loads(line.decode("utf-8"))

    def serve_forever(self):
        while True:
            try:
                msg = self._read_message()
            except Exception as ex:
                sys.stderr.write("revit-mcp: bad input frame: %s\n" % ex)
                sys.stderr.flush()
                continue
            if msg is None:
                break
            if isinstance(msg, list):
                for item in msg:
                    self.handle(item)
            else:
                self.handle(msg)


if __name__ == "__main__":
    McpStdioServer().serve_forever()
