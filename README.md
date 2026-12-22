# Shake-n-Bake

An 8-accelerometer Raspberry Pi rig and local web UI for measuring 3D printer frame vibration, plotting frequency spectra and 3D deformed shapes, and comparing before/after changes.

Built for the **AI Make** Shake-n-Bake project.

## Hardware

- **1× Raspberry Pi 4B** (4 GB, with microSD, power supply, and optional cooler/fan)
- **1× TCA9548A** 8-channel I2C multiplexer (`0x70` on I2C bus 1)
- **8× ADXL345** I2C accelerometers (`0x53`, one per mux channel, with each sensor's `INT1` pin wired to Pi GPIO 17, 27, 22, 23, 24, 25, 5, and 6)
- **Wiring & fasteners:** sensor lead wires, short jumpers, and M2 mounting hardware
- **3D-printed mounts:** PLA accelerometer mounts + Pi/mux base (on Printables)

Full wiring diagram, pinout, and part links are in the [build guide](https://aimaketech.com/makes/shake-n-bake/build-guide.html) (the interactive Pi `INT1` pinout is also built into the local web UI).

## Printer compatibility

- **Moonraker:** Standard Moonraker HTTP API (**v0.8+** / current Fluidd & Mainsail installs, including Creality K1/K1 Max rooted Moonraker)
- **Klipper:** Requires `[resonance_tester]` and `[adxl345]` (`TEST_RESONANCES`) configured on the printer
- Built and tested on a **Creality K1 Max**; works with other Klipper + Moonraker printers

## What's in this repo

- `wobblescope-extension/` — Local web app (`http://127.0.0.1:8870`) for running sweeps, viewing spectra and 3D deformed shapes, and comparing recordings.
- `pi-agent/` — Raspberry Pi acquisition service (`snb_pi`) that reads up to 8 ADXL345 accelerometers over I2C via a TCA9548A multiplexer.
- `deploy/` — Helper scripts for Windows workspace setup (`Setup-Workspace.ps1`, `Start-Workspace.ps1`) and Pi installation (`install-pi.py`).
- `fan/` — Optional Raspberry Pi fan control script.
- `examples/` — Offline sample generator (`offline_example.py`) if you want to explore the UI without hardware.

## Quick start (Web UI)

Requires Python 3.10+.

```bash
python -m venv .venv
# Activate .venv, then install dependencies:
pip install -r wobblescope-extension/requirements.txt

# Launch the web UI:
python wobblescope-extension/server.py
```

Open **http://127.0.0.1:8870** in your browser and point it at your printer (Moonraker/Klipper) and Raspberry Pi agent.

**On Windows (PowerShell):**
```powershell
.\deploy\Setup-Workspace.ps1
.\deploy\Start-Workspace.ps1
```

**Try it without hardware:**
```bash
python examples/offline_example.py
```
This writes a sample 8-sensor capture (`synthetic-example.json`) you can load in the UI.

## Raspberry Pi setup

On your Raspberry Pi (with I2C enabled and the TCA9548A mux wired to bus 1, address `0x70`):

```bash
# Preview the install and systemd unit:
python3 deploy/install-pi.py

# Install the Pi agent and stage the systemd unit:
python3 deploy/install-pi.py --apply
```

Or run it directly from `pi-agent/`:
```bash
pip install -r pi-agent/requirements-pi.txt
python3 -m snb_pi --port 8765
```

## Running tests

```bash
python -m unittest discover -s pi-agent/tests -v
python -m unittest discover -s wobblescope-extension -v
```

## Links

- **Build guide, wiring & BOM:** https://aimaketech.com/makes/shake-n-bake/
- **3D-printable mounts:** https://www.printables.com/model/1971022
- **YouTube video:** https://youtu.be/hJWzMS8R2Do

## License

GPL-3.0 — see [LICENSE](LICENSE) and [NOTICE.md](NOTICE.md).
