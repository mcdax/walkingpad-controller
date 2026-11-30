"""Early A1 (WPA1F, 2019) WiLink variant: GATT layout and status framing.

This early A1 speaks the WiLink status protocol but not over service
``0xFE00``: FE01 (status, notify/indicate) and FE02 (commands, Write Without
Response only) sit under service ``0xFEE7``. It rejects Write Requests and
splits a 20-byte status frame across several indications.

Only the status query has been verified on hardware, so the transport for
this layout is telemetry-only: every other command is refused before it
reaches GATT. The layout, not the advertised name, selects it.

This module does not import ph4-walkingpad, so detection works without the
optional WiLink dependency.
"""

from __future__ import annotations

from collections.abc import Iterable

from .const import (
    A1_SERVICE_UUID,
    WILINK_COMMAND_CHAR_UUID,
    WILINK_SERVICE_UUID,
    WILINK_STATUS_CHAR_UUID,
)

# The only command written to an A1: "ask stats" (ph4 Controller.ask_stats).
A1_STATUS_REQUEST = bytes.fromhex("f7a20000a2fd")

# Current-status frame: F8 A2 <16 bytes> <checksum> FD, checksum is the
# low byte of the sum of bytes 1..17.
A1_STATUS_FRAME_SIZE = 20
_STATUS_HEADER = b"\xf8\xa2"
_FRAME_END = 0xFD


def _find_characteristic(service, uuid: str):
    for char in service.characteristics:
        if char.uuid.lower() == uuid:
            return char
    return None


def find_a1_characteristics(services: Iterable) -> tuple | None:
    """Return ``(status_char, command_char)`` if ``services`` is the A1 layout.

    The layout is: no WiLink service ``0xFE00``, and service ``0xFEE7`` with
    FE01 (notify or indicate) and FE02 (Write Without Response). Anything
    else, including a device that has both services, returns None.

    Args:
        services: Bleak services (``BleakClient.services``) of a connected
            device.
    """
    services = list(services)
    uuids = {service.uuid.lower() for service in services}
    if WILINK_SERVICE_UUID in uuids:
        return None
    for service in services:
        if service.uuid.lower() != A1_SERVICE_UUID:
            continue
        status = _find_characteristic(service, WILINK_STATUS_CHAR_UUID)
        command = _find_characteristic(service, WILINK_COMMAND_CHAR_UUID)
        if (
            status is not None
            and command is not None
            and {"notify", "indicate"}.intersection(status.properties)
            and "write-without-response" in command.properties
        ):
            return status, command
    return None


def is_a1_layout(services: Iterable) -> bool:
    """Whether ``services`` is the early A1 layout (see find_a1_characteristics)."""
    return find_a1_characteristics(services) is not None


class A1FrameAssembler:
    """Reassemble current-status frames split across indications.

    Feed every indication to :meth:`feed`; it returns the complete,
    checksum-valid status frames found so far. Noise and corrupt frames are
    skipped, and the buffer never grows beyond one frame.
    """

    def __init__(self) -> None:
        self._buffer = bytearray()

    def __len__(self) -> int:
        return len(self._buffer)

    def clear(self) -> None:
        """Drop a partial frame (e.g. on a new connection)."""
        self._buffer.clear()

    def feed(self, data: bytes | bytearray) -> list[bytes]:
        """Add ``data`` and return the complete frames it completed."""
        buf = self._buffer
        buf.extend(data)
        frames: list[bytes] = []
        while buf:
            start = buf.find(_STATUS_HEADER)
            if start < 0:
                # Keep a header byte that may be split from the next one.
                buf[:] = buf[-1:] if buf[-1] == _STATUS_HEADER[0] else b""
                break
            del buf[:start]
            if len(buf) < A1_STATUS_FRAME_SIZE:
                break
            frame = bytes(buf[:A1_STATUS_FRAME_SIZE])
            if frame[-1] != _FRAME_END or sum(frame[1:-2]) & 0xFF != frame[-2]:
                # Not a frame start after all; resync after this byte.
                del buf[0]
                continue
            del buf[:A1_STATUS_FRAME_SIZE]
            frames.append(frame)
        return frames
