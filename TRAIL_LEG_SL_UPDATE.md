# Trail Leg SL

Select **Parameters to Modify → Trail Leg SL**.

- **For Every Increase in Profit By**: the favourable premium move required before a trailing step.
- **Trail SL By**: how far the leg's stop-loss moves at each step.
- Each field supports **Points** or **Percent (%)** independently. Both values must be greater than zero. The initial zero values are placeholders, not an instruction to disable existing trailing.
- Apply to **All legs individually**, or choose **Specific leg numbers** and enter stable serial numbers separated by commas, such as `1, 3`. Load the portfolio to see its leg numbers. Each selected portfolio must contain all requested serials; array positions are not used as a substitute.

Example: 10 points / 5 points configures each selected leg to trail its SL by 5 points for every qualifying favourable move of 10 premium points. The exact market trigger is managed by mtQuant.

Use **Preview combinations**, then **Apply Changes to Selected**, **Create Copy**, or **Loop Action**. These trailing settings apply to each generated copy and can be combined with other selected parameters. They do not introduce an independent trailing-value range.

The initial Stop Loss is configured separately. This feature does not create or enable an initial SL automatically. Existing move-to-cost restrictions, broker-side SL settings and other monitoring controls remain unchanged and may affect when trailing operates. Unchecking Trail Leg SL preserves existing trailing; it does not disable it.

## Schema and implementation

The installed `describe_config_fields(section="sl_trail")` schema defines:

```json
{
  "sl_trail": {
    "trail_every": {"value": 10, "is_percent": false},
    "trail_by": {"value": 5, "is_percent": false}
  }
}
```

Both fields are sent together on selected legs. Unselected legs receive empty positional overrides unless another selected parameter modifies them. The request is validated before saving, and the saved trailing values and units are read back. A mismatch is reported as an error rather than success.

The earlier strike-selection names and Straddle Width confirmation are retained. Trailing copies receive an additional `TLS` suffix recording their scope, values and units.

## Verification

- 31 automated tests passed, including previous strike/confirmation tests, stable leg serials, points/percent, invalid inputs, no-op detection, validation failures, ignored writes, and apply/copy/loop workers.
- Installed mtQuant read-only validation accepted 10/5 points and 3%/1.5% trailing configurations.
- Dashboard controls and specific-leg previews were checked in an isolated browser test. The browser became unresponsive during the subsequent Apply click, so browser-level saving was not verified; all three save paths passed backend mock tests.
- No real portfolios were changed. Live market trailing execution was not tested.

Run tests with `python -m unittest discover -p "test_*.py"`.
