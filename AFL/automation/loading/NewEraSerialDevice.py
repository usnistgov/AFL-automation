"""Addressed RS-232 Basic-mode transport for New Era syringe pumps.

See the NE-1000 user manual (publication 1200-01), sections 10.2.2,
10.2.4 and 10.3. Safe mode uses a different packet format.
"""

import math
import re
import threading

from AFL.automation.loading.SerialDevice import SerialDevice
from AFL.automation.shared.exceptions import SerialCommsException

_BASIC_REPLY = re.compile(r"\x02([0-9]{1,2})([IWSPTUXA])([ -~]*)\x03")
_BASIC_COMMAND = re.compile(rb"([0-9]{1,2})(?:[A-Z][A-Z0-9 .:]*)?\r")


def _timeout(value):
    if not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError("New Era serial timeout must be finite and positive")


def _parse_reply(reply):
    match = _BASIC_REPLY.fullmatch(reply)
    if match is None:
        raise SerialCommsException(f"Invalid New Era Basic reply: {reply!r}")
    address, status, data = match.groups()
    return int(address), status, data


class PumpCommandError(SerialCommsException):
    """A complete addressed reply rejected a command or reported an alarm."""

    def __init__(self, response, status, data):
        self.response = response
        self.status = status
        self.data = data
        super().__init__(f"New Era command error or alarm: {response!r}")


class NewEraSerialDevice(SerialDevice):
    """Serialize complete exchanges on one shared Basic-mode connection.

    A failed exchange faults the connection rather than risking reuse of a
    stale reply. Complete, addressed pump errors don't lose synchronization.
    """

    def __init__(self, port, baudrate=19200, timeout=0.5, raw_writes=False):
        _timeout(timeout)
        super().__init__(port, baudrate, timeout, raw_writes)
        self._lock = threading.Lock()
        self._faulted = False

    def sendCommand(self, cmd, response=True, questionmarkOK=False, timeout: float = -1, debug=False):
        return self._exchange(cmd, response, questionmarkOK, timeout)

    def probe_address(self, address):
        # Discovery can skip a completely silent address. A partial or wrong
        # reply is not absence; never continue discovery on that bus.
        return bool(self._exchange(f"{address}ADR\r", True, False, -1, allow_empty=True))

    def _exchange(self, cmd, response, questionmark_ok, timeout, *, allow_empty=False):
        wire = cmd if isinstance(cmd, bytes) else cmd.encode("ascii")
        command = _BASIC_COMMAND.fullmatch(wire)
        if not command:
            raise ValueError("Expected one explicitly addressed New Era Basic command")
        if not response:
            raise ValueError("New Era commands require reading their acknowledgement")
        if timeout != -1:
            _timeout(timeout)

        with self._lock:
            if self._faulted:
                raise SerialCommsException("New Era exchange failed; reconnect before issuing more commands")
            port = self.serialport
            previous_timeout = port.timeout
            previous_write_timeout = port.write_timeout
            active_timeout = previous_timeout if timeout == -1 else timeout
            _timeout(active_timeout)
            self.busy = True
            try:
                try:
                    if timeout != -1:
                        port.timeout = timeout
                    port.write_timeout = active_timeout
                    if port.write(wire) != len(wire):
                        raise SerialCommsException("Incomplete New Era command write")
                    raw_reply = port.read_until(expected=b"\x03", size=512)
                    if not raw_reply and allow_empty:
                        return ""
                    try:
                        reply = raw_reply.decode("ascii")
                    except UnicodeDecodeError as exc:
                        raise SerialCommsException(f"Invalid New Era Basic reply: {raw_reply!r}") from exc
                    address, status, data = _parse_reply(reply)
                    if address != int(command[1]):
                        raise SerialCommsException(f"Wrong address in New Era reply: {reply!r}")
                finally:
                    if timeout != -1:
                        port.timeout = previous_timeout
                    port.write_timeout = previous_write_timeout
            except OSError as exc:
                self._faulted = True
                raise SerialCommsException(f"New Era serial exchange failed: {exc}") from exc
            except BaseException:
                self._faulted = True
                raise
            finally:
                self.busy = False

        if status == "A" or (data.startswith("?") and not questionmark_ok):
            raise PumpCommandError(reply, status, data)
        return reply
