"""ADXL345 stream FIFO acquisition and conservative timestamp reconstruction."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
import gc
from math import cos, pi, sin
from struct import error as StructError, unpack
from time import monotonic_ns, sleep
from uuid import uuid4


SCHEMA = "snb.pi.session.v1"
SOFTWARE_VERSION = "snb-pi/1.0.3"
RATE_HZ = 400
LIVE_DEFAULT_RATE_HZ = 200
RATE_CODES = {200: 0x0B, 400: 0x0C}
NS = 1_000_000_000
PERIOD_NS = NS // RATE_HZ
WATERMARK = 8
FIFO_CAPACITY = 32
POLL_NS = 25_000_000
STARTUP_NS = 250_000_000
SCALE = 0.0039 * 9.80665
SITES = tuple(zip(
    (f"S{n:02}" for n in range(1, 9)),
    ("U-FL", "U-FR", "U-RR", "B-FL", "B-FR", "B-RR", "M-FL", "M-RR"),
    (17, 27, 22, 23, 24, 25, 5, 6),
))
IDENTITY = ((1, 0, 0), (0, 1, 0), (0, 0, 1))

DEVID = 0x00
OFFSET_X = 0x1E
BW_RATE = 0x2C
POWER_CTL = 0x2D
INT_ENABLE = 0x2E
INT_MAP = 0x2F
INT_SOURCE = 0x30
DATA_FORMAT = 0x31
DATAX0 = 0x32
FIFO_CTL = 0x38
FIFO_STATUS = 0x39
MEASURE = 0x08
OVERRUN = 0x01
STANDBY = ((INT_ENABLE, 0), (POWER_CTL, 0), (FIFO_CTL, 0))
CONFIG = (
    (DATA_FORMAT, 0x0B),             # full-resolution ±16 g, active-high INT1
    (INT_MAP, 0),
    (FIFO_CTL, 0x80 | WATERMARK),    # stream, eight queued samples
    (INT_ENABLE, 0x02),              # watermark only
)


class AcquisitionUnavailable(RuntimeError):
    """Capture could not be initialized."""


class CaptureCancelled(RuntimeError):
    """Service shutdown interrupted a recording."""


@dataclass(frozen=True)
class Edge:
    timestamp_ns: int
    gpio: int
    line_seqno: int
    global_seqno: int


@dataclass
class Batch:
    status_started_ns: int
    status_finished_ns: int
    depth: int
    int_source: int
    pop_started_ns: int
    pop_finished_ns: int
    remaining: int | None = None
    raw: list = field(default_factory=list)
    overflow: bool = False
    possible_overflow: bool = False
    error: str | None = None


@dataclass
class Channel:
    armed_ns: int = 0
    due_ns: int = 0
    registers: dict = field(default_factory=dict)
    edges: list = field(default_factory=list)
    batches: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    failed: bool = False


def _read_batch(io, clock, period_ns=PERIOD_NS):
    started_ns = clock()
    depth = io.read_register(FIFO_STATUS) & 0x3F
    status_finished_ns = clock()
    if depth > FIFO_CAPACITY:
        raise OSError(f"Invalid FIFO depth {depth}")
    int_source = io.read_register(INT_SOURCE)
    pop_started_ns = clock()
    batch = Batch(started_ns, status_finished_ns, depth, int_source,
                  pop_started_ns, pop_started_ns)
    batch.overflow = depth == FIFO_CAPACITY or bool(int_source & OVERRUN)
    try:
        for index in range(depth):
            # An overrun can be cleared by the next data read. Flag loss of
            # headroom between the status observation and any attempted pop.
            batch.raw.append(unpack("<hhh", io.read_block(DATAX0, 6)))
            batch.pop_finished_ns = clock()
            elapsed_ns = batch.pop_finished_ns - started_ns
            fast_period_ns = period_ns * 4 // 5  # Allow up to 25% faster than nominal.
            queued_upper = depth - index + 1 + elapsed_ns // fast_period_ns
            if not batch.overflow and queued_upper >= FIFO_CAPACITY:
                batch.possible_overflow = True
        batch.remaining = io.read_register(FIFO_STATUS) & 0x3F
        if batch.remaining > FIFO_CAPACITY:
            raise OSError(f"Invalid post-drain FIFO depth {batch.remaining}")
        if batch.remaining == FIFO_CAPACITY:
            batch.possible_overflow = True
    except (OSError, StructError, ValueError) as exc:
        batch.pop_finished_ns = clock()
        batch.error = str(exc)
    return batch


def _apply_settings(io, channel, rate_hz):
    config = ((BW_RATE, RATE_CODES[rate_hz]),) + CONFIG
    for address, value in STANDBY:
        io.write_register(address, value)
    # The data registers clear data-ready/overrun latches. Discard any old
    # output with measurement off and the FIFO in bypass before a new run.
    if len(io.read_block(DATAX0, 6)) != 6:
        raise OSError("Could not clear stale XYZ data before measuring")
    for address, value in config:
        io.write_register(address, value)
    for address, expected in ((POWER_CTL, 0),) + config:
        actual = io.read_register(address)
        channel.registers[f"0x{address:02x}"] = actual
        if actual != expected:
            raise OSError(f"Register 0x{address:02x} read 0x{actual:02x}, expected 0x{expected:02x}")
    for axis in range(3):
        address = OFFSET_X + axis
        channel.registers[f"0x{address:02x}"] = io.read_register(address)


def collect(io, duration_s, metadata, test_recipe, cancelled, armed=lambda _: None,
            clock=monotonic_ns, *, rate_hz=RATE_HZ, defer_gc=False):
    """Collect eight channels with a single owner of mux and sensor I/O."""
    if rate_hz not in RATE_CODES:
        raise ValueError("Unsupported ADXL345 sample rate")
    period_ns = NS // rate_hz
    poll_ns = POLL_NS * RATE_HZ // rate_hz
    channels = [Channel() for _ in SITES]
    route = {gpio: index for index, (_, _, gpio) in enumerate(SITES)}
    touched = []
    global_sequences = []
    gpio_error = None
    cleanup_errors = []
    started_utc = datetime.now(timezone.utc).isoformat()
    live = False

    def disarm():
        nonlocal live
        if live:
            live = False
            armed(None)

    def disarm_and_standby():
        disarm()
        for index in touched:
            try:
                io.select(index)
            except OSError as exc:
                cleanup_errors.append(f"{SITES[index][0]} standby selection failed: {exc}")
                continue
            for address, value in STANDBY:
                try:
                    io.write_register(address, value)
                except OSError as exc:
                    cleanup_errors.append(f"{SITES[index][0]} standby register 0x{address:02x} failed: {exc}")
        try:
            io.deselect()
        except OSError as exc:
            cleanup_errors.append(f"Mux deselection failed: {exc}")

    def receive_edges(timeout):
        nonlocal gpio_error
        if gpio_error is not None:
            sleep(timeout)
            return
        try:
            events = io.read_edges(timeout)
        except OSError as exc:
            gpio_error = f"GPIO edge reads stopped: {exc}"
            return
        for edge in events:
            global_sequences.append(edge.global_seqno)
            channel = channels[route[edge.gpio]]
            channel.edges.append(edge)
            last_pop = channel.batches[-1].pop_finished_ns if channel.batches else channel.armed_ns
            if channel.armed_ns and edge.timestamp_ns >= last_pop:
                channel.due_ns = min(channel.due_ns, edge.timestamp_ns)

    def service(index):
        channel = channels[index]
        try:
            io.select(index)
            batch = _read_batch(io, clock, period_ns)
            channel.batches.append(batch)
        except OSError as exc:
            channel.errors.append(f"I2C status or mux operation failed: {exc}")
            channel.failed = True
            disarm()
            return None
        if batch.error:
            channel.errors.append(f"I2C FIFO read has uncertain completion: {batch.error}")
            channel.failed = True
            disarm()
        elif batch.overflow or batch.possible_overflow:
            disarm()
        channel.due_ns = batch.status_started_ns + poll_ns
        if batch.remaining is not None and batch.remaining >= WATERMARK:
            channel.due_ns = clock()
        return batch

    def next_service(deadline):
        scheduled = min((ch.due_ns for ch in channels if not ch.failed), default=None)
        if scheduled is None or cancelled():
            return None, None
        receive_edges(max(0, min(scheduled, deadline) - clock()) / NS)
        now = clock()
        if now >= deadline or cancelled():
            return None, None
        due_ns, index = min((ch.due_ns, i) for i, ch in enumerate(channels) if not ch.failed)
        if due_ns > now:
            return None, None
        return index, service(index)

    gc_was_enabled = gc.isenabled()
    boundary_gc = None
    if defer_gc:
        gc.disable()
    try:
        for index, channel in enumerate(channels):
            if cancelled():
                raise CaptureCancelled()
            try:
                io.select(index)
                device_id = io.read_register(DEVID)
                if device_id != 0xE5:
                    raise OSError(f"Expected ADXL345 DEVID 0xe5, got 0x{device_id:02x}")
                channel.registers["0x00"] = device_id
                touched.append(index)
                _apply_settings(io, channel, rate_hz)
            except OSError as exc:
                raise AcquisitionUnavailable(f"{SITES[index][0]} setup failed: {exc}") from exc

        for index, channel in enumerate(channels):
            if cancelled():
                raise CaptureCancelled()
            try:
                io.select(index)
                channel.armed_ns = clock()
                io.write_register(POWER_CTL, MEASURE)
                actual = io.read_register(POWER_CTL)
                if actual != MEASURE:
                    raise OSError(f"POWER_CTL read 0x{actual:02x}, expected 0x{MEASURE:02x}")
                channel.registers["0x2d"] = actual
                channel.due_ns = channel.armed_ns + poll_ns
            except OSError as exc:
                raise AcquisitionUnavailable(f"{SITES[index][0]} start failed: {exc}") from exc

        # Ready means the FIFO path delivered coherent XYZ from each branch,
        # not merely that the measurement bit read back.
        observed = set()
        startup_deadline = clock() + STARTUP_NS
        while len(observed) < len(channels) and clock() < startup_deadline and not cancelled():
            index, batch = next_service(startup_deadline)
            if index is not None and channels[index].failed:
                raise AcquisitionUnavailable(f"{SITES[index][0]} failed before arming: {channels[index].errors[-1]}")
            if batch is not None and (batch.overflow or batch.possible_overflow):
                raise AcquisitionUnavailable(f"{SITES[index][0]} FIFO filled or could have overrun before arming")
            if batch is not None and batch.raw:
                observed.add(index)
        if cancelled():
            raise CaptureCancelled()
        if len(observed) != len(channels):
            absent = ", ".join(site[0] for index, site in enumerate(SITES) if index not in observed)
            raise AcquisitionUnavailable(f"No confirmed XYZ FIFO samples before arming from {absent}")

        start_ns = clock()
        stop_ns = start_ns + round(duration_s * NS)
        window_started_utc = datetime.now(timezone.utc).isoformat()
        live = True
        armed(start_ns / NS)

        while clock() < stop_ns and not cancelled() and any(not ch.failed for ch in channels):
            next_service(stop_ns)

        window_ended_utc = datetime.now(timezone.utc).isoformat()
        disarm()
        if cancelled():
            raise CaptureCancelled()

        # Retain tail samples and their observed timing. Measurement stops on
        # each device during cleanup, so channel record endpoints can differ.
        for index, channel in enumerate(channels):
            if not channel.failed:
                service(index)
        receive_edges(0)
    finally:
        try:
            disarm_and_standby()
            if defer_gc and not cleanup_errors:
                gc_started = clock()
                gc.collect(2)
                boundary_gc = [gc_started / NS, clock() / NS]
        finally:
            if defer_gc and gc_was_enabled:
                gc.enable()

    if gpio_error:
        for channel in channels:
            channel.errors.append(gpio_error)
    # Edges from different kernel IRQ lines can be delivered out of order.
    # Check request-wide sequence coverage after the final event read.
    global_sequences.sort()
    global_gaps = sum(max(1, current - previous - 1)
                      for previous, current in zip([0, *global_sequences], global_sequences)
                      if current != previous + 1)
    sensors = [_channel_result(channel, site, global_gaps, period_ns) for channel, site in zip(channels, SITES)]
    return _session("pi", "pi_monotonic", duration_s, sensors, metadata, test_recipe, {
        "started_utc": started_utc,
        "requested_window_s": [start_ns / NS, stop_ns / NS],
        "window_started_utc": window_started_utc,
        "window_ended_utc": window_ended_utc,
        "boundary_gc_monotonic_s": boundary_gc,
        "axis_frame": "sensor_local",
        "axes_verified": False,
        "scale_m_s2_per_count": SCALE,
        "configured_range_g": 16,
        "watermark_samples": WATERMARK,
        "poll_fallback_ms": poll_ns / 1_000_000,
        "request_gpio_sequence_gaps": global_gaps,
        "gpio_error": gpio_error,
        "cleanup_errors": cleanup_errors,
        "timestamp_method": "provisional GPIO watermark and FIFO index; nominal periods outside accepted anchors",
    }, rate_hz)


def _channel_result(channel, site, global_gaps, period_ns=PERIOD_NS):
    sensor_id, location_id, gpio = site
    # Match only a unique rising edge entirely between drain intervals; an
    # event concurrent with a pop cannot establish the FIFO sample index.
    prior_pop_ns = channel.armed_ns
    line_seq = 0
    gaps = 0
    sequence_breaks = set()
    for edge_index, edge in enumerate(channel.edges):
        if edge.line_seqno != line_seq + 1:
            gaps += max(1, edge.line_seqno - line_seq - 1)
            sequence_breaks.add(edge_index)
        line_seq = edge.line_seqno
    line_gaps = gaps
    edge_index = 0

    raw = []
    samples = []
    runs = []
    anchors = []
    drains = []
    fallbacks = 0
    rejected = 0
    overlapped = 0
    overflows = 0
    possible_overflows = 0
    clipping = 0
    previous_service_ns = channel.armed_ns
    longest_service_ns = 0
    run_start = 0
    fallback_ns = 0

    for batch in channel.batches:
        start_index = len(raw)
        longest_service_ns = max(longest_service_ns, batch.status_started_ns - previous_service_ns)
        previous_service_ns = batch.status_started_ns
        drains.append([
            start_index, len(batch.raw), batch.status_started_ns / NS,
            batch.status_finished_ns / NS, batch.depth, batch.int_source,
            batch.pop_started_ns / NS, batch.pop_finished_ns / NS,
            batch.remaining, batch.overflow, batch.possible_overflow, batch.error,
        ])
        candidates = []
        lost_edge = False
        while (edge_index < len(channel.edges)
               and channel.edges[edge_index].timestamp_ns < batch.pop_started_ns):
            edge_time = channel.edges[edge_index].timestamp_ns
            lost_edge |= edge_index in sequence_breaks
            if edge_time > prior_pop_ns:
                candidates.append(edge_time)
            elif edge_time >= channel.armed_ns:
                overlapped += 1
            edge_index += 1
        if batch.raw or batch.error:
            prior_pop_ns = batch.pop_finished_ns
        bad_drain = batch.overflow or batch.possible_overflow or batch.error is not None
        if bad_drain or lost_edge:
            if start_index > run_start:
                runs.append((run_start, start_index, anchors, fallback_ns))
            run_start = start_index
            anchors = []
            gaps += int(bad_drain)
            overflows += int(batch.overflow)
            possible_overflows += int(batch.possible_overflow)
        if batch.raw and run_start == start_index:
            # Estimate the newest sample at half a nominal period before the
            # occupancy snapshot. Use this only for a run with no usable edge.
            fallback_ns = (batch.status_started_ns + batch.status_finished_ns) // 2
            fallback_ns -= (batch.depth - 0.5) * period_ns
        if len(batch.raw) >= WATERMARK:
            index = start_index + WATERMARK - 1
            usable = len(candidates) == 1 and not bad_drain and not lost_edge
            if usable and anchors:
                last_index, last_time = anchors[-1]
                period = (candidates[0] - last_time) / (index - last_index)
                if not 0.75 * period_ns <= period <= 1.25 * period_ns:
                    rejected += 1
                    usable = False
            if usable:
                anchors.append((index, candidates[0]))
            else:
                fallbacks += 1
        raw.extend(batch.raw)
        clipping += sum(any(value <= -4096 or value >= 4095 for value in row) for row in batch.raw)
        if batch.overflow or batch.possible_overflow or batch.error:
            # Pops from a drain with uncertain continuity stand alone.
            if len(raw) > run_start:
                runs.append((run_start, len(raw), [], fallback_ns))
            run_start = len(raw)
            anchors = []
    if len(raw) > run_start:
        runs.append((run_start, len(raw), anchors, fallback_ns))
    overlapped += sum(channel.armed_ns <= edge.timestamp_ns <= prior_pop_ns
                      for edge in channel.edges[edge_index:])

    adjustments = 0
    anchor_records = []
    run_rates = []
    for first, end, run_anchors, estimate_ns in runs:
        anchor_records.extend([index, timestamp / NS] for index, timestamp in run_anchors)
        if len(run_anchors) >= 2:
            first_index, first_time = run_anchors[0]
            last_index, last_time = run_anchors[-1]
            run_rates.append([first, end, (last_index - first_index) * NS / (last_time - first_time)])
        next_anchor = 0
        shift_ns = 0
        for index in range(first, end):
            while next_anchor < len(run_anchors) and run_anchors[next_anchor][0] < index:
                next_anchor += 1
            if 0 < next_anchor < len(run_anchors):
                left, t_left = run_anchors[next_anchor - 1]
                right, t_right = run_anchors[next_anchor]
                time_ns = t_left + (index - left) * (t_right - t_left) / (right - left)
            elif run_anchors:
                anchor_index, anchor_ns = run_anchors[0 if next_anchor == 0 else -1]
                time_ns = anchor_ns + (index - anchor_index) * period_ns
            else:
                time_ns = estimate_ns + (index - first) * period_ns
            if index == first and samples and time_ns / NS <= samples[-1][0]:
                shift_ns = samples[-1][0] * NS + period_ns - time_ns
                adjustments += 1
            samples.append([(time_ns + shift_ns) / NS, *(value * SCALE for value in raw[index])])

    errors = channel.errors.copy()
    if not raw:
        errors.append("No FIFO samples were read")
    if fallbacks:
        errors.append(f"{fallbacks} above-watermark drain(s) without a usable index anchor")
    if global_gaps:
        errors.append("GPIO request sequence is discontinuous")
    if adjustments:
        errors.append("Overlapping provisional epoch times adjusted to retain row order")
    if overlapped:
        errors.append(f"{overlapped} GPIO edge(s) overlapped a FIFO drain")
    if possible_overflows:
        errors.append(f"{possible_overflows} drain(s) could have overrun while in progress")
    if clipping:
        errors.append(f"{clipping} sample(s) at the configured acceleration limits")
    quality = {
        "gaps": gaps + fallbacks + adjustments + int(channel.failed and not any(b.error for b in channel.batches)),
        "overflows": overflows,
        "errors": errors,
        "timing_qualified": False,
        "axes_verified": False,
        "clipped_samples": clipping,
        "possible_overflows": possible_overflows,
        "gpio_sequence_gaps": global_gaps,
        "line_sequence_gaps": line_gaps,
        "overlapping_edges": overlapped,
        "rejected_anchor_spacing": rejected,
        "timeline_adjustments": adjustments,
        "max_service_interval_s": longest_service_ns / NS,
        "max_fifo_depth": max((batch.depth for batch in channel.batches), default=0),
        "anchors": anchor_records,
        "sample_epochs": [[first, end] for first, end, _, _ in runs],
        "anchor_estimated_rates_hz": run_rates,
        "watermark_edges": [[edge.timestamp_ns / NS, edge.line_seqno, edge.global_seqno] for edge in channel.edges],
        "fifo_drains": drains,
    }
    return {
        "id": sensor_id, "location_id": location_id, "position_mm": None,
        "orientation": IDENTITY, "orientation_verified": False, "axes_verified": False,
        "samples": samples, "raw_counts": raw, "quality": quality,
        "mux_channel": int(sensor_id[1:]) - 1, "int1_bcm": gpio,
        "register_readback": channel.registers,
    }


def _session(source, domain, duration_s, sensors, metadata, test_recipe, acquisition, rate_hz):
    acquisition = {**acquisition, "software_version": SOFTWARE_VERSION}
    return {
        "schema": SCHEMA, "session_id": str(uuid4()), "source": source,
        "time_domain": domain, "units": "m/s^2", "sample_rate_hz": rate_hz,
        "timing": {"qualified": False, "max_phase_error_deg": None, "qualification_id": None},
        "duration_s": duration_s, "sensors": sensors,
        "metadata": {**metadata, "acquisition": acquisition}, "test_recipe": test_recipe,
    }


def synthetic_session(duration_s, metadata, test_recipe, rate_hz=RATE_HZ):
    sensors = []
    for sensor_index, (sensor_id, location_id, _) in enumerate(SITES):
        samples = []
        for index in range(round(duration_s * rate_hz)):
            t = index / rate_hz
            a = 2 * pi * 50 * t + sensor_index * pi / 6
            samples.append([t, sin(a), 0.5 * cos(a), 0.25 * sin(2 * a) + 9.80665])
        sensors.append({
            "id": sensor_id, "location_id": location_id, "position_mm": None,
            "orientation": IDENTITY, "orientation_verified": True, "axes_verified": True,
            "samples": samples,
            "quality": {"gaps": 0, "overflows": 0, "errors": [], "timing_qualified": False,
                        "axes_verified": True, "clipped_samples": 0, "possible_overflows": 0},
        })
    return _session("synthetic", "synthetic_monotonic", duration_s, sensors, metadata, test_recipe,
                    {"generator": "50 Hz sinusoid with illustrative phase offsets"}, rate_hz)
