"""Linux Pi transport for the W3 TCA9548A / ADXL345 wiring."""

from contextlib import ExitStack, contextmanager
from pathlib import Path
import sys

from .acquisition import AcquisitionUnavailable, Edge, SITES


I2C_FUNCTIONS = ("SMBUS_WRITE_BYTE", "SMBUS_READ_BYTE_DATA", "SMBUS_WRITE_BYTE_DATA", "SMBUS_READ_I2C_BLOCK")


def _bindings():
    try:
        import gpiod
        from gpiod.line import Clock, Direction, Edge as GpioEdge
        from smbus2 import I2cFunc, SMBus
    except (ImportError, OSError) as exc:
        raise AcquisitionUnavailable("Live capture requires smbus2 and the official libgpiod 2.x Python bindings") from exc
    if not callable(getattr(gpiod, "request_lines", None)) or not callable(getattr(gpiod, "LineSettings", None)):
        raise AcquisitionUnavailable("The installed gpiod Python binding lacks the official 2.x line request API")
    return gpiod, Clock, Direction, GpioEdge, I2cFunc, SMBus


def binding_issue():
    """Check Python binding compatibility without opening I2C or GPIO devices."""
    try:
        _bindings()
    except AcquisitionUnavailable as exc:
        return str(exc)
    return None


def _require_adapter_functions(bus, flags, bus_number):
    missing = [name for name in I2C_FUNCTIONS if not bus.funcs & getattr(flags, name)]
    if missing:
        raise AcquisitionUnavailable(f"/dev/i2c-{bus_number} lacks required adapter functions: {', '.join(missing)}")


class PiTransport:
    def __init__(self, bus, request, mux_address):
        self.bus = bus
        self.request = request
        self.mux_address = mux_address
        self.sensor_address = 0x53

    def select(self, channel):
        # TCA9548A takes effect on STOP; finish this transaction before ADXL access.
        self.bus.write_byte(self.mux_address, 1 << channel)

    def deselect(self):
        self.bus.write_byte(self.mux_address, 0)

    def read_register(self, address):
        return self.bus.read_byte_data(self.sensor_address, address)

    def write_register(self, address, value):
        self.bus.write_byte_data(self.sensor_address, address, value)

    def read_block(self, address, length):
        # A repeated START and coherent read, followed by STOP to pop this row.
        return bytes(self.bus.read_i2c_block_data(self.sensor_address, address, length))

    def read_edges(self, timeout_s):
        if not self.request.wait_edge_events(timeout=timeout_s):
            return []
        return [Edge(event.timestamp_ns, event.line_offset, event.line_seqno, event.global_seqno)
                for event in self.request.read_edge_events(max_events=256)]


@contextmanager
def open_pi_transport(bus_number, gpiochip, mux_address):
    if sys.platform != "linux":
        raise AcquisitionUnavailable("Live Pi capture requires Linux I2C and GPIO character devices")
    from fcntl import LOCK_EX, LOCK_NB, flock
    gpiod, Clock, Direction, GpioEdge, I2cFunc, SMBus = _bindings()

    for address in (mux_address, 0x53):
        driver = Path(f"/sys/bus/i2c/devices/{bus_number}-{address:04x}/driver")
        if driver.is_symlink():
            raise AcquisitionUnavailable(f"I2C address 0x{address:02x} is owned by a kernel driver")

    with ExitStack() as owned:
        try:
            bus = owned.enter_context(SMBus(force=False))
            bus.open(bus_number)
            _require_adapter_functions(bus, I2cFunc, bus_number)
        except (OSError, ValueError) as exc:
            raise AcquisitionUnavailable(f"Could not open I2C adapter /dev/i2c-{bus_number}: {exc}") from exc
        try:
            flock(bus.fd, LOCK_EX | LOCK_NB)
        except OSError as exc:
            raise AcquisitionUnavailable(f"Could not exclusively claim /dev/i2c-{bus_number}: {exc}") from exc
        try:
            lines = {
                gpio: gpiod.LineSettings(direction=Direction.INPUT, edge_detection=GpioEdge.RISING,
                                         event_clock=Clock.MONOTONIC)
                for _, _, gpio in SITES
            }
            request = gpiod.request_lines(gpiochip, consumer="shake-n-bake-fifo",
                                          config=lines, event_buffer_size=1024)
            owned.callback(request.release)
        except (OSError, ValueError) as exc:
            raise AcquisitionUnavailable(f"Could not request watermark GPIO lines from {gpiochip}: {exc}") from exc
        yield PiTransport(bus, request, mux_address)
