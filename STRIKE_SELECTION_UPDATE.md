# Strike Selection update

## How to use

1. Extract this ZIP to a new folder and run `start.bat` with mtQuant open.
2. Load your existing portfolio, or select portfolios using Load All & Select.
3. Under Parameters to Modify, select **Strike Selection (ATM / Premium)**.
4. Choose **Both CE and PE legs**, **CE legs only**, or **PE legs only**.
5. Choose the new selection:
   - **Premium amount**: enter the option premium, e.g. 100. The default finds the nearest available premium, not necessarily exactly 100. You can restrict the match to at/above or at/below the amount, and to ITM or OTM strikes.
   - **ATM / strike offset**: enter 0 for ATM. Positive offsets select higher strikes; negative offsets select lower strikes for both CE and PE. Offsets are whole numbers of strikes, not premium amounts.
6. Use **Same** for one value. Use **Change** with Base, Max and Increment to generate copies across a range. Maximum 1000 strike values.
7. Click **Preview combinations**, then **Apply Changes to Selected** to update the loaded portfolios, or **Create Copy** to preserve the originals. Loop creation also supports the new parameter.

You can switch an ATM or fixed-strike strategy to premium, and switch a premium strategy back to ATM or an ATM offset. The chosen setting applies to every matching option leg, including buy/hedge legs. Futures are skipped. To use different CE and PE premiums, apply CE only, then PE only.

This updates the saved entry-selection rule. It does not roll, close or replace an already-open position. Other unselected portfolio parameters are omitted from the update.

## Conditions

- Before applying ATM offsets to a portfolio with active Straddle Width, the dashboard lists affected portfolios and asks permission to disable it. Cancel makes no changes. Approval sends a zero multiplier together with the ATM settings. For copies, only the new copy is changed. Disabling this portfolio-wide setting also affects other legs using it. Premium selection does not need this step.
- Any existing search-depth restriction remains in effect. This update does not change max_depth, expiry, symbol or lot sizing.
- The proposed strike changes are checked with mtQuant's validator before saving. After saving, the affected leg settings are read back. A mismatch is reported as an error, not success; it does not automatically roll back other changes already accepted by mtQuant.

## Implementation and verification

- `dashboard.html`: parameter selector, ATM/premium controls, CE/PE scope, range generation, preview and current selection display.
- `mtquant_server.py`: variant generation, positional leg overrides, copy names, no-op detection, Straddle Width conflict check, validation and readback in apply/create/loop flows.
- `test_strike_selection.py` and `test_strike_confirmation.py`: 23 offline tests covering both switch directions, mixed options/futures, rejected/ignored writes, scoped approval, new names, and all three worker flows. Run `python -m unittest discover -p "test_strike*.py" -v`.
- Verified against the installed `describe_config_fields(section="strike_selection")` schema. Read-only `validate_portfolio` accepted both ATM and premium overrides. Browser-tested selection controls and previews.
- Live saved portfolios were not modified during testing. Actual option fills and market selection were not tested.

## Updated copy names (26 September 2026)

- Premium 100: `EXISTINGNAME_100p`.
- ATM offset 0: `EXISTINGNAME_atm(0)`; offset -2: `EXISTINGNAME_atm(-2)`.
- mtQuant stores IDs in uppercase, so these appear as `_100P` and `_ATM(0)` in mtQuant.
- These are new-copy names. Apply Changes keeps the existing portfolio ID. Previously created copies are not renamed.
- Existing name collision checks remain active; the tool refuses to replace an existing portfolio.

## Schema confirmation and approval

Queried the installed MCP portfolio field schema and the `update_portfolio`, `create_portfolio`, and `validate_portfolio` tool schemas before implementation. The supported field is `straddle_width_multiplier` with `{value, is_percent}`. Read-only validation accepted `{value: 0, is_percent: false}` together with relative ATM-offset leg settings. A saved zero-multiplier configuration also reads back as `{value: 0.0}`. The field description does not explicitly document a disable flag; this implementation uses zero and verifies the saved multiplier is zero or null. Live trade execution was not tested.

- Editing sends both changes through `update_portfolio(changesJson=...)`.
- Copying sends both through `create_portfolio(overridesJson=...)`, leaving the source unchanged.
- Approval is limited to the portfolio IDs shown in the prompt and is rebuilt for every submission. The backend checks again before starting a job and while preparing each portfolio.
- An explicit nonzero Straddle Width parameter and ATM selection are rejected as contradictory; unselect Straddle Width and approve the conversion instead.
- Browser testing used an isolated in-memory mock: cancel left it unchanged; approval created an ATM copy with zero width and left the source untouched. No real portfolios were changed.
