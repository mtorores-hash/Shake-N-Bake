"""Time Klipper sweep responses using the Pi's monotonic clock."""

import math
import re
import threading
import time

from toolhead import WebSocket

FREQUENCY = re.compile(r'testing frequency (\d+) hz', re.IGNORECASE)


def record_marker(message, stamp, markers, capture_id=None):
    message = message.strip().removeprefix('//').strip().lower()
    for axis in ('x', 'y'):
        if capture_id:
            start = message == f'snb_sweep_{capture_id} {axis} start'
            end = message == f'snb_sweep_{capture_id} {axis} end'
        else:
            start = f'testing {axis} resonances' in message
            end = f'generating {axis} graph' in message or f'sweep {axis} complete' in message
        if start:
            markers.setdefault(axis + '_start', stamp)
        if end and markers.get(axis + '_start', math.inf) < stamp:
            markers.setdefault(axis + '_end', stamp)
    frequency = FREQUENCY.search(message)
    if frequency:
        for axis in ('x', 'y'):
            if markers.get(axis + '_start', math.inf) <= stamp < markers.get(axis + '_end', math.inf):
                markers.setdefault(axis + '_frequencies', {}).setdefault(frequency[1], stamp)


def sweep_markers(rows, markers, since):
    """Read legacy macro responses that use printer wall-clock timestamps."""
    for row in rows:
        stamp = row.get('time')
        if row.get('type') == 'response' and type(stamp) in (int,float) and stamp >= since:
            record_marker(row['message'],stamp,markers)


class PiSweepEvents:
    """Listen for live Klipper responses and timestamp them on receipt."""

    def __init__(self, printer, capture_id, markers, last_axis):
        self.markers = markers
        self.capture_id = capture_id
        self.last_axis = last_axis
        self.error = None
        self.closed = threading.Event()
        self.finished = threading.Event()
        self.socket = WebSocket(printer, '/websocket')
        # Klipper can spend over a minute processing CSV data between responses.
        self.socket.sock.settimeout(None)
        self.thread = threading.Thread(target=self._listen, daemon=True)
        self.thread.start()

    def _listen(self):
        try:
            while not self.closed.is_set():
                response = self.socket.recv()
                stamp = time.monotonic()
                if response.get('method') != 'notify_gcode_response':
                    continue
                params = response.get('params')
                if not isinstance(params,list) or not params or not isinstance(params[0],str):
                    continue
                for line in params[0].splitlines():
                    record_marker(line,stamp,self.markers,self.capture_id)
                if self.last_axis+'_end' in self.markers:
                    self.finished.set()
        except (OSError, ValueError, TypeError) as exc:
            if not self.closed.is_set():
                self.error = str(exc)
            self.finished.set()

    def close(self, wait_for_end=False):
        if wait_for_end:
            self.finished.wait(2)
        self.closed.set()
        self.socket.close()
        self.thread.join(2)


def capture_coverage(session, markers, local_commands, expected_end_hz):
    ranges = [sensor.get('samples', []) for sensor in session['sensors']]
    if not ranges or any(not samples for samples in ranges):
        return False
    low = max(samples[0][0] for samples in ranges)
    high = min(samples[-1][0] for samples in ranges)
    return bool(local_commands) and all(
        command.get('end') is not None
        and command.get('start') is not None
        and low <= command['start'] < command['end'] <= high
        and str(expected_end_hz) in markers.get(axis+'_frequencies', {})
        for axis,command in local_commands.items()
    )
