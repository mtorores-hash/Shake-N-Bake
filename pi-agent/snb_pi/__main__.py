"""Local HTTP service for live or synthetic Shake-n-Bake acquisition."""

from argparse import ArgumentParser
import gzip
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.util import find_spec
import json
import math
import os
from pathlib import Path
import shutil
import signal
import sys
from tempfile import NamedTemporaryFile
from threading import Event, Lock
from time import monotonic
from urllib.parse import quote, unquote, urlsplit
from uuid import uuid4

from .acquisition import (AcquisitionUnavailable, CaptureCancelled, LIVE_DEFAULT_RATE_HZ, RATE_CODES, RATE_HZ, SCHEMA,
                          SITES, collect, synthetic_session)
from .hardware import binding_issue, open_pi_transport


class Busy(RuntimeError):
    pass


class CaptureStorageError(RuntimeError):
    pass


JSON_OPTIONS = {"separators": (",", ":"), "allow_nan": False}


def _capture_id(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 128:
        raise ValueError("capture_id must be a nonempty string of at most 128 characters")
    value.encode("utf-8")
    return value


def _sync_directory(path):
    if os.name != "posix":
        return
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _atomic_write(path, write):
    temp = None
    try:
        with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, prefix=".capture-",
                                suffix=".tmp", delete=False) as file:
            temp = Path(file.name)
            if path.suffix != ".gz":
                write(file)
                file.flush()
                os.fsync(file.fileno())
        if path.suffix == ".gz":
            with gzip.open(temp, "wt", encoding="utf-8", compresslevel=1) as compressed:
                write(compressed)
            with temp.open("r+b") as committed:
                os.fsync(committed.fileno())
        temp.replace(path)
        _sync_directory(path.parent)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def _write_capture(file, session):
    # Keep the accelerated encoder and buffer just one sensor at a time.
    file.write("{")
    for index, (key, value) in enumerate(session.items()):
        if index:
            file.write(",")
        file.write(json.dumps(key) + ":")
        if key == "sensors":
            file.write("[")
            for sensor_index, sensor in enumerate(value):
                if sensor_index:
                    file.write(",")
                file.write(json.dumps(sensor, **JSON_OPTIONS))
            file.write("]")
        else:
            file.write(json.dumps(value, **JSON_OPTIONS))
    file.write("}")


class CaptureStore:
    def __init__(self, directory, *, compressed=False):
        self.directory = Path(directory).resolve()
        self.data_suffix = ".json.gz" if compressed else ".json"
        self.directory.mkdir(parents=True, exist_ok=True)

    def paths(self, capture_id):
        digest = sha256(capture_id.encode("utf-8")).hexdigest()
        return self.directory / (digest + ".request.json"), self.directory / (digest + self.data_suffix)

    def request(self, capture_id):
        path, _ = self.paths(capture_id)
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (UnicodeError, ValueError) as exc:
            raise CaptureStorageError("The original capture request record cannot be read") from exc
        if (not isinstance(value, dict) or value.get("capture_id") != capture_id
                or not isinstance(value.get("request_sha256"), str)):
            raise CaptureStorageError("The original capture request record is invalid")
        return value

    def claim(self, capture_id, request_sha256):
        path, _ = self.paths(capture_id)
        record = {"capture_id": capture_id, "request_sha256": request_sha256, "state": "accepted"}
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError as exc:
            raise Busy("This capture_id was already accepted") from exc
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                json.dump(record, file, **JSON_OPTIONS)
                file.flush()
                os.fsync(file.fileno())
            _sync_directory(self.directory)
        except OSError as exc:
            raise CaptureStorageError(f"Could not save the capture request on the agent: {exc}") from exc

    def finish(self, capture_id, session):
        _, path = self.paths(capture_id)
        try:
            _atomic_write(path, lambda file: _write_capture(file, session))
        except (OSError, ValueError) as exc:
            raise CaptureStorageError(f"Could not save the completed capture on the agent: {exc}") from exc
        return path

    def fail(self, capture_id, request_sha256, error):
        path, _ = self.paths(capture_id)
        record = {"capture_id": capture_id, "request_sha256": request_sha256, "state": "failed",
                  "error": str(error)[:512] or type(error).__name__}
        try:
            _atomic_write(path, lambda file: json.dump(record, file, **JSON_OPTIONS))
        except OSError:
            # The original accepted marker still prevents an accidental repeat.
            pass


def _finite(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _numeric_row(value, length):
    return isinstance(value, list) and len(value) == length and all(_finite(v) for v in value)


def validate_session(session):
    if not isinstance(session, dict) or session.get("schema") != SCHEMA:
        raise ValueError(f"Expected a {SCHEMA} session object")
    source = session.get("source")
    if source not in ("pi", "synthetic"):
        raise ValueError("Expected pi or synthetic source")
    expected_domain = "pi_monotonic" if source == "pi" else "synthetic_monotonic"
    if session.get("time_domain") != expected_domain or session.get("units") != "m/s^2":
        raise ValueError("Invalid time domain or acceleration units")
    session_id = session.get("session_id")
    rate = session.get("sample_rate_hz")
    if not isinstance(session_id, str) or not session_id.strip() or not _finite(rate) or rate <= 0:
        raise ValueError("Expected a session ID and a positive sample rate")
    timing = session.get("timing")
    if not isinstance(timing, dict) or type(timing.get("qualified")) is not bool:
        raise ValueError("Missing timing qualification state")
    phase = timing.get("max_phase_error_deg")
    qualification_id = timing.get("qualification_id")
    if timing["qualified"] and (not _finite(phase) or phase < 0
                                or not isinstance(qualification_id, str) or not qualification_id.strip()):
        raise ValueError("Qualified timing requires a phase error and a qualification ID")
    sensors = session.get("sensors")
    if not isinstance(sensors, list) or len(sensors) != len(SITES):
        raise ValueError("Expected all eight Shake-n-Bake channels")
    names = {sensor_id: location for sensor_id, location, _ in SITES}
    seen = set()
    for sensor in sensors:
        if not isinstance(sensor, dict):
            raise ValueError("Channels must be objects")
        sensor_id = sensor.get("id")
        if (not isinstance(sensor_id, str) or sensor_id not in names or sensor_id in seen
                or sensor.get("location_id") != names[sensor_id]):
            raise ValueError("Invalid or duplicated channel ID or site mapping")
        seen.add(sensor_id)
        position = sensor.get("position_mm")
        if position is not None and not _numeric_row(position, 3):
            raise ValueError(f"{sensor_id} has an invalid position")
        orientation = sensor.get("orientation")
        if (not isinstance(orientation, list) or len(orientation) != 3
                or not all(_numeric_row(row, 3) for row in orientation)):
            raise ValueError(f"{sensor_id} has an invalid orientation")
        rows = sensor.get("samples")
        if not isinstance(rows, list):
            raise ValueError(f"{sensor_id} has no sample array")
        previous = -math.inf
        for sample in rows:
            if not _numeric_row(sample, 4) or sample[0] <= previous:
                raise ValueError(f"{sensor_id} samples require finite values and strictly increasing time")
            previous = sample[0]
        quality = sensor.get("quality")
        if (not isinstance(quality, dict) or type(quality.get("timing_qualified")) is not bool
                or not isinstance(quality.get("errors"), list)
                or not all(isinstance(error, str) for error in quality["errors"])
                or any(type(quality.get(key)) is not int or quality[key] < 0 for key in ("gaps", "overflows"))):
            raise ValueError(f"{sensor_id} has invalid quality fields")
        if timing["qualified"] and (not quality["timing_qualified"] or quality["gaps"]
                                    or quality["overflows"] or quality["errors"] or len(rows) < 2):
            raise ValueError(f"{sensor_id} quality conflicts with session timing qualification")
    return session


class Service:
    def __init__(self, synthetic, max_duration_s, transport, capture_dir=None, readiness=None, *,
                 rate_hz=RATE_HZ, long_print_dir=None):
        self.synthetic = synthetic
        self.max_duration_s = max_duration_s
        self.transport = transport
        self.rate_hz = rate_hz
        self.store = CaptureStore(capture_dir) if capture_dir is not None else None
        self.long_print_dir = Path(long_print_dir) if long_print_dir is not None else None
        self.audit_readiness = readiness
        self.stopping = Event()
        self.lock = Lock()
        self.capture_id = None
        self.armed_monotonic_s = None

    def status(self):
        with self.lock:
            return {
                "service": "shake-n-bake-pi", "source": "synthetic" if self.synthetic else "pi",
                "state": "idle" if self.capture_id is None else "capturing",
                "capture_id": self.capture_id, "armed": self.armed_monotonic_s is not None,
                "armed_monotonic_s": self.armed_monotonic_s, "sample_rate_hz": self.rate_hz,
                "max_duration_s": self.max_duration_s, "min_duration_s": 0.25,
                "hardware_verified": False, "capture_path": "/capture",
                "durable_captures": self.store is not None, "capture_status_template": "/captures/{capture_id}/status",
                "supported_sample_rates_hz": sorted(RATE_CODES),
                "boundary_gc": not self.synthetic,
                "capture_storage_ready": self.long_print_dir is None or self.long_print_dir.is_dir(),
            }

    def _long_store(self):
        if self.long_print_dir is not None and self.long_print_dir.is_dir():
            return CaptureStore(self.long_print_dir, compressed=True)
        return None

    def readiness(self):
        audit = self.audit_readiness() if self.audit_readiness else {}
        if self.store:
            audit["capture_store_free_bytes"] = shutil.disk_usage(self.store.directory).free
        return {"source": "synthetic" if self.synthetic else "pi", "hardware_verified": False,
                "sampling_attempted": False, "durable_captures": self.store is not None, **audit}

    def lookup(self, capture_id):
        capture_id = _capture_id(capture_id)
        with self.lock:
            result = {"capture_id": capture_id, "state": "unknown"}
            if capture_id == self.capture_id:
                result.update(state="pending", armed=self.armed_monotonic_s is not None)
                return result, None
            for store in filter(None, (self.store, self._long_store())):
                _, capture_file = store.paths(capture_id)
                if capture_file.is_file():
                    result.update(state="complete", capture_path="/captures/" + quote(capture_id, safe=""))
                    return result, capture_file
                accepted = store.request(capture_id)
                if accepted and accepted.get("state") == "failed":
                    result.update(state="failed", error=accepted.get("error"))
                elif accepted:
                    result.update(state="interrupted", error="The agent has no completed data for this accepted capture")
                if accepted:
                    return result, None
            return result, None

    def capture(self, request, *, deliver_file=False):
        if not isinstance(request, dict):
            raise ValueError("Expected a capture request object")
        duration = request.get("duration_s")
        if not _finite(duration) or not 0.25 <= duration <= 600:
            raise ValueError("duration_s must be between 0.25 and 600 seconds")
        metadata = request.get("metadata", {})
        test_recipe = request.get("test_recipe", {})
        if not isinstance(metadata, dict) or not isinstance(test_recipe, dict):
            raise ValueError("metadata and test_recipe must be objects")
        rate = request.get("sample_rate_hz", self.rate_hz)
        defer_gc = request.get("defer_gc", False)
        if type(rate) is not int or rate not in RATE_CODES:
            raise ValueError("sample_rate_hz must be 200 or 400")
        if type(defer_gc) is not bool or (defer_gc and self.synthetic):
            raise ValueError("defer_gc requires a live acquisition and a boolean value")
        capture_id = _capture_id(request.get("capture_id", str(uuid4())))
        effective_request = {"duration_s": float(duration), "metadata": metadata, "test_recipe": test_recipe,
                             "source": "synthetic" if self.synthetic else "pi"}
        if "sample_rate_hz" in request:
            effective_request["sample_rate_hz"] = rate
        if "defer_gc" in request:
            effective_request["defer_gc"] = defer_gc
        request_bytes = json.dumps(effective_request, sort_keys=True, **JSON_OPTIONS).encode("utf-8")
        request_hash = sha256(request_bytes).hexdigest()

        def armed(timestamp):
            with self.lock:
                self.armed_monotonic_s = timestamp

        replay = None
        long_store = self._long_store()
        store = long_store if self.long_print_dir is not None else self.store
        with self.lock:
            if capture_id == self.capture_id:
                raise Busy("This capture_id is in progress")
            for existing_store in filter(None, (self.store, long_store)):
                _, capture_file = existing_store.paths(capture_id)
                accepted = existing_store.request(capture_id)
                if accepted or capture_file.exists():
                    if not accepted or accepted["request_sha256"] != request_hash:
                        raise Busy("This capture_id belongs to a different capture request")
                    if not capture_file.is_file():
                        raise Busy("This capture_id was already accepted and has no completed data")
                    replay = capture_file
                    break
            if replay is None:
                if self.capture_id is not None:
                    raise Busy("A capture is already in progress")
                if self.stopping.is_set():
                    raise CaptureCancelled()
                if duration > self.max_duration_s:
                    raise ValueError(f"duration_s must be between 0.25 and {self.max_duration_s} seconds")
                if self.long_print_dir is not None and store is None:
                    raise CaptureStorageError("The configured Pi capture drive is unavailable")
                if store:
                    if self.long_print_dir is not None and shutil.disk_usage(store.directory).free < 256 * 1024**2:
                        raise CaptureStorageError("Less than 256 MiB remains on the Pi capture drive")
                    store.claim(capture_id, request_hash)
                self.capture_id = capture_id
        if replay is not None:
            return replay if deliver_file else _read_capture(replay)
        try:
            if self.synthetic:
                armed(monotonic())
                if self.stopping.wait(duration):
                    raise CaptureCancelled()
                armed(None)
                session = synthetic_session(duration, metadata, test_recipe, rate)
            else:
                with self.transport() as io:
                    session = collect(io, duration, metadata, test_recipe, self.stopping.is_set, armed,
                                      rate_hz=rate, defer_gc=defer_gc)
            session["metadata"]["acquisition"].update(capture_id=capture_id, request_sha256=request_hash)
            if store:
                stored = store.finish(capture_id, session)
                if deliver_file:
                    return stored
            return session
        except Exception as exc:
            if store:
                store.fail(capture_id, request_hash, exc)
            raise
        finally:
            with self.lock:
                self.capture_id = None
                self.armed_monotonic_s = None


def _read_capture(path):
    try:
        read = gzip.open if path.suffix == ".gz" else open
        with read(path, "rt", encoding="utf-8") as file:
            return json.load(file)
    except (UnicodeError, ValueError) as exc:
        raise CaptureStorageError("The stored capture cannot be read") from exc


def _readiness(synthetic, bus, chip, mux_address):
    if synthetic:
        return {"status": "synthetic"}
    linux = sys.platform == "linux"
    addresses = (mux_address, 0x53)
    drivers = [f"0x{address:02x}" for address in addresses if linux and
               Path(f"/sys/bus/i2c/devices/{bus}-{address:04x}/driver").is_symlink()]
    bus_path = f"/dev/i2c-{bus}"
    try:
        clock_value = Path(f"/sys/class/i2c-dev/i2c-{bus}/device/of_node/clock-frequency").read_bytes() if linux else b""
    except OSError:
        clock_value = b""
    return {"status": "audit_only", "linux": linux, "python_modules": {
                name: find_spec(name) is not None for name in ("smbus2", "gpiod")},
            "python_binding_issue": binding_issue() if linux else "Live acquisition needs Linux",
            "declared_i2c_clock_hz": int.from_bytes(clock_value, "big") if len(clock_value) == 4 else None,
            "i2c_device_exists": linux and Path(bus_path).exists(),
            "i2c_device_accessible": linux and os.access(bus_path, os.R_OK | os.W_OK),
            "gpio_device_exists": linux and Path(chip).exists(),
            "gpio_device_accessible": linux and os.access(chip, os.R_OK | os.W_OK),
            "kernel_bound_i2c_addresses": drivers,
            "note": "Filesystem checks only. Use the Pi read-only audit for device and GPIO ownership."}


def _invalid_constant(value):
    raise ValueError(f"Invalid JSON constant {value}")


def _finite_float(value):
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError("JSON numbers must be finite")
    return parsed


class Handler(BaseHTTPRequestHandler):
    def _send(self, status, payload):
        data = json.dumps(payload, **JSON_OPTIONS).encode("utf-8")
        self._response_headers(status, len(data))
        self.wfile.write(data)

    def _response_headers(self, status, length, *, compressed=False):
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if compressed:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(length))
        self.end_headers()

    def _send_capture(self, path):
        with path.open("rb") as file:
            length = os.fstat(file.fileno()).st_size
            try:
                self._response_headers(200, length, compressed=path.suffix == ".gz")
                shutil.copyfileobj(file, self.wfile, length=1024 * 1024)
            except OSError:
                # A response may already have started. Leave the saved file
                # available and close this connection rather than emit a second response.
                self.close_connection = True

    def _body(self, limit):
        if self.headers.get_content_type() != "application/json":
            raise ValueError("Content-Type must be application/json")
        length = int(self.headers.get("Content-Length", "0"))
        if not 1 <= length <= limit:
            raise ValueError(f"Request body must be between 1 and {limit} bytes")
        self.connection.settimeout(15)
        return json.loads(self.rfile.read(length), parse_constant=_invalid_constant, parse_float=_finite_float)

    def _trusted_host(self):
        if not self.server.loopback_only:
            return True
        host = self.headers.get("Host", "").split(":", 1)[0].lower()
        if host in ("127.0.0.1", "localhost"):
            return True
        self._send(403, {"error": "Use a loopback Host for this listener"})
        return False

    def do_GET(self):
        try:
            if not self._trusted_host():
                return
            path = urlsplit(self.path).path
            if path.startswith("/api/"):
                path = path[4:]
            if path == "/status":
                self._send(200, self.server.service.status())
                return
            if path == "/diagnostics/readiness":
                self._send(200, self.server.service.readiness())
                return
            segments = path.split("/")
            if len(segments) in (3, 4) and segments[1] == "captures" and (
                len(segments) == 3 or segments[-1] == "status"
            ):
                capture_id = unquote(segments[2], errors="strict")
                state, stored = self.server.service.lookup(capture_id)
                if len(segments) == 4:
                    self._send(200, state)
                elif stored is not None:
                    self._send_capture(stored)
                elif state["state"] == "unknown":
                    self._send(404, {**state, "error": "No capture was found for this ID"})
                else:
                    self._send(409, {"error": "Capture data is not available", **state})
                return
            self._send(404, {"error": "Endpoint not found"})
        except (BrokenPipeError, ConnectionResetError):
            return
        except (CaptureStorageError, OSError) as exc:
            self._send(503, {"error": str(exc)})
        except ValueError as exc:
            self._send(400, {"error": str(exc)})

    def do_POST(self):
        try:
            if not self._trusted_host():
                return
            if self.path in ("/capture", "/api/capture"):
                result = self.server.service.capture(self._body(64 * 1024), deliver_file=True)
            elif self.path in ("/import", "/api/import"):
                result = validate_session(self._body(512 * 1024 * 1024))
            else:
                self._send(404, {"error": "Endpoint not found"})
                return
            if isinstance(result, Path):
                self._send_capture(result)
            else:
                self._send(200, result)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Busy as exc:
            self._send(409, {"error": str(exc)})
        except (AcquisitionUnavailable, CaptureStorageError, OSError) as exc:
            self._send(503, {"error": str(exc)})
        except CaptureCancelled:
            self._send(503, {"error": "Service shut down during capture"})
        except (UnicodeError, ValueError, RecursionError) as exc:
            self._send(400, {"error": str(exc)})


class Server(ThreadingHTTPServer):
    daemon_threads = False

    def __init__(self, address, service):
        self.service = service
        self.loopback_only = address[0] in ("127.0.0.1", "localhost")
        super().__init__(address, Handler)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", default=8765, type=int)
    parser.add_argument("--synthetic", action="store_true")
    parser.add_argument("--i2c-bus", default=1, type=int)
    parser.add_argument("--gpiochip", default="/dev/gpiochip0")
    parser.add_argument("--mux-address", default=0x70, type=lambda value: int(value, 0))
    parser.add_argument("--max-duration-s", default=60, type=float)
    parser.add_argument("--sample-rate-hz", choices=sorted(RATE_CODES), type=int,
                        help="ADXL345 sample rate (default: 200 live, 400 synthetic)")
    parser.add_argument("--data-dir", default=os.environ.get("SNB_PI_DATA_DIR") or "pi-captures",
                        help="Directory for durable capture data and request records")
    parser.add_argument("--capture-archive-dir", "--long-print-data-dir", dest="long_print_data_dir", type=Path,
                        help="Existing archive directory for new captures; --data-dir remains readable")
    args = parser.parse_args()
    if not 0.25 <= args.max_duration_s <= 600:
        parser.error("--max-duration-s must be between 0.25 and 600")
    if not 0x70 <= args.mux_address <= 0x77 or args.i2c_bus < 0:
        parser.error("Invalid TCA9548A address or I2C adapter number")

    def transport():
        return open_pi_transport(args.i2c_bus, args.gpiochip, args.mux_address)

    def interrupt(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)

    def readiness():
        return _readiness(args.synthetic, args.i2c_bus, args.gpiochip, args.mux_address)

    rate_hz = args.sample_rate_hz or (RATE_HZ if args.synthetic else LIVE_DEFAULT_RATE_HZ)
    service = Service(args.synthetic, args.max_duration_s, transport, args.data_dir, readiness,
                      rate_hz=rate_hz, long_print_dir=args.long_print_data_dir)
    with Server((args.bind, args.port), service) as server:
        print(f"Shake-n-Bake {service.status()['source']} service listening on {server.server_address}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            service.stopping.set()


if __name__ == "__main__":
    main()
