"""ph4-walkingpad Controller that picks its transport by GATT layout.

Imported lazily by WiLinkController: ph4-walkingpad is optional.

On the usual layout (service 0xFE00) it behaves exactly like ph4's
Controller. On the early A1 layout (see a1.py) it switches to telemetry-only:
status indications are reassembled before parsing, and the status query is
the only write that reaches GATT, as Write Without Response.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time

from ph4_walkingpad.pad import Controller

from .a1 import A1_STATUS_REQUEST, A1FrameAssembler, find_a1_characteristics

_LOGGER = logging.getLogger(__name__)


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

    async def connect(self, address=None):
        """Connect, unless run() already did and only hands over to ph4."""
        if self._reuse_connection:
            return True
        return await super().connect(address)

    async def run(self, address=None):
        """Connect, choose the transport from the GATT layout and subscribe.

        Any failure or cancellation, including during connect, closes the
        link before the original exception propagates. Otherwise an aborted
        attempt (e.g. a reconnect cancelled on unload) would leave the BLE
        link open with nobody owning it.
        """
        self.telemetry_only = False
        self._assembler.clear()
        try:
            await self.connect(address)
            chars = find_a1_characteristics(self.client.services)
            if chars is None:
                # Usual layout: ph4's own enumeration on this connection.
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
        except BaseException:
            await self._close_quietly()
            raise

    async def _close_quietly(self) -> None:
        """Close the link without masking the error that got us here."""
        client = self.client
        if client is None:
            return
        # Shielded: a second cancellation must not abort the disconnect.
        with contextlib.suppress(Exception):
            await asyncio.shield(client.disconnect())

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
