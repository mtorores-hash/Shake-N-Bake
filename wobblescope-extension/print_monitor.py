"""Passive print monitoring using bounded, individually archived capture windows."""

from concurrent.futures import ThreadPoolExecutor, TimeoutError
from copy import deepcopy
import csv
from datetime import datetime, timezone
import json
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile


ACTIVE_STATES = {"waiting", "recording", "paused", "stopping"}
ENDED_STATES = {"complete", "cancelled", "error"}
UNITS = {"acceleration": "m/s^2", "frequency": "Hz", "psd": "(m/s^2)^2/Hz"}
PEAK_COLUMNS = ("session_id", "window", "print_elapsed_s", "sensor", "location_id",
                "axis", "peak_hz", "peak_psd", "time_domain", "warning")


def _utc():
    return datetime.now(timezone.utc).isoformat()


def _json(path, value):
    path.write_text(json.dumps(value, allow_nan=False, indent=2), encoding="utf-8")


class PrintMonitor:
    def __init__(self, store, remote, printer_info, archive, create_bundle, recorder_factory=None,
                 *, poll_interval=0.75, spectrum=None, demo_session=None):
        self.store = Path(store)
        self.remote = remote
        self.printer_info = printer_info
        self.archive = archive
        self.create_bundle = create_bundle
        self.recorder_factory = recorder_factory
        self.poll_interval = poll_interval
        self.spectrum = spectrum
        self.demo_session = demo_session
        self.lock = Lock()
        self.stop_event = Event()
        self.job = {"state": "idle", "window_count": 0, "units": UNITS}

    def status(self):
        with self.lock:
            return deepcopy(self.job)

    def _update(self, **changes):
        with self.lock:
            if self.stop_event.is_set() and changes.get("state") in ACTIVE_STATES:
                changes.update(state="stopping", message="Stopping after the current window")
            self.job.update(changes)

    def start(self, payload):
        if not isinstance(payload, dict):
            raise ValueError("Expected a print monitor request")
        window_s = payload.get("window_s", 600)
        if type(window_s) not in (int, float) or window_s not in (15, 30, 60, 600):
            raise ValueError("Select a 15, 30 or 60 second window, or the 10-minute window")
        toolhead = payload.get("toolhead", False)
        demo = payload.get("demo", False)
        one_window = payload.get("one_window", False)
        long_print = window_s == 600 and not demo
        continue_on_incomplete = payload.get("continue_on_incomplete", long_print)
        if type(continue_on_incomplete) is not bool:
            raise ValueError("The incomplete-window policy must be true or false")
        if any(type(choice) is not bool for choice in (toolhead, demo, one_window)):
            raise ValueError("Toolhead, demo and recording mode choices must be true or false")
        printer_url = payload.get("printer_url")
        pi_url = payload.get("pi_url", "http://127.0.0.1:8765")
        if not demo and (not isinstance(pi_url, str) or not pi_url.strip()
                         or not isinstance(printer_url, str) or not printer_url.strip()):
            raise ValueError("Connect the printer and Pi agent to monitor printing")
        with self.lock:
            if self.job["state"] in ACTIVE_STATES:
                raise ValueError("A print monitor is already active")
            monitor_id = uuid4().hex
            self.stop_event = Event()
            self.job = {
                "state": "waiting", "monitor_id": monitor_id, "started_utc": _utc(),
                "window_s": 6 if demo else window_s, "window_count": 0, "latest_session_id": None,
                "filename": None, "windows": [], "events": [], "conditions": deepcopy(payload.get("conditions", {})),
                "message": "Preparing a synthetic demo" if demo else "Checking the acquisition agent",
                "units": UNITS, "bundle_id": None, "demo": demo,
                "toolhead_requested": toolhead and not demo, "continuous": False,
                "sample_rate_hz": None if demo else (400 if long_print else 200),
                "defer_gc": long_print,
                "continue_on_incomplete": continue_on_incomplete, "one_window": one_window,
            }
            profile=deepcopy(payload.get('printer_profile',{}))
            self.job.update(printer_id=profile.get('id','k1-max'),printer_name=profile.get('name','K1 Max'),printer_profile=profile)
            thread = Thread(target=self._run, args=(printer_url, pi_url, window_s, toolhead and not demo, demo),
                            name=f"print-monitor-{monitor_id[:8]}", daemon=True)
            thread.start()
            return deepcopy(self.job)

    def stop(self):
        with self.lock:
            if self.job["state"] in ACTIVE_STATES:
                self.stop_event.set()
                self.job.update(state="stopping", message="Stopping after the current window")
            return deepcopy(self.job)

    def _event(self, event, sample=None):
        with self.lock:
            self.job["events"].append({"utc": _utc(), "event": event, "print": sample})

    def _printer_sample(self, url, demo):
        if demo:
            progress = self.status()["window_count"]
            return {"state": "printing", "filename": "Synthetic print demo", "print_elapsed_s": 8 * progress}
        response = self.printer_info(url)
        info = response.get("info", {})
        job = response.get("print_stats", {})
        toolhead = response.get("toolhead", {})
        virtual_sd = response.get("virtual_sdcard", {})
        if info.get("state") != "ready":
            raise ValueError(f"Printer reported {info.get('state', 'unknown')} during monitoring")
        state = job.get("state")
        if state not in {"standby", "printing", "paused", *ENDED_STATES}:
            raise ValueError("Printer print state is unavailable")
        filename = job.get("filename") or None
        if state in ("printing", "paused") and not filename:
            raise ValueError("An active print filename is unavailable")
        return {
            "state": state, "filename": filename, "print_elapsed_s": job.get("print_duration"),
            "job_elapsed_s": job.get("total_duration"), "filament_used_mm": job.get("filament_used"),
            "layer": job.get("info"), "position_mm": toolhead.get("position"),
            "file_position_bytes": virtual_sd.get("file_position"), "progress": virtual_sd.get("progress"),
            "toolhead_print_time": toolhead.get("print_time"),
            "accelerometers": [name for name in response.get("configuration", {})
                               if name == "adxl345" or name.startswith("adxl345 ")],
        }

    def _agent(self, url, window_s, demo):
        result = self.remote(url, "/status")
        expected = "synthetic" if demo else "pi"
        if result.get("service") != "shake-n-bake-pi" or result.get("source") != expected:
            raise ValueError(f"This monitor needs a {expected} acquisition agent")
        if result.get("state") != "idle":
            raise ValueError("The acquisition agent is busy")
        if result.get("max_duration_s", 0) < window_s:
            raise ValueError("The monitoring window exceeds the Pi agent duration limit")
        if window_s == 600 and (400 not in result.get("supported_sample_rates_hz", []) or not result.get("boundary_gc")):
            raise ValueError("The Pi agent must support 400 Hz capture with garbage collection between windows")
        if result.get("capture_storage_ready") is False:
            raise ValueError("The Pi capture drive is unavailable")
        if window_s != 600 and 200 not in result.get("supported_sample_rates_hz", [result.get("sample_rate_hz", 200)]):
            raise ValueError("The Pi agent does not support 200 Hz capture")
        return result

    def _transition(self, sample, filename, previous):
        if filename and sample["filename"] not in (None, filename):
            return "print_changed"
        if filename and sample["state"] in ENDED_STATES | {"standby"}:
            return "print_" + sample["state"]
        old, new = previous.get("print_elapsed_s"), sample.get("print_elapsed_s")
        if filename and type(old) in (int, float) and type(new) in (int, float) and new < old - 1:
            return "print_changed"
        if sample["state"] == "paused":
            return "print_paused"
        return None

    def _run(self, printer_url, pi_url, window_s, toolhead, demo):
        monitor_id = self.status()["monitor_id"]
        folder = self.store / (monitor_id + ".monitor")
        filename = None
        previous = {}
        last_window = None
        reason = "stopped"
        error = None
        try:
            folder.mkdir(parents=True, exist_ok=False)
            self._checkpoint(folder, self.status())
            agent = {}
            if not demo:
                agent = self._agent(pi_url, window_s, demo)
            while not self.stop_event.is_set():
                sample = self._printer_sample(printer_url, demo)
                transition = self._transition(sample, filename, previous)
                if transition and transition != "print_paused":
                    reason = transition
                    self._event(reason, sample)
                    break
                if sample["state"] in ("printing", "paused") and filename is None:
                    filename = sample["filename"]
                    self._update(filename=filename)
                if sample["state"] != previous.get("state"):
                    self._event(sample["state"], sample)
                previous = sample
                if sample["state"] != "printing":
                    state = "paused" if sample["state"] == "paused" else "waiting"
                    message = "Print paused. Monitoring will resume with printing" if state == "paused" else "Waiting for a print to begin"
                    self._update(state=state, message=message)
                    self.stop_event.wait(self.poll_interval)
                    continue
                window, sample, transition = self._record_window(
                    folder, printer_url, pi_url, window_s, filename, sample, last_window, toolhead, demo,
                    request_rate=bool(agent.get("supported_sample_rates_hz")),
                )
                previous = sample
                if window is not None:
                    last_window = window
                    with self.lock:
                        self.job["windows"].append(window)
                        self.job.update(window_count=len(self.job["windows"]), latest_session_id=window["session_id"])
                    self._checkpoint(folder, self.status())
                    if not window["collection_complete"] and not self.status()["continue_on_incomplete"]:
                        reason = "incomplete_window"
                        error = "A recording window is incomplete. Available raw data and diagnostics were retained"
                        break
                if transition and transition != "print_paused":
                    reason = transition
                    self._event(reason, sample)
                    break
                if transition == "print_paused":
                    self._event(transition, sample)
                if window is not None and self.status()["one_window"]:
                    reason = "recording_window_complete"
                    break
                if demo and window is not None and window["window"] == 3:
                    reason = "demo_complete"
                    break
        except Exception as exc:
            reason, error = "monitor_error", str(exc)
        if reason == "print_error":
            error = "The printer reported a print error"
        self._event(reason)
        windows = self.status()["windows"]
        count = sum(window["valid_print_interval"] and window["collection_complete"] for window in windows)
        message = error or f"Saved {len(windows)} recording window(s), including {count} printing-only window(s)"
        if error is None and not windows:
            message = "Monitoring ended before any recording windows were saved"
        final = {"state": "error" if error else "complete", "message": message, "reason": reason,
                 "ended_utc": _utc(), "printing_window_count": count, "error": error}
        try:
            self._finish(folder, {**self.status(), **final})
            final["bundle_id"] = monitor_id
        except Exception as exc:
            final.update(state="error", message=f"Monitoring stopped. Summary ZIP could not be saved: {exc}")
        self._update(**final)


    def _record_window(self, folder, printer_url, pi_url, window_s, filename, before, last_window, toolhead, demo,
                       *, request_rate):
        context = self.status()
        monitor_id = context["monitor_id"]
        window_index = context["window_count"] + 1
        capture_id = uuid4().hex
        filename_prefix = f"window-{window_index:04d}-{capture_id[:8]}"
        capture_path = folder / (filename_prefix + "-toolhead.csv")
        recorder, toolhead_result = None, None
        self._update(state="recording", message=f"Recording print window {window_index}")
        if toolhead:
            sensors = before["accelerometers"]
            if not self.recorder_factory or len(sensors) != 1:
                toolhead_result = {"failure": "The monitor requires one discoverable toolhead ADXL345 when toolhead capture is selected"}
            else:
                recorder = self.recorder_factory(printer_url, capture_path, sensors[0])
                try:
                    recorder.start()
                except Exception as exc:
                    toolhead_result = {"failure": str(exc)}
        last_sample = before
        transitions = []
        telemetry_error = None
        session = None
        try:
            last_sample = self._printer_sample(printer_url, demo)
            pre_transition = self._transition(last_sample, filename, before)
            if pre_transition or self.stop_event.is_set():
                return None, last_sample, pre_transition
            before = last_sample
            began, requested = _utc(), monotonic()
            payload = {"duration_s": window_s, "capture_id": capture_id, "test_recipe": {"id": "print_monitor"},
                       "metadata": {"monitor_id": monitor_id, "window": window_index, "conditions": context["conditions"]}}
            if request_rate:
                payload["sample_rate_hz"] = context["sample_rate_hz"]
            if context["defer_gc"]:
                payload["defer_gc"] = True
            if demo:
                if self.demo_session is None:
                    from analysis import demo as demo_session
                else:
                    demo_session = self.demo_session
                session = demo_session()
                session["session_id"] = f"synthetic-monitor-{capture_id}"
            else:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(self.remote, pi_url, "/capture", payload, window_s + 30)
                    while True:
                        try:
                            session = future.result(timeout=self.poll_interval)
                            break
                        except TimeoutError:
                            if future.done():
                                session = future.result()
                                break
                        if telemetry_error:
                            continue
                        try:
                            sample = self._printer_sample(printer_url, demo)
                            transition = self._transition(sample, filename, last_sample)
                            if transition and (not transitions or transition != transitions[-1]):
                                transitions.append(transition)
                                self._event(transition, sample)
                            last_sample = sample
                        except Exception as exc:
                            telemetry_error = str(exc)
            ended, returned = _utc(), monotonic()
            try:
                sample = self._printer_sample(printer_url, demo)
                transition = self._transition(sample, filename, last_sample)
                if transition and (not transitions or transition != transitions[-1]):
                    transitions.append(transition)
                last_sample = sample
            except Exception as exc:
                telemetry_error = str(exc)
        finally:
            if recorder:
                try:
                    observed = recorder.finish()
                    toolhead_result = {**observed, **(toolhead_result or {})}
                except Exception as exc:
                    toolhead_result = {"failure": str(exc)}
            if session is None and toolhead_result is not None:
                _json(folder / (filename_prefix + "-toolhead-diagnostics.json"), toolhead_result)

        expected = "synthetic" if demo else "pi"
        domain = "synthetic_monotonic" if demo else "pi_monotonic"
        if (not isinstance(session, dict) or session.get("source") != expected or session.get("time_domain") != domain
                or not isinstance(session.get("metadata"), dict) or not isinstance(session.get("sensors"), list)
                or not all(isinstance(sensor, dict) for sensor in session["sensors"])):
            _json(folder / (filename_prefix + "-unrecognized-response.json"), session)
            if toolhead_result is not None:
                _json(folder / (filename_prefix + "-toolhead-diagnostics.json"), toolhead_result)
            raise ValueError("An unexpected acquisition response was saved. No print-only interval was inferred")
        acquisition = session["metadata"].get("acquisition", {})
        if not isinstance(acquisition, dict):
            acquisition = {}
        pi_window = acquisition.get("requested_window_s") if not demo else None
        if (not isinstance(pi_window, list) or len(pi_window) != 2
                or not all(type(value) in (int, float) for value in pi_window) or pi_window[1] <= pi_window[0]):
            pi_window = None
        gap_before = None
        gap_clock = None
        if last_window:
            last_pi_window = last_window.get("pi_requested_window_s")
            if demo:
                gap_before, gap_clock = 2, "synthetic_schedule"
            elif pi_window and last_pi_window and pi_window[0] >= last_pi_window[1]:
                gap_before, gap_clock = pi_window[0] - last_pi_window[1], "pi_monotonic"
            else:
                gap_before = max(0, requested - last_window["request_end_local_monotonic_s"])
                gap_clock = "local_request_intervals"
        incomplete = _collection_issues(session, toolhead_result, toolhead, telemetry_error)
        boundary_gc = acquisition.get("boundary_gc_monotonic_s")
        if context["defer_gc"]:
            if session.get("sample_rate_hz") != context["sample_rate_hz"]:
                incomplete.append("The Pi did not record at the requested sample rate")
            if (not pi_window or not isinstance(boundary_gc, list) or len(boundary_gc) != 2
                    or not all(type(value) in (int, float) for value in boundary_gc)
                    or not pi_window[1] <= boundary_gc[0] <= boundary_gc[1]):
                incomplete.append("The Pi did not verify garbage collection after acquisition")
                boundary_gc = None
        prior_gc = last_window.get("boundary_gc_monotonic_s") if last_window else None
        window = {
            "window": window_index,
            "started_utc": acquisition.get("window_started_utc", began),
            "ended_utc": acquisition.get("window_ended_utc", ended),
            "sample_rate_hz": session.get("sample_rate_hz"),
            "print_elapsed_s": before.get("print_elapsed_s"), "gap_before_s": gap_before,
            "gap_time_basis": gap_clock, "pi_requested_window_s": pi_window,
            "boundary_gc_monotonic_s": boundary_gc,
            "gap_before_gc_s": prior_gc[1] - prior_gc[0] if prior_gc and gap_clock == "pi_monotonic" else None,
            "request_end_local_monotonic_s": returned, "print_before": before, "print_after": last_sample,
            "valid_print_interval": not transitions and not telemetry_error,
            "collection_complete": not incomplete, "transitions": transitions, "quality_issues": incomplete,
            "toolhead": toolhead_result, "clocks_aligned": False,
        }
        session["metadata"]["print_monitor"] = {"monitor_id": monitor_id, **window}
        session['metadata'].update(printer_id=context['printer_id'],printer_profile=context['printer_profile'])
        session_id = self.archive(session)
        window["session_id"] = session_id
        if session["metadata"].get("analysis_validation_error"):
            incomplete.append(session["metadata"]["analysis_validation_error"])
            window["collection_complete"] = False
            session["metadata"]["print_monitor"]["collection_complete"] = False
        try:
            self._save_spectra(folder, session, window, capture_path)
        except Exception as exc:
            window["spectra_error"] = str(exc)
            window["collection_complete"] = False
            session["metadata"]["print_monitor"].update(collection_complete=False, spectra_error=str(exc))
        try:
            self.create_bundle(self.store, session_id, session, capture_path if capture_path.exists() else None)
        except Exception as exc:
            window["export_error"] = str(exc)
            window["collection_complete"] = False
        return window, last_sample, next((event for event in transitions if event != "print_paused"),
                                         "print_paused" if last_sample["state"] == "paused" else None)

    def _save_spectra(self, folder, session, window, toolhead_path):
        if not window["valid_print_interval"]:
            return
        if self.spectrum is None:
            from analysis import spectrum
        else:
            spectrum = self.spectrum
        manifest = {"window": window["window"], "session_id": window["session_id"],
                    "print_elapsed_s": window["print_elapsed_s"], "units": UNITS, "spectra": []}
        inputs = [(sensor, session["time_domain"]) for sensor in session["sensors"]]
        if toolhead_path.exists() and not _toolhead_issues(window["toolhead"]):
            with toolhead_path.open(newline="", encoding="utf-8") as file:
                rows = csv.reader(file)
                next(rows)
                samples = [[float(t), float(x) / 1000, float(y) / 1000, float(z) / 1000] for t, x, y, z in rows]
            inputs.append(({"id": "toolhead", "location_id": "toolhead", "samples": samples}, "klipper_print_time"))
        for sensor, time_domain in inputs:
            for index, axis in enumerate("XYZ"):
                entry = {"sensor": sensor["id"], "location_id": sensor.get("location_id"), "axis": axis,
                         "axis_frame": ("configured" if sensor.get("quality", {}).get("axes_verified")
                                        else "sensor_local"), "time_domain": time_domain}
                issue = _sensor_issue(sensor)
                if issue:
                    entry["warning"] = issue
                else:
                    try:
                        entry.update(spectrum(sensor, index))
                    except (ValueError, IndexError, ArithmeticError) as exc:
                        entry["warning"] = str(exc)
                if entry.get("psd"):
                    entry["peak_psd"] = max(entry["psd"])
                manifest["spectra"].append(entry)
        with (folder / "window-psd.jsonl").open("a", encoding="utf-8") as file:
            file.write(json.dumps(manifest, allow_nan=False, separators=(",", ":")) + "\n")
        peak_path = folder / "psd-peaks.csv"
        new = not peak_path.exists()
        with peak_path.open("a", newline="", encoding="utf-8") as file:
            writer = csv.DictWriter(file, fieldnames=PEAK_COLUMNS, extrasaction="ignore")
            if new:
                writer.writeheader()
            for entry in manifest["spectra"]:
                writer.writerow({**manifest, **entry})

    def _checkpoint(self, folder, summary):
        staging = folder / "monitor-summary.tmp"
        _json(staging, summary)
        staging.replace(folder / "monitor-summary.json")

    def _finish(self, folder, summary):
        monitor_id = summary["monitor_id"]
        summary["bundle_id"] = monitor_id
        self._checkpoint(folder, summary)
        temporary = self.store / (monitor_id + ".building")
        target = self.store / (monitor_id + ".zip")
        try:
            with ZipFile(temporary, "w", ZIP_DEFLATED) as bundle:
                for file in sorted(folder.iterdir()):
                    bundle.write(file, file.name)
                for window in summary["windows"]:
                    session_id = window["session_id"]
                    archive = self.store / (session_id + ".zip")
                    raw = self.store / (session_id + ".json")
                    if archive.exists():
                        bundle.write(archive, "recordings/" + archive.name, compress_type=ZIP_STORED)
                    elif raw.exists():
                        bundle.write(raw, "recordings/" + raw.name)
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)


def _sensor_issue(sensor):
    quality = sensor.get("quality", {})
    samples = sensor.get("samples")
    if not isinstance(samples, list) or len(samples) < 32:
        return "Too few samples for PSD"
    if not isinstance(quality, dict):
        return "Invalid acquisition diagnostics"
    # An edge during a drain cannot anchor a timestamp. The collector separately
    # flags missing sample continuity or missing anchors when they affect the data.
    overlap = quality.get("overlapping_edges", 0)
    overlap_notice = f"{overlap} GPIO edge(s) overlapped a FIFO drain" if overlap else None
    errors = quality.get("errors", [])
    if (not isinstance(errors, list) or any(error != overlap_notice for error in errors) or
        any(quality.get(key) for key in ("gaps", "overflows", "possible_overflows", "clipped_samples",
                                         "gpio_sequence_gaps", "line_sequence_gaps"))):
        return "Acquisition recorded gaps, overflows, clipping or errors"
    return None


def _toolhead_issues(result):
    return not result or result.get("failure") or any(result.get(key) for key in ("errors", "overflows")) or result.get("sample_count", 0) < 32


def _collection_issues(session, toolhead_result, toolhead, telemetry_error):
    issues = [f"Printer telemetry: {telemetry_error}"] if telemetry_error else []
    if len(session["sensors"]) != 8:
        issues.append("The Pi did not return eight sensor records")
    for sensor in session["sensors"]:
        issue = _sensor_issue(sensor)
        if issue:
            issues.append(f"{sensor.get('id', 'Pi sensor')}: {issue}")
    if toolhead and _toolhead_issues(toolhead_result):
        failure = (toolhead_result or {}).get("failure") or "missing samples, errors or overflows"
        issues.append(f"Toolhead stream: {failure}")
    return issues
