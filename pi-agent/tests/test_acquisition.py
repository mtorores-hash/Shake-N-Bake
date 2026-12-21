from collections import deque
from contextlib import nullcontext
import gc
import json
from struct import pack
from threading import Thread
from time import monotonic, sleep
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from snb_pi.__main__ import Busy, Server, Service, validate_session
from snb_pi.acquisition import (AcquisitionUnavailable, Batch, CaptureCancelled, Channel, DATAX0,
                                DEVID, Edge, FIFO_CTL, FIFO_STATUS, INT_ENABLE, INT_SOURCE, MEASURE, NS,
                                PERIOD_NS, POWER_CTL, SCALE, SITES, WATERMARK, _channel_result,
                                _read_batch, collect)


class SimulatedTransport:
    """Eight independently queued fake devices and a deterministic kernel clock."""

    def __init__(self, period_ns=PERIOD_NS):
        self.now = 100 * NS
        self.period_ns = period_ns
        self.selected = None
        self.interrupts = []
        self.fifos = [deque(maxlen=32) for _ in SITES]
        self.registers = [{} for _ in SITES]
        self.next_sample = [None] * len(SITES)
        self.produced = [0] * len(SITES)
        self.seq = [0] * len(SITES)
        self.full = [False] * len(SITES)
        self.global_seq = 0
        self.trace = []
        self.short_read = False
        self.bad_device = None

    def clock(self):
        return self.now

    def advance(self, elapsed_ns):
        self.now += elapsed_ns
        for index, next_sample in enumerate(self.next_sample):
            if next_sample is None:
                continue
            while next_sample <= self.now:
                count = self.produced[index]
                fifo = self.fifos[index]
                fifo.append((index * 100 + count, -count, 256))
                if len(fifo) == fifo.maxlen:
                    self.full[index] = True
                if len(fifo) == WATERMARK:
                    self.seq[index] += 1
                    self.global_seq += 1
                    gpio = SITES[index][2]
                    self.interrupts.append(Edge(next_sample, gpio, self.seq[index], self.global_seq))
                self.produced[index] += 1
                next_sample += self.period_ns
            self.next_sample[index] = next_sample

    def select(self, index):
        self.selected = index
        self.advance(45_000)

    def deselect(self):
        self.selected = None

    def read_register(self, address):
        self.trace.append(("register", self.selected, address))
        self.advance(70_000)
        index = self.selected
        if address == DEVID:
            return 0 if index == self.bad_device else 0xE5
        if address == FIFO_STATUS:
            return len(self.fifos[index])
        if address == INT_SOURCE:
            return int(self.full[index])
        return self.registers[index].get(address, 0)

    def write_register(self, address, value):
        self.trace.append(("write", self.selected, address, value))
        self.advance(70_000)
        index = self.selected
        self.registers[index][address] = value
        if address == POWER_CTL:
            self.next_sample[index] = self.now + self.period_ns if value == MEASURE else None
        if address == FIFO_CTL and value == 0:
            self.fifos[index].clear()

    def read_block(self, address, length):
        index = self.selected
        if self.registers[index].get(POWER_CTL) == 0 and not self.fifos[index]:
            self.trace.append(("bypass", index, address, length))
            self.advance(207_000)
            self.full[index] = False
            return pack("<hhh", 0, 0, 0)
        self.trace.append(("block", self.selected, address, length))
        self.advance(207_000)
        raw = self.fifos[self.selected].popleft()
        self.full[self.selected] = False
        if self.short_read:
            return b"\x01\x00"
        return pack("<hhh", *raw)

    def read_edges(self, timeout_s):
        if not self.interrupts:
            self.advance(round(timeout_s * NS))
        ready, self.interrupts = self.interrupts, []
        return sorted(ready, key=lambda event: event.global_seqno)


class CollectorTests(unittest.TestCase):
    def test_deferred_gc_runs_once_with_all_sensors_in_standby(self):
        io = SimulatedTransport()
        observed = []

        def boundary_collection(generation):
            observed.append((generation, gc.isenabled(), io.selected,
                             [registers[POWER_CTL] for registers in io.registers]))

        original = gc.isenabled()
        with patch("snb_pi.acquisition.gc.collect", side_effect=boundary_collection):
            session = collect(io, 0.3, {}, {}, lambda: False, clock=io.clock, defer_gc=True)
        acquisition = session["metadata"]["acquisition"]
        self.assertEqual(observed, [(2, False, None, [0] * 8)])
        self.assertGreaterEqual(acquisition["boundary_gc_monotonic_s"][0], acquisition["requested_window_s"][1])
        self.assertEqual(gc.isenabled(), original)

    def test_request_sequence_counts_missing_events_and_allows_cross_line_reordering(self):
        class ReorderedTransport(SimulatedTransport):
            def read_edges(self, timeout_s):
                return list(reversed([edge for edge in super().read_edges(timeout_s)
                                      if edge.global_seqno != 3 or not self.drop_event]))

        for drop_event in (False, True):
            with self.subTest(drop_event=drop_event):
                io = ReorderedTransport()
                io.drop_event = drop_event
                session = collect(io, 0.2, {}, {}, lambda: False, clock=io.clock)
                self.assertEqual(session["metadata"]["acquisition"]["request_gpio_sequence_gaps"], int(drop_event))

    def test_200_hz_programs_rate_and_reconstructs_the_correct_timebase(self):
        io = SimulatedTransport(period_ns=5_000_000)
        session = collect(io, 0.3, {}, {}, lambda: False, clock=io.clock, rate_hz=200)
        self.assertEqual(session["sample_rate_hz"], 200)
        self.assertEqual(session["metadata"]["acquisition"]["poll_fallback_ms"], 50)
        for sensor in session["sensors"]:
            self.assertEqual(sensor["register_readback"]["0x2c"], 0x0B)
            self.assertGreaterEqual(len(sensor["raw_counts"]), 59)
            self.assertEqual(sensor["quality"]["overflows"], 0)
            self.assertEqual(sensor["quality"]["gaps"], 0)
            self.assertAlmostEqual(sensor["quality"]["anchor_estimated_rates_hz"][0][2], 200)

    def test_all_eight_fifo_order_coherent_pops_and_monotonic_conversion(self):
        io = SimulatedTransport()
        started = []
        session = collect(io, 0.3, {"test_id": "simulated"}, {}, lambda: False,
                          started.append, clock=io.clock)
        self.assertEqual(session["schema"], "snb.pi.session.v1")
        self.assertFalse(session["timing"]["qualified"])
        self.assertEqual(len(session["sensors"]), 8)
        self.assertEqual(started, [session["metadata"]["acquisition"]["requested_window_s"][0], None])
        for index, (sensor, site) in enumerate(zip(session["sensors"], SITES)):
            self.assertEqual((sensor["id"], sensor["location_id"], sensor["int1_bcm"]), site)
            raw = sensor["raw_counts"]
            self.assertGreaterEqual(len(raw), 118)
            self.assertEqual(raw[:2], [(index * 100, 0, 256), (index * 100 + 1, -1, 256)])
            self.assertEqual([row[0] for row in raw], list(range(index * 100, index * 100 + len(raw))))
            self.assertAlmostEqual(sensor["samples"][1][2], -SCALE)
            self.assertTrue(all(a[0] < b[0] for a, b in zip(sensor["samples"], sensor["samples"][1:])))
            anchor_index, expected_seconds = sensor["quality"]["anchors"][0]
            self.assertEqual(anchor_index, WATERMARK - 1)
            self.assertGreater(expected_seconds, 100)
            self.assertAlmostEqual(sensor["samples"][anchor_index][0], expected_seconds)
            self.assertEqual(sensor["quality"]["overflows"], 0)
            self.assertEqual(io.registers[index][POWER_CTL], 0)
        blocks = [operation for operation in io.trace if operation[0] == "block"]
        self.assertTrue(all(operation[2:] == (DATAX0, 6) for operation in blocks))
        self.assertIsNone(io.selected)

    def test_full_and_overrun_captured_before_pops(self):
        io = SimulatedTransport()
        io.select(0)
        io.write_register(POWER_CTL, MEASURE)
        io.advance(40 * PERIOD_NS)
        io.trace.clear()
        batch = _read_batch(io, io.clock)
        self.assertEqual(io.trace[:3], [("register", 0, FIFO_STATUS), ("register", 0, INT_SOURCE),
                                        ("block", 0, DATAX0, 6)])
        self.assertTrue(batch.overflow)
        self.assertEqual(batch.int_source & 1, 1)
        self.assertEqual(batch.raw[0], (8, -8, 256))
        self.assertEqual(len(batch.raw), 32)
        self.assertFalse(io.full[0])

    def test_failed_pop_completion_is_reported_and_not_retried(self):
        io = SimulatedTransport()
        io.select(0)
        io.write_register(POWER_CTL, MEASURE)
        io.advance(10 * PERIOD_NS)
        io.short_read = True
        batch = _read_batch(io, io.clock)
        self.assertIsNotNone(batch.error)
        self.assertEqual(batch.raw, [])
        self.assertEqual(len(io.fifos[0]), 9)
        self.assertEqual(sum(op[0] == "block" for op in io.trace), 1)

    def test_drain_overlap_and_sequence_loss_invalidate_later_anchor(self):
        base = 10 * NS
        row = (5, 6, 7)
        first = Batch(base + 21_000_000, base + 21_100_000, 8, 2,
                      base + 21_200_000, base + 23_000_000, raw=[row] * 8)
        second = Batch(base + 42_000_000, base + 42_100_000, 8, 2,
                       base + 42_200_000, base + 44_000_000, raw=[row] * 8)
        third = Batch(base + 120_000_000, base + 120_100_000, 32, 3,
                      base + 120_200_000, base + 128_000_000, raw=[row] * 32, overflow=True)
        channel = Channel(armed_ns=base, batches=[first, second, third], edges=[
            Edge(base + 20_000_000, 17, 1, 1), Edge(base + 22_000_000, 17, 3, 3),
            Edge(base + 110_000_000, 17, 4, 4),
        ])
        result = _channel_result(channel, SITES[0], 1)
        quality = result["quality"]
        self.assertEqual(quality["anchors"], [[7, 10.02]])
        self.assertEqual(quality["overflows"], 1)
        self.assertEqual(quality["line_sequence_gaps"], 1)
        self.assertEqual(quality["overlapping_edges"], 1)
        self.assertEqual(quality["sample_epochs"], [[0, 8], [8, 16], [16, 48]])
        self.assertFalse(quality["timing_qualified"])

    def test_start_failure_and_cancellation_release_mux_and_sensors(self):
        io = SimulatedTransport()
        io.bad_device = 3
        with self.assertRaisesRegex(AcquisitionUnavailable, "S04 setup failed"):
            collect(io, 0.25, {}, {}, lambda: False, clock=io.clock)
        self.assertIsNone(io.selected)
        self.assertEqual([registers.get(POWER_CTL) for registers in io.registers[:4]], [0, 0, 0, None])

        active = []
        io = SimulatedTransport()
        with self.assertRaises(CaptureCancelled):
            collect(io, 1, {}, {}, lambda: bool(active), active.append, clock=io.clock)
        self.assertIsNone(io.selected)
        self.assertTrue(all(registers[POWER_CTL] == 0 for registers in io.registers))

    def test_all_eight_fifo_paths_produce_data_before_arm_and_disarm_precedes_tail(self):
        io = SimulatedTransport()
        events = []

        def armed(value):
            channels = {operation[1] for operation in io.trace if operation[0] == "block"}
            events.append((value, channels, len(io.trace)))

        collect(io, 0.25, {}, {}, lambda: False, armed, clock=io.clock)
        self.assertEqual(events[0][1], set(range(8)))
        self.assertIsNone(events[1][0])
        tail = io.trace[events[1][2]:]
        self.assertEqual(sum(op[:1] == ("register",) and op[2] == INT_SOURCE for op in tail), 8)

    def test_register_readback_without_fifo_samples_never_arms(self):
        class SilentFifo(SimulatedTransport):
            def write_register(self, address, value):
                super().write_register(address, value)
                if self.selected == 5 and address == POWER_CTL and value == MEASURE:
                    self.next_sample[5] = None

        io = SilentFifo()
        arm_events = []
        with self.assertRaisesRegex(AcquisitionUnavailable, "No confirmed XYZ FIFO samples before arming from S06"):
            collect(io, 0.25, {}, {}, lambda: False, arm_events.append, clock=io.clock)
        self.assertEqual(arm_events, [])
        self.assertIsNone(io.selected)
        self.assertTrue(all(registers[POWER_CTL] == 0 for registers in io.registers))

    def test_stale_overrun_latch_is_cleared_before_new_capture(self):
        io = SimulatedTransport()
        io.full[0] = True
        result = collect(io, 0.25, {}, {}, lambda: False, clock=io.clock)
        self.assertEqual(result["sensors"][0]["quality"]["overflows"], 0)
        self.assertEqual(sum(operation[0] == "bypass" for operation in io.trace), 8)

    def test_active_fifo_failure_clears_arm_and_retains_other_channels(self):
        class RuntimeFault(SimulatedTransport):
            fail_branch = False

            def read_block(self, address, length):
                if self.fail_branch and self.selected == 1:
                    raise OSError("test branch disconnected")
                return super().read_block(address, length)

        io = RuntimeFault()
        arm_events = []

        def armed(value):
            arm_events.append(io.now)
            if value is not None:
                io.fail_branch = True

        capture = collect(io, 0.25, {}, {}, lambda: False, armed, clock=io.clock)
        self.assertEqual(len(arm_events), 2)
        self.assertLess(arm_events[1] - arm_events[0], 250_000_000)
        failed = capture["sensors"][1]
        self.assertGreater(len(failed["raw_counts"]), 0)
        self.assertIn("test branch disconnected", " ".join(failed["quality"]["errors"]))
        self.assertGreater(len(capture["sensors"][0]["raw_counts"]), len(failed["raw_counts"]))

    def test_cleanup_attempts_standby_when_interrupt_disable_fails(self):
        class CleanupFault(SimulatedTransport):
            cleanup = False

            def write_register(self, address, value):
                if self.cleanup and self.selected == 0 and address == INT_ENABLE:
                    raise OSError("test interrupt disable failure")
                super().write_register(address, value)

        io = CleanupFault()

        def armed(value):
            if value is None:
                io.cleanup = True

        capture = collect(io, 0.25, {}, {}, lambda: False, armed, clock=io.clock)
        self.assertEqual(io.registers[0][POWER_CTL], 0)
        self.assertEqual(io.registers[0][FIFO_CTL], 0)
        self.assertIn("S01 standby register 0x2e failed", capture["metadata"]["acquisition"]["cleanup_errors"][0])


class ServiceTests(unittest.TestCase):
    def test_armed_capture_status_and_conflicting_request(self):
        service = Service(True, 300, lambda: nullcontext())
        completed = []
        capture = Thread(target=lambda: completed.append(service.capture({
            "duration_s": 0.25, "capture_id": "scripted-recipe", "test_recipe": {"id": "idle"},
        })))
        capture.start()
        deadline = monotonic() + 1
        while not service.status()["armed"] and capture.is_alive() and monotonic() < deadline:
            sleep(0.005)
        status = service.status()
        self.assertEqual(status["capture_id"], "scripted-recipe")
        self.assertTrue(status["armed"])
        self.assertEqual(status["max_duration_s"], 300)
        with self.assertRaises(Busy):
            service.capture({"duration_s": 0.25})
        capture.join(2)
        self.assertFalse(capture.is_alive())
        self.assertEqual(service.status()["state"], "idle")
        self.assertFalse(service.status()["armed"])
        session = completed[0]
        self.assertEqual(session["source"], "synthetic")
        self.assertEqual(session["metadata"]["acquisition"]["capture_id"], "scripted-recipe")
        self.assertEqual(session["test_recipe"]["id"], "idle")
        self.assertEqual(len(session["sensors"][0]["samples"]), 100)

    def test_import_rejects_duplicate_sites_and_nonmonotonic_samples(self):
        from snb_pi.acquisition import synthetic_session

        session = json.loads(json.dumps(synthetic_session(0.25, {}, {})))
        self.assertIs(validate_session(session), session)
        session["sensors"][0]["samples"][1][0] = session["sensors"][0]["samples"][0][0]
        with self.assertRaisesRegex(ValueError, "strictly increasing"):
            validate_session(session)
        session["sensors"][0]["samples"][1][0] = 1 / 400
        session["sensors"][1] = session["sensors"][0]
        with self.assertRaisesRegex(ValueError, "duplicated"):
            validate_session(session)

    def test_http_status_capture_and_import(self):
        service = Service(True, 300, lambda: nullcontext())
        with Server(("127.0.0.1", 0), service) as server:
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
            thread.start()
            try:
                base_url = f"http://127.0.0.1:{server.server_port}"

                def request(path, payload=None):
                    data = None if payload is None else json.dumps(payload).encode()
                    req = Request(base_url + path, data, {"Content-Type": "application/json"})
                    with urlopen(req, timeout=3) as response:
                        return json.load(response)

                self.assertEqual(request("/status")["state"], "idle")
                session = request("/api/capture", {"duration_s": 0.25})
                self.assertEqual(session["time_domain"], "synthetic_monotonic")
                self.assertEqual(len(session["sensors"]), 8)
                self.assertEqual(request("/import", session)["session_id"], session["session_id"])
                with self.assertRaises(HTTPError) as rejected:
                    request("/capture", {"duration_s": 301})
                self.assertEqual(rejected.exception.code, 400)
                rejected.exception.close()
            finally:
                server.shutdown()
                thread.join(3)


if __name__ == "__main__":
    unittest.main()
