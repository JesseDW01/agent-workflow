# Channel A — Live Agent Bridge (Python in the running Revit session)

`bridge/AgentBridge.extension/startup.py` (v2.0.0) registers pyRevit Routes endpoints. Two access surfaces use the **same** live engine and safety model:

- **A1 — Native MCP facade:** `scripts/revit_mcp_server.py` (server name `revit`, zero third-party Python deps). Exposes 5 tools: `status`, `exec`, `job_status`, `job_cancel`, `snapshot`.
- **A2 — Python CLI / importable client:** `scripts/revit_bridge.py` (CPython 3 stdlib).

Each main-thread call runs on **Revit's main thread via pyRevit's ExternalEvent** (same API context as a button click): real `uiapp`/`uidoc`, active view, user selection, immediate visual updates.

## Critical pyRevit Routes concurrency fix (v2)

pyRevit 6.5.3 Routes (`server.py`) creates **one global** `RequestHandler` + **one global** `ExternalEvent` on a `ThreadingMixIn` server. Concurrent HTTP requests overwrite `request`/`handler` and read each other's responses (verified: 10 parallel calls all returned `B2`/`B3` before the fix).

Bridge v2 wraps `HttpRequestHandler._handle_route` (patched on the **live** `RequestHandlerClass` and module class) with a shared `http_lock` for all main-thread routes. At Revit startup pyRevit runs extension startup scripts **before** `routes.activate_server()`, and `clean=True` script engines load separate module classes — so startup schedules a daemon timer retry until the live `RequestHandlerClass` exists, and `ping`/`execute` self-heal the patch on the main thread (`ping` preflights before every `exec` guarantee it is installed). Only `/agent/health`, `/agent/job_status` and `/agent/job_cancel` bypass the lock because pyRevit runs their handlers directly on the HTTP thread (their function signature is `(request)` with no `uiapp` parameter).

Shared runtime state (`http_lock`, `jobs`, `_SESSION`, `stats`) is stored in **`.NET AppDomain.SetData("RevitAgentBridge.RuntimeV2")`** so separate IronPython script engines share the exact same lock, job registry and session dict. If you hot-load startup scripts via `sessionmgr.execute_extension_startup_script`, pyRevit uses a `clean=True` engine with its **own** `pyrevit` module classes — patching `_routes_server.HttpRequestHandler` alone misses the live server class; always patch `srv.server.RequestHandlerClass` too.

## Contract

| Item | Value |
|---|---|
| Engine | **IronPython 2.7** on .NET 10. No f-strings. Use `.format()` or `%`. Keep code PY2/PY3-safe. `import System` explicitly when using `System.Int64` in a fresh namespace. |
| Namespace | `uiapp`, `app` (`uiapp.Application`), `uidoc`, `doc` (active document or `None` on Home screen), `DB`, `UI`, `Tx`, `TxGroup`, `args`, `result`, `failures`, `check_cancelled`. |
| Return data | Assign to `result`. Auto-JSON: `ElementId` → int, `XYZ` → `[x, y, z]` (feet), `Element` → `{id, unique_id, name, category, class}`, `.NET` enumerables → lists. |
| Output caps | Collections are capped at **500 items** (longer sequences become `{items, shown, total?, truncated: true}`). Strings >100k chars truncated. For huge exports write a CSV/JSON file and return the path + summary counts. |
| Persistence | Namespace persists on the same document; **automatically clears on active document path change** and on `fresh=true`. Wrap scripts in `def main(args): ...` + `result = main(args)` to keep loop variables out of the persistent namespace. Never cache `Element` handles across undo/doc switches — re-fetch by id. |
| Transactions | None by default. `transaction` (MCP) / `--tx` (CLI) wraps the whole script with quiet failure handling. Inside code, `with Tx("Name"):` works too. |
| Nested `Tx` | When a transaction is already open (via `--tx` or outer `Tx`), an inner `with Tx(...)` acts as a **scope marker joining the outer transaction** (no illegal nested `DB.Transaction`). Exceptions still propagate and roll back the outer transaction. |
| Undo grouping | `TxGroup("Name")` context manager or `transaction_group` param wraps inner committed transactions in `TransactionGroup.Assimilate()` → **one Ctrl+Z step**. Never nest a `TransactionGroup` inside an outer plain transaction (bridge treats nested groups inside `Tx` as scope markers for this reason). |
| Dry run | `dry_run: true` (MCP) / `--rollback` (CLI) **implies a transaction** even if `transaction` omitted. Runs script, serializes `result` **before** rollback, rolls back, returns `ok: true`, `dry_run: true`, `transaction: "RolledBack (dry run)"` and `changes` with `added_count` and `added` IDs (computed by diffing two filtered collectors before rollback — unfiltered `ToElementIds()` is forbidden by Revit). |
| Failure suppression | `Tx` / `--tx` attach `IFailuresPreprocessor` that **deletes warnings**, logs descriptions into `failures`, and returns `ProceedWithRollBack` on errors. Commit returning non-`Committed` status sets `ok: false`. |
| Non-transaction ops | Switching `uidoc.ActiveView`, `doc.Save()`, `OpenAndActivateDocument`, `doc.ExportImage`, `doc.Export` must run **without** `transaction` and **without** `dry_run` (e.g. do view switch + snapshot in separate `exec`/`snapshot` calls). |

## Non-blocking HTTP-thread endpoints

Because they never touch pyRevit's shared `RequestHandler` and run on HTTP threads:

| Endpoint | Returns | Works during modal dialog / long job? |
|---|---|---|
| `/agent/health` (`health` CLI / part of `status` tool) | `active_job_id`, `running_seconds`, `queued_jobs`, `last_main_thread_ok`, `last_doc_path`, cached doc | **Yes** (~7 ms measured while main thread slept) |
| `/agent/job_status` (`status` CLI / `job_status` or `status` MCP tool) | Full job record (including final `result` and `response` for single `job_id`), or recent `jobs` | **Yes** |
| `/agent/job_cancel` (`cancel` CLI / `job_cancel` MCP tool) | `mode: "dequeued"` (never ran) or `"cooperative"` (running; must call `check_cancelled()`) or `"already_finished"` | **Yes** |

Note: `health` verifies only HTTP-thread responsiveness. `ping` (and `exec` preflight) use the main thread and prove Revit is idle. When Revit is busy running one long job, `ping` from another process queues behind the HTTP lock and may time out — check `health` + `job_status` to distinguish "running job" from "modal dialog".

## Jobs, idempotency and timeouts

- Client generates a `job_id` UUID per call and sends it both as `X-Agent-Job-Id` header and in JSON body.
- While a request waits on the HTTP serialization lock it appears in `job_status` as **`queued`**.
- **Queued cancel is exact:** once cancelled while queued, the HTTP wrapper returns `{ok: false, cancelled: true}` and never invokes the script (verified live: zero side effects).
- **Running cancel is cooperative:** loops in your scripts must call `check_cancelled()` periodically. It raises `JobCancelledError`, rolling back the outer transaction and returning `cancelled: true`, `transaction: "RolledBack (cancelled)"`. Code that never calls `check_cancelled()` cannot be force-stopped mid-loop on Revit's main thread.
- **Timeout recovery:** client timeout (or MCP timeout) never cancels code. Response is `{ok: false, timed_out: true, job_id, job: <current record>, hint}`. Poll `job_status(job_id)` until status `completed`/`failed` to retrieve the stored `result`. Never blindly re-send.
- **Idempotency by `job_id`:** re-submitting an already completed/failed `job_id` returns its cached response with `duplicate_job: true` instead of running model changes again. (Normal callers should always use fresh job_ids; reuse only for explicit retry-after-connection-loss.)

## Change tracking

For committed (non-dry-run) scripts, bridge subscribes temporarily to `app.DocumentChanged` (`Application.DocumentChanged` — verified event source on Revit 2027) and returns `changes: {added_count, modified_count, deleted_count, added, modified, deleted, sample_capped: true}` (ID lists capped at 500 per kind). Auxiliary subscription is isolated with try/except so it never blocks user code. Dry runs report `added` IDs via pre/post ID diff (DocumentChanged does not fire on rollback).

## Client commands (CLI `scripts/revit_bridge.py`)

Common per-subcommand options: `--port P`, `--doc-path PATH` (exact normalized `PathName`), `--doc SUBSTR` (active title substring).

```bash
B="D:/GIT/agent-workflow/.agents/skills/revit-automation/scripts/revit_bridge.py"
python "$B" health                                  # HTTP-thread health on known bridges (~10 ms)
python "$B" ping [--doc-path "...CorbieLaan17.rvt"] # main-thread ping; proves Revit main thread idle
python "$B" exec -c "result = [v.Name for v in DB.FilteredElementCollector(doc).OfClass(DB.ViewPlan)]"
python "$B" exec work.py --tx "Add walls" --doc-path "D:\...\CorbieLaan17.rvt"
python "$B" exec work.py --tx "Probe" --rollback    # dry run; previews added IDs, rolls back
python "$B" exec work.py --tx "Step" --group "Whole feature"   # one Ctrl+Z group
python "$B" exec work.py --args '{"level":"Level 1"}' --timeout 120
python "$B" exec work.py --queue                    # skip preflight main-thread ping, queue behind busy work
python "$B" status <job_id>                         # HTTP-thread: full stored result once done
python "$B" status                                  # recent jobs across reachable bridges
python "$B" cancel <job_id>                         # HTTP-thread: dequeue or cooperative cancel
python "$B" snapshot C:/path/out.png [--view "3D"] [--px 1600]
```

- Default `exec` **preflights** with a main-thread `ping` (10 s `--preflight-timeout`). If Revit has a modal dialog open, `exec` aborts with `preflight_failed: true` and **never queues the script**. `--queue` opts into queueing behind busy work.
- Port discovery caches healthy ports in `%APPDATA%\pyRevit\agent_bridge_known_ports.json` and probes in parallel. This matters on Windows: unused ports in `48885..48893` can **blackhole TCP SYNs** (~1.5 s timeout each instead of instant connection-refused), turning a naive sequential scan into a 13.5 s stall. Client also uses a no-proxy opener for loopback.
- Python callers can import `revit_bridge` (`bridge_exec`, `bridge_ping`, `bridge_status`, `bridge_cancel`, `bridge_snapshot`, `health`) — library functions return dicts and never call `sys.exit`.

## MCP facade notes (`revit` server)

- `exec` returns text content containing JSON (`ok`, `job_id`, `result`, `error`, `traceback`, `failures`, `changes`, `transaction`, `dry_run`, `seconds`, etc.) and **`isError: true`** whenever `ok` is false (unlike legacy MCP which printed `"Code execution successful!"` even on `success: false`).
- `snapshot` returns an MCP `image` content block (`image/png` base64) plus a text block with the saved PNG path — no extra Read call needed to see it (and the file path is there if needed). Default image files go to `%TEMP%\revit_mcp_snaps\` (last 20 kept); temp export folders are always cleaned up.
- Long `exec` and `snapshot` tool calls run in background threads inside the MCP stdio process so `status`, `job_status` and `job_cancel` from stdin still get served while a job is running (verified live).
- `install_mcp.py` sets Pi `timeout: 360` and `exposure: "direct"`, and OpenCode `timeout: 15000` (OpenCode's MCP `timeout` key only governs fetching the tool list).

## "Anything a human can do": recipes (IronPython 2.7)

```python
from System import Int64
from System.Collections.Generic import List
mm = lambda v: DB.UnitUtils.ConvertToInternalUnits(v, DB.UnitTypeId.Millimeters)   # internal = feet

# --- Selection (what the user has selected / select for them)
sel = [doc.GetElement(i) for i in uidoc.Selection.GetElementIds()]
uidoc.Selection.SetElementIds(List[DB.ElementId]([e.Id for e in sel]))
uidoc.ShowElements(List[DB.ElementId]([eid for eid in uidoc.Selection.GetElementIds()]))

# --- Ask the user to click something (ONLY when user is actively waiting to click;
#     blocks main thread and subsequent jobs until user clicks or presses Esc)
from Autodesk.Revit.UI.Selection import ObjectType
ref = uidoc.Selection.PickObject(ObjectType.Element, "Pick a wall for the agent")
pt  = uidoc.Selection.PickPoint("Click insertion point")

# --- Views: switch, open, zoom (NO transaction)
v = next(x for x in DB.FilteredElementCollector(doc).OfClass(DB.View) if x.Name == "Level 1" and not x.IsTemplate)
uidoc.ActiveView = v                       # fallback: uidoc.RequestViewChange(v)
for uv in uidoc.GetOpenUIViews():
    if uv.ViewId == v.Id: uv.ZoomToFit()

# --- Documents (NO transaction for Open/Save)
uiapp.OpenAndActivateDocument(r"D:\path\model.rvt")
# doc.Save()  # ONLY with explicit user permission

# --- Run a ribbon command (fires AFTER this request returns; only last posted command counts)
uiapp.PostCommand(UI.RevitCommandId.LookupPostableCommandId(UI.PostableCommand.Wall))
# Non-postable/add-in commands: UI.RevitCommandId.LookupCommandId("ID_...")

# --- Create / modify (use transaction/dry_run or Tx)
lvl = next(l for l in DB.FilteredElementCollector(doc).OfClass(DB.Level) if l.Name == "Level 1")
w = DB.Wall.Create(doc, DB.Line.CreateBound(DB.XYZ(0,0,0), DB.XYZ(mm(5000),0,0)), lvl.Id, False)
w.get_Parameter(DB.BuiltInParameter.ALL_MODEL_INSTANCE_COMMENTS).Set("made by agent")
result = w

# --- Parameters (read like Properties palette)
result = dict((p.Definition.Name, p.AsValueString() or p.AsString()) for p in elem.Parameters if p.Definition)

# --- Load family / place instance (IronPython returns out-params as tuple)
ok, fam = doc.LoadFamily(r"D:\path\Thing.rfa")
if not ok:
    fam = next(f for f in DB.FilteredElementCollector(doc).OfClass(DB.Family) if f.Name in r"D:\path\Thing.rfa")
sym = doc.GetElement(list(fam.GetFamilySymbolIds())[0])
if not sym.IsActive: sym.Activate()
inst = doc.Create.NewFamilyInstance(DB.XYZ(0,0,0), sym, lvl, DB.Structure.StructuralType.NonStructural)
result = inst

# --- Export PDF (NO transaction)
opts = DB.PDFExportOptions(); opts.FileName = "out"; opts.Combine = True
doc.Export(r"C:\out", List[DB.ElementId]([sheet.Id]), opts)

# --- Long cancellable loop pattern
import time
def main(args):
    items = list(DB.FilteredElementCollector(doc).OfClass(DB.Wall))[:1000]
    done = 0
    for e in items:
        check_cancelled()   # aborts cleanly if job_cancel called; outer transaction rolls back
        p = e.get_Parameter(DB.BuiltInParameter.ALL_MODEL_INSTANCE_COMMENTS)
        # if not p.IsReadOnly: p.Set("processed")
        done += 1
    return {"processed": done}
result = main(args)
```

## Visual verification loop

1. Make change with `transaction` (or `dry_run` first) and return ids/counts in `result`; inspect `failures` and `changes`.
2. Call `snapshot` (`view` optional — view switch not required for export since `ExportImage` exports the specified view directly) and look at the returned PNG.
3. Read values back in a **separate** `exec` call. Don't trust the write call's own return alone.

## Gotchas & verified pitfalls

- Never open modal UI from bridge code (`TaskDialog.Show`, `forms.alert`, `forms.SelectFromList`). It blocks Revit and all subsequent jobs.
- `PostCommand` runs after your code returns, and only the last posted command counts. Don't expect its model effect in the same request.
- Never call the bridge's own HTTP endpoints synchronously from inside bridge `exec` code — the main thread would block waiting on the HTTP lock held for your current job (self-deadlock).
- Do NOT reload pyRevit by POSTing `http://127.0.0.1:48884/pyrevit-core/sessions/`: that route calls `sessionmgr.reload_pyrevit()` → `routes.init()` → `server.stop()` from an HTTP-waiting ExternalEvent and can deadlock `RoutesServer` shutdown. Use `scripts/reload_bridge.py` instead.
- Persistent namespace can hold stale `Element` objects after undo (`--fresh` clears them; document switch auto-clears).
- Long loops freeze Revit's UI while running (main thread). Batch sensibly and call `check_cancelled()`.
- Security: every request needs the token from `%APPDATA%\pyRevit\agent_bridge_token.txt`; installer binds Routes to `127.0.0.1` (pyRevit default is `0.0.0.0`). Verify netstat shows `127.0.0.1:48884`. Note pyRevit's built-in `/pyrevit-core/sessions/` route is unauthenticated on the same loopback port (`# TODO: auth` upstream).
- **Revit 2027 crash shortly after startup (`0xe0434352` / `NullReferenceException` in `ScriptIO.FlushUpToBudget`):** pyRevit 6.1+ with `verbose = true` or `debug = true` queues 600+ startup messages into `ScriptIO._pending`; `ScriptConsole.ComposeEntry` runs `DoEvents()` re-entrantly, letting `output_window.self_destruct(10)` dispose `this.renderer` mid-method. Keep `verbose = false` and `debug = false` in `%APPDATA%\pyRevit\pyRevit_config.ini` (use `filelogging = true` only), and ensure `_cleanup_output()` in `pyrevitlib/pyrevit/loader/sessionmgr.py` calls `out.output_stream.Flush()` *before* `self_destruct`. `scripts/install_bridge.ps1` enforces this.
- **`Element.HasPhases()` is False for infill walls (verified 2027):** walls auto-created when doors/windows are demolished (phases follow insert; `ArePhasesModifiable()` False, often zero bbox) still have valid `PHASE_CREATED` / `GetPhaseStatus()`. Filter on `CreatedPhaseId != InvalidElementId`, not `HasPhases()`. `doc.Delete` on them fails at commit ("Can't delete infilling element without deleting its insert or host") and rolls back the whole transaction — never bulk-delete them.
- IronPython: `DB.ElementId(i)` with a Python int can be ambiguous (BuiltInParameter/BuiltInCategory/Int64) → use `import System; DB.ElementId(System.Int64(i))`. `WallType.Name` can raise AttributeError → `DB.Element.Name.GetValue(t)`. `doc.GetUnusedElements` needs `HashSet[DB.ElementId]()`, not a Python `set` (verified 2027).
