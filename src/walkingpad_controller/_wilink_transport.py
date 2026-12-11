"""ph4-walkingpad Controller that picks its transport by GATT layout.

Imported lazily by WiLinkController: ph4-walkingpad is optional.

On the usual layout (service 0xFE00) it behaves exactly like ph4's
Controller; only if another service has FE01/FE02 as well does it bind and
subscribe the ones of 0xFE00 itself. On
the early A1 layout (see a1.py) it switches to telemetry-only: status
indications are reassembled before parsing, and the status query is the only
write that reaches GATT, as Write Without Response. Any other layout is
refused, so an unexpected service table never gets control commands.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time

from bleak import BleakClient
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import establish_connection
from ph4_walkingpad.pad import Controller

from .a1 import A1_STATUS_REQUEST, A1FrameAssembler, find_a1_characteristics
from .const import WILINK_COMMAND_CHAR_UUID, WILINK_SERVICE_UUID, WILINK_STATUS_CHAR_UUID
from .exceptions import ProtocolMismatchError

_LOGGER = logging.getLogger(__name__)

# Upper bound for closing the link after a failed or cancelled connect.
_CLEANUP_TIMEOUT_SECONDS = 10.0


# ph4 binds FE01/FE02 by these prefixes, not by the full UUID.
_PH4_CHAR_PREFIXES = ("0000fe01", "0000fe02")


def _has_wilink_chars_outside(services, wilink) -> bool:
    """Whether a service other than ``wilink`` has a characteristic ph4 would bind."""
    return any(
        char.uuid.lower().startswith(_PH4_CHAR_PREFIXES)
        for service in services
        if service is not wilink
        for char in service.characteristics
    )


def _wilink_service(services):
    """Return the 0xFE00 service, or None."""
    for service in services:
        if service.uuid.lower() == WILINK_SERVICE_UUID:
            return service
    return None


class TelemetryOnlyError(RuntimeError):
    """A control command was refused on a telemetry-only device."""


class WiLinkTransport(Controller):
    """ph4 Controller with the A1 telemetry-only variant and failure cleanup."""

    def __init__(self) -> None:
        super().__init__()
        self.log_messages_info = False
        # Set by run() from the GATT layout of the live connection.
        self.telemetry_only = False
        self._assembler = A1FrameAssembler()
        self._reuse_connection = False

    async def connect(self, address=None, disconnected_callback=None):
        """Connect, unless run() already did and only hands over to ph4.

        A BLEDevice is connected through bleak-retry-connector like the
        other backends. ph4's own connect is a single bare
        ``BleakClient.connect(timeout=10)``: no retries or backoff, no
        connection-slot handling, and Home Assistant logs a warning for it.
        ``disconnected_callback`` is handed to the BleakClient there; Bleak
        has no way to set it later. Plain addresses still go to ph4, which
        takes no callback.
        """
        if self._reuse_connection:
            return True
        address = address or self.address
        if not isinstance(address, BLEDevice):
            return await super().connect(address)
        self.client = None
        self.client = await establish_connection(
            BleakClient,
            address,
            address.name or address.address,
            disconnected_callback=disconnected_callback,
        )
        return True

    async def run(self, address=None, disconnected_callback=None):
        """Connect, choose the transport from the GATT layout and subscribe.

        ``disconnected_callback`` goes to connect(); Bleak calls it with the
        client once the link is gone, also after a failed attempt here.

        Any failure or cancellation, including during connect, closes the
        link before the original exception propagates. Otherwise an aborted
        attempt (e.g. a reconnect cancelled on unload) would leave the BLE
        link open with nobody owning it. As before, ph4 only logs a failed
        subscription on the 0xFE00 layout and the connection stands, unless
        the link is gone by then: that raises BleakError like any other
        failed attempt instead of reporting a dead connection as up.
        """
        self.telemetry_only = False
        self._assembler.clear()
        try:
            await self._connect_and_subscribe(address, disconnected_callback)
            if self.client is None or not self.client.is_connected:
                raise BleakError("WiLink: link dropped right after connecting")
        except BaseException:
            await self._close_quietly()
            raise

    async def _connect_and_subscribe(self, address, disconnected_callback) -> None:
        """The body of run(): connect, pick the layout, subscribe."""
        await self.connect(address, disconnected_callback)
        services = list(self.client.services)
        chars = find_a1_characteristics(services)
        if chars is None:
            wilink = _wilink_service(services)
            if wilink is None:
                raise ProtocolMismatchError(
                    "No supported WiLink GATT layout (neither service 0xFE00 "
                    "nor the early A1 layout under 0xFEE7)"
                )
            if _has_wilink_chars_outside(services, wilink):
                await self._run_on_fe00(wilink)
                return
            # Usual layout: ph4's own enumeration on this connection. It
            # swallows a failed subscription, so run() checks the link after.
            self._reuse_connection = True
            try:
                await super().run(address)
            finally:
                self._reuse_connection = False
            return
        _LOGGER.info(
            "WiLink: early A1 layout (service 0xFEE7); telemetry only, "
            "control commands are disabled"
        )
        self.telemetry_only = True
        self.char_fe01, self.char_fe02 = chars
        await self.client.start_notify(self.char_fe01, self.notif_handler)

    async def _run_on_fe00(self, wilink) -> None:
        """Bind FE01/FE02 of service 0xFE00 when another service has them too.

        ph4 binds both by UUID across all services, so it could subscribe to
        or write to the other service's characteristic.
        """
        status = command = None
        for char in wilink.characteristics:
            if char.uuid.lower() == WILINK_STATUS_CHAR_UUID:
                status = char
            elif char.uuid.lower() == WILINK_COMMAND_CHAR_UUID:
                command = char
        if status is None or command is None:
            raise BleakError("Service 0xFE00 lacks FE01 or FE02")
        self.char_fe01, self.char_fe02 = status, command
        await self.client.start_notify(status, self.notif_handler)

    async def _close_quietly(self) -> None:
        """Close the link without masking the error that got us here.

        The disconnect runs to completion (bounded) even if this task is
        cancelled again meanwhile; that cancellation is re-raised afterwards.
        """
        client = self.client
        if client is None:
            return
        disconnect = asyncio.ensure_future(client.disconnect())
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _CLEANUP_TIMEOUT_SECONDS
        cancelled_again = False
        while not disconnect.done():
            remaining = deadline - loop.time()
            if remaining <= 0:
                _LOGGER.warning("WiLink: closing the link timed out")
                disconnect.cancel()
                break
            try:
                # wait() never cancels the disconnect itself.
                await asyncio.wait({disconnect}, timeout=remaining)
            except asyncio.CancelledError:
                cancelled_again = True
        if disconnect.done() and not disconnect.cancelled():
            with contextlib.suppress(Exception):
                disconnect.result()
        if cancelled_again:
            raise asyncio.CancelledError

    def notif_handler(self, sender, data):
        """Parse a status frame; on the A1 reassemble it from fragments first."""
        if not self.telemetry_only:
            return super().notif_handler(sender, data)
        for frame in self._assembler.feed(data):
            super().notif_handler(sender, bytearray(frame))
        return None

    async def send_cmd_raw(self, cmd):
        """Write ``cmd``; on the A1 only the status query, without response."""
        if not self.telemetry_only:
            return await super().send_cmd_raw(cmd)
        if bytes(cmd) != A1_STATUS_REQUEST:
            raise TelemetryOnlyError(
                "This device supports telemetry only; control commands are disabled"
            )
        self.last_raw_cmd = cmd
        self.last_cmd_time = time.time()
        return await self.client.write_gatt_char(self.char_fe02, cmd, response=False)
