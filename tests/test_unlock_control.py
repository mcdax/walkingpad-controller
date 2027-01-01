"""Pads that grant control only after the supplement unlock (KS-AP-ZF3)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from walkingpad_controller import FTMSController, ftms
from walkingpad_controller.const import (
    DEVICE_NAME_UUID,
    FTMS_CONTROL_POINT_UUID,
    SUPPLEMENT_SERVICE_UUID,
    SUPPLEMENT_WRITE_UUID,
)


class LockedPad:
    """Replays a KS-Z3F (firmware V0.0.4) as seen through an ESPHome proxy."""

    is_connected = True

    def __init__(self, locked=True, name=b"KS-AP-ZF3", answers_unlock=True, lost=0):
        self.locked, self.name, self.answers_unlock = locked, name, answers_unlock
        self.lost = lost  # Control Point answers that never arrive
        self.handlers: dict = {}
        self.log: list[tuple[str, bytes, bool]] = []
        write = SimpleNamespace(
            uuid=SUPPLEMENT_WRITE_UUID, handle=77, properties=["write-without-response"]
        )
        service = SimpleNamespace(
            uuid=SUPPLEMENT_SERVICE_UUID,
            characteristics=[write],
            get_characteristic=lambda uuid: write if uuid == write.uuid else None,
        )
        fm = SimpleNamespace(uuid=ftms.FTMS_SERVICE_UUID, characteristics=[])

        class Services(list):
            def get_service(self, uuid):
                return next((s for s in self if s.uuid == uuid), None)

            def get_characteristic(self, uuid):
                return None

        self.services = Services([fm, service])

    async def start_notify(self, uuid, handler):
        self.handlers[uuid] = handler

    async def stop_notify(self, uuid):
        self.handlers.pop(uuid, None)

    async def disconnect(self):
        self.is_connected = False

    async def read_gatt_char(self, uuid):
        if uuid == DEVICE_NAME_UUID:
            return bytearray(self.name)
        raise ftms.BleakError("not readable")

    async def write_gatt_char(self, uuid, data, response):
        data = bytes(data)
        self.log.append((uuid, data, response))
        if uuid == SUPPLEMENT_WRITE_UUID:
            # Token for "-ZF3": nonce, then key + nonce (little endian).
            key = int.from_bytes(b"-ZF3", "little") + data[3]
            if self.answers_unlock and data[4:8] == key.to_bytes(4, "little"):
                self.locked = False
                self.handlers[ftms.SUPPLEMENT_NOTIFY_UUID](0, bytearray.fromhex("718000f1"))
        elif uuid == FTMS_CONTROL_POINT_UUID and self.lost:
            self.lost -= 1
        elif uuid == FTMS_CONTROL_POINT_UUID and not self.locked:
            self.handlers[uuid](0, bytearray([0x80, data[0], 0x01]))


def connect(monkeypatch, pad, name="WalkingPad Z3") -> FTMSController:
    async def establish_connection(*args, **kwargs):
        return pad

    monkeypatch.setattr(ftms, "establish_connection", establish_connection)
    monkeypatch.setattr(ftms, "_CP_ACK_TIMEOUT", 0.05)
    monkeypatch.setattr(ftms, "_CONTROL_RETRY_TIMEOUT", 0.05)
    monkeypatch.setattr(ftms, "_SUPPLEMENT_TIMEOUT", 0.05)
    c = FTMSController()
    c._telemetry_check_timeout = 0.01
    device = SimpleNamespace(name=None, address="AA:BB:CC:DD:EE:FF")
    asyncio.run(c.connect(device, name))  # type: ignore[arg-type]
    return c


def frames(pad, uuid):
    return [data for u, data, _ in pad.log if u == uuid]


def test_locked_pad_is_unlocked_and_control_requested_again(monkeypatch) -> None:
    pad = LockedPad()
    c = connect(monkeypatch, pad)
    assert not pad.locked
    # First try, one repeat, then again after the unlock.
    assert frames(pad, FTMS_CONTROL_POINT_UUID) == [b"\x00"] * 3
    assert c._has_control
    # The display name doesn't hide the model: key and stop rule use 0x2A00.
    assert c._ble_name == "KS-AP-ZF3"
    assert c.capabilities.pause_before_stop
    # The characteristic only offers Write Without Response.
    assert [r for u, _, r in pad.log if u == SUPPLEMENT_WRITE_UUID] == [False]


def test_pad_that_grants_control_is_never_unlocked(monkeypatch) -> None:
    pad = LockedPad(locked=False)
    connect(monkeypatch, pad)
    assert frames(pad, FTMS_CONTROL_POINT_UUID) == [b"\x00"]
    assert frames(pad, SUPPLEMENT_WRITE_UUID) == []


def test_one_lost_answer_does_not_unlock(monkeypatch) -> None:
    pad = LockedPad(locked=False, name=b"KS-AP-RQ3", lost=1)
    c = connect(monkeypatch, pad)
    assert frames(pad, FTMS_CONTROL_POINT_UUID) == [b"\x00"] * 2
    assert frames(pad, SUPPLEMENT_WRITE_UUID) == []
    assert not c._supplement_unlocked


@pytest.mark.parametrize("kwargs", [{"name": b"Treadmill"}, {"answers_unlock": False}])
def test_connect_survives_without_an_unlock(monkeypatch, kwargs) -> None:
    pad = LockedPad(**kwargs)
    c = connect(monkeypatch, pad)
    assert c.connected
    assert pad.locked
