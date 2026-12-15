"""Known protocol across restarts, probe failures and protocol mismatches.

No Bluetooth adapter is used: every ``establish_connection`` is replaced by a
fake that hands out a client with a chosen GATT layout.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError

from walkingpad_controller import (
    ProtocolMismatchError,
    ProtocolType,
    UnknownProtocolError,
    WalkingPadController,
)
from walkingpad_controller import controller as controller_mod
from walkingpad_controller.const import FTMS_SERVICE_UUID, SPERAX_SERVICE_UUID

from test_a1_legacy import (
    GENERIC_ACCESS,
    FakeClient,
    a1_services,
    fe00_services,
    service,
)

pytest.importorskip("ph4_walkingpad.pad")

MAC = "AA:BB:CC:DD:EE:FF"


def ftms_services():
    return [service(GENERIC_ACCESS), service(FTMS_SERVICE_UUID)]


def sperax_services():
    return [service(GENERIC_ACCESS), service(SPERAX_SERVICE_UUID)]


@pytest.fixture
def ble(monkeypatch):
    """One fake device behind every connection path.

    ``ble.services`` is its GATT layout; ``ble.reachable = False`` makes every
    connection fail like a device no scanner has seen. ``ble.log`` records
    which path connected: "probe", "wilink", "ftms" or "sperax". Entries in
    ``ble.queue`` are used first, one per connection: a GATT layout, or an
    exception to raise.
    """
    state = SimpleNamespace(
        services=a1_services(), reachable=True, log=[], clients=[], queue=[]
    )

    def fake(path):
        async def establish_connection(client_cls, device, name, **kwargs):
            state.log.append(path)
            services = state.queue.pop(0) if state.queue else state.services
            if isinstance(services, BaseException):
                raise services
            if not state.reachable:
                raise BleakError(
                    f"{name} - {device.address}: Failed to connect after 9 attempt(s): "
                    "no scanner currently has it in its discovered devices"
                )
            client = FakeClient(services)
            state.clients.append(client)
            return client

        return establish_connection

    monkeypatch.setattr(controller_mod, "establish_connection", fake("probe"))
    monkeypatch.setattr(
        "walkingpad_controller._wilink_transport.establish_connection", fake("wilink")
    )
    monkeypatch.setattr("walkingpad_controller.ftms.establish_connection", fake("ftms"))
    monkeypatch.setattr("walkingpad_controller.sperax.establish_connection", fake("sperax"))
    monkeypatch.setattr(controller_mod, "RETRY_DELAY_SECONDS", 0)
    return state


@pytest.fixture
def ftms_setup_ok(monkeypatch):
    """FTMS setup after the service check succeeds without real GATT traffic."""
    from walkingpad_controller import FTMSController

    async def noop(self, *args, **kwargs):
        return None

    for method in (
        "_relax_connection_interval",
        "_read_capabilities",
        "_subscribe_notifications",
        "_ensure_telemetry",
        "_request_control",
    ):
        monkeypatch.setattr(FTMSController, method, noop)


def controller(name="Walkingpad", entry_name=None) -> WalkingPadController:
    return WalkingPadController(BLEDevice(MAC, name, {}), name=entry_name)


# --- Skipping the probe -------------------------------------------------------


def test_without_a_known_protocol_wilink_needs_the_probe(ble):
    c = controller()
    asyncio.run(c.connect())
    assert ble.log == ["probe", "wilink"]


@pytest.mark.parametrize("known", [ProtocolType.WILINK, "wilink"])
def test_known_protocol_skips_the_probe(ble, known):
    c = controller()
    c.set_known_protocol(known)
    assert c.protocol is ProtocolType.WILINK  # before connecting already
    asyncio.run(c.connect())
    assert ble.log == ["wilink"]
    assert c.protocol is ProtocolType.WILINK
    # The live connection still decides the capability.
    assert c.supports_remote_control is False


def test_known_protocol_keeps_the_full_fe00_control(ble):
    ble.services = fe00_services()
    c = controller()
    c.set_known_protocol(ProtocolType.WILINK)
    asyncio.run(c.connect())
    assert ble.log == ["wilink"]
    assert c.supports_remote_control is True


@pytest.mark.parametrize(
    ("name", "protocol"),
    [("KS-HD-Z1D", ProtocolType.FTMS), ("SPERAX_P3MAX", ProtocolType.SPERAX)],
)
def test_name_detection_wins_over_a_known_protocol(name, protocol):
    c = controller(name)
    c.set_known_protocol(ProtocolType.WILINK)
    assert c.protocol is protocol


def test_name_learned_later_wins_over_an_unconfirmed_known_protocol(ble, ftms_setup_ok):
    ble.services = ftms_services()
    c = controller(None, entry_name="Living room")
    c.set_known_protocol(ProtocolType.WILINK)
    c.set_name("KS-HD-Z1D")
    asyncio.run(c.connect())
    assert c.protocol is ProtocolType.FTMS
    assert ble.log == ["ftms"]


def test_confirmed_protocol_ignores_later_hints(ble):
    c = controller()
    c.set_known_protocol(ProtocolType.WILINK)
    asyncio.run(c.connect())
    c.set_known_protocol(ProtocolType.FTMS)
    c.set_known_protocol(None)
    assert c.protocol is ProtocolType.WILINK


def test_none_withdraws_an_unconfirmed_known_protocol(ble):
    c = controller()
    c.set_known_protocol(ProtocolType.WILINK)
    c.set_known_protocol(None)
    assert c.protocol is ProtocolType.UNKNOWN
    asyncio.run(c.connect())
    assert ble.log == ["probe", "wilink"]


def test_invalid_known_protocol_is_rejected():
    with pytest.raises(ValueError):
        controller().set_known_protocol("bogus")


# --- Unreachable device -------------------------------------------------------


def test_unreachable_with_known_protocol_keeps_it_and_does_not_probe(ble):
    c = controller()
    c.set_known_protocol(ProtocolType.WILINK)
    ble.reachable = False
    with pytest.raises(BleakError) as excinfo:
        asyncio.run(c.connect())
    assert not isinstance(excinfo.value, ProtocolMismatchError)
    assert ble.log == ["wilink"]
    assert c.protocol is ProtocolType.WILINK
    ble.reachable = True
    asyncio.run(c.connect())
    assert ble.log == ["wilink", "wilink"]


def test_unreachable_probe_raises_a_bleak_error_not_unknown_protocol(ble):
    c = controller()
    ble.reachable = False
    with pytest.raises(BleakError, match="no scanner currently has it"):
        asyncio.run(c.connect())
    assert c.protocol is ProtocolType.UNKNOWN
    assert ble.log == ["probe"]
    # Nothing was learned: the next connect probes again.
    ble.reachable = True
    asyncio.run(c.connect())
    assert ble.log == ["probe", "probe", "wilink"]
    assert c.protocol is ProtocolType.WILINK


def test_unreachable_probe_raises_instead_of_returning_unknown(ble):
    c = controller()
    ble.reachable = False
    with pytest.raises(BleakError):
        asyncio.run(c._detect_protocol_from_probe())


def test_reachable_device_without_known_service_is_unknown_protocol(ble):
    ble.services = [service(GENERIC_ACCESS)]
    c = controller()
    with pytest.raises(UnknownProtocolError, match="Unknown protocol") as excinfo:
        asyncio.run(c.connect())
    # Same type as before for callers catching RuntimeError; not a BLE error.
    assert isinstance(excinfo.value, RuntimeError)
    assert not isinstance(excinfo.value, BleakError)
    assert ble.clients[0].disconnects == 1  # the probe link is closed


# --- Stale known protocol -----------------------------------------------------


def test_stale_wilink_falls_back_to_the_probe(ble, ftms_setup_ok):
    # Stored WiLink, but the device only offers FTMS (e.g. misdetected before).
    ble.services = ftms_services()
    c = controller()
    c.set_known_protocol(ProtocolType.WILINK)
    asyncio.run(c.connect())
    assert ble.log == ["wilink", "probe", "ftms"]
    assert c.protocol is ProtocolType.FTMS
    assert c.connected
    assert ble.clients[0].disconnects == 1  # the refused WiLink link is closed


def test_stale_ftms_falls_back_to_the_probe(ble):
    c = controller()
    c.set_known_protocol(ProtocolType.FTMS)
    asyncio.run(c.connect())
    assert ble.log == ["ftms", "probe", "wilink"]
    assert c.protocol is ProtocolType.WILINK
    assert c.supports_remote_control is False
    assert ble.clients[0].disconnects == 1


def test_stale_sperax_falls_back_to_the_probe(ble):
    ble.services = fe00_services()
    c = controller()
    c.set_known_protocol(ProtocolType.SPERAX)
    asyncio.run(c.connect())
    assert ble.log == ["sperax", "probe", "wilink"]
    assert c.protocol is ProtocolType.WILINK
    assert ble.clients[0].disconnects == 1


def test_stale_known_protocol_and_unreachable_probe(ble, ftms_setup_ok):
    ble.services = ftms_services()
    c = controller()
    c.set_known_protocol(ProtocolType.WILINK)

    async def scenario():
        real = controller_mod.establish_connection

        async def gone(*args, **kwargs):
            ble.reachable = False
            return await real(*args, **kwargs)

        controller_mod.establish_connection = gone
        try:
            with pytest.raises(BleakError):
                await c.connect()
        finally:
            controller_mod.establish_connection = real

    asyncio.run(scenario())
    # The stale hint is gone; the next connect probes.
    assert c.protocol is ProtocolType.UNKNOWN
    ble.reachable = True
    asyncio.run(c.connect())
    assert c.protocol is ProtocolType.FTMS


def test_mismatch_of_a_name_detected_protocol_is_not_reprobed_or_retried(ble, monkeypatch):
    monkeypatch.setattr(controller_mod, "MAX_CONNECT_RETRIES", 5)
    ble.services = fe00_services()
    c = controller("KS-HD-Z1D")
    with pytest.raises(ProtocolMismatchError, match="no Fitness Machine service"):
        asyncio.run(c.connect())
    assert ble.log == ["ftms"]


@pytest.fixture
def stale_probe(ble, monkeypatch):
    """The next probe sees ``stale_probe.services`` (e.g. a stale GATT cache).

    Later connections, including later probes, see ``ble.services``.
    """
    state = SimpleNamespace(services=None)
    real = controller_mod.establish_connection

    async def establish_connection(client_cls, device, name, **kwargs):
        if state.services is None:
            return await real(client_cls, device, name, **kwargs)
        services, state.services = state.services, None
        ble.log.append("probe")
        client = FakeClient(services)
        ble.clients.append(client)
        return client

    monkeypatch.setattr(controller_mod, "establish_connection", establish_connection)
    return state


def test_mismatch_of_a_probed_protocol_is_not_reprobed(ble, stale_probe):
    stale_probe.services = ftms_services()  # the device is WiLink (A1)
    c = controller()
    with pytest.raises(ProtocolMismatchError):
        asyncio.run(c.connect())
    # One probe per call: no second probe, no retry.
    assert ble.log == ["probe", "ftms"]


def test_mismatch_of_a_probed_protocol_is_forgotten(ble, stale_probe):
    # Probe says FTMS, the live connection disagrees: the probe result must
    # not stick, or every later connect skips detection and fails again.
    stale_probe.services = ftms_services()
    c = controller()
    with pytest.raises(ProtocolMismatchError):
        asyncio.run(c.connect())
    assert c.protocol is ProtocolType.UNKNOWN
    asyncio.run(c.connect())
    assert ble.log == ["probe", "ftms", "probe", "wilink"]
    assert c.protocol is ProtocolType.WILINK
    assert c.connected


def test_mismatch_after_reprobing_a_stale_hint_is_forgotten(ble, stale_probe):
    # Stored Sperax is stale, the re-probe is stale too: nothing usable is
    # left, and the next call probes again instead of reusing the re-probe.
    c = controller()
    c.set_known_protocol(ProtocolType.SPERAX)
    stale_probe.services = ftms_services()
    with pytest.raises(ProtocolMismatchError):
        asyncio.run(c.connect())
    assert ble.log == ["sperax", "probe", "ftms"]
    assert c.protocol is ProtocolType.UNKNOWN
    asyncio.run(c.connect())
    assert ble.log[3:] == ["probe", "wilink"]
    assert c.protocol is ProtocolType.WILINK


def test_mismatch_of_a_confirmed_protocol_is_detected_again(ble, ftms_setup_ok):
    # Connected as WiLink before; now the device offers FTMS only (e.g. a
    # firmware update): detect it again instead of failing on every connect.
    c = controller()
    asyncio.run(c.connect())
    asyncio.run(c.disconnect())
    ble.services = ftms_services()
    ble.log.clear()
    asyncio.run(c.connect())
    assert ble.log == ["wilink", "probe", "ftms"]
    assert c.protocol is ProtocolType.FTMS


def test_probe_result_survives_an_unreachable_backend(ble, stale_probe):
    # Not reachable is no evidence against the probe: keep it, no new probe.
    c = controller()
    stale_probe.services = a1_services()

    async def scenario():
        ble.reachable = False
        with pytest.raises(BleakError) as excinfo:
            await c.connect()
        assert not isinstance(excinfo.value, ProtocolMismatchError)

    asyncio.run(scenario())
    assert c.protocol is ProtocolType.WILINK
    ble.reachable = True
    asyncio.run(c.connect())
    assert ble.log == ["probe", "wilink", "wilink"]


# --- FTMS pads that also offer the Sperax service (issue #32) ----------------


def z3_services():
    """FTMS plus the Sperax vendor service, like the Z3 Hybrid (KS-AP-ZQ3)."""
    return [
        service(GENERIC_ACCESS),
        service(FTMS_SERVICE_UUID),
        service(SPERAX_SERVICE_UUID),
    ]


def test_sperax_backend_refuses_a_device_with_ftms_and_closes_the_link(ble):
    from walkingpad_controller.sperax import SperaxController

    ble.services = z3_services()
    sperax = SperaxController()
    with pytest.raises(ProtocolMismatchError, match="0x1826"):
        asyncio.run(sperax.connect(BLEDevice(MAC, None, {})))
    assert ble.log == ["sperax"]
    assert ble.clients[0].disconnects == 1
    assert ble.clients[0].notify == []  # no Sperax setup on the FTMS pad
    assert not sperax.connected


def test_stored_sperax_on_an_ftms_pad_with_fff0_reconnects_via_ftms(ble, ftms_setup_ok):
    # Misdetected once (issue #32): the stored hint must not stick.
    ble.services = z3_services()
    c = controller(None)
    c.set_known_protocol(ProtocolType.SPERAX)
    asyncio.run(c.connect())
    assert ble.log == ["sperax", "probe", "ftms"]  # one re-probe
    assert c.protocol is ProtocolType.FTMS
    assert c.connected
    assert c._sperax is None
    assert ble.clients[0].disconnects == 1  # the refused Sperax link is closed


def test_fresh_probe_with_incomplete_table_does_not_stick_to_sperax(
    ble, stale_probe, ftms_setup_ok
):
    # The probe sees only 0xFFF0, the live link the full table: Sperax
    # refuses it, which is positive FTMS evidence, so the next call uses FTMS.
    ble.services = z3_services()
    stale_probe.services = sperax_services()
    c = controller(None)
    with pytest.raises(ProtocolMismatchError):
        asyncio.run(c.connect())
    assert c.protocol is ProtocolType.FTMS
    asyncio.run(c.connect())
    assert ble.log == ["probe", "sperax", "ftms"]
    assert c.protocol is ProtocolType.FTMS


@pytest.mark.parametrize("confirmed", [False, True])
def test_known_ftms_is_not_replaced_by_sperax(ble, ftms_setup_ok, confirmed):
    # Right after power-on the pad may list 0xFFF0 without 0x1826. A known
    # FTMS protocol must survive that instead of switching to Sperax.
    c = controller(None)
    if confirmed:
        ble.services = z3_services()
        c.set_known_protocol(ProtocolType.FTMS)
        asyncio.run(c.connect())
        asyncio.run(c.disconnect())
        ble.log.clear()
    else:
        c.set_known_protocol(ProtocolType.FTMS)
    ble.services = sperax_services()
    with pytest.raises(ProtocolMismatchError, match="incomplete service table"):
        asyncio.run(c.connect())
    assert ble.log == ["ftms", "probe"]  # no Sperax connection
    assert c.protocol is ProtocolType.FTMS
    assert not c.connected
    assert c._backend is None
    assert all(client.disconnects == 1 for client in ble.clients)
    # Once the table is complete again, FTMS connects without probing.
    ble.services = z3_services()
    asyncio.run(c.connect())
    assert ble.log == ["ftms", "probe", "ftms"]
    assert c.protocol is ProtocolType.FTMS
    assert c.connected


def test_kept_ftms_hint_stays_withdrawable(ble, ftms_setup_ok):
    # The kept FTMS is still the unconfirmed hint, not a confirmation.
    c = controller(None)
    c.set_known_protocol(ProtocolType.FTMS)
    ble.services = sperax_services()
    with pytest.raises(ProtocolMismatchError):
        asyncio.run(c.connect())
    c.set_known_protocol(None)
    assert c.protocol is ProtocolType.UNKNOWN


def test_p3max_by_name_still_uses_sperax(ble):
    ble.services = sperax_services()
    c = controller("SPERAX_P3MAX")
    asyncio.run(c.connect())
    assert ble.log == ["sperax"]
    assert c.protocol is ProtocolType.SPERAX
    assert c.connected


def test_unknown_name_with_only_fff0_is_still_sperax(ble):
    ble.services = sperax_services()
    c = controller(None)
    asyncio.run(c.connect())
    assert ble.log == ["probe", "sperax"]
    assert c.protocol is ProtocolType.SPERAX
    assert c.connected


def test_probe_logs_the_services_it_found(ble, caplog):
    ble.services = z3_services()
    c = controller(None)
    with caplog.at_level(logging.DEBUG, logger="walkingpad_controller.controller"):
        assert asyncio.run(c._detect_protocol_from_probe()) is ProtocolType.FTMS
    assert FTMS_SERVICE_UUID in caplog.text
    assert SPERAX_SERVICE_UUID in caplog.text


# --- Positive FTMS evidence wins (review of PR #40) --------------------------


def connected_via_ftms(ble):
    """A controller whose FTMS protocol was confirmed by a connection."""
    ble.services = z3_services()
    c = controller(None)
    c.set_known_protocol(ProtocolType.FTMS)
    asyncio.run(c.connect())
    asyncio.run(c.disconnect())
    assert c._protocol_source == "connection"
    ble.log.clear()
    return c


def test_ftms_seen_by_the_sperax_backend_is_not_discarded(ble, ftms_setup_ok):
    # Stored Sperax; the live link shows 0x1826 + 0xFFF0 and Sperax refuses.
    # The re-probe and the next live link only show 0xFFF0 (incomplete):
    # that must not end up connected via Sperax.
    c = controller(None)
    c.set_known_protocol(ProtocolType.SPERAX)
    ble.queue = [z3_services()]  # the Sperax link, then only 0xFFF0
    ble.services = sperax_services()
    with pytest.raises(ProtocolMismatchError, match="incomplete service table"):
        asyncio.run(c.connect())
    assert ble.log == ["sperax", "probe"]
    assert c.protocol is ProtocolType.FTMS
    with pytest.raises(ProtocolMismatchError, match="incomplete service table"):
        asyncio.run(c.connect())
    assert ble.log == ["sperax", "probe", "ftms", "probe"]
    assert c.protocol is ProtocolType.FTMS
    assert not c.connected
    assert c._sperax is None
    # Complete table again: FTMS connects.
    ble.services = z3_services()
    asyncio.run(c.connect())
    assert ble.log[-1] == "ftms"
    assert c.protocol is ProtocolType.FTMS
    assert c.connected


@pytest.mark.parametrize("confirmed", [False, True])
def test_known_ftms_survives_a_reprobe_that_sees_ftms(ble, ftms_setup_ok, confirmed):
    # Known FTMS; live link 0xFFF0 only; the re-probe sees FTMS; the second
    # live link 0xFFF0 only again. FTMS stays (with its source), and the
    # next call never connects via Sperax.
    if confirmed:
        c = connected_via_ftms(ble)
    else:
        c = controller(None)
        c.set_known_protocol(ProtocolType.FTMS)
    source = c._protocol_source
    ble.queue = [sperax_services(), z3_services(), sperax_services()]
    ble.services = sperax_services()
    with pytest.raises(ProtocolMismatchError):
        asyncio.run(c.connect())
    assert ble.log == ["ftms", "probe", "ftms"]
    assert c.protocol is ProtocolType.FTMS
    assert c._protocol_source == source
    with pytest.raises(ProtocolMismatchError, match="incomplete service table"):
        asyncio.run(c.connect())
    assert ble.log[3:] == ["ftms", "probe"]
    assert "sperax" not in ble.log
    assert c.protocol is ProtocolType.FTMS
    assert c._protocol_source == source


def test_unreachable_reprobe_keeps_known_ftms(ble, ftms_setup_ok):
    c = connected_via_ftms(ble)
    ble.queue = [sperax_services(), BleakError("probe: device not found")]
    with pytest.raises(BleakError, match="device not found") as excinfo:
        asyncio.run(c.connect())
    assert not isinstance(excinfo.value, ProtocolMismatchError)
    assert ble.log == ["ftms", "probe"]
    assert c.protocol is ProtocolType.FTMS
    assert c._protocol_source == "connection"
    asyncio.run(c.connect())  # complete table again: FTMS, no probe
    assert ble.log == ["ftms", "probe", "ftms"]
    assert c.connected


def test_timeout_of_the_reprobe_keeps_known_ftms(ble, ftms_setup_ok):
    c = controller(None)
    c.set_known_protocol(ProtocolType.FTMS)
    ble.queue = [sperax_services(), TimeoutError()]
    with pytest.raises(TimeoutError):
        asyncio.run(c.connect())
    assert c.protocol is ProtocolType.FTMS
    assert c._protocol_source == "hint"


def test_cancelled_reprobe_keeps_known_ftms(ble, ftms_setup_ok, monkeypatch):
    c = connected_via_ftms(ble)
    ble.services = sperax_services()
    probing = asyncio.Event()

    async def hanging_probe(*args, **kwargs):
        ble.log.append("probe")
        probing.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(controller_mod, "establish_connection", hanging_probe)

    async def scenario():
        task = asyncio.create_task(c.connect())
        await probing.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert ble.log == ["ftms", "probe"]
    assert c.protocol is ProtocolType.FTMS
    assert c._protocol_source == "connection"


@pytest.mark.parametrize(
    ("services", "remote_control"), [(fe00_services, True), (a1_services, False)]
)
def test_validated_wilink_transition_replaces_known_ftms(
    ble, ftms_setup_ok, services, remote_control
):
    c = connected_via_ftms(ble)
    ble.services = services()
    asyncio.run(c.connect())
    assert ble.log == ["ftms", "probe", "wilink"]
    assert c.protocol is ProtocolType.WILINK
    assert c._protocol_source == "connection"
    assert c.supports_remote_control is remote_control
    assert c.connected


def test_p3max_by_name_ignores_an_ftms_hint(ble):
    ble.services = sperax_services()
    c = controller("SPERAX_P3MAX")
    c.set_known_protocol(ProtocolType.FTMS)
    asyncio.run(c.connect())
    assert ble.log == ["sperax"]
    assert c.protocol is ProtocolType.SPERAX
    assert c.connected


def test_p3max_named_late_reconnects_despite_a_stale_ftms_hint(ble):
    # No BLE name at first, a stale FTMS hint, then the name shows up: the
    # name-based Sperax connection must also hold on the next reconnect.
    ble.services = sperax_services()
    c = controller(None, entry_name="Living room")
    c.set_known_protocol(ProtocolType.FTMS)
    c.set_name("SPERAX_P3MAX")
    asyncio.run(c.connect())
    assert c.protocol is ProtocolType.SPERAX
    asyncio.run(c.disconnect())
    asyncio.run(c.connect())
    assert ble.log == ["sperax", "sperax"]
    assert c.protocol is ProtocolType.SPERAX
    assert c.connected


# --- One guard where Sperax is selected (review round 3 of PR #40) -----------


def test_sperax_backend_reports_ftms_even_without_fff0(ble):
    from walkingpad_controller.exceptions import FtmsOfferedError
    from walkingpad_controller.sperax import SperaxController

    ble.services = ftms_services()  # 0x1826, but 0xFFF0 not listed (yet)
    sperax = SperaxController()
    with pytest.raises(FtmsOfferedError):
        asyncio.run(sperax.connect(BLEDevice(MAC, None, {})))
    assert sperax.ftms_offered
    assert ble.clients[0].disconnects == 1


def test_stored_sperax_with_ftms_but_no_fff0_never_falls_back_to_sperax(
    ble, ftms_setup_ok
):
    # Stored Sperax; the live link lists 0x1826 without 0xFFF0; the probe
    # and the next link only list 0xFFF0. The 0x1826 must count as evidence.
    c = controller(None)
    c.set_known_protocol(ProtocolType.SPERAX)
    ble.queue = [ftms_services()]
    ble.services = sperax_services()
    with pytest.raises(ProtocolMismatchError, match="incomplete service table"):
        asyncio.run(c.connect())
    assert ble.log == ["sperax", "probe"]
    assert c.protocol is ProtocolType.FTMS
    with pytest.raises(ProtocolMismatchError, match="incomplete service table"):
        asyncio.run(c.connect())
    assert ble.log == ["sperax", "probe", "ftms", "probe"]
    assert c._sperax is None
    assert not c.connected


def test_cancelled_close_of_a_refused_link_keeps_the_evidence(ble, monkeypatch):
    # Cancelled while the Sperax backend closes a refused 0x1826 + 0xFFF0
    # link: the link is still closed, the caller sees the cancellation, and
    # the next 0xFFF0-only link is not connected via Sperax.
    closing, release = asyncio.Event(), asyncio.Event()

    class SlowCloseClient(FakeClient):
        async def disconnect(self):
            closing.set()
            await release.wait()
            return await super().disconnect()

    from walkingpad_controller import sperax as sperax_mod

    fake = sperax_mod.establish_connection  # the ``ble`` fixture's fake
    slow = []

    async def establish_connection(client_cls, device, name, **kwargs):
        if slow:
            return await fake(client_cls, device, name, **kwargs)
        ble.log.append("sperax")
        slow.append(SlowCloseClient(z3_services()))
        return slow[0]

    monkeypatch.setattr(sperax_mod, "establish_connection", establish_connection)
    c = controller(None)
    c.set_known_protocol(ProtocolType.SPERAX)

    async def scenario():
        task = asyncio.create_task(c.connect())
        await closing.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert slow[0].is_connected  # still closing
        release.set()
        for _ in range(5):
            await asyncio.sleep(0)

    asyncio.run(scenario())
    assert slow[0].disconnects == 1
    assert not slow[0].is_connected  # the shielded close finished
    assert c._sperax is None
    ble.services = sperax_services()
    with pytest.raises(ProtocolMismatchError, match="incomplete service table"):
        asyncio.run(c.connect())
    assert ble.log == ["sperax", "probe"]  # no second Sperax connection
    assert c.protocol is ProtocolType.FTMS
    assert c._sperax is None


@pytest.mark.parametrize("hint", [ProtocolType.SPERAX, "sperax"])
def test_reapplied_sperax_hint_after_ftms_evidence_is_refused(ble, stale_probe, hint):
    # A probe showed FTMS, the live link disagreed: UNKNOWN, but 0x1826 was
    # seen. A Sperax hint applied afterwards must not lead to Sperax.
    stale_probe.services = ftms_services()
    ble.services = sperax_services()
    c = controller(None)
    with pytest.raises(ProtocolMismatchError):
        asyncio.run(c.connect())
    assert c.protocol is ProtocolType.UNKNOWN
    c.set_known_protocol(hint)
    with pytest.raises(ProtocolMismatchError, match="incomplete service table"):
        asyncio.run(c.connect())
    assert ble.log == ["probe", "ftms", "probe"]
    assert "sperax" not in ble.log
    assert c.protocol is ProtocolType.FTMS
    assert c._sperax is None


def test_sperax_hint_is_ignored_after_a_refused_dual_service_link(
    ble, stale_probe, ftms_setup_ok
):
    # The reviewer's sequence: a 0xFFF0-only probe, then Sperax refuses the
    # 0x1826 + 0xFFF0 link. The controller now knows FTMS, so a stored
    # Sperax hint applied afterwards cannot bring Sperax back.
    ble.services = z3_services()
    stale_probe.services = sperax_services()
    c = controller(None)
    with pytest.raises(ProtocolMismatchError):
        asyncio.run(c.connect())
    c.set_known_protocol(ProtocolType.SPERAX)
    assert c.protocol is ProtocolType.FTMS
    ble.services = sperax_services()
    with pytest.raises(ProtocolMismatchError, match="incomplete service table"):
        asyncio.run(c.connect())
    assert ble.log == ["probe", "sperax", "ftms", "probe"]
    assert c._sperax is None


# --- WiLink transport connects through bleak-retry-connector -----------------


def test_wilink_connects_a_ble_device_through_bleak_retry_connector(ble, monkeypatch):
    import ph4_walkingpad.pad as ph4

    from walkingpad_controller.wilink import WiLinkController

    async def bare_connect(self, address=None):
        raise AssertionError("ph4's bare BleakClient.connect(timeout=10) used")

    monkeypatch.setattr(ph4.Controller, "connect", bare_connect)
    device = BLEDevice(MAC, "Walkingpad", {})
    wilink = WiLinkController()
    asyncio.run(wilink.connect(device))
    assert ble.log == ["wilink"]
    assert wilink.connected


def test_wilink_connect_failure_leaves_no_client(ble):
    from walkingpad_controller._wilink_transport import WiLinkTransport

    ble.reachable = False
    transport = WiLinkTransport()
    with pytest.raises(BleakError):
        asyncio.run(transport.run(BLEDevice(MAC, "Walkingpad", {})))
    assert transport.client is None
