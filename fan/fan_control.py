#!/usr/bin/env python3
"""Prepared EP-0163 on/off controller; not installed or hardware-qualified.

BCM14 / physical8 is the manufacturer's PWM-control connection. Constant low
and high implement its documented 0% and 100% endpoints without software PWM.
Use the native thermal overlay instead when suitable; never run both owners.
"""
import argparse
import math
from pathlib import Path
import signal
import sys
import time

FAN_BCM = 14
CPU_TEMP = Path('/sys/class/thermal/thermal_zone0/temp')


def next_state(current_on, temperature_c, on_c, off_c):
    if not math.isfinite(temperature_c):
        raise ValueError('CPU temperature must be finite')
    if temperature_c >= on_c:
        return True
    if temperature_c <= off_c:
        return False
    return current_on


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--on-c', type=float, default=50.0)
    parser.add_argument('--off-c', type=float, default=45.0)
    parser.add_argument('--always-on', action='store_true')
    parser.add_argument('--simulate', type=float, nargs='+', metavar='TEMP_C',
                        help='offline temperatures; does not import/access GPIO')
    args = parser.parse_args(argv)
    if not all(map(math.isfinite, (args.on_c, args.off_c))):
        parser.error('thresholds must be finite')
    if args.off_c >= args.on_c:
        parser.error('--off-c must be lower than --on-c')
    return args


def main(argv=None):
    args = parse_args(argv)
    # Explicit starting state: on until a valid reading reaches the off boundary.
    state = True
    if args.simulate is not None:
        for temp in args.simulate:
            state = True if args.always_on else next_state(
                state, temp, args.on_c, args.off_c)
            print(f'{temp:g}C fan={"ON" if state else "OFF"}')
        return 0

    try:
        import RPi.GPIO as GPIO
    except ImportError:
        print('RPi.GPIO unavailable; no automatic installation attempted.', file=sys.stderr)
        return 1

    def stop(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    GPIO.setmode(GPIO.BCM)
    GPIO.setup(FAN_BCM, GPIO.OUT, initial=GPIO.HIGH)
    print(f'EP-0163 BCM{FAN_BCM}: always-on' if args.always_on else
          f'EP-0163 BCM{FAN_BCM}: on>={args.on_c:g}C off<={args.off_c:g}C',
          flush=True)
    try:
        while True:
            if not args.always_on:
                temp = float(CPU_TEMP.read_text(encoding='ascii').strip()) / 1000.0
                wanted = next_state(state, temp, args.on_c, args.off_c)
                if wanted != state:
                    GPIO.output(FAN_BCM, GPIO.HIGH if wanted else GPIO.LOW)
                    state = wanted
                    print(f'{temp:.1f}C fan={"ON" if state else "OFF"}', flush=True)
            time.sleep(2.0)
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError) as exc:
        print(f'Temperature read failed: {exc}', file=sys.stderr)
        return 1
    finally:
        # Intentional final state; cleanup would return the pin to an input.
        # No promise is made about reboot, power loss or another process owner.
        GPIO.output(FAN_BCM, GPIO.HIGH)
        print('Leaving fan control HIGH; no GPIO.cleanup reset.', flush=True)


if __name__ == '__main__':
    raise SystemExit(main())
