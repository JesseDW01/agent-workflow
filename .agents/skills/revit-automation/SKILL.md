---
name: revit-automation
description: >-
  Drive Autodesk Revit (2027, pyRevit 6.x) like a human would, from an agent: read and modify the model,
  select, switch views, run ribbon commands, create walls, families, materials and schedules, export, and
  screenshot views to verify visually. Three channels: (A) live Python in the running Revit via the
  pyRevit Agent Bridge — exposed both as native `revit` MCP tools and as `scripts/revit_bridge.py` CLI,
  (B) legacy mcp-server-for-revit C# `send_code_to_revit` (fallback only), (C) headless `pyrevit run`.
  Includes verified Revit 2027 API facts, job status/cancellation, dry-run rollback and doc pinning.
  USE FOR: revit, pyrevit, revitpy, revit api, revit python, rvt, rfa, family creation, schedule,
  material takeoff, revit mcp, send code to revit, pyrevit run, pyrevit extension, BIM automation.
  DO NOT USE FOR: Dynamo graphs, standalone C# add-in projects, IFC-only work without Revit.
type: prompt
whenToUse: >-
  Whenever the task touches an Autodesk Revit model (.rvt), family (.rfa), or the Revit/pyRevit API, or
  the user asks the agent to "do something in Revit".
metadata:
  version: "3.0.0"
  origin: "Revit 2027 verified skill + pyRevit Agent Bridge v2 + native stdio MCP facade over the bridge"
---

# Revit Automation

Goal: do in Revit anything a human can do, scripted, with every change verified. Knowledge here is **verified empirically on Revit 2027 + pyRevit 6.5.3**. Where it conflicts with training data, trust this skill and runtime reflection.

## 1. Pick the channel

| Situation | Channel | Speed / latency | Language |
|---|---|---|---|
| Revit open (default): native MCP tools `status`, `exec`, `job_status`, `job_cancel`, `snapshot` from server `revit` are exposed | **A1. Live bridge via own MCP** (`scripts/revit_mcp_server.py`) | ~10–30 ms per bridge call + MCP overhead | IronPython 2.7 |
| Revit open, no MCP tools in this client/session (or running shell scripts/subagents) | **A2. Live bridge via CLI** (`scripts/revit_bridge.py`) | ~10–30 ms per bridge call + process start | IronPython 2.7 |
| Bridge not installed, legacy `mcp-server-for-revit` plugin running | **B. Legacy C# MCP** (`send_code_to_revit`) — fallback only | ~0.6 s+ compile per call; see heavy limits | C# snippet |
| Revit closed, batch over closed `.rvt` files, building `.rfa` families unattended | **C. Headless `pyrevit run`** | 1–5 min boot per run, flaky | IronPython 2.7 |

**Channel A1 and A2 are the same engine.** MCP is only a thin stdio facade over the live pyRevit bridge; both share the same transaction, failure-suppression, job-queue and serialization rules.

Start every live session with either `status` (MCP tool, non-blocking) or:
```bash
python <skill>/scripts/revit_bridge.py health    # HTTP-thread: works even during modal dialogs
python <skill>/scripts/revit_bridge.py ping      # main-thread via ExternalEvent: confirms Revit idle
```
- `health` ok + `ping` ok → use Channel A (A1 or A2).
- `health` ok but `ping` fails/times out → bridge is alive but Revit main thread is blocked (modal dialog, edit mode) or busy running another job. Use `job_status` to check running jobs, or ask the user to close dialogs / press Esc. **Do not blindly queue modifying work.**
- `health` exit 2 / `ok: false` → bridge unreachable. If Revit is running, offer `scripts/install_bridge.ps1` (needs Revit restart). Otherwise fall back to B or C.

Tool naming by client (server name is `revit`, tool names are `status`, `exec`, `job_status`, `job_cancel`, `snapshot`):
- Claude Code / Pi native tool names: `mcp__revit__status`, `mcp__revit__exec`, `mcp__revit__snapshot`, etc. (In Pi default `codemode` exposure they may be called from codemode instead; this machine sets Pi `exposure: "direct"`.)
- OpenCode MCP tool names: typically `revit_exec`, `revit_snapshot`, etc.
- After registering MCP config on this machine, **reload/restart running client sessions** (`/reload` in Pi) for tools to appear.

## 2. Setup & scripts (one-time per machine)

- **Bridge (A):** `powershell -File <skill>/scripts/install_bridge.ps1`. Junctions `AgentBridge.extension` into `%USERPROFILE%\pyRevit`, enables Routes, binds Routes to `127.0.0.1`, and guards against `verbose/debug=true` startup crashes. Restart Revit after first install.
- **Own `revit` MCP facade:** `python <skill>/scripts/install_mcp.py` registers server `revit` into Pi (`~/.pi/agent/mcp.json`), Claude Code (`~/.claude.json`) and OpenCode (`~/.config/opencode/opencode.json`) with timestamped backups. `--uninstall` removes it. In OpenCode it **replaces** the legacy `npx mcp-server-for-revit` entry.
- **Hot-reload bridge after editing `startup.py` (no Revit restart):** `python <skill>/scripts/reload_bridge.py`. Uses pyRevit's official script executor on the main thread. Never use `POST /pyrevit-core/sessions/` for this — it can deadlock Routes from inside an ExternalEvent.
- **Legacy MCP security (important):** `mcp-servers-for-revit` binds **unauthenticated** `0.0.0.0:8080` with arbitrary C# execution. When switching to our bridge facade, run `powershell -File <skill>/scripts/secure_legacy_mcp.ps1` (reversibly disables its `.addin` manifest; Revit restart unloads the running listener). `-BlockFirewall` from an elevated shell blocks remote TCP 8080 immediately without a Revit restart; `-Restore` undoes.
- **pyRevit environment:** run `pyrevit env` to check installs/engines. Revit 2027 / .NET 10 `DriveInfo` fix: `references/pyrevit-headless.md` §4.

## 3. Core rules (all live channels)

1. **Probe before building.** Read project state first (levels, views, types, phases, selection, active document path). When an API name fails, reflect on runtime types (`clr.GetClrType(DB.X).GetMethods()` in Python, `typeof(X).GetMethods()` in C#). Never guess repeatedly.
2. **Pin the document on risky writes.** Pass `expected_doc_path` (MCP `exec` arg, or CLI `--doc-path`) so a job refuses to run if the user switched models or a second Revit instance answers.
3. **Revit 2027 API traps:** `ElementId.Value` (long) — `.IntegerValue` is **removed**; construct with `DB.ElementId(System.Int64(i))` (import `System` explicitly in fresh namespaces). `Ellipse.CreateCurve` (not CreateEllipse). `NewRevolution` takes a `Line` axis. `Material.Create` returns an `ElementId`. `OST_SpecialityEquipment` (British). `GroupTypeId.Dimensions` does not exist. `DocumentChanged` is an event on `Application` (`app`), not `Document`/`UIApplication`. Revit forbids `ToElementIds()` on an **unfiltered** `FilteredElementCollector`.
4. **Units:** internal length is **feet**. Convert with `DB.UnitUtils.ConvertToInternalUnits(v, DB.UnitTypeId.Millimeters)` or `v / 304.8`. Areas/volumes returned from API are internal sq ft / cu ft.
5. **Transactions:**
   - Use `transaction` (MCP) or `--tx` (CLI), or `with Tx("Name"):` inside code. They attach a failures preprocessor that **deletes warnings, rolls back on errors and returns failure descriptions** instead of popping modal dialogs.
   - Inner `with Tx(...)` inside an open `--tx`/`transaction` **joins the outer transaction** (scope marker, no illegal nested `DB.Transaction`). `with TxGroup("...")` / `transaction_group` assimilates multiple inner `Tx` commits into **one Ctrl+Z step** (never wrap `TransactionGroup` inside an open plain transaction).
   - **Dry run:** `dry_run=true` (MCP) / `--rollback` (CLI) implies a transaction if none is given and rolls back at the end. It serializes `result` *before* rollback and previews newly created ElementIds (`changes.added`) via ID diff.
   - **Outside transactions** (omit `transaction` and `dry_run`): switching `uidoc.ActiveView` (fallback `uidoc.RequestViewChange(v)`), `doc.Save()`, `OpenAndActivateDocument`, `doc.ExportImage`, `doc.Export`. Legacy C# MCP auto-wraps a transaction and cannot do these in its installed build.
6. **No modal dialogs, ever.** Never call `TaskDialog.Show`, `forms.alert`, `forms.SelectFromList`, or legacy MCP `say_hello`. An open dialog blocks main-thread ExternalEvents. Use `result`/`print` to report back to the user.
7. **Timeouts do NOT cancel Revit work.** If a call times out, its response includes `job_id` and instructions. **Never re-send modifying code after a timeout** — first call `job_status(job_id)` (non-blocking, returns the final stored `result` once done) or `job_cancel(job_id)`. `job_cancel` dequeues a `queued` job immediately and never runs its code; for `running` jobs it is cooperative via `check_cancelled()`, so put `check_cancelled()` in long Python loops (cancelled jobs roll back their transaction and return `cancelled: true`).
8. **Concurrency & batching.** Bridge v2 serializes ExternalEvent routes server-side, fixing pyRevit Routes' shared-handler cross-talk. Parallel calls are safe from cross-wiring, but they queue on Revit's one main thread — batch related operations into one script for speed. Never call bridge HTTP synchronously from inside bridge code.
9. **Verify like a human.** Read values back in a separate call (do not trust only the write call), check `failures` and `changes` counts, and use `snapshot` (MCP tool returns inline PNG; CLI writes `.png` then Read it) to look at the result. Cross-check schedule quantities against independent sums.
10. **Be careful with the user's model.** Prefer dry runs for risky bulk edits. One named transaction per logical step. Never `doc.Save()`, synchronize workshared models, delete in bulk or purge without user agreement. Don't run Channel C against a file open in the UI; abort Channel C if `doc.IsWorkshared` unless explicitly asked.
11. **State known limits honestly**, with a manual workaround (e.g. calculated-value schedule columns cannot be created via API — see `references/mcp-csharp.md` §6).
12. **OneDrive paths move between sessions.** Re-verify file paths before scripted runs.

## 4. Reference files

- **`references/live-bridge.md`** — Channel A1/A2 full contract: MCP tools, CLI, transactions/dry-run/jobs, namespace persistence/reset, recipes (selection, views, families, parameters, PostCommand, export), gotchas.
- **`references/mcp-csharp.md`** — Legacy Channel B C# executor contract and limitations, plus cross-channel verified Revit 2027 API facts (materials, appearance assets, material takeoff schedules, phase filters).
- **`references/pyrevit-headless.md`** — Channel C headless execution, family authoring, FamilyManager/visibility recipes, materials, shared parameters and schedules. Applies to every channel unless noted.

## 5. Learning loop

When you discover a new verified fact (an API rename, a recipe, a pitfall), add it to the matching `references/*.md` in this repo (`D:\GIT\agent-workflow\.agents\skills\revit-automation`) with "verified 2027" and a one-line why. Keep facts empirical; don't add generic API docs. Unit tests for the client and MCP facade live in `tests/test_bridge_and_mcp.py` (run with `python -B -m unittest discover -s tests`).
