# MCP reference — own `revit` bridge facade vs legacy C# executor

> **Two different MCP servers have both been called "revit MCP". Do not confuse them.**

| | **Own `revit` MCP facade** (Channel A1 — preferred) | **Legacy `mcp-server-for-revit` C# executor** (Channel B — fallback only) |
|---|---|---|
| Source | `scripts/revit_mcp_server.py` (stdlib Python, in this skill) | npm package `mcp-server-for-revit@1.0.0` + `RevitMCPPlugin` C# add-in |
| Talks to | **pyRevit Agent Bridge** (loopback HTTP, token auth, port 48884+) → live IronPython | Revit TCP socket plugin on hardwired **port 8080** → C# command handlers / Roslyn |
| Tools | 5 compact tools: `status`, `exec`, `job_status`, `job_cancel`, `snapshot` | 26 tools (`get_current_view_info`, `create_point_based_element`, `send_code_to_revit`, …) |
| Language inside Revit | **IronPython 2.7** (persistent namespace, `result` JSON) | C# compiled by Roslyn per call inside `Execute(Document document, object[] parameters)` |
| Transactions | Explicit (`transaction`, `Tx`, dry-run `rollback`, `transaction_group`); non-transaction actions supported | Auto-opens `Transaction` on installed build → cannot switch views / Save / Export via `send_code` |
| Error reporting | Full Python `traceback`, `failures`, proper MCP `isError: true` | Runtime errors lose inner exception unless caught by user code; Node prints `"Code execution successful!"` even on `success: false` |
| Auth / network | Token + `127.0.0.1` verified | **No auth, `0.0.0.0:8080`, arbitrary C# execution** |
| Status on this machine | Registered and verified connected in Pi, Claude Code and OpenCode via `install_mcp.py` | **Disabled as startup add-in** (manifest renamed `.addin.disabled` by `scripts/secure_legacy_mcp.ps1`); Revit restart unloads listener |

Sections below marked **Legacy C#** apply only to the legacy `send_code_to_revit` / `mcp-server-for-revit` tool set. All Revit API recipes in §§3–6 apply equally to IronPython via the bridge (translating C# syntax to Python — see `live-bridge.md` and `pyrevit-headless.md`).

---

## 0. Legacy C# MCP: security & operational warnings

1. **Unauthenticated RCE listener:** `SocketService` binds `TcpListener(IPAddress.Any, 8080)` (port hard-wired; config-port code commented out) with no token. Any host that can reach TCP 8080 can run arbitrary C# inside Revit's process. Installing/disabling the MCP entry in a client does **not** close this listener — it lives inside Revit.
2. **Never use `say_hello` as a health check:** it opens a **modal greeting dialog** in Revit (`SayHelloCommand`), freezing main-thread ExternalEvents until a human clicks OK.
3. **Re-enabling legacy (only if truly needed):** `powershell -File <skill>/scripts/secure_legacy_mcp.ps1 -Restore` then restart Revit; optionally re-add the OpenCode entry from the timestamped `opencode.json.revitskill-*.bak` created when `install_mcp.py` replaced it. Block inbound TCP 8080 via `secure_legacy_mcp.ps1 -BlockFirewall` (elevated).
4. **Scary log lines are a false alarm:** startup logs print `"创建命令实例失败 [x]: RevitMCPCommandSet.dll"` (`Failed to create command instance`) for all 23 commands — upstream `CommandManager.cs` logs that failure text **inside the success branch right after `RegisterCommand(command)`**. Commands actually register and run (verified live).

## 1. Legacy `send_code_to_revit` executor contract (verified live 2027)

- Code is injected into `static object Execute(Document document, object[] parameters)` inside `namespace AIGeneratedCode`, class `CodeExecutor`.
- `Document` variable is **`document`** (not `doc`, not `this.Document`). `this` is invalid (static method). `document` is `app.ActiveUIDocument.Document` — fails on Home screen (`NullReferenceException`) and cannot target a specific non-active or background document.
- Template imports ONLY: `System`, `System.Linq`, `Autodesk.Revit.DB`, `Autodesk.Revit.UI`, `System.Collections.Generic`. **Fully qualify or use C# `using`?** You cannot add top-level `using` directives inside the method body — qualify types like `System.Reflection.BindingFlags.Public` and `Autodesk.Revit.DB.Visual.Asset`.
- Return value is JSON-serialized with `JsonConvert.SerializeObject(result)` into a string field (`result.result` is a JSON-encoded string, e.g. `"\"CorbieLaan17\""` — double-encoded). Return a plain string for simple outputs, or a `Dictionary`/`JObject`/`anon object` of primitives (avoid raw Revit `Element` graphs with circular references). Skill previously recommended `File.WriteAllText` fallback — still works for large payloads.
- **Installed build (Feb 26, 2026; npm 1.0.0) ALWAYS opens one transaction** named `"执行AI代码"` (Chinese label in Ctrl+Z). **Never open your own `Transaction`** inside it — Revit rejects nested transactions. Also do **not** try `doc.Export`, `doc.Save`, `OpenDocumentFile` or `uidoc.ActiveView` inside it (not allowed inside a transaction).
  - `transactionMode: "none"` exists only in upstream git master (commit `86cf705`, Apr 5, 2026), **not** in npm `1.0.0` or the installed local DLL (verified absent from DLL strings and npm `build/`).
- **60 s hardcoded main-thread timeout vs 120 s Node timeout:** C# handler calls `RaiseAndWaitForCompletion(60000)`. After 60 s it reports timeout while the code **can still run and later commit**. Node SocketClient's own timeout is 120 s. Timeouts do not cancel.
- **No failures preprocessor on the auto transaction:** Revit warning dialogs can pop and block the call until timeout (unlike bridge `Tx` which suppresses warnings). Keep code warning-free and avoid operations known to warn.

### Verified failure modes of the legacy Node plugin & C# bridge

- **8 KB request ceiling (verified live):** C# `SocketService.HandleClientCommunication` reads once into `byte[8192]` with no length prefix or framing. A valid 10 KB C# snippet instantly failed with JSON-RPC `-32700: Invalid JSON`. Node `SocketClient.processBuffer` also assumes accumulated socket data parses as a single complete JSON object. Keep legacy C# snippets well below ~7 KB.
- **Concurrent callers corrupt each other (verified live):** C# command instances and their ExternalEvent handlers are singletons storing mutable fields (`_generatedCode`, `_executionParameters`, `ManualResetEvent`). Node's `withRevitConnection` mutex only serializes calls inside **one Node process**; separate MCP client instances or direct TCP clients collide. Verified: 6 parallel `send_code_to_revit` calls over separate sockets **all returned `"T2"`** instead of `T0..T5`.
- **Errors are hidden and mislabeled (verified over MCP stdio):**
  - User code exception (e.g. `throw new Exception("probe")`) comes back as `{success: false, errorMessage: "执行失败: Exception has been thrown by the target of an invocation."}` — reflection wraps user exceptions in `TargetInvocationException` and C# code returns only `ex.Message` (not `ex.InnerException` or stack trace).
  - **Workaround:** wrap your snippet in its own try/catch and return `ex.ToString()` (includes stack trace):
    ```csharp
    try {
        // your code
        return "ok";
    } catch (System.Exception ex) {
        return "ERROR: " + ex.ToString();
    }
    ```
  - Node wrapper unconditionally formats non-throwing responses as `"Code execution successful!\nResult: {...}"` even when inner JSON says `"success": false`, and never sets MCP `isError`.
- **Compilation behavior:** every call compiles a fresh assembly via Roslyn referencing all loaded AppDomain assemblies and `Assembly.Load`s it into the default context (never unloaded → memory growth across hundreds of calls). Median trivial round-trip measured **~576 ms** (vs bridge **~10–17 ms** HTTP-to-main-thread).
- **Line numbers are wrapper-relative:** zero-based `StartLinePosition.Line` reported as `Line N` — user line 1 is reported as **`Line 14`** in the installed template.
- **Structured legacy tools are narrow / buggy (verified source + live):**
  - `ai_element_filter` schema says `boundingBoxMin`/`Max` are `{p0:{x,y,z}, p1:{x,y,z}}`, backend expects `JZPoint {X,Y,Z}` — spatial filter params broken via tool schema.
  - `ai_element_filter` returns only thickness (`厚度`) and bbox height (`高度`) parameters on instances, reports zero matches as `Success: false` with Chinese message, and computes "total found" **after** `.Take(maxElements)` (so total equals maxElements when capped).
  - `store_project_data` / `store_room_data` / `query_stored_data` never read/write Revit — they write caller-supplied fields to SQLite `revit-data.db` **inside the npx cache folder** (wiped on cache cleanup/version change).
  - `ElementId.GetIntValue()` casts `id.Value` back to `int` (truncates >2^31 ids).
  - `mcp-servers-for-revit` upstream `.csproj` files target up to `net8.0` (Revit 2026); `2027` folder contains the R26 build (loads on .NET 10 via runtime roll-forward). Dynamic Roslyn compiles against loaded Revit 2027 API assemblies.

## 2. Probe the runtime API instead of assuming

When a known method/enum fails (in C# remember `System.Reflection` is not imported):

```csharp
Enum.GetNames(typeof(ScheduleFieldType))
typeof(ScheduleField).GetMethods(System.Reflection.BindingFlags.Public | System.Reflection.BindingFlags.Instance | System.Reflection.BindingFlags.DeclaredOnly)
```

In bridge Python (preferred): `clr.GetClrType(DB.ScheduleField).GetMethods(...)` (see `pyrevit-headless.md` §2 for reflection helper notes).

## 3. Verified Revit 2027 API facts (apply to bridge Python too)

- `ElementId.Value` (long). `IntegerValue` is **REMOVED**. Construct from long: `new ElementId((long)id)` in C#, `DB.ElementId(System.Int64(i))` in Python.
- `element.GetMaterialArea(matId, false)` — 2 args required. `element.GetMaterialVolume(matId)` — 1 arg only (no bool overload).
- Material cost parameter: `material.get_Parameter(BuiltInParameter.ALL_MODEL_COST)` — Double storage, Currency spec (`autodesk.spec.measurable:currency-2.0.0`).
- Element phase: `element.get_Parameter(BuiltInParameter.PHASE_CREATED).AsValueString()` returns the phase name string.
- Elements with material quantities: `WhereElementIsNotElementType()` + `e.Category != null && e.Category.HasMaterialQuantities`.
- Areas/volumes are internal units (sq ft / cu ft): `UnitUtils.ConvertFromInternalUnits(v, UnitTypeId.SquareMeters)`.
- **Creation return types are inconsistent:** `Material.Duplicate(name)` → `Material`, but `Material.Create(doc, name)` → `ElementId` (`doc.GetElement(id)` to get the `Material`).
- Fill pattern creation: `new FillPattern(name, FillPatternTarget.Model, FillPatternHostOrientation.ToHost, angleRadians, spacing1, spacing2)` (spacings in feet) + `FillPatternElement.Create(doc, fillPattern)`. Enum is `FillPatternHostOrientation`, NOT `FillPatternOrientation`.
- Assign patterns: `material.SurfaceForegroundPatternId = fillPatternElement.Id`; shading color via `material.Color` + `material.UseRenderAppearanceForShading = false` (otherwise new materials render gray in shaded views).
- **`AppearanceAssetEditScope` / `Application.get_Assets(AssetType.Appearance)` can hang Revit and pop modal dialogs** — call times out and rolls back. Avoid, or isolate in its own call after base creation commits. Prefer duplicating an existing material to inherit its appearance asset.
- **Appearance asset editing (verified working recipe, C# namespaces):**
  - Types live in `Autodesk.Revit.DB.Visual` (`Asset`, `AssetProperty`, `AssetPropertyDoubleArray4d`, `AppearanceAssetEditScope`) — fully qualify in C# executor.
  - `Material.Duplicate` **SHARES** the appearance asset with the source. Get an independent asset via `AppearanceAssetElement.Duplicate(name)` (returns `AppearanceAssetElement`, cheap) then assign `mat.AppearanceAssetId`.
  - `Asset` is NOT `IEnumerable` — enumerate via `asset.Size` + `asset[i]` indexer. Check `AssetProperty.IsEditable()` before writing.
  - Tint: set `<schema>_color` (e.g. `concrete_color`) AND `common_Tint_color` via `SetValueAsColor(Color)`; enable `common_Tint_toggle` if you want tint multiplier active. Keep connected bump/texture maps.

## 4. Material takeoff schedule recipe (verified working)

```csharp
var sched = ViewSchedule.CreateMaterialTakeoff(doc, ElementId.InvalidElementId); // in bridge: doc
var def = sched.Definition;
foreach (var f in def.GetSchedulableFields()) {
    var n = f.GetName(doc);
    if (n == "Material: Name") fName = def.AddField(f);   // keep ScheduleField refs
    // "Material: Cost", "Material: Area", "Material: Volume" also exist
}
def.IsItemized = false;
def.AddSortGroupField(new ScheduleSortGroupField(fName.FieldId, ScheduleSortOrder.Ascending));
def.ShowGrandTotal = true;
fArea.DisplayType = ScheduleFieldDisplayType.Totals;     // else grouped rows show "<varies>"
def.SetFieldOrder(new List<ScheduleFieldId> { fName.FieldId, fCost.FieldId, fArea.FieldId });
doc.Regenerate();                                        // required before reading table data
```

Read back: `sched.GetTableData().GetSectionData(SectionType.Body)` + `sched.GetCellText(SectionType.Body, row, col)`. In bridge IronPython run inside `with Tx("Schedule"):` (or `--tx`), then read cells back in a separate call after commit.

## 5. Phase filtering a schedule — works via view phase parameters

Filter tab has no Phase field for material takeoffs, **but schedule view honors phase settings**:

```csharp
sched.get_Parameter(BuiltInParameter.VIEW_PHASE).Set(ncPhaseId);
sched.get_Parameter(BuiltInParameter.VIEW_PHASE_FILTER).Set(showNewId); // PhaseFilter "Show New"
doc.Regenerate();
```
Verified 2027: 33 → 15 rows; overlapping material areas matched independent computation.

## 6. Confirmed API limitations (don't waste time)

- **Calculated-value (formula) schedule columns CANNOT be created via API** (still true in 2027):
  - `AddField(ScheduleFieldType.Formula)` and `InsertField` → `"fieldType is not a schedulable field type"`.
  - `TableCellCalculatedValueData` has no public constructor/factory; only `TableSectionData.Get/SetCellCalculatedValue` (get-only in practice). `ScheduleField` has no `SetFormula`. `FormulaManager` only validates/evaluates formula strings.
  - **Manual workaround for user:** schedule Properties → Fields → Calculated Value → Type Currency → `Material: Cost * Material: Area` (fallback `/ 1 m²` if "Inconsistent units"). Alternatively compute the table values in Python and write to a non-formula text/number field or external report.
- `ScheduleFieldType.CustomField` needs a custom-field server id — not usable directly.

## 7. Connectivity on legacy C# socket (if ever restored)

- `connect to revit client failed` → legacy add-in disabled/not loaded or Revit closed.
- `operation timed out` → Revit busy, modal dialog open, or job still running past 60 s. Never blindly resend.
