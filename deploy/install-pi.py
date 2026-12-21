"""Prepare the loopback Pi agent and stage a reviewable systemd unit."""

import argparse
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tempfile


AGENT_ROOT = Path(__file__).resolve().parents[1] / "pi-agent"
UNIT_NAME = "shake-n-bake-pi.service"


def unit_value(value):
    value = str(value)
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError("Unit paths must not contain control characters")
    return value.replace("%", "%%")


def exec_word(value):
    value = unit_value(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{value}"'


def render_unit(release, args, uid):
    command = (
        release / ".venv/bin/python", "-B", "-E", "-s", "-m", "snb_pi",
        "--bind", "127.0.0.1", "--port", args.port,
        "--i2c-bus", args.i2c_bus, "--gpiochip", args.gpiochip,
        "--mux-address", hex(args.mux_address), "--max-duration-s", args.max_duration_s,
        "--data-dir", args.data_dir,
    )
    if args.long_print_data_dir is not None:
        command += ("--capture-archive-dir", args.long_print_data_dir)
    return "\n".join((
        "[Unit]",
        "Description=Shake-n-Bake Pi acquisition agent",
        "",
        "[Service]",
        "Type=exec",
        f"User={uid}",
        f"WorkingDirectory={unit_value(release / 'agent')}",
        "ExecStart=:" + " ".join(map(exec_word, command)),
        "Restart=on-failure",
        "RestartSec=3s",
        "StandardOutput=journal",
        "StandardError=journal",
        "",
    ))


def read_arguments(argv=None):
    home = Path.home()
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    state_home = Path(os.environ.get("XDG_STATE_HOME") or home / ".local/state")
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Preview only (default)")
    mode.add_argument("--apply", action="store_true", help="Install a new release and stage the unit without starting it")
    parser.add_argument("--prefix", type=Path, default=home / ".local/opt/shake-n-bake-pi",
                        help="Code and virtual environment parent")
    parser.add_argument("--unit-dir", type=Path, default=config_home / "shake-n-bake",
                        help="Where to stage the systemd unit for review")
    parser.add_argument("--data-dir", type=Path, default=state_home / "shake-n-bake/pi-captures",
                        help="Durable captures directory (outside the installation prefix)")
    parser.add_argument("--capture-archive-dir", "--long-print-data-dir", dest="long_print_data_dir", type=Path,
                        help="Existing archive directory for new captures; --data-dir remains readable")
    parser.add_argument("--wheelhouse", type=Path, help="Install offline from wheels built for this OS, architecture and Python")
    parser.add_argument("--port", type=int, default=8765, help="Loopback listener port")
    parser.add_argument("--i2c-bus", type=int, default=1)
    parser.add_argument("--gpiochip", type=PurePosixPath, default=PurePosixPath("/dev/gpiochip0"))
    parser.add_argument("--mux-address", type=lambda value: int(value, 0), default=0x70)
    parser.add_argument("--max-duration-s", type=float, default=60)
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if not 0.25 <= args.max_duration_s <= 600:
        parser.error("--max-duration-s must be between 0.25 and 600")
    if args.i2c_bus < 0 or not 0x70 <= args.mux_address <= 0x77:
        parser.error("Use a nonnegative I2C bus number and a mux address in 0x70–0x77")
    if not args.gpiochip.is_absolute():
        parser.error("--gpiochip must be an absolute Linux device path")
    for field in ("prefix", "unit_dir", "data_dir"):
        setattr(args, field, getattr(args, field).expanduser().resolve())
    if args.long_print_data_dir is not None:
        args.long_print_data_dir = args.long_print_data_dir.expanduser().resolve()
        if args.long_print_data_dir.is_relative_to(args.prefix):
            parser.error("Put the long-print capture directory outside the installation prefix")
    if args.wheelhouse is not None:
        args.wheelhouse = args.wheelhouse.expanduser().resolve()
        if not args.wheelhouse.is_dir():
            parser.error(f"Wheelhouse directory not found: {args.wheelhouse}")
    if args.data_dir.is_relative_to(args.prefix) or args.unit_dir.is_relative_to(args.prefix):
        parser.error("Put --data-dir and --unit-dir outside --prefix, so replacing code does not remove them")
    return args


def write_unit(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", newline="\n", delete=False) as file:
            pending = Path(file.name)
            file.write(content)
        os.replace(pending, path)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


def stage_release(args, uid, source=AGENT_ROOT):
    args.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    # An existing directory can be readable but unable to persist the first capture.
    with tempfile.TemporaryFile(dir=args.data_dir) as probe:
        probe.write(b"snb\n")
        probe.flush()
    releases = args.prefix / "releases"
    releases.mkdir(parents=True, exist_ok=True)
    release = Path(tempfile.mkdtemp(dir=releases, prefix="r-"))
    venv = release / ".venv"
    python = venv / "bin/python"
    agent = release / "agent"
    unit = args.unit_dir / UNIT_NAME
    try:
        content = render_unit(release, args, uid)
        package = agent / "snb_pi"
        package.mkdir(parents=True)
        for module in (source / "snb_pi").glob("*.py"):
            shutil.copyfile(module, package / module.name)
        requirements = agent / "requirements-pi.txt"
        shutil.copyfile(source / "requirements-pi.txt", requirements)
        try:
            subprocess.run([sys.executable, "-I", "-m", "venv", str(venv)], check=True)
        except subprocess.CalledProcessError as error:
            raise ValueError("Could not create the Pi venv. If ensurepip is missing, install python3-venv and retry.") from error
        install = [str(python), "-I", "-m", "pip", "--disable-pip-version-check", "--no-input",
                   "--timeout", "10", "--retries", "1", "install"]
        if args.wheelhouse:
            install.extend(["--no-index", "--only-binary=:all:", "--find-links", str(args.wheelhouse)])
        subprocess.run([*install, "-r", str(requirements)], check=True)
        subprocess.run([str(python), "-I", "-m", "pip", "check"], check=True)
        subprocess.run([str(python), "-I", "-c", "from gpiod import LineSettings, request_lines\n"
                        "from gpiod.line import Clock, Direction, Edge\nfrom smbus2 import SMBus"], check=True)
        subprocess.run([str(python), "-B", "-E", "-s", "-m", "snb_pi", "--help"], cwd=agent,
                       stdout=subprocess.DEVNULL, check=True)
    except (Exception, KeyboardInterrupt):
        # Only the new private release is discarded. Installed units use earlier paths.
        if release.is_relative_to(releases.resolve()):
            shutil.rmtree(release, ignore_errors=True)
        raise
    # If staging the unit fails, the complete release remains safe for inspection.
    write_unit(unit, content)
    return release, unit


def main(argv=None):
    args = read_arguments(argv)
    if sys.version_info < (3, 10):
        print("Python 3.10 or newer is required", file=sys.stderr)
        return 1
    if not (AGENT_ROOT / "snb_pi/__main__.py").is_file() or not (AGENT_ROOT / "requirements-pi.txt").is_file():
        print(f"Pi agent source is missing at {AGENT_ROOT}", file=sys.stderr)
        return 1
    try:
        if not args.apply:
            uid = os.getuid() if hasattr(os, "getuid") and os.getuid() else "<Pi service user ID>"
            release = args.prefix / "releases/r-EXAMPLE"
            print(f"Preview writes nothing. With --apply the unit is staged at {args.unit_dir / UNIT_NAME}.")
            if args.wheelhouse:
                print(f"Install offline from wheels in {args.wheelhouse}.")
            print(render_unit(release, args, uid), end="")
            return 0
        if sys.platform != "linux" or os.geteuid() == 0:
            raise ValueError("Run --apply on Linux as the unprivileged Pi account that will run the agent")
        release, unit = stage_release(args, os.getuid())
        print(f"Installed code and venv at {release}")
        print(f"Staged systemd unit at {unit}")
        print(f"Durable captures directory: {args.data_dir}")
        print("Review the unit before installing it into systemd. No service was started or enabled.")
    except (OSError, subprocess.CalledProcessError, ValueError) as error:
        print(f"Pi preparation failed: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Pi preparation interrupted", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
