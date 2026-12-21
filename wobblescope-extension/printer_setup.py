"""Discover and install the Shake-n-Bake resonance macro configuration."""

from dataclasses import dataclass
from fnmatch import fnmatchcase
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
from tempfile import mkdtemp
from threading import RLock
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4


REQUIRED = ("SNB_FRAME_X", "SNB_FRAME_Y", "SNB_FRAME_XY")
MANAGED_FILE = "shake_n_bake_frame_tests.cfg"
BACKUPS = Path(os.environ.get('SNB_DATA_DIR',str(Path(__file__).resolve().parent / 'sessions'))).expanduser().resolve() / 'printer-config-backups'
OBJECTS = "/printer/objects/query?print_stats&idle_timeout&configfile"
IDLE_JOB_STATES = {"standby", "complete", "cancelled", "error"}
HOME = (
    '{% set axes = printer.toolhead.homed_axes %}',
    '{% if "x" not in axes or "y" not in axes or "z" not in axes %}',
    'G28',
    '{% endif %}',
)
GCODE = {
    "SNB_FRAME_X": (*HOME, "TEST_RESONANCES AXIS=X OUTPUT=resonances NAME=snb_x", "M400"),
    "SNB_FRAME_Y": (*HOME, "TEST_RESONANCES AXIS=Y OUTPUT=resonances NAME=snb_y", "M400"),
    "SNB_FRAME_XY": ("SNB_FRAME_X", "SNB_FRAME_Y", "M400"),
}
MACRO_FILE = ("# Shake-n-Bake frame resonance recipes\n\n" + "\n".join(
    f"[gcode_macro {name}]\ndescription: Shake-n-Bake {name.removeprefix('SNB_FRAME_')} frame resonance test\ngcode:\n"
    + "".join(f"    {line}\n" for line in steps) for name, steps in GCODE.items()
)).encode("utf-8")
FOOTER = re.compile(rb"(?m)^#\*# <[- ]+SAVE_CONFIG[- ]+>[ \t]*\r?$")
SECTIONS = re.compile(r"(?m)^\[([^\]\r\n]+)\]")
MAGIC = re.compile(r"[*?[]")
LOCK = RLock()
PLANS = {}


class SetupError(ValueError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


HTTP = build_opener(NoRedirect())


def _base(url):
    parsed = urlsplit(url or "")
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.path not in ("", "/")):
        raise SetupError("Use a Moonraker HTTP(S) host URL without credentials or a path")
    return f"{parsed.scheme}://{parsed.netloc.lower()}"


def _result(remote, base, path):
    response = remote(base, path)
    if not isinstance(response, dict) or "result" not in response:
        raise SetupError(f"Moonraker returned no result for {path}")
    return response["result"]


def _printer(base, remote):
    info = _result(remote, base, "/printer/info")
    state = info.get("state")
    objects = _result(remote, base, OBJECTS).get("status", {}) if state == "ready" else {}
    commands = _result(remote, base, "/printer/gcode/help") if state == "ready" else {}
    config = objects.get("configfile", {}).get("config", {})
    sections = {name.lower(): values for name, values in config.items()}
    command_names = {name.upper() for name in commands}
    print_state = objects.get("print_stats", {}).get("state")
    idle_state = objects.get("idle_timeout", {}).get("state", "").lower()
    prerequisites = {
        "resonance_tester": "resonance_tester" in sections,
        "adxl345": any(name == "adxl345" or name.startswith("adxl345 ") for name in sections),
        "test_resonances": "TEST_RESONANCES" in command_names,
    }
    configured = {name: sections.get(f"gcode_macro {name.lower()}") for name in REQUIRED}
    installed = [name for name in REQUIRED if name in command_names and configured[name] is not None]
    conflicts = [name for name in REQUIRED if (
        (name in command_names or configured[name] is not None) and (
            name not in installed or _gcode_lines(configured[name]) != GCODE[name]
        )
    )]
    printer = {
        "hostname": info.get("hostname"), "state": state,
        "state_message": info.get("state_message"), "config_path": info.get("config_file"),
        "print_state": print_state, "idle": state == "ready" and print_state in IDLE_JOB_STATES
        and idle_state != "printing",
    }
    return printer, prerequisites, installed, conflicts, sections.get("resonance_tester", {})


def _gcode_lines(section):
    gcode = section.get("gcode", "") if isinstance(section, dict) else ""
    return tuple(line.strip() for line in gcode.splitlines() if line.strip())


def _config_location(base, remote, printer):
    roots = _result(remote, base, "/server/files/roots")
    root = next((item for item in roots if item.get("name") == "config"), None)
    if not root or not root.get("path", "").startswith("/"):
        raise SetupError("Moonraker does not expose the active config directory")
    active = printer.get("config_path")
    if not isinstance(active, str) or not active.startswith("/"):
        raise SetupError("Klipper did not report an absolute active config path")
    config_root = posixpath.normpath(root["path"])
    active_path = _root_relative(config_root, posixpath.normpath(active))
    if not active_path.endswith(".cfg") or active_path.rsplit("/", 1)[-1] == MANAGED_FILE:
        raise SetupError("Klipper's active config is not an eligible .cfg file")
    return config_root, active_path, root.get("permissions") == "rw"


def _root_relative(root, path):
    relative = posixpath.relpath(path, root)
    if (relative in (".", "..") or relative.startswith("../")
            or any(char in relative for char in '\\"\r\n\x00')):
        raise SetupError("A config file or include falls outside the supported Moonraker config root")
    return relative


def _download(base, path):
    req = Request(base + "/server/files/config/" + quote(path, safe="/"))
    try:
        with HTTP.open(req, timeout=8) as response:
            data = response.read(8 * 1024 * 1024 + 1)
    except HTTPError as exc:
        if exc.code == 404:
            return None
        raise
    if len(data) > 8 * 1024 * 1024:
        raise SetupError(f"Config file {path} exceeds the setup reader limit")
    return data


def _hash(data):
    return sha256(data).hexdigest() if data is not None else None


def _upload(base, path, data):
    boundary = "snb-" + uuid4().hex
    name = PurePosixPath(path).name
    directory = posixpath.dirname(path)
    body = bytearray()
    for field, value in (("root", "config"), ("path", directory), ("checksum", _hash(data))):
        body.extend((f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"\r\n\r\n'
                     f'{value}\r\n').encode())
    body.extend((f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
                 'Content-Type: application/octet-stream\r\n\r\n').encode())
    body.extend(data)
    body.extend(f"\r\n--{boundary}--\r\n".encode())
    req = Request(base + "/server/files/upload", data=bytes(body), method="POST", headers={
        "Content-Type": f"multipart/form-data; boundary={boundary}",
    })
    with HTTP.open(req, timeout=15) as response:
        reply = json.load(response)
    item = reply.get("item") or reply.get("result", {}).get("item", {})
    if item.get("root") != "config" or item.get("path") != path:
        raise SetupError(f"Moonraker did not confirm the requested config upload path {path}")


def _inject_include(original):
    match = FOOTER.search(original)
    offset = match.start() if match else len(original)
    before, after = original[:offset], original[offset:]
    match_nl = re.search(rb"\r?\n", before or after)
    newline = match_nl[0] if match_nl else b"\n"
    lead = b"" if not before or before.endswith(b"\n") else newline
    include = f"[include {MANAGED_FILE}]".encode()
    return before + lead + include + newline * (2 if after else 1) + after


def _matches(pattern, path):
    pattern_parts, path_parts = pattern.split("/"), path.split("/")
    return len(pattern_parts) == len(path_parts) and all(
        (not part.startswith(".") or token.startswith(".")) and fnmatchcase(part, token)
        for token, part in zip(pattern_parts, path_parts)
    )


@dataclass
class Snapshot:
    root: str
    active: str
    managed: str
    files: dict
    managed_references: int
    conflicts: list


def _read_tree(base, remote, printer, download):
    root, active, writable = _config_location(base, remote, printer)
    managed = posixpath.join(posixpath.dirname(active), MANAGED_FILE)
    files = {managed: download(base, managed)}
    if files[managed] not in (None, MACRO_FILE):
        raise SetupError(f"Existing {managed} differs from the Shake-n-Bake file. Resolve the conflict before setup")
    inventory = None
    count = 0
    conflicts = []

    def walk(path, stack):
        nonlocal count, inventory
        if path in stack:
            raise SetupError(f"Config includes recursively reference {path}")
        if path == managed:
            count += 1
            return
        if path not in files:
            files[path] = download(base, path)
        source = files[path]
        if source is None:
            raise SetupError(f"Could not inspect required config file {path}")
        visible = re.sub(r"(?m)#.*$", "", source.decode("utf-8-sig"))
        for heading in SECTIONS.findall(visible):
            section, _, value = heading.strip().partition(" ")
            name = value.strip()
            if section.lower() == "gcode_macro" and name.upper() in REQUIRED:
                conflicts.append(f"{name.upper()} in {path}")
            if section != "include" or not name:
                continue
            absolute = posixpath.normpath(posixpath.join(root, posixpath.dirname(path), name))
            pattern = _root_relative(root, absolute)
            if MAGIC.search(pattern):
                if inventory is None:
                    inventory = {item["path"] for item in _result(remote, base, "/server/files/list?root=config")}
                    inventory.add(managed)
                targets = sorted(candidate for candidate in inventory if _matches(pattern, candidate))
            else:
                targets = [pattern]
            for target in targets:
                walk(target, (*stack, path))

    try:
        walk(active, ())
    except (UnicodeError, RecursionError) as exc:
        raise SetupError("Could not read the active config include tree") from exc
    return Snapshot(root, active, managed, files, count, sorted(set(conflicts))), writable


def inspect_setup(base, pi_url, remote, *, download=None):
    base = _base(base)
    printer, prerequisites, installed, runtime_conflicts, resonance = _printer(base, remote)
    missing = [name for name in REQUIRED if name not in installed]
    supported = all(prerequisites.values())
    ready = supported and not missing and not runtime_conflicts
    acquisition = {"connected": False}
    if pi_url:
        try:
            response = remote(pi_url, "/status")
            if response.get("service") != "shake-n-bake-pi":
                raise SetupError("The URL did not report a Shake-n-Bake Pi agent")
            acquisition = {**response, "connected": True}
        except (OSError, ValueError) as exc:
            acquisition["error"] = str(exc)
    issues = []
    if not printer["idle"]:
        issues.append("Printer must be ready and idle to set up or run the tests")
    for key, label in (("resonance_tester", "Resonance tester"), ("adxl345", "ADXL345"),
                       ("test_resonances", "TEST_RESONANCES command")):
        if not prerequisites[key]:
            issues.append(f"{label} is missing from the active Klipper configuration")
    if runtime_conflicts:
        issues.append("Existing test macros conflict with this version: " + ", ".join(runtime_conflicts))
    pending, install_required = False, False
    if supported and missing and not runtime_conflicts:
        try:
            snapshot, writable = _read_tree(base, remote, printer, download or _download)
            if snapshot.conflicts or snapshot.managed_references > 1:
                raise SetupError("Conflicting macro definitions or repeated references in the active config")
            pending = snapshot.files[snapshot.managed] == MACRO_FILE and snapshot.managed_references == 1
            install_required = not pending and writable
            if not pending and not writable:
                issues.append("Moonraker's config root is read-only")
        except (OSError, SetupError) as exc:
            issues.append(str(exc))
    selected_settings = ("min_freq", "max_freq", "hz_per_sec", "accel_per_hz", "probe_points")
    return {
        "printer": printer, "acquisition": acquisition, "required": list(REQUIRED),
        "installed": installed, "missing": missing, "supported": supported, "prerequisites": prerequisites,
        "ready": ready, "activation_pending": pending, "install_required": install_required,
        "issues": issues, "resonance": {key: resonance[key] for key in selected_settings if key in resonance},
    }


def _proposed(base, remote, download):
    printer, prerequisites, installed, runtime_conflicts, _ = _printer(base, remote)
    if not printer["idle"]:
        raise SetupError("Printer must be ready and idle before changing its configuration")
    if not all(prerequisites.values()):
        raise SetupError("Setup needs an active resonance tester, ADXL345 and TEST_RESONANCES command")
    if runtime_conflicts:
        raise SetupError("Existing test macros conflict with this version: " + ", ".join(runtime_conflicts))
    identity = [printer["hostname"], printer["config_path"]]
    if len(installed) == len(REQUIRED):
        return identity, None, installed, {}
    snapshot, writable = _read_tree(base, remote, printer, download)
    if snapshot.conflicts:
        raise SetupError("Existing macro definitions conflict: " + ", ".join(snapshot.conflicts))
    if snapshot.managed_references > 1:
        raise SetupError("The active config includes the Shake-n-Bake file more than once")
    changes = {}
    if snapshot.files[snapshot.managed] is None:
        changes[snapshot.managed] = MACRO_FILE
    if not snapshot.managed_references:
        changes[snapshot.active] = _inject_include(snapshot.files[snapshot.active])
    if changes and not writable:
        raise SetupError("Moonraker's config root is read-only")
    return identity, snapshot, installed, changes


def _plan_token(base, identity, snapshot, installed, changes):
    before = {path: _hash(data) for path, data in snapshot.files.items()} if snapshot else {}
    after = {path: _hash(data) for path, data in changes.items()}
    return _hash(json.dumps([base, identity, before, installed, after], sort_keys=True).encode())


def prepare_install(base, remote, *, download=None):
    base = _base(base)
    identity, snapshot, installed, changes = _proposed(base, remote, download or _download)
    token = _plan_token(base, identity, snapshot, installed, changes)
    with LOCK:
        if len(PLANS) >= 32:
            PLANS.pop(next(iter(PLANS)))
        PLANS[token] = base
    summary = []
    if changes:
        if snapshot.managed in changes:
            summary.append(f"Upload {snapshot.managed} with X, Y and combined frame sweep macros")
        if snapshot.active in changes:
            summary.append(f"Add one include to {snapshot.active} above any SAVE_CONFIG block")
        summary.append("Save and verify local backups before updating files")
    if len(installed) == len(REQUIRED):
        summary.append("All three test macros are already active")
    else:
        summary.append("Restart Klipper separately to load the test macros")
    return {
        "token": token, "summary": summary,
        "changes": [{"path": path, "action": "create" if snapshot.files[path] is None else "update",
                     "before_sha256": _hash(snapshot.files[path]), "after_sha256": _hash(data)}
                    for path, data in changes.items()],
        "missing": [name for name in REQUIRED if name not in installed],
        "requires_restart": len(installed) != len(REQUIRED),
    }


def _backup(root, snapshot, changes):
    root.mkdir(parents=True, exist_ok=True)
    directory = Path(mkdtemp(prefix="setup-", dir=root))
    entries = []
    for index, (path, data) in enumerate(changes.items(), 1):
        old = snapshot.files[path]
        before = f"{index:02d}-before.cfg" if old is not None else None
        after = f"{index:02d}-proposed.cfg"
        if before:
            (directory / before).write_bytes(old)
            if (directory / before).read_bytes() != old:
                raise SetupError(f"Could not verify local backup for {path}")
        (directory / after).write_bytes(data)
        entries.append({"path": path, "before_file": before, "before_sha256": _hash(old),
                        "proposed_file": after, "proposed_sha256": _hash(data)})
    (directory / "manifest.json").write_text(json.dumps({"files": entries}, indent=2), encoding="utf-8")
    return directory


def install(base, token, remote, *, backup_root=None, download=None, upload=None):
    base = _base(base)
    download, upload = download or _download, upload or _upload
    with LOCK:
        if not isinstance(token, str) or PLANS.get(token) != base:
            raise SetupError("Prepare and review a setup plan for this printer first")
        del PLANS[token]
        identity, snapshot, installed, changes = _proposed(base, remote, download)
        if _plan_token(base, identity, snapshot, installed, changes) != token:
            raise SetupError("Printer configuration changed after the plan was prepared. Refresh the setup plan")
        uploaded = []
        directory = None
        if changes:
            directory = _backup(Path(backup_root) if backup_root is not None else BACKUPS, snapshot, changes)
            for path, data in changes.items():
                try:
                    printer, _, _, _, _ = _printer(base, remote)
                    if not printer["idle"] or [printer["hostname"], printer["config_path"]] != identity:
                        raise SetupError("Printer state or active configuration changed during setup")
                    if download(base, path) != snapshot.files[path]:
                        raise SetupError(f"Config file {path} changed since review")
                    upload(base, path, data)
                    if download(base, path) != data:
                        raise SetupError(f"Uploaded file {path} does not match the reviewed bytes")
                except (OSError, ValueError) as exc:
                    raise SetupError(f"Setup stopped at {path}. Verified uploads: {uploaded or 'none'}. "
                                     f"Local backups: {directory}. {exc}") from exc
                uploaded.append(path)
        needs_restart = len(installed) != len(REQUIRED)
        messages = [f"Verified {len(uploaded)} config upload(s)"] if uploaded else []
        messages.append("Restart Klipper to activate the test macros" if needs_restart
                        else "All three test macros are active")
        return {"installed": installed, "uploaded": uploaded, "backup_directory": str(directory) if directory else None,
                "requires_restart": needs_restart, "summary": messages}


def activate(base, remote, *, download=None, wait_s=12):
    base = _base(base)
    download = download or _download
    with LOCK:
        status = inspect_setup(base, None, remote, download=download)
        if status["ready"]:
            return {**status, "restart_requested": False}
        if not status["printer"]["idle"] or not status["activation_pending"]:
            raise SetupError("Restart requires an idle printer and verified test macro files awaiting activation")
        restart_error = None
        try:
            response = remote(base, "/printer/restart", {})
            if response.get("result") != "ok":
                restart_error = "Moonraker did not acknowledge the restart request"
        except HTTPError as exc:
            if 400 <= exc.code < 500:
                raise SetupError(f"Moonraker rejected the restart request (HTTP {exc.code})") from exc
            restart_error = str(exc)
        except OSError as exc:
            restart_error = str(exc)
        deadline = monotonic() + wait_s
        while True:
            try:
                status = inspect_setup(base, None, remote, download=download)
                if status["ready"]:
                    return {**status, "restart_requested": True}
            except (OSError, ValueError):
                pass
            if monotonic() >= deadline:
                break
            sleep(min(0.4, max(0, deadline - monotonic())))
        status["issues"].append("Klipper did not report all three active macros in the restart verification window")
        if restart_error:
            status["issues"].append(restart_error)
        return {**status, "restart_requested": True}
