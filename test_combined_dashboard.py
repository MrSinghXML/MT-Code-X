import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:  # tkinter is only needed by the GUI launchers it imports; stub it where absent
    import tkinter  # noqa: F401
except ImportError:
    import sys
    for name in ("tkinter", "tkinter.filedialog", "tkinter.messagebox", "tkinter.ttk"):
        sys.modules[name] = mock.MagicMock()

import mtquant_combined_dashboard as cd


def leg(sno, lots=1, sl=60.0, action="sell"):
    return {"leg_sno": sno, "action": action, "instrument_type": "ce", "lots": lots, "quantity": 20 * lots,
            "sl_type": "premium", "sl_value": {"value": sl, "is_percent": True},
            "sl_trail": {"trail_by": {"value": 20.0, "is_percent": True}, "trail_every": {"value": 30.0, "is_percent": True}},
            "strike_selection": {"value_type": "nearest_premium", "value_target": 100.0}}


def config(pid="BB5 1010", lots=1, per_lot=True, loss=3000.0, tag="SENSEX-BB2"):
    return {"id": pid, "portfolio_id": pid, "strategy_tag": tag, "exchange_symbol": "SENSEX",
            "combined_sl_type": "combined_loss", "combined_sl_value": {"value": loss},
            "tgt_sl_entry_on_per_lot_basis": per_lot, "legs": [leg(1, lots), leg(2, lots)],
            "run_on_days": ["monday", "tuesday", "wednesday", "thursday", "friday"],
            "combined_sl_trail": {"trail_by": {"value": 2000.0}, "trail_every": {"value": 2000.0}}}


class MaxLossTests(unittest.TestCase):
    def test_per_lot_basis_multiplies_by_lots(self):
        self.assertEqual(cd.max_loss_rupees(config(lots=3))[0], 9000.0)

    def test_absolute_basis_is_not_multiplied(self):
        self.assertEqual(cd.max_loss_rupees(config(lots=3, per_lot=False))[0], 3000.0)

    def test_zero_or_none_is_not_scored(self):
        self.assertIsNone(cd.max_loss_rupees(config(loss=0))[0])
        c = config(); c["combined_sl_type"] = "none"
        self.assertEqual(cd.max_loss_rupees(c)[1], "No combined loss limit")


class BacktestTests(unittest.TestCase):
    def test_series_metrics(self):
        m = cd.series_metrics([100, -300, 0, 500], [1, 1, 0, 1], [-50, -400, 0, -10], [50, 100, 0, 20])
        self.assertEqual(m["pnl"], 300)
        self.assertEqual(m["max_dd"], -300)
        self.assertEqual(m["days"], 3)            # zero-turnover day is not a traded day
        self.assertAlmostEqual(m["win_pct"], 200 / 3)
        self.assertEqual(m["worst_intraday"], -400)
        self.assertEqual(m["max_daily_range"], 500)
        self.assertEqual(m["dd_days"], 1)
        self.assertEqual(m["max_dd_streak"], 1)

    def test_load_backtest_reads_embedded_block(self):
        data = {"source": "x.htm", "dates": ["2025-01-01", "2025-01-02"], "tags": {"T1": ["P1"]},
                "series": {"P1": [10, -5]}, "turnover": {"P1": [1, 1]}, "intradayLow": {"P1": [-1, -9]},
                "legFiles": {"P1": "per_portfolio_dashboards/P1.html"}, "tagFiles": {"T1": "per_tag_dashboards/T1.html"}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "d.html"
            path.write_text(f"<script>const D = {json.dumps(data)};\nfunction bindTableSlider() {{}}</script>", encoding="utf-8")
            bt = cd.load_backtest(path)
        self.assertIsNone(bt["error"])
        self.assertEqual(bt["portfolios"]["P1"]["tag"], "T1")
        self.assertEqual(bt["portfolios"]["P1"]["pnl"], 5)

    def test_load_backtest_bad_file_is_soft_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "d.html"; path.write_text("nothing", encoding="utf-8")
            self.assertTrue(cd.load_backtest(path)["error"])


class PayloadTests(unittest.TestCase):
    def payload(self, previous=None, configs=None, missing=(), bt=None):
        inventory = [{"id": "BB5 1010", "strategy_tag": "SENSEX-BB2", "exchange_symbol": "SENSEX", "enabled": True},
                     {"id": "GONE 1", "strategy_tag": "T", "exchange_symbol": "NIFTY", "enabled": False}]
        configs = {"bb5 1010": config()} if configs is None else configs
        return cd.build_payload(inventory, configs, list(missing), bt, previous, "now", "/report/r1")

    def test_missing_config_is_kept_and_flagged(self):
        p = self.payload(missing=["GONE 1"])
        self.assertEqual(len(p["rows"]), 2)
        self.assertIn("reported missing", p["calc"][1]["recon"][0])

    def test_backtest_join_and_reconciliation(self):
        bt = {"portfolios": {"BB5 1010": {"pnl": 100, "tag": "OLD-TAG", "worst_intraday": -5000, "file": "p.html"},
                             "ONLY BT": {"pnl": 1, "tag": "X"}}, "tag_files": {}}
        p = self.payload(bt=bt)
        recon = p["calc"][0]["recon"]
        self.assertTrue(any("Tag changed" in r for r in recon))
        self.assertTrue(any("beyond configured max loss" in r for r in recon))
        self.assertEqual(p["calc"][0]["btLink"], "/report/r1/p.html")
        self.assertIn("Not in this backtest", p["calc"][1]["recon"])
        self.assertEqual(p["rows"][-1]["Portfolio / strategy name"], "ONLY BT")
        self.assertIn("Backtest only", p["calc"][-1]["recon"][0])

    def test_change_tracking(self):
        before = {"fetched": "t0", "configs": {"BB5 1010": cd.flatten_config(config()), "DELETED": {}}}
        changed = config(); changed["legs"][0]["sl_value"] = {"value": 80.0, "is_percent": True}
        p = self.payload(previous=before, configs={"bb5 1010": changed})
        self.assertEqual(p["calc"][0]["changeState"], "changed")
        self.assertTrue(any(c.startswith("L1 sl_value") and "60" in c and "80" in c for c in p["calc"][0]["changes"]))
        self.assertEqual(p["meta"]["removed"], ["DELETED"])
        self.assertEqual(p["calc"][1]["changeState"], "n/a")   # no config read -> not "new"

    def test_extra_columns(self):
        cols = cd.extra_columns(config(lots=2))
        self.assertEqual(cols["Lots"], "2 × 2 legs")
        self.assertEqual(cols["Run days"], "Mon–Fri")
        self.assertIn("₹2,000 every ₹2,000", cols["Portfolio SL trail"])
        self.assertIn("L1 20%", cols["Leg SL trail"])

    def test_idle_legs_are_exposed_for_capital_estimate(self):
        saved = config()
        saved["legs"][1]["is_idle"] = True
        p = self.payload(configs={"bb5 1010": saved})
        self.assertEqual([leg["idle"] for leg in p["calc"][0]["legs"]], [False, True])


class ReaderTests(unittest.TestCase):
    def test_call_read_full_returns_missing(self):
        client = mock.Mock()
        client.tool_names.return_value = {"get_portfolios"}
        client.call.return_value = {"items": [config()], "missing": ["NOPE"]}
        items, missing = cd.call_read_full(client, ["BB5 1010", "NOPE"])
        self.assertEqual(len(items), 1)
        self.assertEqual(missing, ["NOPE"])

    def test_all_missing_is_not_an_error(self):
        client = mock.Mock()
        client.tool_names.return_value = {"get_portfolios"}
        client.call.return_value = {"items": [], "missing": ["NOPE"]}
        self.assertEqual(cd.call_read_full(client, ["NOPE"]), ([], ["NOPE"]))

    def test_page_is_served_without_jinja(self):
        with cd.app.test_client() as c:
            body = c.get("/").get_data(as_text=True)
        self.assertIn("MTQuant Combined Research Dashboard", body)
        self.assertIn("${", body)  # JS template literals survive untouched


class FinishTests(unittest.TestCase):
    def test_reentry_alias_maps_only_to_existing_saved_original(self):
        keep, aliases, absent = cd.resolve_finish_selection(
            ["SXPL 1445_TGT_REX1", "SEN_20P_0915", "SX 20RS 1110_SL_REX1"],
            {"sxpl 1445": "SXPL 1445", "sx 20rs 1110": "SX 20RS 1110"})
        self.assertEqual(keep, {"sxpl 1445", "sx 20rs 1110"})
        self.assertEqual(aliases[0], {"report": "SXPL 1445_TGT_REX1", "saved": "SXPL 1445"})
        self.assertEqual(absent, ["SEN_20P_0915"])

    def test_bulk_delete_rejects_unconfirmed_call(self):
        with self.assertRaises(ValueError):
            cd.call_bulk_delete(mock.Mock(), ["DROP"], False)

    def setUp(self):
        self.old_state = cd.STATE.copy()
        cd.STATE.update(run_id="test_run", backtest={"portfolios": {"KEEP": {}, "DROP": {}}},
                        include_temporary=False)
        cd.FINISH_PLANS.clear()
        self.client = cd.app.test_client()

    def tearDown(self):
        cd.STATE.clear()
        cd.STATE.update(self.old_state)
        cd.FINISH_PLANS.clear()

    def test_preview_uses_exact_ids_without_delete_call(self):
        inventory = [{"id": "KEEP", "updated_at": "t1"}, {"id": "DROP", "updated_at": "t1"}]
        configs = {"keep": config(pid="KEEP"), "drop": config(pid="DROP")}
        with mock.patch.object(cd, "fetch_catalog", return_value=(inventory, configs, [], "now")), \
             mock.patch.object(cd, "call_bulk_delete") as delete:
            response = self.client.post("/api/finish/preview", json={"run_id": "test_run", "keep_ids": ["KEEP"]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["delete"], ["DROP"])
        delete.assert_not_called()

    def test_preview_maps_reentry_and_discloses_missing_report_only_id(self):
        cd.STATE["backtest"] = {"portfolios": {"KEEP_TGT_REX1": {}, "MISSING": {}, "DROP": {}}}
        inventory = [{"id": "KEEP", "updated_at": "t1"}, {"id": "DROP", "updated_at": "t1"}]
        configs = {"keep": config(pid="KEEP"), "drop": config(pid="DROP")}
        with mock.patch.object(cd, "fetch_catalog", return_value=(inventory, configs, [], "now")):
            response = self.client.post("/api/finish/preview", json={"run_id": "test_run", "keep_ids": ["KEEP_TGT_REX1", "MISSING"]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["keep"], ["KEEP"])
        self.assertEqual(response.json["delete"], ["DROP"])
        self.assertEqual(response.json["absent"], ["MISSING"])
        self.assertEqual(response.json["report_selected"], ["KEEP_TGT_REX1", "MISSING"])

    def test_finish_requires_exact_confirmation_before_mtquant_connection(self):
        cd.FINISH_PLANS["token"] = {"run_id": "test_run", "report_selection_keys": {"keep"},
                                    "keep_keys": {"keep"}, "keep_ids": ["KEEP"],
                                    "delete_ids": ["DROP"], "inventory": [], "configs": {},
                                    "include_temporary": False, "created": cd.time.monotonic(), "stamp": "now"}
        with mock.patch.object(cd, "MTQuant") as mt:
            response = self.client.post("/api/finish/execute", json={"token": "token", "keep_ids": ["KEEP"],
                                                                      "confirmation": "DELETE"})
        self.assertEqual(response.status_code, 400)
        mt.assert_not_called()


if __name__ == "__main__":
    unittest.main()
