"""Exceptions raised by walkingpad-controller."""

from __future__ import annotations

from bleak.exc import BleakError


class ProtocolMismatchError(BleakError):
    """The connected device lacks the GATT service of the chosen protocol.

    Raised by a backend once the link is up (the device was reachable) but
    its service table does not fit the protocol it was connected with. A
    ``BleakError``, so callers that treat connection failures alike need no
    change; ``WalkingPadController.connect()`` uses it to detect a stale
    protocol passed to ``set_known_protocol()`` and probes again.
    """


class UnknownProtocolError(RuntimeError):
    """The device was reachable but offers none of the supported protocols.

    Not a ``BleakError``: retrying the connection will not help. It is a
    ``RuntimeError`` as in earlier versions, which raised a plain
    ``RuntimeError("Unknown protocol ...")`` here.
    """
