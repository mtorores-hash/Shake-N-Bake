"""Persist the printer identities and sensor layouts used by local recordings."""

from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
from urllib.parse import urlsplit
from uuid import uuid4
from fixed_mounts import K1_MAX_PRESET, k1_max_layout


SCHEMA = "snb.printer.profiles.v1"
DEFAULT_ID = "k1-max"
DEFAULT_MOONRAKER = "http://127.0.0.1:7125"
DEFAULT_PI = "http://127.0.0.1:8765"
MODEL_NAMES={'k1-max':'K1 Max','k1':'K1','k1c':'K1C','k1-se':'K1 SE','custom':'Other'}
CAD_LAYOUT = Path(__file__).resolve().parent / "web" / "k1-max-layout.json"
SITES = ("U-FL", "U-FR", "U-RR", "B-FL", "B-FR", "B-RR", "M-FL", "M-RR")
SENSOR_IDS = tuple(f"S{index:02}" for index in range(1, 9))
IDENTITY = [[1, 0, 0], [0, 1, 0], [0, 0, 1]]
PROCESS_LOCK = RLock()


class ProfileError(ValueError):
    pass


class ProfileConflict(ProfileError):
    pass


def _utc():
    return datetime.now(timezone.utc).isoformat()


def _text(value, label, limit=80):
    if (not isinstance(value, str) or not (value := value.strip()) or len(value) > limit
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ProfileError(f"{label} must be between 1 and {limit} characters")
    return value


def _url(value, label):
    value = _text(value, label, 2048)
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise ProfileError(f"{label} must be an HTTP(S) host URL") from exc
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment or parsed.path not in ("", "/")
            or port == 0 or "\\" in value or any(char.isspace() for char in value)):
        raise ProfileError(f"{label} must be an HTTP(S) host URL without credentials or a path")
    return f"{parsed.scheme}://{parsed.netloc}"


def _number(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _vector(value):
    return isinstance(value, list) and len(value) == 3 and all(_number(component) for component in value)


def _orientation(value, sensor_id):
    if not isinstance(value, list) or len(value) != 3 or not all(_vector(row) for row in value):
        raise ProfileError(f"{sensor_id} orientation must be a finite 3 × 3 matrix")
    for i, left in enumerate(value):
        for j, right in enumerate(value):
            dot = sum(a * b for a, b in zip(left, right))
            if not math.isclose(dot, float(i == j), abs_tol=1e-5):
                raise ProfileError(f"{sensor_id} orientation axes must be orthonormal")
    a, b, c = value
    determinant = (a[0] * (b[1] * c[2] - b[2] * c[1]) - a[1] * (b[0] * c[2] - b[2] * c[0])
                   + a[2] * (b[0] * c[1] - b[1] * c[0]))
    if not math.isclose(determinant, 1, abs_tol=1e-5):
        raise ProfileError(f"{sensor_id} orientation must preserve handedness")
    return deepcopy(value)


def _seed_layout(model):
    if model == "k1-max":
        layout = json.loads(CAD_LAYOUT.read_text(encoding="utf-8"))
    else:
        layout = {
            "id": "custom", "name": "Custom sensor layout", "coordinate_source": "unknown",
            "coordinate_frame": {"units": "mm", "axes": "X right, Y rear, Z up", "origin": None},
            "sensors": [{"id": sensor_id, "location_id": location, "position_mm": None,
                         "coordinate_source": "unknown"} for sensor_id, location in zip(SENSOR_IDS, SITES)],
        }
    for sensor in layout["sensors"]:
        sensor.update(orientation=deepcopy(IDENTITY), orientation_source="sensor_local")
    return layout


def _layout(update, base):
    if not isinstance(update, dict):
        raise ProfileError("Sensor layout must be an object")
    result = deepcopy(base)
    if "name" in update:
        result["name"] = _text(update["name"], "Layout name")
    if "coordinate_frame" in update:
        frame = update["coordinate_frame"]
        if not isinstance(frame, dict) or frame.get("units", "mm") != "mm":
            raise ProfileError("The coordinate frame must use millimeters")
        for field in ("axes", "origin", "source_transform"):
            if field in frame:
                result["coordinate_frame"][field] = (
                    None if frame[field] is None else _text(frame[field], f"Coordinate {field}", 160)
                )
    edits = update.get("sensors", [])
    if not isinstance(edits, list) or len(edits) > len(SENSOR_IDS):
        raise ProfileError("Layout must use up to eight matching sensor rows")
    by_id = {sensor["id"]: sensor for sensor in result["sensors"]}
    seen = set()
    for edit in edits:
        sensor_id = edit.get("id") if isinstance(edit, dict) else None
        if not isinstance(sensor_id, str) or sensor_id not in by_id or sensor_id in seen:
            raise ProfileError("Sensor IDs must be unique channels S01 through S08")
        seen.add(sensor_id)
        sensor = by_id[sensor_id]
        if "location_id" in edit:
            location = _text(edit["location_id"], f"{sensor_id} location ID")
            if location != sensor["location_id"] and sensor["coordinate_source"] == "cad_nominal":
                sensor["coordinate_source"] = "user_entered"
            sensor["location_id"] = location
        if "name" in edit:
            if edit["name"] in (None, ""):
                sensor.pop("name", None)
            else:
                sensor["name"] = _text(edit["name"], f"{sensor_id} name")
        if "position_mm" in edit:
            position = edit["position_mm"]
            if position is not None and not _vector(position):
                raise ProfileError(f"{sensor_id} needs three finite coordinates or an empty position")
            if position != sensor["position_mm"]:
                sensor["position_mm"] = deepcopy(position)
                sensor["coordinate_source"] = "unknown" if position is None else "user_entered"
        if "orientation" in edit:
            orientation = _orientation(edit["orientation"], sensor_id)
            if orientation != sensor["orientation"]:
                sensor.update(orientation=orientation, orientation_source="user_entered")
    if len({sensor["location_id"] for sensor in result["sensors"]}) != len(SENSOR_IDS):
        raise ProfileError("Each sensor location ID must be unique")
    sources = {sensor["coordinate_source"] for sensor in result["sensors"]}
    result["coordinate_source"] = sources.pop() if len(sources) == 1 else "mixed"
    return result


class Profiles:
    def __init__(self, store):
        self.store = Path(store)
        self.path = self.store / "printers.json"

    @contextmanager
    def _locked(self):
        with PROCESS_LOCK:
            self.store.mkdir(parents=True, exist_ok=True)
            with (self.store / "printers.lock").open("a+b") as handle:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    if os.name == "nt":
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _read(self):
        try:
            collection = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            now = _utc()
            records = [{"id": DEFAULT_ID, "name": "K1 Max", "model": "k1-max",
                        "moonraker_url": DEFAULT_MOONRAKER, "pi_url": DEFAULT_PI,
                        "layout": _seed_layout("k1-max"), "revision": 1,
                        "created_utc": now, "updated_utc": now}]
            self._write(records)
            return records
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise ProfileError("The stored printer profiles cannot be read") from exc
        if (not isinstance(collection, dict) or collection.get("schema") != SCHEMA
                or not isinstance(collection.get("printers"), list)
                or not all(isinstance(record, dict) and isinstance(record.get("id"), str)
                           for record in collection["printers"])):
            raise ProfileError("The stored printer profiles have an unsupported format")
        return collection["printers"]

    def _write(self, records):
        temporary = None
        try:
            with NamedTemporaryFile(mode="w", dir=self.store, prefix="printers-", suffix=".tmp",
                                    encoding="utf-8", delete=False) as file:
                temporary = Path(file.name)
                json.dump({"schema": SCHEMA, "printers": records}, file, indent=2, allow_nan=False)
                file.write("\n")
                file.flush()
                os.fsync(file.fileno())
            temporary.replace(self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def list(self):
        with self._locked():
            return self._read()

    def get(self, profile_id):
        with self._locked():
            existing = next((profile for profile in self._read() if profile["id"] == profile_id), None)
            if existing is None:
                raise ProfileError("Printer profile was not found")
            return existing

    def save(self, payload):
        if not isinstance(payload, dict):
            raise ProfileError("Printer profile must be an object")
        profile_id = payload.get("id")
        if profile_id is not None and not isinstance(profile_id, str):
            raise ProfileError("Invalid printer profile ID")
        with self._locked():
            records = self._read()
            index = next((i for i, record in enumerate(records) if record["id"] == profile_id), None)
            if profile_id and index is None:
                raise ProfileError("Printer profile was not found")
            prior = records[index] if index is not None else {}
            revision = payload.get("revision")
            if index is not None and "revision" in payload and (type(revision) is not int
                                                               or revision != prior["revision"]):
                raise ProfileConflict("Printer profile changed. Reload it before saving")
            if index is None and revision is not None and (type(revision) is not int or revision != 0):
                raise ProfileError("A new printer profile starts at revision 1")
            prior_model = prior.get("model")
            model = payload.get("model", prior_model or "custom")
            if model not in MODEL_NAMES:
                raise ProfileError("Select a supported printer model or Other")
            layout = prior["layout"] if prior_model == model else _seed_layout(model)
            if "layout_preset" in payload:
                if model != "k1-max" or payload["layout_preset"] != K1_MAX_PRESET:
                    raise ProfileError("This layout preset requires a K1 Max with the supplied R04 mounts")
                layout = k1_max_layout(_seed_layout(model))
            if "layout" in payload:
                layout = _layout(payload["layout"], layout)
            now = _utc()
            saved = {
                "id": prior["id"] if prior else str(uuid4()), "model": model,
                "name": _text(payload.get("name", prior.get("name")), "Printer name"),
                "moonraker_url": _url(payload.get("moonraker_url", prior.get("moonraker_url")), "Moonraker URL"),
                "pi_url": _url(payload.get("pi_url", prior.get("pi_url", DEFAULT_PI)), "Pi agent URL"),
                "layout": layout, "revision": prior.get("revision", 0) + 1,
                "created_utc": prior.get("created_utc", now), "updated_utc": now,
            }
            if index is None:
                records.append(saved)
            else:
                records[index] = saved
            self._write(records)
            return saved
