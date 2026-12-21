"""Check documented peripheral APIs without opening hardware devices."""

from enum import IntFlag
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from snb_pi.acquisition import AcquisitionUnavailable, Edge, SITES
from snb_pi import hardware


class Flags(IntFlag):
    SMBUS_WRITE_BYTE = 1
    SMBUS_READ_BYTE_DATA = 2
    SMBUS_WRITE_BYTE_DATA = 4
    SMBUS_READ_I2C_BLOCK = 8


class Bus:
    def __init__(self, functions=15, open_error=None):
        self.funcs = functions
        self.open_error = open_error
        self.fd = None
        self.closed = False
        self.commands = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.closed = True

    def open(self, bus):
        self.fd = 19
        self.number = bus
        if self.open_error:
            raise self.open_error

    def write_byte(self, address, value):
        self.commands.append(("single", address, value))

    def read_i2c_block_data(self, address, register, length):
        self.commands.append(("i2c-block", address, register, length))
        return [0] * length


class HardwareContractTests(unittest.TestCase):
    def setUp(self):
        self.lock_call = Mock()
        self.request = Mock()
        self.gpiod = SimpleNamespace(request_lines=Mock(return_value=self.request), LineSettings=Mock(side_effect=SimpleNamespace))

    def transport(self, bus):
        self.constructor = Mock(return_value=bus)
        bindings = (self.gpiod, SimpleNamespace(MONOTONIC="monotonic"), SimpleNamespace(INPUT="input"),
                    SimpleNamespace(RISING="rising"), Flags, self.constructor)
        patches = (
            patch.object(hardware.sys, "platform", "linux"), patch.object(hardware, "_bindings", return_value=bindings),
            patch.object(hardware.Path, "is_symlink", return_value=False),
            patch.dict("sys.modules", {"fcntl": SimpleNamespace(LOCK_EX=1, LOCK_NB=2, flock=self.lock_call)}),
        )
        for edit in patches:
            edit.start()
            self.addCleanup(edit.stop)
        return hardware.open_pi_transport(1, "/dev/gpiochip0", 0x70)

    def test_public_apis_separate_mux_stop_from_fifo_read_and_use_kernel_event_identity(self):
        bus = Bus()
        self.request.wait_edge_events.return_value = True
        self.request.read_edge_events.return_value = [SimpleNamespace(timestamp_ns=4300, line_offset=17,
                                                                     line_seqno=5, global_seqno=41)]
        with self.transport(bus) as transport:
            transport.select(2)
            self.assertEqual(transport.read_block(0x32, 6), b"\x00" * 6)
            self.assertEqual(transport.read_edges(0.1), [Edge(4300, 17, 5, 41)])
            transport.deselect()
        self.constructor.assert_called_once_with(force=False)
        self.lock_call.assert_called_once_with(19, 3)
        self.request.wait_edge_events.assert_called_once_with(timeout=0.1)
        self.request.read_edge_events.assert_called_once_with(max_events=256)
        self.assertEqual(bus.commands, [("single", 0x70, 4), ("i2c-block", 0x53, 0x32, 6), ("single", 0x70, 0)])
        line_args = self.gpiod.request_lines.call_args.kwargs
        self.assertEqual(set(line_args["config"]), {gpio for _, _, gpio in SITES})
        self.assertEqual(line_args["config"][17].event_clock, "monotonic")
        self.request.release.assert_called_once()
        self.assertTrue(bus.closed)

    def test_unsupported_adapter_closes_before_requesting_gpio_or_starting_traffic(self):
        bus = Bus(functions=7)
        with self.assertRaisesRegex(AcquisitionUnavailable, "SMBUS_READ_I2C_BLOCK"):
            with self.transport(bus):
                self.fail("Unsupported adapter was used")
        self.assertTrue(bus.closed)
        self.assertEqual(bus.commands, [])
        self.gpiod.request_lines.assert_not_called()

    def test_partial_adapter_open_releases_descriptor_and_reports_stage(self):
        bus = Bus(open_error=OSError("could not read I2C capabilities"))
        with self.assertRaisesRegex(AcquisitionUnavailable, "Could not open I2C adapter /dev/i2c-1"):
            with self.transport(bus):
                self.fail("Unusable adapter was opened")
        self.assertTrue(bus.closed)
        self.gpiod.request_lines.assert_not_called()
