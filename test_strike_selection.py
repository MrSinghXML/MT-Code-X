"""Offline tests: never connects to or changes mtQuant portfolios."""
import copy
import unittest
from unittest.mock import patch
import mtquant_server as m


class StrikeSelectionTests(unittest.TestCase):
    def setUp(self):
        self.legs = [
            {"leg_sno": 1, "instrument_type": "ce", "strike_selection": {"method": "relative", "atm_offset": 0}, "lots": 2},
            {"leg_sno": 3, "instrument_type": "fut", "lots": 1},
            {"leg_sno": 7, "instrument_type": "pe", "strike_selection": {"method": "fixed", "fixed_strike": 25000}, "lots": 3},
        ]

    def variant(self, mode="premium", values=None, scope="both", **extra):
        return m.build_variant_list({"strike_selection": dict(mode=mode, values=values or [100], option_type=scope, **extra)})[0]

    def test_atm_to_premium_preserves_other_fields_and_positions(self):
        before = copy.deepcopy(self.legs)
        changes = m.build_overrides(self.legs, self.variant())["legs"]
        self.assertEqual(changes[1], {})
        self.assertEqual(changes[0]["strike_selection"]["value_type"], "nearest_premium")
        self.assertEqual(changes[2]["strike_selection"]["value_target"], 100)
        self.assertEqual(set(changes[0]), {"strike_selection"})
        self.assertEqual(self.legs, before)

    def test_premium_to_atm_and_signed_offsets(self):
        self.legs[0]["strike_selection"] = {"method": "value_based", "value_type": "nearest_premium", "value_target": 100}
        for offset in [0, -2, 3]:
            result = m.build_overrides(self.legs, self.variant("relative", [offset], "ce"))["legs"]
            self.assertEqual(result[0]["strike_selection"], {"method": "relative", "atm_offset": offset, "atm_offset_unit": "strikes"})
            self.assertEqual(result[2], {})

    def test_pe_only(self):
        changes = m.build_overrides(self.legs, self.variant(scope="pe"))["legs"]
        self.assertEqual(changes[0], {})
        self.assertIn("strike_selection", changes[2])

    def test_no_matching_options(self):
        with self.assertRaisesRegex(ValueError, "No matching"):
            m.build_overrides([self.legs[1]], self.variant())

    def test_invalid_values(self):
        for mode, value in [("premium", 0), ("premium", -1), ("premium", float("nan")), ("premium", float("inf")), ("relative", .5), ("premium", True), ("relative", None)]:
            with self.subTest(mode=mode, value=value), self.assertRaises(ValueError):
                self.variant(mode, [value])

    def test_conflicting_straddle_width(self):
        with self.assertRaisesRegex(ValueError, "Straddle Width"):
            m.build_overrides(self.legs, self.variant("relative", [0]), {"straddle_width_multiplier": {"value": .2}})
        m.build_overrides(self.legs, self.variant(), {"straddle_width_multiplier": {"value": .2}})

    def test_cartesian_preview_and_names(self):
        variants = m.build_variant_list({"strike_selection": {"mode": "premium", "values": [100, 125]}, "entry_times": ["09:20:00", "09:30:00"]})
        self.assertEqual(len(variants), 4)
        self.assertEqual(len({m.build_copy_name("SOURCE", v) for v in variants}), 4)
        self.assertIn("Premium=100", m.format_variant(variants[0]))

    def test_noop_detection_does_not_hide_strike_change(self):
        v = self.variant()
        v.update(sl_type="premium", sl_value={"value": 30, "is_percent": True})
        for leg in self.legs:
            leg.update(sl_type=v["sl_type"], sl_value=v["sl_value"])
        overrides = m.build_overrides(self.legs, v)
        self.assertFalse(m.overrides_is_noop(self.legs, {}, overrides))
        saved = copy.deepcopy(self.legs)
        for leg, change in zip(saved, overrides["legs"]):
            leg.update(change)
        self.assertTrue(m.overrides_is_noop(saved, {}, overrides))

    def test_omitted_parameter_unchanged(self):
        self.assertEqual(m.build_overrides(self.legs, {"entry_time": "09:20:00"}), {"start_time": "09:20:00"})

    def test_readback_detects_ignored_write(self):
        changes = m.build_overrides(self.legs, self.variant())
        fake = FakeMT(self.legs, ignore=True)
        with self.assertRaisesRegex(RuntimeError, "not verified"):
            m.verify_strike_selection(fake, "TEST", changes)

    def test_workers_verify_apply_create_and_loop(self):
        for worker in ("apply", "create", "loop"):
            for ignore in (False, True):
                with self.subTest(worker=worker, ignore=ignore):
                    fake = FakeMT(self.legs, ignore=ignore)
                    job_id = worker + str(ignore)
                    m.start_job(job_id, {"status": "running", "cancel": False, "results": [], "progress": 0})
                    variant = self.variant()
                    with patch.object(m, "get_mt", return_value=fake):
                        if worker == "apply":
                            m.run_apply_job(job_id, ["SOURCE"], variant)
                        elif worker == "create":
                            m.run_job(job_id, ["SOURCE"], [variant], {"SOURCE": self.legs})
                        else:
                            m.run_loop_create_job(job_id, ["SOURCE"], [variant])
                    entry = m._jobs[job_id]["results"][0]
                    self.assertEqual(entry["status"], "error" if ignore else "done", entry)

    def test_preview_endpoint(self):
        client = m.app.test_client()
        response = client.post('/api/preview', json={"strike_selection": {"mode": "relative", "values": [0]}})
        self.assertEqual(response.status_code, 200)
        self.assertIn("ATM offset=+0", response.json["sample"][0])
        response = client.post('/api/preview', json={"strike_selection": {"mode": "premium", "values": [-1]}})
        self.assertEqual(response.status_code, 400)

    def test_rejected_configuration_is_not_saved(self):
        fake = FakeMT(self.legs)
        before = copy.deepcopy(fake.saved)
        fake.validate = lambda *args: {"valid": False, "error": "Unsupported selection"}
        m.start_job('rejected', {"status": "running", "cancel": False, "results": [], "progress": 0})
        with patch.object(m, 'get_mt', return_value=fake):
            m.run_apply_job('rejected', ['SOURCE'], self.variant())
        self.assertEqual(fake.saved, before)
        self.assertEqual(m._jobs['rejected']['results'][0]['status'], 'error')


class FakeMT:
    def __init__(self, legs, ignore=False):
        self.saved = {"SOURCE": {"legs": copy.deepcopy(legs)}}
        self.ignore = ignore

    def get_portfolio(self, pid):
        return copy.deepcopy(self.saved.get(pid, self.saved["SOURCE"]))

    get_template_details = get_portfolio

    def update(self, pid, overrides):
        if not self.ignore:
            for key, value in overrides.items():
                if key != 'legs':
                    self.saved[pid][key] = copy.deepcopy(value)
            for leg, change in zip(self.saved[pid]["legs"], overrides.get("legs", [])):
                leg.update(copy.deepcopy(change))
        return {}

    def create_copy(self, source, new_id, overrides, **kwargs):
        self.saved[new_id] = copy.deepcopy(self.saved[source])
        self.update(new_id, overrides)
        return {"portfolio_id": new_id}

    def list_saved_portfolio_ids(self):
        return list(self.saved)

    def validate(self, pid, overrides=None):
        return {"valid": True}


if __name__ == '__main__':
    unittest.main()
