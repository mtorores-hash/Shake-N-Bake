"""Exercise durable delivery, history, and the actual loopback HTTP endpoints."""

from contextlib import contextmanager
from copy import deepcopy
from hashlib import sha256
from http.server import ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zipfile import ZipFile

import numpy as np

import analysis
import recording_catalog
import server
from printer_profiles import Profiles
from storage import atomic_json


@contextmanager
def local_workspace(store):
    with patch.object(server, "STORE", store), patch.object(server, "PROFILES", Profiles(store)), patch.object(
        server, "remote", side_effect=AssertionError("The test attempted to contact a printer or Pi")
    ):
        with ThreadingHTTPServer(("127.0.0.1", 0), server.Handler) as http:
            worker = Thread(target=http.serve_forever, kwargs={"poll_interval": 0.01})
            worker.start()
            try:
                yield f"http://127.0.0.1:{http.server_port}"
            finally:
                http.shutdown()
                worker.join(3)


def request(base, path, value=None):
    body = None if value is None else json.dumps(value).encode()
    req = Request(base + path, body, {"Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=5) as response:
            return response.status, response.headers, response.read()
    except HTTPError as error:
        with error:
            return error.code, error.headers, error.read()


class CaptureRecoveryTests(unittest.TestCase):
    def test_lost_response_recovers_same_capture_id_without_posting_again(self):
        capture_id = "test capture/a"
        payload = {"capture_id": capture_id, "duration_s": 30}
        recovered = {"session_id": "from-disk", "metadata": {"acquisition": {"capture_id": capture_id}}}
        responses = [URLError(TimeoutError("response was lost")), {"state": "pending"},
                     {"state": "complete"}, recovered]
        with patch.object(server, "remote", side_effect=responses) as remote, patch.object(server.time, "sleep"):
            result = server.capture_from_pi("http://uncontacted-pi", payload, 2)
        self.assertEqual([call.args[1] for call in remote.call_args_list], [
            "/capture", "/captures/test%20capture%2Fa/status", "/captures/test%20capture%2Fa/status",
            "/captures/test%20capture%2Fa",
        ])
        self.assertEqual(remote.call_args_list[0].args[2], payload)
        self.assertEqual(result["session_id"], "from-disk")
        delivery = result["metadata"]["capture_delivery"]
        self.assertTrue(delivery["recovered_by_capture_id"])
        self.assertFalse(delivery["motion_retried"])

    def test_failed_or_interrupted_state_stops_read_only_recovery(self):
        for state in ("failed", "interrupted", "unknown"):
            with self.subTest(state=state), patch.object(server, "remote", side_effect=[
                TimeoutError("response was lost"), {"state": state},
            ]) as remote:
                with self.assertRaisesRegex(ValueError, state):
                    server.capture_from_pi("http://uncontacted-pi", {"capture_id": "proof"}, 2)
                self.assertEqual([call.args[1] for call in remote.call_args_list], ["/capture", "/captures/proof/status"])


class StorageHardeningTests(unittest.TestCase):
    def test_atomic_write_failure_preserves_existing_file_and_removes_temporary_file(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "capture.json"
            atomic_json(path, {"session_id": "original"})
            original = path.read_bytes()
            with patch.object(Path, "replace", side_effect=PermissionError("write target was locked")):
                with self.assertRaises(PermissionError):
                    atomic_json(path, {"session_id": "replacement"})
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(list(path.parent.iterdir()), [path])
            with self.assertRaises(ValueError):
                atomic_json(path, {"invalid": float("nan")})
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_corrupt_recording_or_index_does_not_hide_healthy_history(self):
        with TemporaryDirectory() as directory:
            store = Path(directory)
            healthy = "a" * 32
            corrupt_raw = "b" * 32
            corrupt_index = "c" * 32
            raw = {"source": "synthetic", "session_id": "usable", "metadata": {"printer_id": "printer-a"}}
            atomic_json(store / (healthy + ".json"), raw)
            atomic_json(store / (corrupt_index + ".json"), raw)
            (store / (corrupt_raw + ".json")).write_text("{broken JSON", encoding="utf-8")
            atomic_json(store / "index" / (corrupt_index + ".json"), [])
            unfiltered = {item["id"]: item for item in recording_catalog.list_recordings(store)}
            self.assertEqual(unfiltered[healthy]["session_id"], "usable")
            self.assertIn("error", unfiltered[corrupt_raw])
            self.assertIn("error", unfiltered[corrupt_index])
            self.assertEqual([item["id"] for item in recording_catalog.list_recordings(store, "printer-a")], [healthy])


class AnalysisHardeningTests(unittest.TestCase):
    def test_xyz_total_sums_directional_powers_and_withholds_motion_shape(self):
        session = analysis.demo()
        first = session["sensors"][0]
        expected = [analysis.spectrum(first, axis) for axis in range(3)]
        total = analysis.spectrum(first, 3)
        for axis in expected:
            self.assertEqual(total["frequency_hz"], axis["frequency_hz"])
        np.testing.assert_allclose(total["psd"], np.sum([axis["psd"] for axis in expected], axis=0))
        self.assertTrue(analysis.analyze(session, 50, 0)["phase_allowed"])
        analyzed = analysis.analyze(session, 50, 3)
        self.assertFalse(analyzed["phase_allowed"])
        self.assertEqual(analyzed["shape"], [])
        self.assertIn("XYZ total combines directional power", " ".join(analyzed["blocked_reasons"]))


class HttpIntegrationTests(unittest.TestCase):
    def test_saved_raw_and_bundle_and_commissioning_endpoints(self):
        with TemporaryDirectory() as directory, local_workspace(Path(directory)) as base:
            first = analysis.demo()
            first["session_id"] = "first synthetic recording"
            first["metadata"]["printer_id"] = "k1-max"
            for sensor in first["sensors"]:
                sensor["samples"] = sensor["samples"][:512]
                sensor["quality"].update(clipped_samples=0, possible_overflows=0)
            second = deepcopy(first)
            second["session_id"] = "second synthetic recording"
            for sensor in second["sensors"]:
                for row in sensor["samples"]:
                    row[1] *= 1.5

            status, _, raw = request(base, "/api/import", first)
            self.assertEqual(status, 200, raw)
            first_saved = json.loads(raw)
            ident = first_saved["session_id"]
            status, _, raw = request(base, "/api/import", second)
            self.assertEqual(status, 200, raw)
            second_id = json.loads(raw)["session_id"]

            status, _, raw = request(base, "/api/audit", {"session_id": ident})
            self.assertEqual(status, 200, raw)
            audit = json.loads(raw)
            self.assertEqual(audit["input"]["session_id"], first["session_id"])
            self.assertEqual(audit["status"], "recorded")
            self.assertFalse(audit["phase_qualified"])
            self.assertEqual(len(audit["channels"]), 8)
            self.assertEqual(request(base, "/api/audit", {"session_id": "../invalid"})[0], 400)

            options = {"baseline_id": ident, "current_id": second_id}
            status, _, raw = request(base, "/api/compare", options)
            self.assertEqual(status, 200, raw)
            comparison = json.loads(raw)
            self.assertEqual(comparison["status"], "diagnostic")
            self.assertIsNone(comparison["decision"])
            self.assertAlmostEqual(comparison["channels"][0]["delta"]["band_rms_ratio"], 1.5, places=6)
            self.assertEqual(request(base, "/api/compare", {**options, "band": [75, 35]})[0], 400)

            status, _, raw = request(base, "/api/common-motion", {"fit_id": ident, "validation_id": ident,
                                                                 "idle_id": second_id})
            self.assertEqual(status, 200, raw)
            report = json.loads(raw)
            self.assertEqual(report["status"], "invalid")
            self.assertIn("three distinct saved recordings", report["issues"][0])
            self.assertFalse(report["phase_qualified"])

            status, headers, raw_file = request(base, f"/api/artifacts/{ident}/session.json")
            self.assertEqual(status, 200)
            self.assertIn("attachment", headers["Content-Disposition"])
            self.assertEqual(json.loads(raw_file)["sensors"][7]["samples"], first["sensors"][7]["samples"])
            status, headers, zipped = request(base, first_saved["bundle_url"])
            self.assertEqual(status, 200)
            self.assertEqual(headers["Content-Type"], "application/zip")
            with ZipFile(BytesIO(zipped)) as archive:
                self.assertEqual(archive.read("session.json"), raw_file)
                self.assertIn("frame-samples.csv", archive.namelist())
                import csv
                from io import StringIO
                rows = list(csv.DictReader(StringIO(archive.read("frame-samples.csv").decode("utf-8"))))
                self.assertEqual({row["sensor_id"] for row in rows}, {sensor["id"] for sensor in first["sensors"]})
                self.assertEqual(len(rows), sum(len(sensor["samples"]) for sensor in first["sensors"]))
                for sensor in first["sensors"]:
                    saved = [row for row in rows if row["sensor_id"] == sensor["id"]]
                    self.assertEqual([[float(row[key]) for key in ("time_pi_s", "local_x_m_s2", "local_y_m_s2", "local_z_m_s2")] for row in saved], sensor["samples"])
                manifest = json.loads(archive.read("manifest.json"))
                raw_entry = next(item for item in manifest["files"] if item["name"] == "session.json")
                self.assertEqual(raw_entry["sha256"], sha256(raw_file).hexdigest())


if __name__ == "__main__":
    unittest.main()

