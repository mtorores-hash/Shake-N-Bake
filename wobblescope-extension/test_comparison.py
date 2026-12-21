"""Synthetic tests for the same-state comparison and repeatability report."""

from copy import deepcopy
import json
import math
import unittest

from comparison import compare_sessions


def recording(identifier, minute, frequency=50, amplitude=1, phase=0, source="synthetic"):
    offset = 100 + minute * 8
    sensors = []
    for index, (site, position) in enumerate((("U-FL", [0, 0, 50]), ("B-FL", [0, 0, 0]))):
        samples = []
        for row in range(1600):
            time = row / 400
            value = amplitude * (1 + index * 0.5) * math.sin(2 * math.pi * frequency * time + phase)
            samples.append([offset + time, value, 0.25 * value, 0.5 * value + 9.80665])
        sensors.append({
            "id": f"S{index + 1:02}", "location_id": site, "position_mm": position,
            "coordinate_source": "user_entered", "coordinate_frame": {"name": "Measured frame", "units": "mm"},
            "orientation": [[1, 0, 0], [0, 1, 0], [0, 0, 1]], "samples": samples,
            "quality": {"axes_verified": True, "gaps": 0, "overflows": 0, "clipped_samples": 0,
                        "possible_overflows": 0, "errors": [], "timing_qualified": False},
        })
    return {
        "schema": "snb.pi.session.v1", "session_id": identifier, "source": source,
        "time_domain": "pi_monotonic" if source == "pi" else "synthetic_monotonic",
        "units": "m/s^2", "sample_rate_hz": 400, "timing": {"qualified": False}, "sensors": sensors,
        "test_recipe": {"id": "frame-x-v1", "command_sha256": "a" * 64, "duration_s": 4},
        "metadata": {
            "printer_id": "printer-001",
            "conditions": {"support": "workbench and stock feet", "enclosure": "panels installed",
                           "temperature": "cold stabilized at 22 C", "fan_policy": "stock and idle",
                           "mounting": "R04, same installation", "harness": "routing H1",
                           "printer_config": {"firmware": "v0.12", "max_velocity": 400}},
            "acquisition": {"started_utc": f"2026-12-03T06:{minute:02}:00+00:00", "software_version": "1.0.0",
                            "configured_range_g": 16, "scale_m_s2_per_count": 0.0382, "watermark_samples": 8},
        },
    }


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        self.baseline = recording("base", 0)
        self.repeats = [recording("r1", 1, 49.8, 0.96, 0.21), recording("r2", 2, 50.2, 1.04, 0.32)]

    def test_before_after_shows_changes_with_freeform_label_and_different_conditions(self):
        after = recording("after", 3, 55)
        conditions = after["metadata"]["conditions"]
        conditions.update(support="other table", intervention="Workbench swap")
        after["sensors"][0]["quality"]["errors"] = ["4 GPIO edge(s) overlapped a FIFO drain"]
        report = compare_sessions(self.baseline, after, observed=True)
        self.assertEqual(report["status"], "diagnostic")
        self.assertIsNone(report["inputs"]["baseline"]["intervention"])
        self.assertEqual(report["inputs"]["current"]["intervention"], "Workbench swap")
        self.assertAlmostEqual(report["channels"][0]["delta"]["peak_hz"], 5, delta=0.5)
        self.assertTrue(any(issue["field"] == "conditions.support" and issue["severity"] == "different"
                            for issue in report["issues"]))
        self.assertEqual(compare_sessions(self.baseline, after)["status"], "invalid")

    def test_report_peaks_band_rms_and_ratio_without_phase_qualification(self):
        report = compare_sessions(self.baseline, recording("cur", 3, 55, 2, 0.12))
        self.assertEqual(report["status"], "diagnostic")
        self.assertIsNone(report["decision"])
        self.assertFalse(report["spatial_validation"])
        first = report["channels"][0]
        self.assertAlmostEqual(first["baseline"]["peak_hz"], 50, delta=0.25)
        self.assertAlmostEqual(first["current"]["peak_hz"], 55, delta=0.25)
        self.assertAlmostEqual(first["baseline"]["band_rms_m_s2"], 1 / math.sqrt(2), places=5)
        self.assertAlmostEqual(first["delta"]["band_rms_ratio"], 2, places=5)
        self.assertAlmostEqual(first["delta"]["peak_hz"], 5, delta=0.5)
        self.assertEqual(report["processing"]["units"]["band_rms"], "m/s^2")

    def test_observed_repeat_limits_supports_within_and_exceeds_conclusions(self):
        within = compare_sessions(self.baseline, recording("within", 3, 50.1, 1.02, 0.57), self.repeats)
        self.assertEqual(within["status"], "qualified")
        self.assertEqual(within["decision"], "within_observed_repeatability")
        self.assertEqual(within["repeatability"]["usable_reference_count"], 3)
        first = within["channels"][0]
        self.assertAlmostEqual(first["repeatability"]["band_rms_m_s2_max_abs_difference"], 0.08 / math.sqrt(2), places=5)
        self.assertGreater(first["repeatability"]["peak_hz_max_abs_difference"], 0)
        self.assertFalse(within["spatial_validation"])
        changed = compare_sessions(self.baseline, recording("later", 4, 55, 1.4, 0.44), self.repeats)
        self.assertEqual(changed["decision"], "change_exceeds_repeatability")
        self.assertEqual(changed["channels"][0]["repeatability"], first["repeatability"])

    def test_missing_conditions_are_diagnostic_and_never_assumed_to_match(self):
        current = recording("cur", 3, 50, 1, 0.27)
        del current["metadata"]["conditions"]["fan_policy"]
        current["metadata"]["conditions"]["temperature"] = {"chamber": "unknown"}
        del current["metadata"]["acquisition"]["software_version"]
        current["sensors"][0]["quality"]["axes_verified"] = False
        report = compare_sessions(self.baseline, current, self.repeats)
        self.assertEqual(report["status"], "diagnostic")
        self.assertIsNone(report["decision"])
        self.assertTrue(report["repeatability"]["usable"])
        missing = {issue["field"] for issue in report["issues"] if issue["severity"] == "missing"}
        self.assertTrue({"conditions.fan_policy", "conditions.temperature", "acquisition.software_version", "S01.orientation"} <= missing)
        self.assertIsNotNone(report["channels"][0]["current"])

    def test_incompatible_printer_geometry_and_mounting_do_not_get_delta(self):
        current = recording("cur", 3, 50, 1.1)
        current["metadata"]["printer_id"] = "printer-002"
        current["sensors"][0]["position_mm"][0] += 2
        current["metadata"]["conditions"]["mounting"] = "different mount"
        report = compare_sessions(self.baseline, current, self.repeats)
        self.assertEqual(report["status"], "incompatible")
        incompatible = {issue["field"] for issue in report["issues"] if issue["severity"] == "incompatible"}
        self.assertTrue({"printer_id", "S01.position_mm", "conditions.mounting"} <= incompatible)
        self.assertIsNone(report["channels"][0]["delta"])

    def test_rejects_mixing_synthetic_and_live(self):
        report = compare_sessions(self.baseline, recording("live", 3, source="pi"), self.repeats)
        self.assertEqual(report["status"], "incompatible")
        self.assertEqual(report["issues"][0]["field"], "source")
        self.assertEqual(report["channels"], [])

    def test_renamed_repeat_and_post_current_reference_fail_the_whole_reference_set(self):
        renamed = deepcopy(self.baseline)
        renamed["session_id"] = "new name on old capture"
        renamed["metadata"]["acquisition"]["started_utc"] = "2026-12-03T06:02:00Z"
        fresh = recording("repeat-too-late", 5, 50.1, 1.01)
        report = compare_sessions(self.baseline, recording("cur", 3, phase=0.2), [*self.repeats, renamed, fresh])
        self.assertEqual(report["status"], "diagnostic")
        self.assertFalse(report["repeatability"]["usable"])
        self.assertEqual(report["repeatability"]["usable_reference_count"], 3)
        self.assertIsNone(report["decision"])
        self.assertIsNone(report["channels"][0]["repeatability"])
        fields = {issue["field"] for issue in report["repeatability"]["issues"]}
        self.assertTrue({"distinct_capture", "captured_utc"} <= fields)

    def test_clipped_samples_and_nonuniform_time_block_metrics(self):
        current = recording("cur", 3, 55, 1.7)
        current["sensors"][0]["quality"]["clipped_samples"] = 2
        for row in current["sensors"][1]["samples"][500:]:
            row[0] += 0.05
        report = compare_sessions(self.baseline, current, self.repeats)
        self.assertEqual(report["status"], "invalid")
        fields = {issue["field"] for issue in report["issues"] if issue["severity"] == "invalid"}
        self.assertEqual(fields, {"S01.quality", "S02.spectrum"})
        self.assertTrue(all(row["current"] is None for row in report["channels"]))

    def test_relative_window_and_input_hashes_freeze_report_reproduction(self):
        current = recording("cur", 3, 55, 1.1)
        report = compare_sessions(self.baseline, current, self.repeats, window=(0.7, 3.2))
        self.assertEqual(report["status"], "qualified")
        self.assertAlmostEqual(report["processing"]["current_relative_window_s"][0], 0.7)
        self.assertEqual(report, json.loads(json.dumps(report, allow_nan=False)))
        again = compare_sessions(self.baseline, current, self.repeats, window=(0.7, 3.2))
        self.assertEqual(report, again)
        current["metadata"]["conditions"]["support"] = "stand"
        edited = compare_sessions(self.baseline, current, self.repeats, window=(0.7, 3.2))
        self.assertNotEqual(report["inputs"]["current"]["sha256"], edited["inputs"]["current"]["sha256"])
        self.assertEqual(report["inputs"]["baseline"], edited["inputs"]["baseline"])

    def test_string_timestamps_and_mixed_time_domains_are_invalid(self):
        current = recording("cur", 3, 56)
        current["sensors"][0]["samples"][1][0] = str(current["sensors"][0]["samples"][1][0])
        invalid = compare_sessions(self.baseline, current, self.repeats, window=(0.1, 3.1))
        self.assertEqual(invalid["status"], "invalid")
        self.assertIn("timestamps must be numbers", invalid["issues"][0]["message"])
        current = recording("cur", 3, 56)
        current["time_domain"] = "pi_monotonic"
        invalid = compare_sessions(self.baseline, current, self.repeats)
        self.assertIn("time domain conflicts", invalid["issues"][0]["message"])


if __name__ == "__main__":
    unittest.main()
