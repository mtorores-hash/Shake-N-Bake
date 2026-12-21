"""Verify qualification calculations with generated records and known limitations."""

from copy import deepcopy
import json
import unittest

import numpy as np

from qualification import IDS, audit_session, common_motion_report


def recording(name, seed, kind="motion", source="synthetic"):
    rng = np.random.default_rng(seed)
    sites = ("U-FL", "U-FR", "U-RR", "B-FL", "B-FR", "B-RR", "M-FL", "M-RR")
    sensors = []
    for index, (sensor_id, site) in enumerate(zip(IDS, sites)):
        offset = index * 0.0001
        time = np.arange(4096) / 400 + offset
        amplitude = (1 + 0.03 * index) if kind != "idle" else 0
        phase = np.radians(index * 0.6)
        if kind == "loud-idle":
            amplitude *= 1.2
        x = amplitude * np.sin(2 * np.pi * 50 * time + phase) + 0.009 * rng.standard_normal(len(time))
        if kind == "incoherent" and index == 7:
            x = 0.9 * rng.standard_normal(len(time))
        samples = np.column_stack((time + seed * 12, x, 0.15 * x, 0.2 * x + 9.81)).tolist()
        sensors.append({
            "id": sensor_id, "location_id": site, "samples": samples,
            "orientation": [[1, 0, 0], [0, 1, 0], [0, 0, 1]],
            "quality": {"gaps": 0, "overflows": 0, "possible_overflows": 0, "clipped_samples": 0,
                        "errors": [], "axes_verified": source == "synthetic", "timing_qualified": False},
        })
    return {
        "schema": "snb.pi.session.v1", "session_id": name, "source": source,
        "time_domain": "pi_monotonic" if source == "pi" else "synthetic_monotonic",
        "units": "m/s^2", "sample_rate_hz": 400, "duration_s": 10.24,
        "timing": {"qualified": False}, "sensors": sensors,
        "metadata": {"acquisition": {"configured_range_g": 16, "watermark_samples": 8}},
    }


class QualificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fit = recording("fit", 1)
        cls.validation = recording("validation", 2)
        cls.idle = recording("idle", 3, "idle")

    def test_audit_reports_recorded_throughput_and_separate_psd_readiness(self):
        raw = recording("raw", 4, source="pi")
        sensor = raw["sensors"][0]
        sensor["quality"].update(max_fifo_depth=13, max_service_interval_s=0.030,
                                 anchors=[[8, sensor["samples"][8][0]], [88, sensor["samples"][88][0]]])
        report = audit_session(raw)
        self.assertEqual(report["status"], "incomplete")
        first = report["channels"][0]
        self.assertAlmostEqual(first["achieved_rate_hz"], 400)
        self.assertEqual(first["sample_count"], 4096)
        self.assertEqual(first["max_fifo_depth"], 13)
        self.assertEqual(first["max_service_interval_s"], 0.030)
        self.assertEqual(first["anchor_count"], 2)
        self.assertTrue(first["individual_psd_eligible"])
        self.assertFalse(first["axes_verified"])
        self.assertFalse(report["phase_qualified"])

    def test_all_pairs_report_known_phase_gain_and_held_out_bounds(self):
        report = common_motion_report(self.fit, self.validation, self.idle)
        self.assertEqual(report["status"], "informative")
        self.assertEqual(report["evidence_scope"], "synthetic")
        self.assertEqual(report["informative_target_pairs"], 28)
        self.assertEqual(len(report["pairs"]), 28)
        target = next(pair["target"] for pair in report["pairs"]
                      if pair["sensor_a"] == "S01" and pair["sensor_b"] == "S08")
        self.assertAlmostEqual(target["validation_phase_deg"], 4.2, delta=0.2)
        self.assertAlmostEqual(target["validation_gain_ratio"], 1.21, delta=0.01)
        self.assertGreaterEqual(target["phase_bound_deg"], abs(target["validation_phase_deg"]))
        self.assertGreaterEqual(target["fit_coherence"], 0.95)
        self.assertGreaterEqual(target["minimum_snr_db"], 10)
        self.assertEqual(len(report["inputs"]["validation"]["sha256"]), 64)
        self.assertFalse(report["delay_correction_applied"])
        self.assertFalse(report["installed_mount_thermal_verified"])
        self.assertFalse(report["phase_qualified"])
        self.assertFalse(self.validation["timing"]["qualified"])
        json.dumps(report, allow_nan=False)

    def test_report_distinguishes_discarded_edge_from_capture_integrity_fault(self):
        raw = recording("raw-overlap", 4, source="pi")
        for sensor in raw["sensors"]:
            sensor["quality"].update(
                anchors=[[8, sensor["samples"][8][0]], [4000, sensor["samples"][4000][0]]],
                overlapping_edges=4, errors=["4 GPIO edge(s) overlapped a FIFO drain"],
            )
        audit = audit_session(raw)
        self.assertEqual(audit["status"], "recorded")
        self.assertEqual(audit["channels"][0]["quality"]["overlapping_edges"], 4)
        self.assertFalse(audit["phase_qualified"])
        raw["sensors"][0]["quality"]["gaps"] = 1
        self.assertEqual(audit_session(raw)["status"], "invalid")

    def test_low_cross_coherence_is_inconclusive_despite_signal_above_idle(self):
        low = recording("low-coherence", 5, "incoherent")
        report = common_motion_report(self.fit, low, self.idle)
        self.assertEqual(report["status"], "inconclusive")
        self.assertEqual(report["informative_target_pairs"], 21)
        target = next(pair["target"] for pair in report["pairs"] if pair["sensor_b"] == "S08")
        self.assertGreater(target["minimum_snr_db"], 10)
        self.assertLess(target["validation_coherence"], 0.95)
        self.assertIsNone(target["phase_bound_deg"])

    def test_idle_snr_screen_is_inconclusive_even_when_coherent(self):
        loud = recording("loud-idle", 6, "loud-idle")
        report = common_motion_report(self.fit, self.validation, loud)
        self.assertEqual(report["status"], "inconclusive")
        self.assertEqual(report["informative_target_pairs"], 0)
        self.assertGreater(report["pairs"][0]["target"]["validation_coherence"], 0.95)
        self.assertLess(report["pairs"][0]["target"]["minimum_snr_db"], 10)
        self.assertIsNone(report["maximum_target_phase_bound_deg"])

    def test_invalid_integrity_preserves_other_channel_audit_without_spatial_inference(self):
        clipped = deepcopy(self.validation)
        clipped["sensors"][1]["quality"]["clipped_samples"] = 2
        audit = audit_session(clipped)
        self.assertEqual(audit["status"], "invalid")
        self.assertTrue(audit["channels"][0]["individual_psd_eligible"])
        self.assertFalse(audit["channels"][1]["individual_psd_eligible"])
        self.assertEqual(common_motion_report(self.fit, clipped, self.idle)["status"], "invalid")

    def test_rejects_same_record_and_copy_with_changed_id(self):
        duplicate = common_motion_report(self.fit, self.fit, self.idle)
        self.assertEqual(duplicate["status"], "invalid")
        self.assertIn("three distinct saved recordings", duplicate["issues"][0])
        copy = {**self.fit, "session_id": "different name"}
        duplicate = common_motion_report(self.fit, copy, self.idle)
        self.assertIn("duplicates another acceleration stream", duplicate["issues"][0])


if __name__ == "__main__":
    unittest.main()
