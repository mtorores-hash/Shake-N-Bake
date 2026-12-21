"""Tests for passive monitoring with generated measurements and no remote I/O."""

import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock
from time import monotonic, sleep
import unittest
from uuid import uuid4
from zipfile import ZipFile

from print_monitor import PrintMonitor, _sensor_issue


PRINTER = "http://mock-k1.local:7125"
PI = "http://mock-pi.local:8765"


def _session(index=0, source="pi"):
    sample_time = float(index * 17 + 100)
    sensors = [{"id": f"S{channel + 1:02d}", "location_id": f"R{channel + 1}",
                "samples": [[sample_time + row / 400, 1, 2, 3] for row in range(40)], "quality": {}}
               for channel in range(8)]
    return {
        "schema": "snb.pi.session.v1", "session_id": f"mock-capture-{index}", "source": source,
        "time_domain": "pi_monotonic" if source == "pi" else "synthetic_monotonic",
        "units": "m/s^2", "sensors": sensors,
        "metadata": {"acquisition": {"requested_window_s": [sample_time, sample_time + 15]}},
    }


def _spectrum(sensor, axis):
    return {"frequency_hz": [48, 50], "psd": [0.25, axis + 1], "peak_hz": 50}


class MockRecorder:
    def __init__(self, url, path, sensor):
        self.path = path

    def start(self):
        with self.path.open("w", newline="", encoding="utf-8") as file:
            writer = csv.writer(file)
            writer.writerow(("time_klipper_s", "x_mm_s2", "y_mm_s2", "z_mm_s2"))
            writer.writerows((index / 400, 1000, 2000, 3000) for index in range(64))

    def finish(self):
        return {"time_domain": "klipper_print_time", "sample_count": 64, "failure": None,
                "errors": 0, "overflows": 0}


class Harness:
    def __init__(self, folder, active="printing"):
        self.folder = Path(folder)
        self.operations = []
        self.lock = Lock()
        self.print_state = active
        self.filename = "test.gcode"
        self.capture_count = 0
        self.state_reads = 0
        self.source = "pi"
        self.long_mode = False
        self.corrupt = False
        self.hold = [Event() for _ in range(4)]
        self.started = [Event() for _ in self.hold]
        self.monitor = PrintMonitor(self.folder, self.remote, self.printer, self.archive, self.bundle,
                                    MockRecorder, poll_interval=0.01, spectrum=_spectrum,
                                    demo_session=lambda: _session(source="synthetic"))

    def remote(self, base, path, body=None, timeout=None):
        self.operations.append((base, path, body))
        if base != PI:
            raise AssertionError("Passive monitoring must not dispatch printer requests to the capture API")
        if path == "/status" and body is None:
            return {"service": "shake-n-bake-pi", "source": self.source, "state": "idle",
                    "max_duration_s": 600 if self.long_mode else 60,
                    "supported_sample_rates_hz": [200, 400], "boundary_gc": self.long_mode}
        if path == "/capture" and body["duration_s"] == (600 if self.long_mode else 15):
            index = self.capture_count
            self.capture_count += 1
            self.started[index].set()
            if not self.hold[index].wait(3):
                raise RuntimeError("Test did not release mock capture")
            session = _session(index)
            session["sample_rate_hz"] = body["sample_rate_hz"]
            if self.long_mode:
                start = 100 + index * 605
                session["metadata"]["acquisition"].update(requested_window_s=[start, start + 600],
                    boundary_gc_monotonic_s=[start + 601, start + 602])
            if self.corrupt:
                session["sensors"][3]["quality"]["overflows"] = 1
            return session
        raise AssertionError((base, path, body))

    def printer(self, base):
        if base != PRINTER:
            raise AssertionError(base)
        with self.lock:
            self.state_reads += 1
            return {
                "info": {"state": "ready"}, "configuration": {"adxl345": {}},
                "print_stats": {"state": self.print_state, "filename": self.filename,
                                "print_duration": 40 + self.state_reads / 20},
                "toolhead": {"position": [14, 21, 6, 0], "print_time": 600},
                "virtual_sdcard": {"file_position": 1234, "progress": 0.4},
            }

    def archive(self, session):
        ident = uuid4().hex
        (self.folder / (ident + ".json")).write_text(json.dumps(session), encoding="utf-8")
        return ident

    def bundle(self, store, ident, session, toolhead_csv):
        with ZipFile(store / (ident + ".zip"), "w") as bundle:
            bundle.write(store / (ident + ".json"), "session.json")
            if toolhead_csv:
                bundle.write(toolhead_csv, "toolhead.csv")
                toolhead_csv.unlink()

    def start(self, *, toolhead=False):
        return self.monitor.start({"printer_url": PRINTER, "pi_url": PI, "window_s": 15, "toolhead": toolhead})

    def until(self, condition):
        deadline = monotonic() + 3
        while monotonic() < deadline:
            status = self.monitor.status()
            if condition(status):
                return status
            sleep(0.005)
        raise AssertionError(self.monitor.status())

    def finished(self):
        return self.until(lambda state: state["state"] in ("complete", "error"))

    def set_state(self, state, filename=None):
        with self.lock:
            self.print_state = state
            if filename:
                self.filename = filename


class PrintMonitorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_default_long_monitor_records_400hz_and_marks_boundary_gaps(self):
        rig = Harness(self.tmp.name)
        rig.long_mode = True
        rig.hold[0].set()
        job = rig.monitor.start({"printer_url": PRINTER, "pi_url": PI})
        self.assertEqual((job["window_s"], job["sample_rate_hz"]), (600, 400))
        self.assertTrue(rig.started[1].wait(3))
        rig.monitor.stop()
        rig.hold[1].set()
        job = rig.finished()
        self.assertEqual(job["state"], "complete")
        requests = [body for _, path, body in rig.operations if path == "/capture"]
        self.assertEqual([(body["duration_s"], body["sample_rate_hz"], body["defer_gc"]) for body in requests],
                         [(600, 400, True), (600, 400, True)])
        self.assertIsNone(job["windows"][0]["gap_before_s"])
        self.assertEqual(job["windows"][1]["gap_before_s"], 5)
        self.assertEqual(job["windows"][1]["gap_before_gc_s"], 1)
        self.assertEqual(job["windows"][1]["gap_time_basis"], "pi_monotonic")

    def test_two_windows_toolhead_psd_and_stop_after_active_capture(self):
        harness = Harness(self.tmp.name)
        harness.start(toolhead=True)
        self.assertTrue(harness.started[0].wait(2))
        harness.hold[0].set()
        self.assertTrue(harness.started[1].wait(2))
        self.assertEqual(harness.monitor.stop()["state"], "stopping")
        harness.hold[1].set()
        status = harness.finished()
        self.assertEqual(status["state"], "complete")
        self.assertEqual(status["reason"], "stopped")
        self.assertEqual(status["window_count"], 2)
        self.assertFalse(status["continuous"])
        self.assertEqual(status["windows"][1]["gap_before_s"], 2)
        self.assertEqual(status["windows"][1]["gap_time_basis"], "pi_monotonic")
        self.assertEqual(status["windows"][1]["print_before"]["file_position_bytes"], 1234)
        with ZipFile(Path(self.tmp.name) / (status["bundle_id"] + ".zip")) as bundle:
            names = bundle.namelist()
            self.assertIn("monitor-summary.json", names)
            self.assertIn("psd-peaks.csv", names)
            self.assertEqual(len([name for name in names if name.startswith("recordings/")]), 2)
            full = bundle.read("window-psd.jsonl").decode().splitlines()
            self.assertEqual(len(full), 2)
            series = json.loads(full[0])["spectra"]
            self.assertEqual(len(series), 27)
            self.assertEqual({item["time_domain"] for item in series}, {"pi_monotonic", "klipper_print_time"})
        self.assertTrue(all(base == PI for base, _, _ in harness.operations))

    def test_pause_and_print_end_save_windows_without_treating_them_as_steady_print(self):
        harness = Harness(self.tmp.name, active="paused")
        harness.start()
        harness.until(lambda status: status["state"] == "paused")
        self.assertEqual(harness.capture_count, 0)
        harness.set_state("printing")
        self.assertTrue(harness.started[0].wait(2))
        harness.set_state("paused")
        harness.until(lambda status: any(event["event"] == "print_paused" for event in status["events"]))
        harness.hold[0].set()
        harness.until(lambda status: status["state"] == "paused" and status["window_count"] == 1)
        harness.set_state("printing")
        self.assertTrue(harness.started[1].wait(2))
        harness.set_state("complete")
        harness.hold[1].set()
        status = harness.finished()
        self.assertEqual(status["reason"], "print_complete")
        self.assertEqual(status["window_count"], 2)
        self.assertEqual(status["printing_window_count"], 0)
        self.assertEqual([window["transitions"] for window in status["windows"]], [["print_paused"], ["print_complete"]])
        self.assertTrue(all(not window["valid_print_interval"] for window in status["windows"]))
        with ZipFile(Path(self.tmp.name) / (status["bundle_id"] + ".zip")) as bundle:
            self.assertNotIn("window-psd.jsonl", bundle.namelist())
            self.assertEqual(len([name for name in bundle.namelist() if name.startswith("recordings/")]), 2)

    def test_failed_channel_is_retained_and_marked_incomplete(self):
        harness = Harness(self.tmp.name)
        harness.corrupt = True
        harness.start()
        self.assertTrue(harness.started[0].wait(2))
        harness.hold[0].set()
        status = harness.finished()
        self.assertEqual(status["state"], "error")
        self.assertEqual(status["reason"], "incomplete_window")
        self.assertFalse(status["windows"][0]["collection_complete"])
        session_id = status["latest_session_id"]
        self.assertEqual(harness.capture_count, 1)
        saved = json.loads((Path(self.tmp.name) / (session_id + ".json")).read_text())
        self.assertEqual(saved["sensors"][3]["quality"]["overflows"], 1)
        with ZipFile(Path(self.tmp.name) / (status["bundle_id"] + ".zip")) as bundle:
            series = json.loads(bundle.read("window-psd.jsonl"))["spectra"]
            flagged = [item for item in series if item["sensor"] == "S04"]
            self.assertEqual(len(flagged), 3)
            self.assertTrue(all("warning" in record and "psd" not in record for record in flagged))

    def test_overlapping_anchor_is_not_reported_as_sample_loss(self):
        sensor = _session()["sensors"][0]
        sensor["quality"] = {"overlapping_edges": 150, "errors": ["150 GPIO edge(s) overlapped a FIFO drain"]}
        self.assertIsNone(_sensor_issue(sensor))
        sensor["quality"]["gaps"] = 1
        self.assertIsNotNone(_sensor_issue(sensor))
        sensor["quality"]["gaps"] = 0
        sensor["quality"]["errors"].append("I²C read failed")
        self.assertIsNotNone(_sensor_issue(sensor))

    def test_monitor_can_continue_after_archiving_an_incomplete_window(self):
        harness = Harness(self.tmp.name)
        harness.corrupt = True
        harness.monitor.start({"printer_url": PRINTER, "pi_url": PI, "window_s": 15,
                               "continue_on_incomplete": True})
        self.assertTrue(harness.started[0].wait(2))
        harness.hold[0].set()
        self.assertTrue(harness.started[1].wait(2))
        harness.corrupt = False
        harness.monitor.stop()
        harness.hold[1].set()
        status = harness.finished()
        self.assertEqual(status["state"], "complete")
        self.assertEqual([window["collection_complete"] for window in status["windows"]], [False, True])

    def test_demo_is_bounded_and_has_no_external_calls(self):
        harness = Harness(self.tmp.name)
        harness.monitor.start({"demo": True})
        status = harness.finished()
        self.assertEqual(status["reason"], "demo_complete")
        self.assertEqual(status["window_count"], 3)
        self.assertEqual(status["windows"][1]["gap_before_s"], 2)
        self.assertEqual(harness.operations, [])
        self.assertEqual(harness.state_reads, 0)
        self.assertFalse(status["toolhead_requested"])
        self.assertEqual(json.loads((Path(self.tmp.name) / (status["latest_session_id"] + ".json")).read_text())["source"],
                         "synthetic")

    def test_live_monitor_refuses_synthetic_agent_before_reading_printer(self):
        harness = Harness(self.tmp.name)
        harness.source = "synthetic"
        harness.start()
        status = harness.finished()
        self.assertEqual(status["state"], "error")
        self.assertIn("pi acquisition agent", status["message"])
        self.assertEqual(harness.state_reads, 0)
        self.assertEqual(harness.capture_count, 0)


if __name__ == "__main__":
    unittest.main()
