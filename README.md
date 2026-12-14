
## 2026-09-17 — mCode premium UI refresh
- Dashboard branding changed from `mtQuant Parameter Copier` to `mCode`.
- Source Portfolio, Segment, Parameters to Modify, and Strategy Tag remain in the top control strip with aligned headings and compact controls.
- Source selection controls were tightened so the strip remains horizontally aligned on desktop; search-mode Load All stays on the main control line.
- Refined buttons, inputs, toggles, cards, shadows, focus states, spacing, and background treatment for a more modern/premium UI while preserving existing behavior.
- Strategy Tag manager remains a compact anchored scrollable popover rather than a full-screen modal.
# mtQuant Parameter Copier — MCP-compatible build

This build supports the gateway interface verified with mtQuant MCP Server 1.0.0.20, and retains direct-tool routing for older MCP servers.

## Download future schema changes

### Automatic check from start.bat

`start.bat` now runs the baseline/schema check after dependencies are ready, before starting the dashboard. On the first launch without a full audit baseline, it downloads and saves the current MCP version, all advertised tool schemas, configuration fields, and code contract. On subsequent launches it checks the server name/version: an unchanged version skips downloading; a different version captures the latest details and creates a comparison ZIP with both the old and new snapshots. Only after a complete capture and verified ZIP does it archive the old baseline and save the new version and full snapshot. Failed captures leave the baseline intact so the next launch retries. A schema-check failure is displayed but does not prevent dashboard startup.

Automatic checking is version-based. Use the manual download BAT to detect schema changes made without a server version bump. Updating the audit baseline records the new server contract; it does not automatically rewrite dashboard code or its separate compatibility baseline. The startup-enabled project ZIP omits the machine-specific audit baseline so your first launch initializes it locally; an existing baseline in your project is retained.

1. Keep mtQuant running and logged in, and double-click `Download_Latest_Schema.bat`.
2. Wait for the capture to complete. The terminal prints the ZIP path under `schema_audit`.
3. Share that ZIP for review. It includes the latest and baseline schemas, detailed changes, code contracts, and project source used to interpret the changes.

The full baseline is stored as `schema_audit/baseline.json`. Manual downloads never overwrite it. You can also use `Set_Schema_Baseline.bat` to explicitly refresh it; the previous baseline is archived. This full audit baseline is separate from the dashboard's existing required-tool health baseline.

The downloader collects every advertised toolset and tool schema, including operations the dashboard does not currently use. It collects paginated configuration fields, nested sections, enum values, required fields, defaults, descriptions, and any other tool metadata returned by the MCP. Output/return details are limited to what the MCP documents; this does not download mtQuant's internal implementation.

`CHANGES.json` records added/removed/changed properties with before/after values and flags changes affecting required tools. `CODE_CONTRACT.json` captures required tool aliases, Python functions and parameters, MCP call expressions, and source hashes. The ZIP includes Python/HTML/BAT source for review of dynamically constructed payloads and UI functions, but excludes local configuration, portfolio data, and runtime logs. `SUMMARY.txt` explains completeness and lists changes. Incomplete captures are marked invalid for comparison and cannot replace a baseline.

The audit runs discovery and description operations only. It does not invoke portfolio mutations, trading operations, or backtests. Python and the project's existing Flask dependencies are required; run `start.bat` first if these are missing.

## 2026-09-30 — MCP schema and tool compatibility fix

The latest MCP exposes five entry-point tools in `tools/list`. Portfolio and Strategy Tag tools remain available through `list_toolsets`, `describe_tool`, and `call_tool`. Previously the dashboard treated these hidden tools as missing.

- Each MCP connection discovers toolsets and describes the dashboard's required hidden tools before using them. Schemas are cached per connection and refreshed after reconnecting.
- Hidden operations use `call_tool` with their original argument object. Directly exposed operations still use direct calls. Existing argument names, including `includeUnused`, `changesJson`, and `overridesJson`, match the verified latest schema.
- Fresh Strategy Tag connections use the same discovery and routing logic. Strategy Tags continue to come exclusively from `list_strategy_tags`.
- MCP `isError` and gateway `{error, code}` results now fail explicitly, preserving error details. Failed mutations are not automatically retried.
- The Tools health check compares effective required-tool schemas rather than treating hidden tools as removed. `list_portfolios` is now included in the required contract because the code uses it.
- The bundled baseline was refreshed from the installed 1.0.0.20 server. It contains the directly exposed tools plus schemas for the dashboard's required hidden operations, not every unrelated hidden MCP tool. Raw diagnostics retain the actual entry-point inventory separately.

Validation: all 40 offline tests passed (`python -m unittest discover -v`). A read-only check against the installed MCP resolved all required tools and successfully fetched Strategy Tags. No portfolio mutation or browser save was exercised.

Run: extract the updated ZIP and launch `start.bat` with mtQuant running and logged in. Existing custom `config.json`, if used, should be retained alongside the extracted files.

Changed files: `mtquant_server.py`, `test_mcp_gateway.py`, `mcp_diagnostics/baseline_schema.json`, and this README. Historical notes below describe previous releases.

## Important schema behavior

The dashboard does **not** hard-code Stop Loss type values. On startup it calls `describe_config_fields` for the `leg` section and `sl` fields, then populates the Stop Loss Type dropdown from the installed MCP schema.

If the installed schema contains `Percent`, the UI exposes it and sends the exact schema value through `sl_type` / `sl_value`.

If `Percent` is absent, the UI does not invent it. The current documented config schema distinguishes the normal `sl_type`/`sl_value` stop from `sl_trail`, whose `is_percent` fields are specifically for percent/point-based trailing.

## Run

1. Start mtQuant and log in.
2. Run `start.bat`.
3. Open the dashboard.

The backend uses the current MCP wrapper names and camelCase arguments, including `get_template_details`, `list_templates`, `create_portfolio`, `update_portfolio`, `validate_portfolio`, and `describe_config_fields`.


## Strategy Tag Assignment

This build uses the installed mtQuant MCP `list_strategy_tags` tool to fetch the authoritative Strategy Tag list, including unused tags. The dashboard adds **Change Strategy Tags** for selected portfolios.

- **Sequential**: assigns one selected tag to each selected portfolio, in portfolio selection order. It requires at least as many selected tags as portfolios.
- **Cycle**: repeats the selected tags when there are fewer tags than portfolios.
- The dashboard previews the complete portfolio → tag mapping before applying it.
- On Apply, the backend calls mtQuant `update_portfolio` with only `strategy_tag`, so other portfolio settings are not intentionally changed.
- The backend validates selected tags against the live `list_strategy_tags` result before starting the update job.
- Changes are processed in a background job with progress/results and the existing Cancel control.

The implementation was built against the mtQuant MCP schema snapshot generated on 12-Sep-2026, which exposes `list_strategy_tags`, `update_portfolio`, and 40 tools in total.

## Parameter update behavior
- Apply Changes sends only the parameters selected in the Parameters to Modify dropdown.
- Any unselected parameter is omitted from `update_portfolio`, so its original value remains unchanged.
- Stop loss, target, combined stop loss, and combined target use mtQuant's `{value, is_percent}` wire format.
- Entry Time and Square-off Time support Same/Change modes. For Apply Changes, use Same; Change is intended for Create Copy ranges.


### Straddle Width + signed Wait & Trade
- Straddle Width is available as a selectable parameter with Same/Change modes. Change defaults to Base 0, Max 3, Increment +0.1; increments must always be positive. The mtQuant wire field is `straddle_width_multiplier` as `{value,is_percent}`.
- Wait & Trade Change mode accepts signed increments. For example, Base `0`, Max `-10`, Increment `-1` generates `0,-1,...,-10`. When Unit is Percent, values may not go below `-100%`.

## Startup / diagnostics
- `start.bat` starts the Flask backend first and waits for `/api/status` to return HTTP 200 before opening the dashboard, avoiding the file:// startup race.
- The dashboard shows only `Tools` and `Connection` status indicators. `Tools` compares the MCP tools actually used by this code against the local baseline; a mismatch/missing tool creates a schema-change ZIP under `mcp_diagnostics/reports/`.
- The bottom Loop Action has an unlabeled Change-Tags checkbox. When enabled, the backend calculates the exact number of parameter combinations, checks that enough distinct live Strategy Tags exist after excluding the selected portfolios' original tags, and assigns one fresh tag to every portfolio/copy within each parameter loop. No tags are invented or manually entered.
- The Error Report button captures client/server/MCP diagnostics and opens a Save dialog where supported.

## MTQuant Strategy Configuration Catalog
- Run `mtquant_strategy_catalog.bat` to open a separate read-only table of saved portfolio configurations fetched from the installed mtQuant MCP server.
- The table includes portfolio name, strategy tag, index, premium selector, Wait & Trade, leg target/SL, configured re-entry/re-execution limits, portfolio max loss/profit, leg count, entry and square-off times, expiry, enabled status, and last update.
- Filter by strategy tag or search across the visible columns. Export the current view to CSV, save the fetched configuration fields as JSON, or double-click a row to inspect its JSON.
- Disabled saved portfolios are included. Temporary/scratch portfolios can be included using the checkbox before pressing Refresh. This tool only reads and exports configuration; it does not update portfolios or submit trades.

## MTQuant Combined Research Dashboard
- Run `mtquant_combined_dashboard.bat` for a local browser-based app with **Backtest report** and **Strategy configurations** tabs.
- Upload the detailed mtQuant `.htm`/`.html` backtest file in the web UI. The app runs its own `mtquant_combined_report.py` generator against an isolated copy and serves the resulting interactive report inside the combined view. The standalone `mtquant_report_launcher.bat` continues to use `MTquant_Report_v2.py`.
- The configuration tab reads the current saved portfolio settings from the local mtQuant MCP connection. It supports Strategy Tag filtering, text search, CSV/JSON export, row-level JSON inspection, and refresh.
- Strategy configuration rows flag leg SLs above the adjustable percentage threshold and legs with no SL. The table can filter those conditions and sort by name, tag, leg SL, deployed capital, or max-loss percentage.
- Each configuration table header has an Excel-style menu for sorting and selecting column values. The combined page scrolls vertically as one page; the wide table scrolls horizontally.
- The Strategy configurations table also has a bottom slider synchronized with horizontal scrolling so columns can be reached without using the table's scrollbar.
- The max-loss percentage check compares an absolute rupee `combined_loss` with estimated deployed capital. The input is margin for two active legs (NIFTY defaults to ₹240,000); each active leg contributes half that amount times its lots, while idle legs are excluded. Set an appropriate value for each index. Other max-loss bases are shown as not scored.
- The Strategy configurations tab scores matched portfolios on a 1–10 risk-o-meter using backtested drawdown depth and duration, intraday low, daily high–low P&L range, and configured stops. Click a score to inspect its factors; high–low range is a volatility proxy, not a time-ordered intraday drawdown.
- **Finish** compares the report's final selected portfolios, including the portfolio-table Strategy tag filter, with current mtQuant IDs. Backtest-only `_REX`, `_SL_REX`, and `_TGT_REX` IDs retain their saved original when present; other absent report IDs are disclosed. It previews exact keep/delete lists and requires a typed confirmation before irreversible bulk deletion. A local configuration JSON backup is saved first; it does not restore mtQuant history.
- **Collapse identical configs by tag** combines a tag's portfolios into one row only when their complete saved configurations match. Tags with differing configurations stay expanded.
- Each generated run is saved under `report_runs/combined_runs/<run-id>/`; source reports and the original `dashboard.html` are not modified. Close the launcher process to stop its localhost web server.

## Final diagnostics and Change-Tags behavior
- Startup waits for `/api/status` before opening the dashboard.
- `Tools` checks only MCP tools actually used by the dashboard and compares their `inputSchema` to a local baseline.
- `Connection` reflects dashboard/backend connectivity.
- Change-Tags is enabled by the checkbox beside the Loop button. It calculates required loop combinations, verifies enough fresh live Strategy Tags exist, and assigns one fresh tag per parameter loop across all selected portfolios.
- Error Report exports a diagnostic ZIP using the browser save/download flow.

## MCP Strategy Tag Incident — 16-Sep-2026

### Confirmed facts
- `list_strategy_tags` and `list_portfolios` are two different MCP tools and must remain separate.
- The live MCP schema contains `list_strategy_tags` and its `includeUnused` argument; the schema matched the dashboard call contract.
- The user's standalone Strategy Tag Fetcher successfully retrieves the Strategy Tags.
- The main dashboard previously called the same tool through its long-lived shared MCP connection and the mtQuant MCP log showed the internal `/api/strategy-tags?include_unused=true` request returning HTTP 400.
- Therefore the failure was not caused by treating portfolios as tags and was not a schema-name mismatch.

### Fix
- The dashboard's authoritative Strategy Tag fetch now creates a **fresh MCP stdio connection**, performs `initialize` + `notifications/initialized`, calls the actual `list_strategy_tags` tool, normalizes its response, and closes that dedicated connection.
- This intentionally matches the known-working standalone Strategy Tag Fetcher transport.
- `list_portfolios` is **never** used as a Strategy Tag fallback.
- If `list_strategy_tags` fails, the dashboard reports the actual MCP error instead of converting it into a false zero-tag result.
- Manual Error Report includes Strategy Tag diagnostics: request arguments, MCP server information, success/error attempts, raw response/error, and normalized tag result when available.

### Change Tags loop contract
1. Change Tags checkbox ON.
2. Fetch actual Strategy Tags via `list_strategy_tags`.
3. Exclude the selected portfolios' original tags.
4. Deduplicate tags case-insensitively and normalize to uppercase.
5. Require one distinct fresh tag per parameter combination.
6. If enough tags exist, start the existing loop unchanged.
7. If not enough tags exist, show the real fetch/availability error; never fabricate tags and never derive tags from portfolios.

### Debugging rule for future iterations
When Strategy Tags fail, inspect in this order:
1. Live MCP `tools/list` schema for `list_strategy_tags`.
2. Exact `tools/call` arguments.
3. MCP raw response / IsError state.
4. mtQuant internal HTTP status.
5. Connection lifecycle/transport differences against the standalone fetcher.
6. Response parsing only after the above are confirmed.

Do not change the Strategy Tag logic to use `list_portfolios` merely because that tool happens to expose a `strategy_tag` field.


## Portfolio Create Incident — 16-Sep-2026

### Symptom
During Loop/Create Copy, mtQuant showed rows such as `S150X_1020_CS(500)` with:
`error: mtQuant did not return portfolio_id.`

### Confirmed MCP contract
The live `create_portfolio` schema documents a result containing `{portfolio_id, requested_portfolio_id}`. The dashboard was incorrectly assuming that the decoded wrapper result would always be a plain dictionary at the top level and was doing `result.get("portfolio_id")`.

### Fix
- Added tolerant `portfolio_id` extraction across the MCP response wrappers used by mtQuant: direct object, `structuredContent`, nested `result`/`data`/`content`/`value`, and JSON-encoded text.
- Also accepts the documented camelCase forms `portfolioId` / `requestedPortfolioId` where encountered.
- If the MCP response omits the ID, the dashboard checks the authoritative saved-portfolio inventory for the exact requested ID before accepting creation. It does **not** guess an unrelated alternate portfolio ID.
- If neither the response nor the authoritative inventory proves the created ID, the error now includes the requested ID and the decoded create response so the next Error Report contains actionable evidence.
- Manual Error Report now includes the current mutation job context and individual create results/errors under `RUNTIME/JOB_CONTEXT.json`.

### Strategy Tag transport reference
The known-working standalone fetcher uses the exact MCP call:

`list_strategy_tags(includeUnused=true)`

In Python this is sent as:

`{"includeUnused": True}`

Do not change this to `include_unused` at the MCP tool layer. The `include_unused` spelling belongs only to mtQuant's internal HTTP endpoint observed in earlier diagnostics. `list_strategy_tags` and `list_portfolios` remain separate MCP tools.

### Future debugging rule for create_portfolio
If a new create error says the portfolio ID is missing, inspect in this order:
1. The raw JSON-RPC `tools/call` response.
2. The decoded MCP result shape (`structuredContent`, `content`, nested JSON text).
3. The exact `portfolio_id` / `portfolioId` field.
4. The authoritative saved-portfolio inventory for the exact requested ID.
5. Only then investigate naming collisions, MCP transport, or mtQuant server behavior.
Never replace a real create response with `list_portfolios` or invent an ID.

## 2026-09-17 UI/Strategy Tag Update
- Reworked the top controls into one horizontal strip: Source Portfolio, Segment, Parameters to Modify, and Change Tag.
- Segment and Parameters to Modify are adjacent to Source Portfolio as requested; the Change Tag button is immediately to the right of Parameters to Modify.
- Parameter cards 4–7 are now conditional: only the groups represented by selected Parameters to Modify are displayed. Per-leg and combined groups remain grouped, but empty groups stay hidden.
- Change Tag opens a fixed-size scrollable modal showing every selected portfolio, its current Strategy Tag, its proposed new Strategy Tag, and readiness status.
- Strategy Tag assignment is one-to-one: every selected portfolio must receive a different new tag. The dashboard uses unused tags returned by mtQuant and refuses to apply if there are not enough.
- If tags are insufficient, the UI reports the exact shortage and tells the user to add that many Strategy Tags in mtQuant.
- The backend revalidates tag availability, uniqueness, portfolio identity, and current tag values immediately before starting the tag-update job.
- Existing Loop Action `Change Tags in Loop` checkbox is retained for backward compatibility; the new Change Tag button is a separate direct portfolio-tag operation.
- `list_strategy_tags` and Portfolios remain separate MCP resources; no portfolio list is substituted for Strategy Tags.


## Recent UI / Strategy Tag changes

- Fixed the Change Strategy Tag modal error `escapeHtml is not defined`. Added a shared `escapeHtml()` helper used by the portfolio/tag preview and error renderer. This prevents the UI from masking the underlying Strategy Tag API error and allows the actual mtQuant response to be displayed.

## 2026-09-17 Strategy Tag Compact Popover
- Replaced the full-screen Strategy Tag modal overlay with a compact 300x300px anchored popover inside the main control card.
- The website remains visible behind/around the popover; there is no page-covering backdrop.
- The portfolio assignment table remains internally scrollable so the complete selected portfolio set can be reviewed in the compact box.
- Retained current-tag/new-tag/status columns, shortage messaging, unique-tag validation, Apply and Cancel actions.


## MTQuant Report button

A1-V3 includes `MTquant_Report_v2.py` and an **MTQuant Report** button in the dashboard footer.

1. Click **MTQuant Report**.
2. Windows launches the local `mtquant-report://` handler.
3. A native file picker opens for an `.htm`/`.html` mtQuant backtest report.
4. `MTquant_Report_v2.py` runs directly on that selected file — no Flask/API upload is used.
5. The generated `dashboard_MTquant_exact_DD.html` opens directly in the default browser.

Run `start.bat` once before using the button so the custom protocol is registered for the current Windows user.

## MTQuant Report — no-server button

The **MTQuant Report** button uses a Windows `mtquant-report://` custom protocol.
After `start.bat` registers the protocol, clicking the button launches the local
`mtquant_report_launcher.bat`, which opens a native `.htm/.html` picker, runs
`MTquant_Report_v2.py` directly on the selected file, and opens the generated
`dashboard_MTquant_exact_DD.html` in the default browser.

This report workflow does **not** upload the selected HTML to Flask and does not
use `/api/run_mtquant_report` or the local backend to generate/serve the result.
The normal A1-V3 dashboard still uses its existing mtQuant backend for portfolio
operations.
