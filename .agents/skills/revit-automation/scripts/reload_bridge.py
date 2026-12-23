#!/usr/bin/env python3
"""Hot-reload AgentBridge startup.py inside the running Revit without restarting Revit.

Uses pyRevit's official script executor (`execute_extension_startup_script`) on the
Revit main thread (outside any transaction). Routes are re-registered and the HTTP
serialization lock / shared AppDomain runtime stay active.

Do NOT use pyRevit's `POST /pyrevit-core/sessions/` route to reload: it calls
`routes_server.stop()` from an ExternalEvent on the HTTP thread while that same HTTP
thread waits on the event, which can deadlock the Routes server.
"""
import json
import os
import sys

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import revit_bridge as bridge  # noqa: E402

STARTUP = os.path.normpath(os.path.join(HERE, "..", "bridge", "AgentBridge.extension", "startup.py"))

CODE = (
    "from pyrevit.loader import sessionmgr\n"
    "sessionmgr.execute_extension_startup_script(" + repr(STARTUP) + ", 'AgentBridge')\n"
    "result = 'AgentBridge startup.py hot-reloaded'\n"
)


def main():
    res = bridge.bridge_exec(CODE, timeout=120.0, preflight=True)
    # Second call confirms the freshly registered execute handler is serving.
    if res.get("ok"):
        verify = bridge.bridge_exec("result = doc.Title", timeout=20.0, preflight=False)
        res["verify_after_reload"] = {
            "ok": verify.get("ok"), "active_doc": verify.get("result"),
            "error": verify.get("error"),
        }
    print(json.dumps(res, indent=2, ensure_ascii=False))
    sys.exit(0 if res.get("ok") else 1)


if __name__ == "__main__":
    main()
