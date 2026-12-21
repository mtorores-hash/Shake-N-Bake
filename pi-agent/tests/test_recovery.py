"""Check response loss, agent restart and idempotency without requesting hardware."""

from contextlib import contextmanager
import gzip
from http.client import RemoteDisconnected
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

import snb_pi.__main__ as agent


CAPTURE = {"duration_s": 0.25, "capture_id": "capture/../../#proof é",
           "metadata": {"test": "USB path retry"}, "test_recipe": {"id": "idle"}}
CAPTURE_URL = "/captures/" + quote(CAPTURE["capture_id"], safe="")


def no_hardware():
    raise AssertionError("Recovery attempted hardware access")


@contextmanager
def listen(service):
    with agent.Server(("127.0.0.1", 0), service) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join(3)


def request(base, path, data=None):
    body = None if data is None else json.dumps(data).encode("utf-8")
    req = Request(base + path, body, {"Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=4) as response:
            return response.status, response.read()
    except HTTPError as exc:
        with exc:
            return exc.code, exc.read()


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.service = agent.Service(True, 60, no_hardware, self.folder)

    def test_usb_archive_is_compressed_and_recoverable(self):
        usb = self.folder / "usb"
        usb.mkdir()
        service = agent.Service(True, 60, no_hardware, self.folder / "legacy", long_print_dir=usb)
        with listen(service) as base:
            code, encoded = request(base, "/capture", {**CAPTURE, "sample_rate_hz": 200})
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(gzip.decompress(encoded))["sample_rate_hz"], 200)
            self.assertEqual(request(base, CAPTURE_URL), (200, encoded))
        self.assertEqual(list((self.folder / "legacy").iterdir()), [])
        self.assertEqual(len(list(usb.glob("*.json.gz"))), 1)

    def test_lost_response_can_be_recovered_after_restart(self):
        def broken_delivery(handler, path):
            state, stored = handler.server.service.lookup(CAPTURE["capture_id"])
            self.assertEqual(state["state"], "complete")
            self.assertEqual(path, stored)
            self.assertTrue(stored.is_file())
            raise BrokenPipeError("simulated dropped response")

        with listen(self.service) as base, patch.object(agent.Handler, "_send_capture", broken_delivery):
            with self.assertRaises(RemoteDisconnected):
                request(base, "/capture", CAPTURE)

        restarted = agent.Service(True, 60, no_hardware, self.folder)
        with listen(restarted) as base:
            code, state = request(base, "/api" + CAPTURE_URL + "/status")
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(state), {"capture_id": CAPTURE["capture_id"], "state": "complete",
                                                 "capture_path": CAPTURE_URL})
            code, data = request(base, CAPTURE_URL)
            self.assertEqual(code, 200)
            session = json.loads(data)
            self.assertEqual(session["metadata"]["acquisition"]["capture_id"], CAPTURE["capture_id"])
            self.assertEqual(len(session["metadata"]["acquisition"]["request_sha256"]), 64)
            self.assertEqual(session["source"], "synthetic")
        files = sorted(self.folder.iterdir())
        self.assertEqual(len(files), 2)
        self.assertTrue(all(len(path.name.split(".")[0]) == 64 for path in files))

    def test_repeat_post_replays_verbatim_and_conflict_preserves_original(self):
        with patch.object(agent, "synthetic_session", wraps=agent.synthetic_session) as generate:
            with listen(self.service) as base:
                code, first = request(base, "/capture", CAPTURE)
                self.assertEqual(code, 200)
            restarted = agent.Service(True, 60, no_hardware, self.folder)
            with listen(restarted) as base:
                code, replay = request(base, "/api/capture", dict(reversed(list(CAPTURE.items()))))
                self.assertEqual(code, 200)
                self.assertEqual(replay, first)
                code, data = request(base, "/capture", {**CAPTURE, "duration_s": 0.5})
                self.assertEqual(code, 409)
                self.assertIn("different capture request", json.loads(data)["error"])
                code, data = request(base, CAPTURE_URL)
                self.assertEqual((code, data), (200, first))
            self.assertEqual(generate.call_count, 1)

    def test_pending_and_unknown_are_distinct_from_completed(self):
        payload = {**CAPTURE, "duration_s": 0.5}
        with listen(self.service) as base:
            code, value = request(base, CAPTURE_URL + "/status")
            self.assertEqual((code, json.loads(value)["state"]), (200, "unknown"))
            self.assertEqual(request(base, CAPTURE_URL)[0], 404)
            result = []
            worker = Thread(target=lambda: result.append(request(base, "/capture", payload)))
            worker.start()
            deadline = monotonic() + 2
            state = "unknown"
            while state == "unknown" and monotonic() < deadline:
                _, value = request(base, CAPTURE_URL + "/status")
                state = json.loads(value)["state"]
                if state == "unknown":
                    sleep(0.005)
            self.assertEqual(state, "pending")
            code, status = request(base, CAPTURE_URL)
            self.assertEqual((code, json.loads(status)["state"]), (409, "pending"))
            self.assertEqual(request(base, "/capture", payload)[0], 409)
            worker.join(3)
            self.assertEqual(result[0][0], 200)
            self.assertEqual(request(base, CAPTURE_URL)[0], 200)

    def test_interrupted_request_requires_new_id_after_service_restart(self):
        with patch.object(agent, "synthetic_session", side_effect=SystemExit("simulated interruption")):
            with self.assertRaises(SystemExit):
                self.service.capture(CAPTURE)
        restarted = agent.Service(True, 60, no_hardware, self.folder)
        with listen(restarted) as base, patch.object(agent, "synthetic_session") as generate:
            code, state = request(base, CAPTURE_URL + "/status")
            self.assertEqual((code, json.loads(state)["state"]), (200, "interrupted"))
            self.assertEqual(request(base, CAPTURE_URL)[0], 409)
            self.assertEqual(request(base, "/capture", CAPTURE)[0], 409)
            generate.assert_not_called()

    def test_failed_file_write_never_reports_complete(self):
        with listen(self.service) as base:
            with patch.object(agent, "_write_capture", side_effect=OSError("test disk full")):
                code, data = request(base, "/capture", CAPTURE)
            self.assertEqual(code, 503)
            self.assertIn("disk full", json.loads(data)["error"])
            status_code, response = request(base, CAPTURE_URL + "/status")
            self.assertEqual((status_code, json.loads(response)["state"]), (200, "failed"))
            self.assertEqual(request(base, CAPTURE_URL)[0], 409)
            self.assertEqual(request(base, "/capture", CAPTURE)[0], 409)
            self.assertEqual(list(self.folder.glob(".capture-*.tmp")), [])

    def test_readiness_queries_do_not_call_transport(self):
        live = agent.Service(False, 60, no_hardware, self.folder,
                             lambda: agent._readiness(False, 1, "/dev/gpiochip0", 0x70))
        with listen(live) as base:
            status, raw = request(base, "/api/diagnostics/readiness")
            info = json.loads(raw)
            self.assertEqual(status, 200)
            self.assertEqual(info["status"], "audit_only")
            self.assertFalse(info["hardware_verified"])
            self.assertFalse(info["sampling_attempted"])
            self.assertTrue(info["durable_captures"])


if __name__ == "__main__":
    unittest.main()
