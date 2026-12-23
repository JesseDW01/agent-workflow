#!/usr/bin/env python3
"""Register (or unregister) the native Revit bridge MCP facade in MCP clients.

Registers server name `revit` (tools `mcp__revit__status`, `mcp__revit__exec`, ...)
in:
  - Pi          (~/.pi/agent/mcp.json)
  - Claude Code (~/.claude.json -> mcpServers)
  - OpenCode    (~/.config/opencode/opencode.json -> mcp)

Replaces OpenCode's legacy `revit` entry (npx mcp-server-for-revit) with the bridge
facade and saves timestamped backups before touching any config. No token is written
to config files: the server reads the bridge token file at runtime.

Usage:
  python install_mcp.py                     # install into all 3 clients
  python install_mcp.py --clients pi claude # subset
  python install_mcp.py --uninstall         # remove `revit` entry from all 3
"""
import argparse
import json
import os
import shutil
import sys
import time


def default_python():
    # Prefer standard Store Python (stdlib only is enough; avoids FreeCAD's bundled python).
    winapps = os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WindowsApps\python.exe")
    if os.path.isfile(winapps):
        return winapps
    return sys.executable


def config_paths():
    home = os.path.expanduser("~")
    return {
        "pi": (os.path.join(home, ".pi", "agent", "mcp.json"), "mcpServers"),
        "claude": (os.path.join(home, ".claude.json"), "mcpServers"),
        "opencode": (os.path.join(home, ".config", "opencode", "opencode.json"), "mcp"),
    }


def load_json(path):
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8-sig") as f:
        return json.load(f)


def backup_file(path):
    if os.path.exists(path):
        stamp = time.strftime("%Y%m%d-%H%M%S")
        bak = "%s.revitskill-%s.bak" % (path, stamp)
        shutil.copy2(path, bak)
        return bak
    return None


def atomic_write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".revitskill.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def entry_for(client, python_exe, server_path):
    if client == "pi":
        return {
            "command": python_exe,
            "args": [server_path],
            "timeout": 360,
            "exposure": "direct",
            "description": "Live Revit via pyRevit Agent Bridge: status, Python exec, dry-run/rollback, job cancel/status, inline view snapshots.",
        }
    if client == "claude":
        return {
            "type": "stdio",
            "command": python_exe,
            "args": [server_path],
        }
    if client == "opencode":
        return {
            "type": "local",
            "command": [python_exe, server_path],
            "enabled": True,
            "timeout": 15000,
        }
    raise ValueError(client)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--clients", nargs="+", choices=["pi", "claude", "opencode", "all"],
                    default=["all"])
    ap.add_argument("--uninstall", action="store_true")
    ap.add_argument("--python", default=default_python(), help="Python executable used to launch the server")
    args = ap.parse_args()

    clients = ["pi", "claude", "opencode"] if "all" in args.clients else args.clients
    server_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "revit_mcp_server.py")
    paths = config_paths()

    for c in clients:
        path, root_key = paths[c]
        data = load_json(path)
        mapping = data.get(root_key)
        if not isinstance(mapping, dict):
            mapping = {}
            data[root_key] = mapping
        bak = backup_file(path)
        if args.uninstall:
            mapping.pop("revit", None)
            atomic_write_json(path, data)
            print("[%s] removed revit entry from %s (backup: %s)" % (c, path, bak))
        else:
            entry = entry_for(c, args.python, server_path)
            prev = mapping.get("revit")
            if prev and isinstance(prev, dict):
                cmd = prev.get("command")
                if "mcp-server-for-revit" in json.dumps(cmd):
                    print("[%s] replacing legacy npx mcp-server-for-revit entry (backup: %s)" % (c, bak))
            mapping["revit"] = entry
            atomic_write_json(path, data)
            print("[%s] wrote revit MCP entry to %s (backup: %s)" % (c, path, bak))

    if not args.uninstall:
        print("\nNext steps:")
        print("  - Pi: run `/reload` in open sessions (or restart pi), then `/mcp` to verify.")
        print("  - Claude Code / OpenCode: restart running sessions to load the new server.")


if __name__ == "__main__":
    main()
