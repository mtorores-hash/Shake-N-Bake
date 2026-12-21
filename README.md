# Shake-n-Bake

Record eight printer-frame accelerometers and compare before/after measurements.
The Python companion is separate from native Wobblescope acquisition: see NOTICE.md.

## Start with an offline example
Requires Python3.12 and NumPy2.5.5.
1. Create an environment: `python -m venv .venv`.
2. Activate it and run `python -m pip install -r wobblescope-extension/requirements.txt`.
3. Run `python examples/offline_example.py`.

The example saves eight explicitly synthetic streams to synthetic-example.json.
It opens no socket and reads no hardware. Package installation needs access to a
package source or compatible wheels supplied separately.

## Open the workspace
Run `python wobblescope-extension/server.py`, then open http://127.0.0.1:8870.
Enter endpoints for your own printer and acquisition device; the loopback7125
example is not a remote machine. Saved profiles and captures stay outside Git.
Real acquisition needs the Pi dependencies in pi-agent/requirements-pi.txt and the
correct wiring. Printer controls may home/move hardware: use the build instructions
and the actual machine's readiness procedure before invoking them.

## Software checks
From pi-agent: `python -B -m unittest discover -s tests -v`.
From wobblescope-extension: `python -B -m unittest discover -v`.
These use synthetic/mocked inputs and temporary loopback servers. They do not
establish physical calibration or a validated installation on another printer.
Frame and toolhead clocks/scales differ; preserve each recording's quality flags
and valid report bands. A frame spectrum does not directly measure printed ringing.

## Links and license
The project page, printable release and film links will be added at release.
See LICENSE and NOTICE.md for attribution and the upstream/companion boundary.
