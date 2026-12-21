"""Compare per-channel vibration spectra against observed same-state variability."""

from bisect import bisect_left, bisect_right
from datetime import datetime
from hashlib import sha256
import json
import math
import re

import numpy as np

import analysis


SCHEMA = "snb.session.comparison.v1"
MIN_REFERENCE_CAPTURES = 3
CONDITION_FIELDS = {
    "support": ("support", "support_feet"),
    "enclosure": ("enclosure", "panels_lid"),
    "temperature": ("temperature", "thermal"),
    "fan_policy": ("fan_policy", "fans"),
    "mounting": ("mounting", "mounts"),
    "harness": ("harness", "cable_routing"),
}
ACQUISITION_FIELDS = {
    "software_version": ("software_version", "acquisition_version", "version"),
    "configured_range_g": ("configured_range_g", "range_g"),
    "scale_m_s2_per_count": ("scale_m_s2_per_count",),
    "watermark_samples": ("watermark_samples", "fifo_watermark"),
}
SHA256 = re.compile(r"[a-fA-F0-9]{64}\Z")
MISSING_VALUES = {"", "unknown", "unreported", "not recorded", "unverified"}


def _dict(value):
    return value if isinstance(value, dict) else {}


def _present(value):
    if isinstance(value, str):
        return value.strip().lower() not in MISSING_VALUES
    return value is not None and value != [] and value != {}


def _first(source, keys):
    return next((source[key] for key in keys if key in source and _present(source[key])), None)


def _finite(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _issue(issues, severity, field, message, session=None, **evidence):
    issues.append({"severity": severity, "field": field, "message": message,
                   "session_id": _dict(session).get("session_id"), **evidence})


def _fingerprint(session):
    try:
        payload = json.dumps(session, sort_keys=True, separators=(",", ":"),
                             allow_nan=False, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError, OverflowError, RecursionError):
        return None
    return sha256(payload).hexdigest()


def _input(session):
    original = _dict(session)
    metadata = _dict(original.get("metadata"))
    acquisition = _dict(metadata.get("acquisition"))
    timestamp = _first(acquisition, ("started_utc", "captured_utc")) or _first(
        metadata, ("captured_utc", "started_utc", "recorded_at"))
    return {"session_id": original.get("session_id"), "sha256": _fingerprint(session),
            "captured_utc": timestamp, "source": original.get("source")}


def _utc(value):
    if not isinstance(value, str):
        return None
    try:
        time = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        return None
    return time if time.tzinfo is not None else None


def _recipe(session, metadata, conditions):
    recipe = _dict(session.get("test_recipe")) or _dict(metadata.get("test_recipe"))
    supplied_hash = _first(recipe, ("sha256", "command_sha256", "version_sha256", "script_sha256"))
    provided_hash = supplied_hash or _first(conditions, ("excitation_sha256", "command_sha256"))
    identity = _first(recipe, ("id", "macro", "type", "name"))
    if not isinstance(identity, str) or not isinstance(provided_hash, str) or not SHA256.fullmatch(provided_hash):
        return None, recipe
    version = {key: value for key, value in recipe.items()
               if key not in ("sha256", "command_sha256", "version_sha256", "script_sha256", "captured_utc")}
    return {**version, "command_sha256": provided_hash.lower()}, recipe


def _context(session):
    metadata = _dict(session.get("metadata"))
    conditions = _dict(metadata.get("conditions")) or _dict(metadata.get("operator_conditions"))
    acquisition = _dict(metadata.get("acquisition"))
    explicit_acquisition = _dict(metadata.get("acquisition_config"))
    acquisition = {**conditions, **explicit_acquisition, **acquisition}
    recipe, recipe_hint = _recipe(session, metadata, conditions)
    profile = _dict(metadata.get("printer_profile"))
    original_printer = _dict(metadata.get("printer_before"))
    printer_config = (_first(conditions, ("printer_config", "printer_configuration", "runtime_configuration"))
                      or _first(metadata, ("printer_config", "printer_configuration"))
                      or original_printer.get("configuration"))
    values = {
        "printer_id": None if metadata.get("legacy_profile_reconstruction") else (
            metadata.get("printer_id") or profile.get("id") or session.get("printer_id")),
        "printer_config": printer_config,
        "units": session.get("units"),
        "time_domain": session.get("time_domain"),
        "sample_rate_hz": session.get("sample_rate_hz"),
        "test_recipe": recipe,
    }
    for field, aliases in CONDITION_FIELDS.items():
        comment = _first(conditions, aliases)
        values[f"conditions.{field}"] = comment if _condition_present(comment) else None
    values.update({f"acquisition.{field}": _first(acquisition, aliases)
                   for field, aliases in ACQUISITION_FIELDS.items()})
    if not _finite(values["sample_rate_hz"]) or values["sample_rate_hz"] <= 0:
        values["sample_rate_hz"] = None
    for field in ("configured_range_g", "scale_m_s2_per_count", "watermark_samples"):
        field = "acquisition." + field
        if not _finite(values[field]) or values[field] <= 0:
            values[field] = None
    return values, recipe_hint, _dict(profile.get("layout")).get("coordinate_frame")


def _condition_present(value):
    if isinstance(value, dict):
        return bool(value) and all(_condition_present(item) for item in value.values())
    if isinstance(value, list):
        return bool(value) and all(_condition_present(item) for item in value)
    return _present(value)


def _integrity(sensor, observed=False):
    quality = _dict(sensor.get("quality"))
    present = {key: quality.get(key) for key in ("gaps", "overflows", "possible_overflows", "clipped_samples")}
    flags = [key for key, value in present.items() if value is not None and (type(value) is not int or value != 0)]
    errors = quality.get("errors")
    if observed and isinstance(errors, list):
        errors = [entry for entry in errors if not isinstance(entry,str)
                  or not re.fullmatch(r"\d+ GPIO edge\(s\) overlapped a FIFO drain", entry)]
    if errors not in (None, []):
        flags.append("errors")
    missing = [key for key, value in present.items() if value is None]
    if "errors" not in quality or quality["errors"] is None:
        missing.append("errors")
    return flags, missing


def _record_integrity(session):
    mesh = _dict(session.get("metadata"))
    orchestration = _dict(mesh.get("orchestration"))
    window = _dict(mesh.get("print_monitor"))
    if mesh.get("analysis_validation_error"):
        return "The archived recording failed its analytical validation"
    if orchestration and (orchestration.get("command_error") or orchestration.get("collection_complete") is False
                          or orchestration.get("full_excitation_coverage_verified") is not True):
        return "The recording lacks complete excitation coverage"
    if window and (window.get("valid_print_interval") is not True or window.get("collection_complete") is not True):
        return "The recording contains an incomplete or mixed-state print interval"
    return None


def _review(session, reference, label, issues, observed=False):
    if _input_identity_missing(session):
        _issue(issues, "missing", "session_id", f"{label} needs a stable recording ID", session)
    invalid_record = _record_integrity(session)
    if invalid_record:
        _issue(issues, "invalid", "recording_quality", f"{label}: {invalid_record}", session)
    metadata = _dict(session.get("metadata"))
    printer_id = metadata.get("printer_id")
    profile_id = _dict(metadata.get("printer_profile")).get("id")
    if printer_id and profile_id and printer_id != profile_id:
        _issue(issues, "invalid", "printer_id", f"{label} printer ID conflicts with the captured profile", session)
    values, recipe_hint, frame = _context(session)
    for field, value in values.items():
        if observed and field.startswith('conditions.'):
            continue
        if not _present(value):
            _issue(issues, "missing", field, f"{label} lacks {field.replace('_', ' ')}", session)
    sensors = {sensor["id"]: sensor for sensor in session["sensors"]}
    for sensor_id, sensor in sensors.items():
        flags, missing = _integrity(sensor, observed)
        if flags:
            _issue(issues, "invalid", f"{sensor_id}.quality", f"{label} {sensor_id} has {', '.join(flags)}", session)
        if missing:
            _issue(issues, "missing", f"{sensor_id}.quality", f"{label} {sensor_id} lacks {', '.join(missing)} diagnostics", session)
        if not _present(sensor.get("location_id")):
            _issue(issues, "missing", f"{sensor_id}.location_id", f"{label} {sensor_id} lacks a mapped location", session)
        if not _dict(sensor.get("quality")).get("axes_verified") or not _present(sensor.get("orientation")):
            _issue(issues, "missing", f"{sensor_id}.orientation", f"{label} {sensor_id} axes lack verification", session)
        source = sensor.get("coordinate_source")
        if sensor.get("position_mm") is None or not _present(source) or (
            session["source"] == "pi" and source == "cad_nominal"
        ):
            _issue(issues, "missing", f"{sensor_id}.position_mm", f"{label} {sensor_id} lacks installed coordinate evidence", session)
        if not _present(sensor.get("coordinate_frame") or frame):
            _issue(issues, "missing", f"{sensor_id}.coordinate_frame", f"{label} {sensor_id} lacks a coordinate frame", session)
    if reference is None:
        return sensors
    ref_values, ref_recipe_hint, ref_frame = _context(reference)
    ref_sensors = {sensor["id"]: sensor for sensor in reference["sensors"]}
    if session["source"] != reference["source"]:
        _issue(issues, "incompatible", "source", f"{label} mixes live and synthetic evidence", session)
    if sensors.keys() != ref_sensors.keys():
        _issue(issues, "incompatible", "sensor_ids", f"{label} sensor IDs differ from the baseline", session)
    for field, value in values.items():
        if _present(value) and _present(ref_values[field]) and value != ref_values[field]:
            severity = 'different' if observed and (
                field == 'printer_config' or field.startswith('conditions.')
                or field == 'test_recipe' and value.get('id')=='KLIPPER_SWEEP'
                and ref_values[field].get('id')=='KLIPPER_SWEEP'
            ) else 'incompatible'
            if severity=='different' and field=='test_recipe':
                relevant=('axis','start_hz','end_hz','hz_per_sec')
                if all(value.get(key)==ref_values[field].get(key) for key in relevant):
                    continue
            _issue(issues, severity, field, f"{label} {field.replace('_', ' ')} differs from the baseline",
                   session, baseline_value=ref_values[field], observed_value=value)
    if not values["test_recipe"] or not ref_values["test_recipe"]:
        recipe_ids = ("id", "macro", "type", "name")
        left, right = _first(ref_recipe_hint, recipe_ids), _first(recipe_hint, recipe_ids)
        if left and right and left != right:
            _issue(issues, "incompatible", "test_recipe", f"{label} recipe differs from the baseline", session)
    for sensor_id in sensors.keys() & ref_sensors.keys():
        left, right = ref_sensors[sensor_id], sensors[sensor_id]
        comparisons = {key: (left.get(key), right.get(key)) for key in (
            "location_id", "position_mm", "coordinate_source", "orientation", "register_readback",
        )}
        comparisons["coordinate_frame"] = (left.get("coordinate_frame") or ref_frame,
                                            right.get("coordinate_frame") or frame)
        for field, (old, new) in comparisons.items():
            if _present(old) and _present(new) and old != new:
                _issue(issues, "incompatible", f"{sensor_id}.{field}",
                       f"{label} {sensor_id} {field.replace('_', ' ')} differs from the baseline",
                       session, baseline_value=old, observed_value=new)
    return sensors


def _input_identity_missing(session):
    return not isinstance(session.get("session_id"), str) or not _present(session["session_id"])


def _validate(session, identity):
    if identity["sha256"] is None:
        raise ValueError("recording cannot be serialized as finite JSON")
    analysis.validate(session)
    for sensor in session["sensors"]:
        if any(type(row[0]) not in (int, float) for row in sensor["samples"]):
            raise ValueError(f"{sensor['id']} timestamps must be numbers in seconds")
    expected_domain = "pi_monotonic" if session["source"] == "pi" else "synthetic_monotonic"
    if session.get("time_domain") != expected_domain:
        raise ValueError("time domain conflicts with its data source")


def _metrics(session, sensors, axis, band, window, label, issues, observed=False):
    start = max(sensor["samples"][0][0] for sensor in sensors.values())
    finish = min(sensor["samples"][-1][0] for sensor in sensors.values())
    first, last = (start, finish) if window is None else (start + window[0], start + window[1])
    if last <= first or last > finish + 1e-9:
        _issue(issues, "invalid", "window", f"{label} lacks the requested shared time interval", session)
        return {}, None
    results = {}
    for sensor_id, sensor in sensors.items():
        if _integrity(sensor, observed)[0]:
            continue
        rows = sensor["samples"]
        lo = bisect_left(rows, first, key=lambda row: row[0])
        hi = bisect_right(rows, last + 1e-9, key=lambda row: row[0])
        try:
            if hi - lo < 32:
                raise ValueError("insufficient samples in the shared time interval")
            spectrum = analysis.spectrum({**sensor, "samples": rows[lo:hi]}, axis)
            results[sensor_id] = _band_metrics(spectrum, band)
        except (ValueError, IndexError, ArithmeticError) as exc:
            _issue(issues, "invalid", f"{sensor_id}.spectrum", f"{label} {sensor_id}: {exc}", session)
    return results, [first - start, last - start]


def _band_metrics(spectrum, band):
    if spectrum.get("warning"):
        raise ValueError(spectrum["warning"])
    frequency = np.asarray(spectrum["frequency_hz"], dtype=float)
    psd = np.asarray(spectrum["psd"], dtype=float)
    low, high = band
    if len(frequency) < 2 or low < frequency[0] or high > frequency[-1] or not np.isfinite(psd).all():
        raise ValueError("the available PSD does not cover the full comparison band")
    included = (frequency >= low) & (frequency <= high)
    if not included.any():
        raise ValueError("the band contains no resolved spectrum bins")
    band_frequency = frequency[included]
    band_psd = psd[included]
    peak_index = int(np.argmax(band_psd))
    peak_psd = float(band_psd[peak_index])
    if not peak_psd > 0:
        raise ValueError("no spectral peak is resolved in the selected band")
    knots = np.concatenate(([low], frequency[(frequency > low) & (frequency < high)], [high]))
    values = np.interp(knots, frequency, psd)
    power = float(np.sum(np.diff(knots) * (values[:-1] + values[1:]) / 2))
    return {"peak_hz": float(band_frequency[peak_index]), "peak_psd": peak_psd,
            "band_rms_m_s2": math.sqrt(max(0, power)), "achieved_rate_hz": float(spectrum["rate_hz"]),
            "frequency_resolution_hz": float(frequency[1] - frequency[0])}


def _sample_fingerprint(sensors):
    # Compare the acceleration sequence itself so changing an ID or shifting a
    # clock cannot turn a copied file into a repeat capture.
    digest = sha256()
    for sensor_id in sorted(sensors):
        rows = np.asarray(sensors[sensor_id]["samples"], dtype="<f8")[:, 1:]
        digest.update(sensor_id.encode("utf-8") + b"\0")
        digest.update(len(rows).to_bytes(8, "little"))
        digest.update(rows.tobytes())
    return digest.hexdigest()


def _reference_bounds(results, sensor_id):
    metrics = [entry[sensor_id] for entry in results]
    frequencies = [m["peak_hz"] for m in metrics]
    amplitudes = [m["band_rms_m_s2"] for m in metrics]
    return {"peak_hz_max_abs_difference": max(frequencies) - min(frequencies),
            "band_rms_m_s2_max_abs_difference": max(amplitudes) - min(amplitudes),
            "peak_hz_range": [min(frequencies), max(frequencies)],
            "band_rms_m_s2_range": [min(amplitudes), max(amplitudes)]}


def _exceeds(delta, limit):
    difference = abs(delta)
    return difference > limit and not math.isclose(difference, limit, rel_tol=1e-12, abs_tol=1e-12)


def compare_sessions(baseline, current, repeat_sessions=None, axis=0, band=(35, 75), window=None, observed=False):
    """Return a deterministic JSON report. A reference set includes the baseline."""
    if type(axis) is not int or axis not in (0, 1, 2):
        raise ValueError("Axis must be 0, 1 or 2")
    if type(observed) is not bool:
        raise ValueError("Observed comparison must be true or false")
    if (not isinstance(band, (list, tuple)) or len(band) != 2 or not all(_finite(v) for v in band)
            or not 1 <= band[0] < band[1] <= 150):
        raise ValueError("Select an increasing PSD comparison band within 1–150 Hz")
    if window is not None and (
        not isinstance(window, (list, tuple)) or len(window) != 2 or not all(_finite(v) for v in window)
        or not 0 <= window[0] < window[1]
    ):
        raise ValueError("Select an increasing comparison window in relative seconds")
    if repeat_sessions is not None and not isinstance(repeat_sessions, (list, tuple)):
        raise ValueError("Repeat sessions must be a list of saved captures")
    repeats = list(repeat_sessions or ())
    baseline_input, current_input = _input(baseline), _input(current)
    if observed:
        for entry, session in ((baseline_input, baseline), (current_input, current)):
            conditions = _dict(_dict(session.get('metadata')).get('conditions'))
            entry.update(intervention=conditions.get('intervention'), notes=conditions.get('notes'))
    repeat_inputs = [_input(session) for session in repeats]
    issues = []
    repeatability = {
        "method": "maximum absolute pairwise differences among selected same-state reference captures",
        "minimum_reference_captures": MIN_REFERENCE_CAPTURES, "reference_capture_count": 1 + len(repeats),
        "usable_reference_count": 0, "usable": False, "issues": [],
        "scope": "Observed variability in the selected reference captures. Physical independence and remount effects require separate evidence.",
    }
    report = {"schema": SCHEMA, "status": "diagnostic", "decision": None, "issues": issues, "channels": [],
              "inputs": {"baseline": baseline_input, "current": current_input, "repeats": repeat_inputs},
              "processing": {"axis": axis, "band_hz": list(band), "relative_window_s": None if window is None else list(window),
                             "window_origin": "first time common to all channels in each recording",
                             "spectral_estimator": "project Welch PSD (Hann window, 50% overlap)",
                             "peak_method": "maximum in-band PSD bin", "band_rms_method": "square root of integrated one-sided PSD",
                             "units": {"frequency": "Hz", "psd": "(m/s^2)^2/Hz", "band_rms": "m/s^2"}},
              "repeatability": repeatability, "spatial_validation": False}

    for label, session, identity in (("Baseline", baseline, baseline_input), ("Current", current, current_input)):
        try:
            _validate(session, identity)
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
            _issue(issues, "invalid", "session", f"{label}: {exc}", session)
    if issues:
        report["status"] = "invalid"
        return report

    if baseline["source"] != current["source"]:
        _issue(issues, "incompatible", "source", "Synthetic and physical recordings cannot be compared", current)
        report["status"] = "incompatible"
        return report

    baseline_sensors = _review(baseline, None, "Baseline", issues, observed)
    current_sensors = _review(current, baseline, "Current", issues, observed)
    baseline_fingerprint = _sample_fingerprint(baseline_sensors)
    current_fingerprint = _sample_fingerprint(current_sensors)
    duplicate_id = not _input_identity_missing(baseline) and baseline_input["session_id"] == current_input["session_id"]
    if duplicate_id or baseline_fingerprint == current_fingerprint:
        _issue(issues, "incompatible", "distinct_capture", "Baseline and current need distinct recordings", current)
    baseline_metrics, baseline_window = _metrics(baseline, baseline_sensors, axis, band, window, "Baseline", issues, observed)
    report["processing"]["baseline_relative_window_s"] = baseline_window

    repeat_issues = repeatability["issues"]
    references = [baseline_metrics]
    current_time = _utc(current_input["captured_utc"])
    baseline_time = _utc(baseline_input["captured_utc"])
    if not current_time:
        _issue(repeat_issues, "missing", "captured_utc", "Current capture time is required to establish the reference chronology", current)
    if not baseline_time:
        _issue(repeat_issues, "missing", "captured_utc", "Baseline capture time is required to establish the reference chronology", baseline)
    if current_time and baseline_time and baseline_time >= current_time:
        _issue(repeat_issues, "incompatible", "captured_utc", "Baseline must predate the current capture", baseline)
    if 1 + len(repeats) < MIN_REFERENCE_CAPTURES:
        _issue(repeat_issues, "missing", "repeatability", "Select at least three distinct reference captures, including the baseline")
    ids = {baseline_input["session_id"], current_input["session_id"]} if all(
        isinstance(entry["session_id"], str) for entry in (baseline_input, current_input)
    ) else set()
    used_samples = {baseline_fingerprint, current_fingerprint}
    usable_baseline = not any(issue["session_id"] == baseline_input["session_id"] for issue in issues + repeat_issues)
    repeatability["usable_reference_count"] = int(usable_baseline)
    for index, (session, identity) in enumerate(zip(repeats, repeat_inputs), 1):
        label = f"Repeat {index}"
        initial_errors = len(repeat_issues)
        try:
            _validate(session, identity)
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
            _issue(repeat_issues, "invalid", "session", f"{label}: {exc}", session)
            continue
        sensors = _review(session, baseline, label, repeat_issues)
        fingerprint = _sample_fingerprint(sensors)
        if not _input_identity_missing(session):
            if session["session_id"] in ids or fingerprint in used_samples:
                _issue(repeat_issues, "incompatible", "distinct_capture", f"{label} repeats existing recorded data", session)
            ids.add(session["session_id"])
        used_samples.add(fingerprint)
        capture_time = _utc(identity["captured_utc"])
        if not capture_time:
            _issue(repeat_issues, "missing", "captured_utc", f"{label} needs a capture time", session)
        elif current_time and capture_time >= current_time:
            _issue(repeat_issues, "incompatible", "captured_utc", f"{label} must predate the current capture", session)
        if len(repeat_issues) == initial_errors:
            values, used_window = _metrics(session, sensors, axis, band, window, label, repeat_issues)
            identity["relative_window_s"] = used_window
            if len(repeat_issues) == initial_errors:
                references.append(values)
                repeatability["usable_reference_count"] += 1

    # Complete the reference selection and limits before measuring current PSD.
    repeatability["usable"] = usable_baseline and not repeat_issues and len(references) >= MIN_REFERENCE_CAPTURES
    bounds = {sensor_id: _reference_bounds(references, sensor_id) for sensor_id in baseline_metrics} if repeatability["usable"] else {}
    current_metrics, current_window = _metrics(current, current_sensors, axis, band, window, "Current", issues, observed)
    report["processing"]["current_relative_window_s"] = current_window
    invalid = any(issue["severity"] == "invalid" for issue in issues)
    incompatible = any(issue["severity"] == "incompatible" for issue in issues)
    qualified = not issues and repeatability["usable"]
    report["status"] = "invalid" if invalid else "incompatible" if incompatible else "qualified" if qualified else "diagnostic"
    for sensor_id in sorted(baseline_sensors.keys() | current_sensors.keys()):
        old, new = baseline_metrics.get(sensor_id), current_metrics.get(sensor_id)
        comparable = old is not None and new is not None and not incompatible and (not observed or not invalid)
        delta = None
        if comparable:
            delta = {"peak_hz": new["peak_hz"] - old["peak_hz"],
                     "band_rms_m_s2": new["band_rms_m_s2"] - old["band_rms_m_s2"],
                     "band_rms_ratio": new["band_rms_m_s2"] / old["band_rms_m_s2"] if old["band_rms_m_s2"] else None}
        limits = bounds.get(sensor_id)
        decision = None
        if qualified and comparable and limits:
            exceeds = (_exceeds(delta["peak_hz"], limits["peak_hz_max_abs_difference"])
                       or _exceeds(delta["band_rms_m_s2"], limits["band_rms_m_s2_max_abs_difference"]))
            decision = "change_exceeds_repeatability" if exceeds else "within_observed_repeatability"
        mapping = baseline_sensors.get(sensor_id) or current_sensors[sensor_id]
        report["channels"].append({"sensor_id": sensor_id, "location_id": mapping.get("location_id"),
                                   "baseline": old, "current": new, "delta": delta,
                                   "repeatability": limits, "decision": decision})
        if observed:
            report['channels'][-1]['mux_channel'] = mapping.get('mux_channel')
    if qualified:
        report["decision"] = ("change_exceeds_repeatability" if any(
            row["decision"] == "change_exceeds_repeatability" for row in report["channels"]
        ) else "within_observed_repeatability")
    return report
