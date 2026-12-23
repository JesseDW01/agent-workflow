import ast
import base64
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.dont_write_bytecode = True

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPTS = os.path.join(ROOT, "scripts")
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

import revit_bridge as bridge  # noqa: E402
import revit_mcp_server as mcp  # noqa: E402


class StartupSourceTests(unittest.TestCase):
    def test_startup_py_is_valid_syntax_and_no_fstrings(self):
        p = os.path.join(ROOT, "bridge", "AgentBridge.extension", "startup.py")
        with open(p, encoding="utf-8") as f:
            src = f.read()
        tree = ast.parse(src, filename=p)
        for node in ast.walk(tree):
            self.assertNotIsInstance(node, ast.JoinedStr, "IronPython 2.7 has no f-strings")


class McpProtocolTests(unittest.TestCase):
    def run_wire(self, messages):
        inp = io.BytesIO(("\n".join(json.dumps(m) for m in messages) + "\n").encode("utf-8"))
        out = io.BytesIO()
        mcp.McpStdioServer(stdin=inp, stdout=out).serve_forever()
        lines = [l for l in out.getvalue().splitlines() if l.strip()]
        return [json.loads(l.decode("utf-8")) for l in lines]

    def test_initialize_and_tools_list(self):
        res = self.run_wire([
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        ])
        by_id = {r["id"]: r for r in res}
        self.assertEqual(len(res), 2)  # notification must not be answered
        self.assertEqual(by_id[1]["result"]["serverInfo"]["name"], "revit")
        tools = by_id[2]["result"]["tools"]
        self.assertEqual([t["name"] for t in tools],
                         ["status", "exec", "job_status", "job_cancel", "snapshot"])
        for t in tools:
            self.assertIsInstance(t["inputSchema"].get("type"), str)

    def test_exec_error_maps_to_mcp_is_error(self):
        with mock.patch.object(mcp.bridge, "bridge_exec",
                               return_value={"ok": False, "job_id": "j1", "error": "boom"}):
            res = mcp.call_tool("exec", {"code": "result = 1"})
        self.assertTrue(res["isError"])
        self.assertIn("boom", res["content"][0]["text"])

    def test_max_output_truncation_keeps_job_reference(self):
        big = {"ok": True, "job_id": "job-42", "result": "x" * 5000}
        res = mcp._text_result(big, is_error=False, max_chars=1000)
        payload = json.loads(res["content"][0]["text"])
        self.assertTrue(payload["truncated"])
        self.assertEqual(payload["job_id"], "job-42")

    def test_snapshot_returns_image_block(self):
        fake_png = b"\x89PNG\r\n\x1a\n" + b"0" * 100
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "snap.png")

            def fake_snap(out, **kw):
                with open(out, "wb") as f:
                    f.write(fake_png)
                return {"ok": True, "image": out, "bytes": len(fake_png),
                        "seconds": 0.5, "job_id": "s1",
                        "result": {"view": "3D", "view_type": "ThreeD"}}

            with mock.patch.object(mcp.bridge, "bridge_snapshot", side_effect=fake_snap):
                res = mcp.call_tool("snapshot", {"out": p})
        self.assertFalse(res["isError"])
        self.assertEqual(res["content"][0]["type"], "image")
        self.assertEqual(base64.b64decode(res["content"][0]["data"]), fake_png)


class BridgeClientTests(unittest.TestCase):
    def test_preflight_failure_never_sends_exec(self):
        with mock.patch.object(bridge, "bridge_ping", return_value={"ok": False, "error": "timeout"}), \
                mock.patch.object(bridge, "post") as post_mock, \
                mock.patch.object(bridge, "health", return_value={"ok": True, "bridges": []}):
            res = bridge.bridge_exec("result = 1")
        self.assertFalse(res["ok"])
        self.assertTrue(res["preflight_failed"])
        self.assertEqual(post_mock.call_count, 0)

    def test_timeout_returns_job_handle_and_queries_status(self):
        def fake_post(port, route, body, timeout=30.0, job_id=None):
            if route == "exec":
                raise bridge.BridgeTimeout("timeout")
            if route == "job_status":
                return {"ok": True, "job": {"job_id": job_id, "status": "running"}}
            raise AssertionError("Unexpected route " + route)

        with mock.patch.object(bridge, "bridge_ping", return_value={"ok": True, "port": 48884}), \
                mock.patch.object(bridge, "post", side_effect=fake_post):
            res = bridge.bridge_exec("import time; time.sleep(5)", timeout=0.2)
        self.assertFalse(res["ok"])
        self.assertTrue(res["timed_out"])
        self.assertTrue(res["job_id"])
        self.assertEqual(res["job"]["status"], "running")
        self.assertIn("Do NOT blindly re-send", res["error"])


class DiscoverTests(unittest.TestCase):
    PATH = r"D:\Models\House.rvt"

    def test_discover_with_expected_doc_path_pings_and_matches(self):
        health_res = {"ok": True, "bridges": [
            {"port": 48884, "last_doc_path": self.PATH, "last_doc_title": "House"}
        ]}
        ping_res = {"ok": True, "active_doc": "House", "active_doc_path": self.PATH}
        with mock.patch.object(bridge, "health", return_value=health_res), \
                mock.patch.object(bridge, "post", return_value=ping_res) as post_mock:
            port, info = bridge.discover(expected_doc_path=self.PATH)
        self.assertEqual(port, 48884)
        self.assertEqual(info["active_doc_path"], self.PATH)
        self.assertEqual(post_mock.call_args[0][1], "ping")

    def test_discover_ignores_stale_cached_doc_and_uses_fresh_ping(self):
        health_res = {"ok": True, "bridges": [
            {"port": 48884, "last_doc_path": r"D:\Old\Other.rvt", "last_doc_title": "Other"}
        ]}
        ping_res = {"ok": True, "active_doc": "House", "active_doc_path": self.PATH}
        with mock.patch.object(bridge, "health", return_value=health_res), \
                mock.patch.object(bridge, "post", return_value=ping_res):
            port, info = bridge.discover(expected_doc_path=self.PATH)
        self.assertEqual(port, 48884)

    def test_discover_refuses_wrong_active_doc(self):
        health_res = {"ok": True, "bridges": [{"port": 48884, "last_doc_path": None}]}
        ping_res = {"ok": True, "active_doc": "Other", "active_doc_path": r"D:\Other.rvt"}
        with mock.patch.object(bridge, "health", return_value=health_res), \
                mock.patch.object(bridge, "post", return_value=ping_res):
            with self.assertRaises(bridge.BridgeError):
                bridge.discover(expected_doc_path=self.PATH, preflight_timeout=1.0)


if __name__ == "__main__":
    unittest.main()
