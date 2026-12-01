"""Offline Basic-mode regression tests; no serial port is opened."""

from importlib import import_module
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from AFL.automation.loading.NE1kSyringePump import NE1kSyringePump
from AFL.automation.shared.exceptions import NoDeviceFoundException, SerialCommsException


@pytest.fixture
def fake_serial(monkeypatch):
    port = Mock(timeout=0.5, write_timeout=None)
    port.write.side_effect = len
    # The legacy reader also got a reply, but only after waiting for a newline.
    replies = iter([])

    def queue(*frames):
        nonlocal replies
        replies = iter(frames)

    def read(*args, **kwargs):
        return next(replies)

    port.readline.side_effect = read
    port.read_until.side_effect = read
    factory = Mock(return_value=port)
    module = import_module("AFL.automation.loading.SerialDevice")
    monkeypatch.setattr(module, "serial", SimpleNamespace(Serial=factory))
    return port, queue, factory


def test_pump_uses_etx_for_basic_replies(fake_serial):
    port, queue, _ = fake_serial
    queue(b"\x0210S10\x03", b"\x0210S\x03", b"\x0210S\x03", b"\x0210S14.60\x03")
    NE1kSyringePump("fake", 14.6, 10, pumpid=10)
    assert port.write.call_args_list == [
        call(b"10ADR\r"), call(b"10STP\r"), call(b"10DIA 14.60\r"), call(b"10DIA\r")
    ]
    port.readline.assert_not_called()
    assert port.read_until.call_count == 4
    assert all(args.kwargs["expected"] == b"\x03" for args in port.read_until.call_args_list)


def test_discovery_skips_empty_replies_and_handles_single_digit_address(fake_serial):
    port, queue, _ = fake_serial
    queue(b"", b"", b"\x022S2\x03", b"\x022S\x03", b"\x022S\x03", b"\x022S14.60\x03",
          b"\x022S1.20MH\x03", b"\x022WI0.0W2.50ML\x03")
    pump = NE1kSyringePump("fake", 14.6, 10)
    assert pump.pumpid == 2
    assert port.write.call_args_list[:3] == [call(b"0ADR\r"), call(b"1ADR\r"), call(b"2ADR\r")]
    assert pump.getRate() == pytest.approx(0.02)
    assert pump.getStatus() == ("W", 0.0, 2.5)


def test_no_reply_at_explicit_address_closes_owned_port(fake_serial):
    port, queue, _ = fake_serial
    queue(b"")
    with pytest.raises(NoDeviceFoundException):
        NE1kSyringePump("fake", 14.6, 10, pumpid=10)
    port.write.assert_called_once_with(b"10ADR\r")
    port.close.assert_called_once_with()


def test_daisy_chain_shares_transport_but_validates_each_address(fake_serial):
    port, queue, factory = fake_serial
    queue(b"\x0210S10\x03", b"\x0210S\x03", b"\x0210S\x03", b"\x0210S14.60\x03",
          b"\x0211S11\x03", b"\x0211S\x03", b"\x0211S\x03", b"\x0211S14.60\x03",
          b"\x0210S1.20MM\x03")
    first = NE1kSyringePump("fake", 14.6, 10, pumpid=10)
    second = NE1kSyringePump("fake", 14.6, 10, pumpid=11, daisy_chain=first)
    assert first.serial_device is second.serial_device
    factory.assert_called_once()
    with pytest.raises(SerialCommsException):
        second.getRate()
    with pytest.raises(SerialCommsException):
        first.getRate()
    port.write.assert_called_with(b"11RAT\r")
    assert port.write.call_count == 9
    port.close.assert_not_called()


@pytest.mark.parametrize("reply", [b"", b"\x0210S1.20MM", b"junk\x03", b"\x0210S\xff\x03"])
def test_runtime_bad_frame_faults_bus_and_restores_timeout(fake_serial, reply):
    port, queue, _ = fake_serial
    queue(b"\x0210S10\x03", b"\x0210S\x03", b"\x0210S\x03", b"\x0210S14.60\x03", reply)
    device = NE1kSyringePump("fake", 14.6, 10, pumpid=10).serial_device
    with pytest.raises(SerialCommsException):
        device.sendCommand("10RAT\r", timeout=0.25)
    assert port.timeout == 0.5
    assert not device.busy
    with pytest.raises(SerialCommsException):
        device.sendCommand("10RAT\r")
    assert port.write.call_count == 5


def test_already_stopped_does_not_mask_other_stop_errors(fake_serial):
    port, queue, _ = fake_serial
    queue(b"\x0210S10\x03", b"\x0210S?NA\x03", b"\x0210S\x03", b"\x0210S14.60\x03",
          b"\x0210I?NA\x03", b"\x0210A?R\x03", b"\x0210S1.20MM\x03")
    pump = NE1kSyringePump("fake", 14.6, 10, pumpid=10)
    for error in ("I.*NA", "A.*R"):
        with pytest.raises(SerialCommsException, match=error):
            pump.stop()
    assert pump.getRate() == 1.2  # Complete addressed errors did not desynchronize the bus.
    assert port.write.call_count == 7


@pytest.mark.parametrize("operation", ["write", "read_until"])
def test_io_failure_faults_bus_and_restores_timeouts(fake_serial, operation):
    port, queue, _ = fake_serial
    queue(b"\x0210S\x03", b"\x0210S\x03", b"\x0210S\x03", b"\x0210S14.60\x03")
    device = NE1kSyringePump("fake", 14.6, 10, pumpid=10).serial_device

    def fail(*args, **kwargs):
        assert port.timeout == port.write_timeout == 0.25
        raise OSError("serial link lost")

    getattr(port, operation).side_effect = fail
    with pytest.raises(SerialCommsException, match="serial link lost"):
        device.sendCommand("10RAT\r", timeout=0.25)
    assert port.timeout == 0.5
    assert port.write_timeout is None
    assert not device.busy
    with pytest.raises(SerialCommsException, match="reconnect"):
        device.sendCommand("10RAT\r")
    assert port.write.call_count == 5


def test_short_write_faults_bus_without_reading_or_replaying(fake_serial):
    port, queue, _ = fake_serial
    queue(b"\x0210S10\x03", b"\x0210S\x03", b"\x0210S\x03", b"\x0210S14.60\x03")
    pump = NE1kSyringePump("fake", 14.6, 10, pumpid=10)
    port.write.side_effect = lambda wire: len(wire) - 1
    for _ in range(2):
        with pytest.raises(SerialCommsException):
            pump.getRate()
    assert port.write.call_count == 5
    assert port.read_until.call_count == 4


@pytest.mark.parametrize("command", ["ADR\r", "*ADR\r", "100ADR\r", "10 0ADR\r", "10RAT\r11RAT\r"])
def test_invalid_address_or_multiple_commands_do_not_write(fake_serial, command):
    port, queue, _ = fake_serial
    queue(b"\x0210S\x03", b"\x0210S\x03", b"\x0210S\x03", b"\x0210S14.60\x03")
    device = NE1kSyringePump("fake", 14.6, 10, pumpid=10).serial_device
    with pytest.raises(ValueError):
        device.sendCommand(command)
    with pytest.raises(ValueError):
        device.sendCommand("10RAT\r", response=False)
    assert port.write.call_count == 4


def test_legacy_serial_device_still_reads_newline(fake_serial):
    port, queue, _ = fake_serial
    queue(b"Position is 2\r\n")
    module = import_module("AFL.automation.loading.SerialDevice")
    assert module.SerialDevice("fake").sendCommand("CP\r") == "Position is 2\r\n"
    port.write.assert_called_once_with(b"CP\r")
    port.readline.assert_called_once_with()
    port.read_until.assert_not_called()
