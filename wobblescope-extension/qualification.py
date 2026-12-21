"""Review capture integrity and uncorrected common-motion evidence."""

from hashlib import sha256
from itertools import combinations
import json
import math
import re

import numpy as np

import analysis


IDS = tuple(f"S{i:02d}" for i in range(1, 9))
COUNTS = ("gaps", "overflows", "possible_overflows", "clipped_samples")
TIMING_COUNTS = ("gpio_sequence_gaps", "line_sequence_gaps", "overlapping_edges",
                 "rejected_anchor_spacing", "timeline_adjustments")
ACQUISITION = ("software_version", "configured_range_g", "scale_m_s2_per_count", "watermark_samples")
MIN_COHERENCE = 0.95
MIN_SNR_DB = 10.0
MIN_SEGMENTS = 4
OVERLAP_NOTICE = re.compile(r"\d+ GPIO edge\(s\) overlapped a FIFO drain")


def _object(value):
    return value if isinstance(value, dict) else {}


def _input(session):
    value = _object(session)
    try:
        data = json.dumps(session, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        digest = sha256(data).hexdigest()
    except (ValueError, TypeError, RecursionError):
        digest = None
    return {key: value.get(key) for key in ("session_id", "source", "time_domain")} | {"sha256": digest}


def _acquisition(session):
    return _object(_object(session.get("metadata")).get("acquisition"))


def _counter(value):
    return value if type(value) is int and value >= 0 else None


def _nonnegative(value):
    try:
        return float(value) if type(value) in (int, float) and 0 <= value < math.inf else None
    except OverflowError:
        return None


def _time_rows(sensor):
    samples = sensor.get("samples", [])
    try:
        rows = np.asarray(samples, dtype=float)
        if (rows.ndim != 2 or rows.shape[1] != 4 or not 2 <= len(rows) <= 1_000_000
                or any(type(row[0]) not in (int, float) for row in samples)
                or not np.isfinite(rows).all() or np.any(np.diff(rows[:, 0]) <= 0)):
            return None
        return rows
    except (ValueError, TypeError, OverflowError, IndexError):
        return None


def _anchor_span(sensor, rows):
    anchors = _object(sensor.get("quality")).get("anchors")
    if not isinstance(anchors, list) or len(anchors) < 2 or rows is None:
        return None
    previous_index, previous_time = -1, -math.inf
    for entry in anchors:
        if not isinstance(entry, (list, tuple)) or len(entry) != 2:
            return None
        index, time = entry
        if (type(index) is not int or not previous_index < index < len(rows)
                or type(time) not in (int, float) or not previous_time < time < math.inf
                or abs(rows[index, 0] - time) > 1e-6):
            return None
        previous_index, previous_time = index, time
    return [anchors[0][1], anchors[-1][1]]


def _audit_channel(sensor):
    quality = _object(sensor.get("quality"))
    rows = _time_rows(sensor)
    anchor_span = _anchor_span(sensor, rows)
    counts = {key: _counter(quality.get(key)) for key in COUNTS + TIMING_COUNTS}
    errors = quality.get("errors") if isinstance(quality.get("errors"), list) else None
    missing = [key for key in COUNTS if counts[key] is None]
    if errors is None:
        missing.append("errors")
    # An ambiguous edge discarded by the collector is not itself sample loss.
    # Require measured anchors and keep gaps, clock discontinuities and actual
    # read errors as faults. Common-motion analysis uses the shared anchor span.
    overlap_is_notice = anchor_span is not None
    faults = [key for key, value in counts.items()
              if value and (key != "overlapping_edges" or not overlap_is_notice)]
    if any(not (overlap_is_notice and isinstance(error, str) and OVERLAP_NOTICE.fullmatch(error))
           for error in (errors or ())):
        faults.append("transport errors")
    issues = [f"Reported {name.replace('_', ' ')}" for name in faults]
    if overlap_is_notice and counts["overlapping_edges"]:
        issues.append("Discarded overlapping edges. Timing review uses the remaining FIFO anchors.")
    issues.extend(f"Missing {name.replace('_', ' ')} diagnostic" for name in missing)
    if rows is None:
        issues.append("Missing or invalid finite, strictly increasing XYZ time series")
    start, end, max_step, achieved_rate, jitter = None, None, None, None, None
    if rows is not None:
        start, end = float(rows[0, 0]), float(rows[-1, 0])
        steps = np.diff(rows[:, 0])
        median = float(np.median(steps))
        max_step = float(np.max(steps))
        achieved_rate = (len(rows) - 1) / (end - start)
        jitter = float(np.max(np.abs(steps - median)) / median)
        if jitter > 0.05:
            issues.append("Nonuniform sample timebase; inspect FIFO and timing before using PSD")
    anchors = quality.get("anchors")
    anchor_rates = None
    if anchor_span:
        indices, event_time = np.asarray(anchors, dtype=float).T
        rates = np.diff(indices) / np.diff(event_time)
        anchor_rates = [float(np.min(rates)), float(np.max(rates))]
    return {
        "sensor_id": sensor.get("id"), "location_id": sensor.get("location_id"),
        "mux_channel": sensor.get("mux_channel"), "int1_bcm": sensor.get("int1_bcm"),
        "register_readback": sensor.get("register_readback"), "orientation": sensor.get("orientation"),
        "sample_count": len(rows) if rows is not None else len(sensor["samples"]) if isinstance(sensor.get("samples"), list) else 0,
        "start_s": start, "end_s": end, "duration_s": None if start is None else end - start,
        "achieved_rate_hz": achieved_rate, "max_step_s": max_step,
        "max_step_deviation_percent": None if jitter is None else 100 * jitter,
        "max_fifo_depth": _counter(quality.get("max_fifo_depth")),
        "max_service_interval_s": _nonnegative(quality.get("max_service_interval_s")),
        "anchor_count": len(anchors) if isinstance(anchors, list) else None,
        "anchor_span_s": anchor_span, "anchor_rates_hz": quality.get("anchor_estimated_rates_hz"),
        "adjacent_anchor_rate_range_hz": anchor_rates,
        "axes_verified": quality.get("axes_verified") is True,
        "individual_psd_eligible": rows is not None and len(rows) >= 32 and not faults and jitter <= 0.05,
        "quality": {**counts, "errors": errors}, "issues": issues,
        "integrity_invalid": rows is None or bool(faults) or jitter > 0.05,
        "integrity_evidence_incomplete": bool(missing),
    }


def audit_session(session):
    value = _object(session)
    source = _input(session)
    acquisition = _acquisition(value)
    raw = value.get("sensors")
    sensors = [_object(sensor) for sensor in raw] if isinstance(raw, list) else []
    rows = [_audit_channel(sensor) for sensor in sensors]
    issues = []
    identifiers = [channel["sensor_id"] for channel in rows]
    if len(identifiers) != 8 or sorted(str(id_) for id_ in identifiers) != list(IDS):
        issues.append("Expected one record for every channel S01 through S08")
    if not source["sha256"] or value.get("schema", analysis.SCHEMA) != analysis.SCHEMA or value.get("units") != "m/s^2":
        issues.append("Expected finite Shake-n-Bake session JSON with acceleration in m/s^2")
    expected = {"pi": "pi_monotonic", "synthetic": "synthetic_monotonic"}.get(str(source["source"]))
    if not expected or source["time_domain"] != expected:
        issues.append("Capture source and common clock domain are missing or inconsistent")
    common_duration = None
    if rows and all(channel["start_s"] is not None for channel in rows):
        common_duration = min(channel["end_s"] for channel in rows) - max(channel["start_s"] for channel in rows)
        if common_duration <= 0:
            common_duration = None
            issues.append("The channels share no common recorded interval")
    invalid = bool(issues) or any(channel["integrity_invalid"] for channel in rows)
    if acquisition.get("gpio_error") or acquisition.get("request_gpio_sequence_gaps"):
        issues.append("The agent reports a GPIO event receiver fault")
        invalid = True
    if acquisition.get("cleanup_errors"):
        issues.append("The agent reports acquisition cleanup errors")
    if value.get("source") == "pi" and any(channel["anchor_span_s"] is None for channel in rows):
        issues.append("Some channels lack a usable recorded FIFO anchor span")
    if not source["session_id"]:
        issues.append("Capture ID is missing")
    incomplete = bool(issues) or any(channel["integrity_evidence_incomplete"] for channel in rows)
    return {"schema": "snb.qualification.audit.v1", "status": "invalid" if invalid else "incomplete" if incomplete else "recorded",
            "input": source, "units": value.get("units"), "nominal_rate_hz": value.get("sample_rate_hz"),
            "requested_duration_s": value.get("duration_s"), "common_duration_s": common_duration,
            "acquisition": {key: acquisition.get(key) for key in ACQUISITION}, "channels": rows, "issues": issues,
            "recorded_timing_qualified": _object(value.get("timing")).get("qualified") is True,
            "phase_qualified": False}


def _capture_signals(session, audit, axis):
    sensors = sorted(session["sensors"], key=lambda row: row["id"])
    signals = [analysis.arrays(sensor) for sensor in sensors]
    start = max(times[0] for times, _ in signals)
    end = min(times[-1] for times, _ in signals)
    anchors = [row["anchor_span_s"] for row in audit["channels"]]
    if session["source"] == "pi" and all(anchors):
        start = max(start, *(span[0] for span in anchors))
        end = min(end, *(span[1] for span in anchors))
    rate = min(1 / float(np.median(np.diff(times))) for times, _ in signals)
    digest = sha256()
    for _, values in signals:
        digest.update(values.astype("<f8", copy=False).tobytes())
    return start, end, rate, digest.hexdigest(), [(times, values[:, axis]) for times, values in signals]


def _welch(record, rate, n, frequencies):
    start, end, _, _, signals = record
    duration = n / rate
    count = math.floor((end - start) / duration + 1e-10)
    spectral = np.empty((len(IDS), count, len(frequencies)), dtype=complex)
    for channel, (times, values) in enumerate(signals):
        relative = times - start
        limits = np.searchsorted(relative, np.arange(count + 1) * duration)
        channel_period = float(np.median(np.diff(times)))
        for segment, (first, last) in enumerate(zip(limits, limits[1:])):
            t = relative[first:last] - segment * duration
            y = values[first:last]
            window = 0.5 - 0.5 * np.cos(2 * np.pi * t / duration)
            kernel = np.exp(-2j * np.pi * np.outer(frequencies, t))
            scale = np.sqrt(2 * channel_period / np.sum(window ** 2))
            spectral[channel, segment] = np.einsum("ft,t->f", kernel, (y - y.mean()) * window) * scale
    return spectral


def _wrap(degrees):
    return (degrees + 180) % 360 - 180


def _cross(left, right):
    powers = np.stack((np.abs(left) ** 2, np.abs(right) ** 2))
    means = powers.mean(axis=1)
    products = np.conj(left) * right
    cross = products.mean()
    if np.any(means <= 0) or not np.isfinite(means).all():
        return None
    coherence = min(1.0, float((abs(cross) / np.sqrt(means[0]) / np.sqrt(means[1])) ** 2))
    gain_db = float(10 * (np.log10(means[1]) - np.log10(means[0])))
    return coherence, float(np.degrees(np.angle(cross))), gain_db, means, powers, products


def _bin(fit, validation, idle, i, j, k, frequency):
    a = _cross(fit[i, :, k], fit[j, :, k])
    b = _cross(validation[i, :, k], validation[j, :, k])
    noise = (np.abs(idle[[i, j], :, k]) ** 2).mean(axis=1)
    result = {"frequency_hz": float(frequency), "informative": False, "minimum_snr_db": None,
              "fit_coherence": a[0] if a else None, "validation_coherence": b[0] if b else None,
              "validation_phase_deg": None, "phase_uncertainty_deg": None, "phase_bound_deg": None,
              "validation_gain_ratio": None, "gain_uncertainty_db": None}
    if a is None or b is None or np.any(noise <= 0) or not np.isfinite(noise).all():
        return result
    snr = float(10 * np.min(np.log10(np.minimum(a[3], b[3])) - np.log10(noise)))
    result["minimum_snr_db"] = snr
    if min(a[0], b[0]) < MIN_COHERENCE or snr < MIN_SNR_DB or np.any(b[4] <= 0):
        return result
    # Held-out segment spread plus change between the two records. No delay or
    # gain parameters are fit to the validation waveform.
    segment_phase = np.degrees(np.angle(b[5]))
    segment_gain = 10 * (np.log10(b[4][1]) - np.log10(b[4][0]))
    phase_uncertainty = float(max(np.max(np.abs(_wrap(segment_phase - b[1]))), abs(_wrap(a[1] - b[1]))))
    gain_uncertainty = float(max(np.max(np.abs(segment_gain - b[2])), abs(a[2] - b[2])))
    return {**result, "informative": True, "fit_phase_deg": a[1], "validation_phase_deg": b[1],
            "phase_uncertainty_deg": phase_uncertainty, "phase_bound_deg": abs(b[1]) + phase_uncertainty,
            "validation_gain_ratio": 10 ** (b[2] / 20), "gain_uncertainty_db": gain_uncertainty}


def _settings(session):
    sensors = sorted(session["sensors"], key=lambda sensor: sensor["id"])
    acquisition = _acquisition(session)
    return [session.get("sample_rate_hz"), *[acquisition.get(key) for key in ACQUISITION],
            [[sensor.get(key) for key in ("id", "location_id", "orientation", "register_readback", "mux_channel", "int1_bcm")]
             for sensor in sensors]]


def common_motion_report(fit_session, validation_session, idle_session, band=(35, 75), target_hz=50, axis=0):
    """Return common-fixture evidence only. Never assign timing qualification."""
    if type(axis) is not int or axis not in (0, 1, 2):
        raise ValueError("Select X, Y or Z for common-motion comparison")
    if (not isinstance(band, (list, tuple)) or len(band) != 2
            or any(_nonnegative(value) is None for value in (*band, target_hz))
            or not 0 < band[0] <= target_hz <= band[1] or band[0] == band[1]):
        raise ValueError("Supply an increasing positive band containing the target frequency")
    labels = ("fit", "validation", "idle")
    sessions = (fit_session, validation_session, idle_session)
    audits = [audit_session(session) for session in sessions]
    config_keys = ("sensor_id", "location_id", "mux_channel", "int1_bcm", "register_readback", "orientation")
    report = {"schema": "snb.qualification.common-motion.v1", "status": "invalid", "inputs": {
                  label: {**audit["input"], "acquisition": audit["acquisition"], "nominal_rate_hz": audit["nominal_rate_hz"],
                          "sensor_configuration": [{key: row[key] for key in config_keys} for row in audit["channels"]]}
                  for label, audit in zip(labels, audits)},
              "axis": axis, "band_hz": list(band), "target_hz": target_hz, "analyzed_target_hz": None,
              "maximum_target_phase_bound_deg": None, "informative_target_pairs": 0, "pairs": [], "issues": [],
              "phase_qualified": False, "installed_mount_thermal_verified": False, "delay_correction_applied": False,
              "screens": {"minimum_coherence": MIN_COHERENCE, "minimum_snr_db": MIN_SNR_DB},
              "uncertainty_method": "Observed held-out segment envelope and change from fit to validation",
              "uncertainty_scope": "Descriptive bounds for these records. Population confidence is unspecified.",
              "total_project_phase_objective_deg_at_50_hz": 5,
              "allocated_q4_phase_error_deg": None,
              "scope": "Common-fixture evidence. The total near-50 Hz objective also includes installed mounting and thermal effects."}
    issues = report["issues"]
    for label, audit in zip(labels, audits):
        if audit["status"] == "invalid":
            issues.append(f"{label} recording has invalid acquisition integrity; review its capture audit")
    identities = [audit["input"]["session_id"] for audit in audits]
    if any(not isinstance(identity, str) or not identity.strip() for identity in identities) or (
        len({str(identity) for identity in identities}) != 3
    ):
        issues.append("Use three distinct saved recordings for fit, held-out validation and idle")
    sources = {str(audit["input"]["source"]) for audit in audits}
    if len(sources) != 1:
        issues.append("All three records must use the same data source and clock domain")
    if issues:
        return report
    if any(_settings(session) != _settings(fit_session) for session in sessions[1:]):
        issues.append("Sensor mapping, orientations or acquisition settings differ across the recordings")
        return report
    try:
        for session in sessions:
            analysis.validate(session)
        records = [_capture_signals(session, audit, axis) for session, audit in zip(sessions, audits)]
    except (TypeError, ValueError, KeyError, AttributeError, OverflowError) as exc:
        issues.append(f"Recording analysis input is invalid: {exc}")
        return report
    if len({item[3] for item in records}) != 3:
        issues.append("A recording duplicates another acceleration stream under a different ID")
        return report

    report["status"] = "inconclusive"
    report["evidence_scope"] = "synthetic" if fit_session["source"] == "synthetic" else "common_fixture_candidate"
    if fit_session["source"] == "pi":
        if any(audit["status"] == "incomplete" for audit in audits):
            issues.append("At least one live record lacks reported integrity or FIFO anchor evidence")
        if any(not channel["axes_verified"] for audit in audits for channel in audit["channels"]):
            issues.append("Verify the common fixture axes independently")
    rate = min(record[2] for record in records)
    available = min(math.floor((end - start) * rate + 1e-8) for start, end, _, _, _ in records)
    if available < 64 * MIN_SEGMENTS or band[1] >= rate / 2:
        issues.append("The common intervals or sample rate cannot support the requested band and four distinct Welch segments")
        return report
    n = min(1024, 2 ** int(math.log2(available // MIN_SEGMENTS)))
    frequency = np.fft.rfftfreq(n, 1 / rate)
    bins = np.flatnonzero((frequency >= band[0]) & (frequency <= band[1]))
    if not len(bins):
        issues.append("No resolved Fourier bin lies inside the requested band")
        return report
    target_index = int(np.argmin(np.abs(frequency[bins] - target_hz)))
    evaluated_target = float(frequency[bins[target_index]])
    fit, validation, idle = [_welch(record, rate, n, frequency[bins]) for record in records]
    report.update(analyzed_target_hz=evaluated_target, processing={
        "sample_rate_hz": rate, "segment_samples": n, "frequency_resolution_hz": rate / n,
        "windows": "Disjoint Hann segments within each shared interval. Fourier sums at actual recorded timestamps on a common frequency grid.",
        "segment_counts": {key: block.shape[1] for key, block in zip(labels, (fit, validation, idle))},
    })
    for i, j in combinations(range(len(IDS)), 2):
        measurements = [_bin(fit, validation, idle, i, j, k, hz) for k, hz in enumerate(frequency[bins])]
        report["pairs"].append({"sensor_a": IDS[i], "sensor_b": IDS[j], "target": measurements[target_index],
                                "frequencies": measurements})
    phase_bounds = [pair["target"]["phase_bound_deg"] for pair in report["pairs"] if pair["target"]["informative"]]
    report["informative_target_pairs"] = len(phase_bounds)
    report["maximum_target_phase_bound_deg"] = max(phase_bounds, default=None)
    if len(phase_bounds) != 28:
        issues.append("At least one channel pair lacks usable coherence or signal above idle near the target")
    if not issues:
        report["status"] = "informative"
    return report
