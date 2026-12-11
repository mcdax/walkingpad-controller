"""Early A1 (WPA1F) telemetry-only WiLink variant; no Bluetooth adapter is used.

Ported from hass-walkingpad PR #27 by @toper777 and extended: detection by
GATT layout, cleanup on cancellation, naming scenarios and a full-stack check
that only the status query is ever written.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError

from walkingpad_controller import WalkingPadController
from walkingpad_controller.a1 import (
    A1_STATUS_REQUEST,
    A1FrameAssembler,
    find_a1_characteristics,
    is_a1_layout,
)
from walkingpad_controller.const import (
    A1_SERVICE_UUID,
    WILINK_COMMAND_CHAR_UUID,
    WILINK_SERVICE_UUID,
    WILINK_STATUS_CHAR_UUID,
    OperatingMode,
    ProtocolType,
)

MAC = "AA:BB:CC:DD:EE:FF"
GENERIC_ACCESS = "00001800-0000-1000-8000-00805f9b34fb"


def status_frame() -> bytes:
    # Nonzero counters expose truncated frames, wrong offsets and stale defaults.
    frame = bytearray.fromhex("f8 a2 04 00 02 00 00 7b 00 00 2d 00 01 c8 00 00 00 00 00 fd")
    frame[-2] = sum(frame[1:-2]) & 0xFF
    return bytes(frame)


# --- Fake GATT ---------------------------------------------------------------


def char(uuid, *properties):
    return SimpleNamespace(uuid=uuid, properties=list(properties), descriptors=[],
                           handle=0, description="")


def service(uuid, *chars):
    return SimpleNamespace(uuid=uuid, characteristics=list(chars), description="")


def a1_services(status_props=("indicate",), command_props=("write-without-response",)):
    return [
        service(GENERIC_ACCESS),
        service(A1_SERVICE_UUID,
                char(WILINK_STATUS_CHAR_UUID, *status_props),
                char(WILINK_COMMAND_CHAR_UUID, *command_props)),
    ]


def fe00_services():
    return [
        service(GENERIC_ACCESS),
        service(WILINK_SERVICE_UUID,
                char(WILINK_STATUS_CHAR_UUID, "notify"),
                char(WILINK_COMMAND_CHAR_UUID, "write", "write-without-response")),
    ]


class FakeClient:
    def __init__(self, services):
        self.services = services
        self.is_connected = True
        self.writes: list[tuple[str, bytes, object]] = []
        self.notify: list[tuple[str, object]] = []
        self.notify_objects: list[tuple[object, object]] = []
        self.disconnects = 0
        self.notify_error: BaseException | None = None
        self.disconnect_error: BaseException | None = None
        # Bleak only takes it in the constructor (no setter since 0.x).
        self.disconnected_callback = None

    async def write_gatt_char(self, characteristic, data, response=None):
        uuid = getattr(characteristic, "uuid", characteristic)
        self.writes.append((uuid, bytes(data), response))

    async def start_notify(self, characteristic, callback):
        if self.notify_error is not None:
            raise self.notify_error
        self.notify.append((getattr(characteristic, "uuid", characteristic), callback))
        self.notify_objects.append((characteristic, callback))

    async def read_gatt_descriptor(self, handle):
        return b""

    async def disconnect(self):
        self.disconnects += 1
        was_connected = self.is_connected
        self.is_connected = False
        if was_connected and self.disconnected_callback is not None:
            # Like Bleak, also for a disconnect we asked for.
            self.disconnected_callback(self)
        if self.disconnect_error is not None:
            raise self.disconnect_error
        return True

    def drop(self) -> None:
        """The device closes the link (range loss, firmware reboot)."""
        self.is_connected = False
        if self.disconnected_callback is not None:
            self.disconnected_callback(self)

    def indicate(self, data: bytes) -> None:
        for _, callback in self.notify:
            callback(None, bytearray(data))


# --- Layout detection (no ph4 needed) ----------------------------------------


def test_a1_layout_is_detected():
    status, command = find_a1_characteristics(a1_services())
    assert (status.uuid, command.uuid) == (WILINK_STATUS_CHAR_UUID, WILINK_COMMAND_CHAR_UUID)
    assert is_a1_layout(a1_services(status_props=("notify",)))


@pytest.mark.parametrize("services", [
    fe00_services(),
    # Both layouts: the usual FE00 path wins.
    fe00_services() + a1_services(),
    # FEE7 without the WiLink characteristics (e.g. a WeChat service).
    [service(A1_SERVICE_UUID, char("0000fec8-0000-1000-8000-00805f9b34fb", "indicate"))],
    # FE02 only accepts Write Requests, FE01 cannot notify.
    a1_services(command_props=("write",)),
    a1_services(status_props=("read",)),
    [],
])
def test_other_layouts_are_not_a1(services):
    assert not is_a1_layout(services)


# --- Frame reassembly (no ph4 needed) ----------------------------------------


@pytest.mark.parametrize("cut", range(1, 20))
def test_every_two_fragment_split(cut):
    assembler = A1FrameAssembler()
    frame = status_frame()
    assert assembler.feed(frame[:cut]) == []
    assert assembler.feed(frame[cut:]) == [frame]
    assert len(assembler) == 0


def test_noise_invalid_and_concatenated_frames():
    assembler = A1FrameAssembler()
    good = status_frame()
    bad_checksum = bytearray(good)
    bad_checksum[-2] ^= 1
    bad_end = bytearray(good)
    bad_end[-1] = 0
    frames = assembler.feed(b"noise" + bad_checksum + bad_end + good + good)
    assert frames == [good, good]
    assert len(assembler) == 0


def test_byte_at_a_time_and_buffer_stays_bounded():
    assembler = A1FrameAssembler()
    assert assembler.feed(b"noise" * 1000) == []
    assert len(assembler) <= 1
    frames = []
    for byte in status_frame():
        frames += assembler.feed(bytes([byte]))
        assert len(assembler) < 20
    assert frames == [status_frame()]


# --- Transport (needs ph4-walkingpad) ----------------------------------------

ph4 = pytest.importorskip("ph4_walkingpad.pad")

from walkingpad_controller._wilink_transport import (  # noqa: E402
    TelemetryOnlyError,
    WiLinkTransport,
)
from walkingpad_controller.wilink import WiLinkController  # noqa: E402


@pytest.fixture
def gatt(monkeypatch):
    """Make ph4's connect() hand out a FakeClient with the chosen layout."""
    state = SimpleNamespace(services=a1_services(), clients=[], connect_hook=None)

    async def fake_connect(self, address=None):
        client = FakeClient(state.services)
        self.client = client
        state.clients.append(client)
        if state.connect_hook is not None:
            await state.connect_hook(client)
        return True

    async def fake_establish(client_cls, device, name, **kwargs):
        # The BLEDevice path (bleak-retry-connector) hands out the same fake.
        transport = SimpleNamespace(client=None)
        await fake_connect(transport)
        transport.client.disconnected_callback = kwargs.get("disconnected_callback")
        state.establish_calls.append((client_cls, device, name))
        return transport.client

    state.establish_calls = []
    monkeypatch.setattr(ph4.Controller, "connect", fake_connect)
    monkeypatch.setattr(
        "walkingpad_controller._wilink_transport.establish_connection", fake_establish
    )
    return state


def test_a1_transport_subscribes_and_writes_nothing(gatt):
    transport = WiLinkTransport()
    asyncio.run(transport.run(MAC))
    client = gatt.clients[0]
    assert transport.telemetry_only
    assert [uuid for uuid, _ in client.notify] == [WILINK_STATUS_CHAR_UUID]
    assert client.writes == []
    assert client.disconnects == 0


def test_fe00_layout_keeps_ph4_on_the_same_connection(gatt):
    gatt.services = fe00_services()
    transport = WiLinkTransport()
    asyncio.run(transport.run(MAC))
    assert len(gatt.clients) == 1  # ph4's run() did not connect again
    assert not transport.telemetry_only
    asyncio.run(transport.start_belt())
    # ph4's own write path, with Bleak's default response handling.
    assert gatt.clients[0].writes == [(WILINK_COMMAND_CHAR_UUID, bytes.fromhex("f7a20401a7fd"), None)]


def test_status_query_uses_write_without_response(gatt):
    transport = WiLinkTransport()
    asyncio.run(transport.run(MAC))
    asyncio.run(transport.ask_stats())
    assert gatt.clients[0].writes == [(WILINK_COMMAND_CHAR_UUID, A1_STATUS_REQUEST, False)]


@pytest.mark.parametrize("packet", [
    "f7a20401a7fd",  # start
    "f7a2010aadfd",  # speed
    "f7a20100a3fd",  # zero speed / stop
    "f7a20200a4fd",  # operating mode
    "f7a6090000000000affd",  # preferences
    "",  # malformed
    "f7a20000a3fd",  # status-like request with a wrong checksum
])
def test_no_other_packet_reaches_gatt(gatt, packet):
    transport = WiLinkTransport()
    asyncio.run(transport.run(MAC))
    with pytest.raises(TelemetryOnlyError):
        asyncio.run(transport.send_cmd_raw(bytearray.fromhex(packet)))
    assert gatt.clients[0].writes == []


def test_fragmented_indications_reach_the_status_handler(gatt):
    transport = WiLinkTransport()
    statuses = []
    transport.handler_cur_status = lambda sender, status: statuses.append(status)
    asyncio.run(transport.run(MAC))
    frame = status_frame()
    gatt.clients[0].indicate(frame[:7])
    gatt.clients[0].indicate(frame[7:])
    assert len(statuses) == 1
    s = statuses[0]
    assert (s.time, s.dist, s.steps, s.manual_mode) == (123, 45, 456, 2)


# --- Cleanup on failure and cancellation --------------------------------------


@pytest.mark.parametrize("layout", ["a1", "fe00"])
def test_subscribe_failure_closes_link_and_keeps_the_error(gatt, layout):
    gatt.services = a1_services() if layout == "a1" else fe00_services()
    error = BleakError("subscribe failed")

    async def hook(client):
        client.notify_error = error
        # A failing disconnect must not replace the original error.
        client.disconnect_error = BleakError("disconnect failed")

    gatt.connect_hook = hook
    transport = WiLinkTransport()
    if layout == "a1":
        with pytest.raises(BleakError, match="subscribe failed"):
            asyncio.run(transport.run(MAC))
        assert gatt.clients[0].disconnects == 1
    else:
        # ph4 itself only logs a failed subscribe on FE00; nothing to clean up.
        asyncio.run(transport.run(MAC))
        assert gatt.clients[0].disconnects == 0


@pytest.mark.parametrize("layout", ["a1", "fe00"])
def test_cancel_during_subscribe_closes_the_link(gatt, layout):
    gatt.services = a1_services() if layout == "a1" else fe00_services()
    started = asyncio.Event()

    async def hook(client):
        async def hang(characteristic, callback):
            started.set()
            await asyncio.Event().wait()

        client.start_notify = hang

    gatt.connect_hook = hook

    async def scenario():
        transport = WiLinkTransport()
        task = asyncio.create_task(transport.run(MAC))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert gatt.clients[0].disconnects == 1


def test_cancel_during_connect_closes_the_link(gatt):
    started = asyncio.Event()

    async def hook(client):
        started.set()
        await asyncio.Event().wait()

    gatt.connect_hook = hook

    async def scenario():
        transport = WiLinkTransport()
        task = asyncio.create_task(transport.run(MAC))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert gatt.clients[0].disconnects == 1


def test_wilink_controller_keeps_no_connection_after_cancel(gatt):
    started = asyncio.Event()

    async def hook(client):
        async def hang(characteristic, callback):
            started.set()
            await asyncio.Event().wait()

        client.start_notify = hang

    gatt.connect_hook = hook

    async def scenario(drops):
        wilink = WiLinkController()
        wilink.register_disconnect_callback(lambda: drops.append(True))
        task = asyncio.create_task(wilink.connect(BLEDevice(MAC, "WPA1F", {})))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return wilink

    drops = []
    wilink = asyncio.run(scenario(drops))
    assert not wilink.connected
    assert gatt.clients[0].disconnects == 1
    assert drops == []  # an aborted attempt is no dropped link


# --- Disconnect callback ----------------------------------------------------------


def connected_wilink():
    """A WiLinkController connected to ``gatt.services`` and the drops it reported."""
    drops = []

    async def scenario():
        wilink = WiLinkController()
        wilink.register_disconnect_callback(lambda: drops.append(True))
        await wilink.connect(BLEDevice(MAC, "Walkingpad", {}))
        return wilink

    return asyncio.run(scenario()), drops


@pytest.mark.parametrize("layout", ["a1", "fe00"])
def test_disconnect_callback_goes_to_establish_connection(gatt, layout):
    gatt.services = a1_services() if layout == "a1" else fe00_services()
    wilink, drops = connected_wilink()
    client = gatt.clients[0]
    assert not hasattr(client, "set_disconnected_callback")  # as in Bleak 3
    assert client.disconnected_callback == wilink._on_ble_disconnect
    assert wilink.connected
    client.drop()
    assert not wilink.connected
    assert drops == [True]


def test_intended_disconnect_reports_no_drop(gatt):
    gatt.services = fe00_services()
    wilink, drops = connected_wilink()
    asyncio.run(wilink.disconnect())
    assert gatt.clients[0].disconnects == 1
    assert not wilink.connected
    assert drops == []


def test_failed_connect_closes_the_link_and_reports_no_drop(gatt):
    async def hook(client):
        client.notify_error = BleakError("subscribe failed")

    gatt.connect_hook = hook
    drops = []
    wilink = WiLinkController()
    wilink.register_disconnect_callback(lambda: drops.append(True))
    with pytest.raises(BleakError, match="subscribe failed"):
        asyncio.run(wilink.connect(BLEDevice(MAC, "WPA1F", {})))
    assert gatt.clients[0].disconnects == 1
    assert not wilink.connected
    assert drops == []


# --- Naming scenarios -----------------------------------------------------------


def controller_for(gatt, monkeypatch, *, ble_name, entry_name=None):
    """A WalkingPadController whose probe and connection see ``gatt.services``."""
    async def fake_establish(client_cls, device, name, **kwargs):
        return FakeClient(gatt.services)

    monkeypatch.setattr("walkingpad_controller.controller.establish_connection", fake_establish)
    return WalkingPadController(BLEDevice(MAC, ble_name, {}), name=entry_name)


@pytest.mark.parametrize("ble_name,entry_name", [
    ("Walkingpad", None),  # the name observed on the WPA1F
    ("WalkingPad", None),
    (None, "Walkingpad"),  # restart: no BLE name yet, entry name as fallback
])
def test_walkingpad_name_with_fe00_layout_keeps_full_control(gatt, monkeypatch, ble_name, entry_name):
    gatt.services = fe00_services()
    controller = controller_for(gatt, monkeypatch, ble_name=ble_name, entry_name=entry_name)
    # The name alone decides nothing for WiLink.
    assert controller.supports_remote_control is None
    asyncio.run(controller.connect())
    assert controller.protocol == ProtocolType.WILINK
    assert controller.supports_remote_control is True
    assert asyncio.run(controller.set_speed(3.0)) is True
    assert gatt.clients[-1].writes == [(WILINK_COMMAND_CHAR_UUID, bytes.fromhex("f7a2011ec1fd"), None)]


@pytest.mark.parametrize("ble_name,entry_name", [
    ("Walkingpad", None),
    ("WPA1F", None),
    (None, "Living room"),  # restart with a free-text entry name
    (None, None),
])
def test_a1_layout_is_telemetry_only_whatever_the_name(gatt, monkeypatch, ble_name, entry_name):
    controller = controller_for(gatt, monkeypatch, ble_name=ble_name, entry_name=entry_name)
    asyncio.run(controller.connect())
    assert controller.protocol == ProtocolType.WILINK
    assert controller.supports_remote_control is False
    assert controller.supports_sound is False


def test_probe_alone_marks_the_a1_as_telemetry_only(gatt, monkeypatch):
    controller = controller_for(gatt, monkeypatch, ble_name="Walkingpad")
    assert asyncio.run(controller._detect_protocol_from_probe()) == ProtocolType.WILINK
    assert controller.supports_remote_control is False


def test_a1_probe_logs_no_warning(gatt, monkeypatch, caplog):
    controller = controller_for(gatt, monkeypatch, ble_name="Walkingpad")
    with caplog.at_level(logging.DEBUG, logger="walkingpad_controller"):
        assert asyncio.run(controller._detect_protocol_from_probe()) == ProtocolType.WILINK
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert warnings == []


def test_unknown_probe_warns_once_with_the_services(gatt, monkeypatch, caplog):
    gatt.services = [service(GENERIC_ACCESS), service(A1_SERVICE_UUID)]
    controller = controller_for(gatt, monkeypatch, ble_name="Walkingpad")
    with caplog.at_level(logging.DEBUG, logger="walkingpad_controller"):
        assert asyncio.run(controller._detect_protocol_from_probe()) == ProtocolType.UNKNOWN
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert GENERIC_ACCESS in warnings[0] and A1_SERVICE_UUID in warnings[0]


def test_capability_survives_disconnect(gatt, monkeypatch):
    controller = controller_for(gatt, monkeypatch, ble_name="Walkingpad")
    asyncio.run(controller.connect())
    asyncio.run(controller.disconnect())
    assert controller.supports_remote_control is False


@pytest.mark.parametrize("name,protocol", [
    ("KS-HD-Z1D", ProtocolType.FTMS),
    ("SPERAX_P3MAX", ProtocolType.SPERAX),
])
def test_name_detected_protocols_support_control_before_connecting(name, protocol):
    controller = WalkingPadController(BLEDevice(MAC, name, {}))
    assert controller.protocol == protocol
    assert controller.supports_remote_control is True


def test_ftms_sound_support_is_unchanged():
    controller = WalkingPadController(BLEDevice(MAC, "KS-HD-Z1D", {}))
    assert controller.supports_sound is True


# --- Full stack: only the status query reaches GATT ---------------------------


def test_full_stack_writes_only_the_status_query(gatt, monkeypatch):
    controller = controller_for(gatt, monkeypatch, ble_name="Walkingpad")
    statuses = []
    controller.register_status_callback(statuses.append)

    async def scenario():
        await controller.connect()
        results = [
            await controller.start(),
            await controller.stop(),
            await controller.pause(),
            await controller.set_speed(3.0),
            await controller.set_incline(2),
            await controller.set_vibration(1),
            await controller.set_sound(False),
        ]
        for mode in OperatingMode:
            results.append(await controller.switch_mode(mode))
        await controller.update_state()
        return results

    results = asyncio.run(scenario())
    client = gatt.clients[-1]
    assert results == [False] * len(results)
    assert client.writes == [(WILINK_COMMAND_CHAR_UUID, A1_STATUS_REQUEST, False)]

    frame = status_frame()
    client.indicate(frame[:3])
    client.indicate(frame[3:])
    assert len(statuses) == 1
    assert statuses[0].steps == 456
    assert statuses[0].distance == 450
    assert statuses[0].duration == 123


# --- Review follow-ups ---------------------------------------------------------


@pytest.mark.parametrize("services", [
    a1_services(command_props=("write",)),  # FEE7 with unexpected properties
    [service(GENERIC_ACCESS)],
])
def test_unknown_live_layout_is_refused_and_closed(gatt, services):
    gatt.services = services
    transport = WiLinkTransport()
    with pytest.raises(BleakError, match="No supported WiLink GATT layout"):
        asyncio.run(transport.run(MAC))
    assert gatt.clients[0].disconnects == 1
    assert gatt.clients[0].writes == []


def test_probe_a1_but_live_layout_incomplete_writes_nothing(gatt, monkeypatch):
    controller = controller_for(gatt, monkeypatch, ble_name="Walkingpad")
    gatt.connect_hook = None

    async def probe_then_change(client_cls, device, name, **kwargs):
        client = FakeClient(gatt.services)
        # The live connection sees FE02 without Write Without Response.
        gatt.services = a1_services(command_props=("write",))
        return client

    monkeypatch.setattr(
        "walkingpad_controller.controller.establish_connection", probe_then_change
    )

    async def scenario():
        with pytest.raises(BleakError):
            await controller.connect()
        return [await controller.start(), await controller.set_speed(2.0)]

    assert asyncio.run(scenario()) == [False, False]
    # The probe result is not kept: the next connect probes again.
    assert controller.protocol is ProtocolType.UNKNOWN
    assert all(client.writes == [] for client in gatt.clients)


@pytest.mark.parametrize("fe00_first", [True, False])
def test_dual_layout_writes_to_the_fe00_characteristic(gatt, fe00_first):
    fe00 = fe00_services()[1]
    fee7 = a1_services()[1]
    gatt.services = [fe00, fee7] if fe00_first else [fee7, fe00]
    writes = []

    async def hook(client):
        async def record(characteristic, data, response=None):
            writes.append(characteristic)

        client.write_gatt_char = record

    gatt.connect_hook = hook
    transport = WiLinkTransport()
    asyncio.run(transport.run(MAC))
    assert not transport.telemetry_only
    # Subscribed to FE00's FE01 by object, not by the ambiguous UUID.
    assert [c for c, _ in gatt.clients[0].notify_objects] == [fe00.characteristics[0]]
    asyncio.run(transport.start_belt())
    assert writes == [fe00.characteristics[1]]


def test_fe02_only_outside_fe00_is_refused(gatt):
    fe00 = service(WILINK_SERVICE_UUID, char(WILINK_STATUS_CHAR_UUID, "notify"))
    other = service(A1_SERVICE_UUID, char(WILINK_COMMAND_CHAR_UUID, "write"))
    gatt.services = [fe00, other]
    transport = WiLinkTransport()
    with pytest.raises(BleakError, match="lacks FE01 or FE02"):
        asyncio.run(transport.run(MAC))
    assert gatt.clients[0].disconnects == 1
    assert gatt.clients[0].writes == []


def test_second_cancel_during_cleanup_still_closes_the_link(gatt):
    subscribe_started = asyncio.Event()
    disconnect_started = asyncio.Event()
    release = asyncio.Event()

    async def hook(client):
        async def fail(characteristic, callback):
            subscribe_started.set()
            raise BleakError("subscribe failed")

        async def slow_disconnect():
            disconnect_started.set()
            await release.wait()
            client.disconnects += 1

        client.start_notify = fail
        client.disconnect = slow_disconnect

    gatt.connect_hook = hook

    async def scenario():
        transport = WiLinkTransport()
        task = asyncio.create_task(transport.run(MAC))
        await disconnect_started.wait()
        task.cancel()  # arrives while the link is being closed
        await asyncio.sleep(0)
        assert not task.done()  # still closing, not abandoned
        release.set()
        with pytest.raises(asyncio.CancelledError) as excinfo:
            await task
        # The subscribe error stays visible in the context chain (Python
        # 3.10 wraps the task's CancelledError in one more).
        chain, err = [], excinfo.value
        while err is not None:
            chain.append(err)
            err = err.__context__
        assert any(isinstance(e, BleakError) for e in chain)

    asyncio.run(scenario())
    assert gatt.clients[0].disconnects == 1


def test_fe00_probe_reports_control_and_live_connection_has_the_final_word(gatt, monkeypatch):
    gatt.services = fe00_services()
    controller = controller_for(gatt, monkeypatch, ble_name="Walkingpad")
    assert asyncio.run(controller._detect_protocol_from_probe()) == ProtocolType.WILINK
    assert controller.supports_remote_control is True

    # Probe said A1, the live connection says FE00: the live layout wins.
    gatt.services = a1_services()
    controller = controller_for(gatt, monkeypatch, ble_name="Walkingpad")
    asyncio.run(controller._detect_protocol_from_probe())
    assert controller.supports_remote_control is False
    gatt.services = fe00_services()
    controller._protocol = ProtocolType.WILINK
    asyncio.run(controller.connect())
    assert controller.supports_remote_control is True


def test_prefix_collision_outside_fe00_does_not_capture_writes(gatt):
    fe00 = fe00_services()[1]
    vendor = service("0000abcd-0000-1000-8000-00805f9b34fb",
                     char("0000fe02-1111-2222-3333-444455556666", "write"))
    gatt.services = [fe00, vendor]
    writes = []

    async def hook(client):
        async def record(characteristic, data, response=None):
            writes.append(characteristic)

        client.write_gatt_char = record

    gatt.connect_hook = hook
    transport = WiLinkTransport()
    asyncio.run(transport.run(MAC))
    asyncio.run(transport.start_belt())
    assert writes == [fe00.characteristics[1]]


# --- Review round 2: drop while subscribing, stale callbacks -------------------


def drop_while_subscribing(gatt):
    """The link drops while ph4 subscribes on FE00; ph4 only logs the error."""
    async def hook(client):
        async def start_notify(characteristic, callback):
            client.drop()
            raise BleakError("Not connected")

        client.start_notify = start_notify

    gatt.connect_hook = hook


def test_drop_while_subscribing_on_fe00_fails_the_connect(gatt):
    gatt.services = fe00_services()
    drop_while_subscribing(gatt)
    drops = []
    wilink = WiLinkController()
    wilink.register_disconnect_callback(lambda: drops.append(True))
    with pytest.raises(BleakError, match="link dropped right after connecting"):
        asyncio.run(wilink.connect(BLEDevice(MAC, "Walkingpad", {})))
    assert not wilink.connected
    assert not wilink._connected
    assert gatt.clients[0].disconnects == 1  # the link is closed all the same
    assert drops == []  # a failed attempt is no dropped link


def test_drop_while_subscribing_fails_the_full_stack_connect(gatt, monkeypatch):
    gatt.services = fe00_services()
    controller = controller_for(gatt, monkeypatch, ble_name="Walkingpad")
    controller.set_known_protocol("wilink")
    drop_while_subscribing(gatt)
    drops = []
    controller.register_disconnect_callback(lambda: drops.append(True))
    with pytest.raises(BleakError, match="link dropped right after connecting"):
        asyncio.run(controller.connect())
    assert not controller.connected
    assert controller._wilink is None
    assert drops == []


def test_failed_fe00_subscribe_on_a_live_link_keeps_the_connection(gatt):
    async def hook(client):
        client.notify_error = BleakError("subscribe failed")

    gatt.services = fe00_services()
    gatt.connect_hook = hook
    wilink, drops = connected_wilink()
    assert wilink.connected
    assert gatt.clients[0].disconnects == 0
    assert drops == []


def test_late_callback_of_an_old_client_spares_the_new_link(gatt):
    """WiLinkController reused directly (it is exported), not via WalkingPadController."""
    gatt.services = fe00_services()
    drops = []

    async def scenario():
        wilink = WiLinkController()
        wilink.register_disconnect_callback(lambda: drops.append(True))
        device = BLEDevice(MAC, "Walkingpad", {})
        await wilink.connect(device)
        first = gatt.clients[-1]
        first.is_connected = False  # silent drop, its callback comes late
        assert not wilink.connected
        await wilink.connect(device)
        second = gatt.clients[-1]
        assert second is not first and wilink.connected
        first.disconnected_callback(first)
        assert wilink.connected
        assert drops == []
        second.drop()
        assert not wilink.connected
        assert drops == [True]

    asyncio.run(scenario())


def test_reconnect_starts_disconnected_until_the_attempt_succeeds(gatt):
    gatt.services = fe00_services()
    started = asyncio.Event()
    release = asyncio.Event()

    async def scenario():
        wilink = WiLinkController()
        device = BLEDevice(MAC, "Walkingpad", {})
        await wilink.connect(device)
        first = gatt.clients[-1]
        first.is_connected = False  # silent drop: the flag is still set

        async def hook(client):
            started.set()
            await release.wait()

        gatt.connect_hook = hook
        task = asyncio.create_task(wilink.connect(device))
        await started.wait()
        assert not wilink._connected
        # The old client's callback during the new attempt reports nothing.
        drops = []
        wilink.register_disconnect_callback(lambda: drops.append(True))
        first.disconnected_callback(first)
        release.set()
        await task
        assert wilink.connected and drops == []

    asyncio.run(scenario())
