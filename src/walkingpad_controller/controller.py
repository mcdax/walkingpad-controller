"""Unified WalkingPad treadmill controller with auto protocol detection.

This is the main entry point for controlling WalkingPad/KingSmith treadmills.
It auto-detects the BLE protocol (FTMS, legacy WiLink or Sperax/WLT6200)
and delegates to the matching backend.

Example usage:

    from bleak import BleakScanner
    from walkingpad_controller import WalkingPadController

    device = await BleakScanner.find_device_by_name("KS-HD-Z1D")
    controller = WalkingPadController(ble_device=device)
    await controller.connect()

    # Start the belt (runs at minimum speed)
    await controller.start()

    # Set desired speed via the speed slider / set_speed()
    await controller.set_speed(3.0)

    # Get status
    print(controller.status)

    # Stop
    await controller.stop()
    await controller.disconnect()
"""

from __future__ import annotations

import asyncio
import logging
from typing import Callable

from bleak import BleakClient
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError
from bleak_retry_connector import establish_connection

from ._callbacks import fire_callbacks
from .a1 import is_a1_layout
from .const import (
    FTMS_NAME_PREFIXES,
    FTMS_SERVICE_UUID,
    MAX_CONNECT_RETRIES,
    RETRY_DELAY_SECONDS,
    SPERAX_NAME_PREFIXES,
    SPERAX_SERVICE_UUID,
    WILINK_SERVICE_UUID,
    OperatingMode,
    ProtocolType,
)
from .exceptions import (
    FtmsOfferedError,
    ProtocolMismatchError,
    UnknownProtocolError,
)
from .ftms import FTMSController, supports_sound
from .models import TreadmillStatus

_LOGGER = logging.getLogger(__name__)

# Where the protocol in use comes from (WalkingPadController._protocol_source).
_FROM_NAME = "name"  # BLE / configured name prefix
_FROM_HINT = "hint"  # set_known_protocol(), not yet confirmed
_FROM_PROBE = "probe"  # probe connection, not yet confirmed
_FROM_CONNECTION = "connection"  # a backend connected with it


class WalkingPadController:
    """Unified WalkingPad treadmill controller.

    Auto-detects the BLE protocol on first connection and delegates to
    FTMSController, WiLinkController or SperaxController.

    Args:
        ble_device: The BLE device to control.
        name: Optional friendly name for logging.
    """

    def __init__(self, ble_device: BLEDevice, name: str | None = None) -> None:
        self._ble_device = ble_device
        self._name = name or ble_device.name or ble_device.address
        self._protocol: ProtocolType = ProtocolType.UNKNOWN
        # Where _protocol comes from (one of the _FROM_* values; None while
        # it is UNKNOWN). Decides what connect() does when the live GATT
        # layout doesn't fit it.
        self._protocol_source: str | None = None
        # True once the device was known as FTMS (name, hint, probe or
        # connection) or any service table showed FTMS 0x1826 (including a
        # link the Sperax backend refused): Sperax is then never picked
        # automatically for it again (see _connect_sperax).
        self._ftms_seen = False
        self._connected = False
        self._lock = asyncio.Lock()

        # Protocol backends
        self._ftms: FTMSController | None = None
        self._wilink = None  # WiLinkController (lazy import)
        self._sperax = None  # SperaxController (lazy import)
        # Learned from the GATT layout; None until a probe or connection.
        self._remote_control: bool | None = None

        # Status callbacks
        self._status_callbacks: list[Callable[[TreadmillStatus], None]] = []
        self._disconnect_callbacks: list[Callable[[], None]] = []

        # Eagerly detect protocol from BLE name
        name_protocol = self._detect_protocol_from_name()
        if name_protocol is not None:
            self._set_protocol(name_protocol, _FROM_NAME)

    # --- Properties ---

    @property
    def name(self) -> str:
        """Device name."""
        return self._name

    @property
    def address(self) -> str:
        """BLE MAC address."""
        return self._ble_device.address

    @property
    def protocol(self) -> ProtocolType:
        """The detected or configured protocol type."""
        return self._protocol

    @property
    def _backend(self):
        """The active protocol backend, or None before connecting.

        Only one backend is ever set: each `_connect_*` sets its own after
        `connect()` cleared all three via `_close_backend`. Backends define
        no ``__bool__``, so ``or`` picks the first one that is not None.
        """
        return self._ftms or self._wilink or self._sperax

    @property
    def connected(self) -> bool:
        """Whether the device is currently connected.

        Defers to the active backend so the result reflects the live BLE
        state, not just a cached bool that can drift if the firmware
        unilaterally drops the link before the disconnect callback fires.
        """
        backend = self._backend
        return backend.connected if backend is not None else self._connected

    @property
    def status(self) -> TreadmillStatus:
        """Current treadmill status."""
        backend = self._backend
        return backend.status if backend is not None else TreadmillStatus()

    @property
    def min_speed(self) -> float:
        """Minimum speed in km/h."""
        backend = self._backend
        return backend.min_speed if backend is not None else 0.5

    @property
    def max_speed(self) -> float:
        """Maximum speed in km/h."""
        backend = self._backend
        return backend.max_speed if backend is not None else 6.0

    @property
    def speed_increment(self) -> float:
        """Speed increment in km/h."""
        backend = self._backend
        return backend.speed_increment if backend is not None else 0.1

    @property
    def supports_remote_control(self) -> bool | None:
        """Whether the belt can be controlled, or None if not known yet.

        False for a telemetry-only device (the early A1, WPA1F). That is
        decided by the GATT layout, never by the name, so a WiLink device
        reports None until the first probe or connection; each successful
        connection overrides what a probe found. FTMS and Sperax are always
        True. Control commands on a telemetry-only device return False
        without reaching GATT.
        """
        if self._remote_control is not None:
            return self._remote_control
        if self._protocol in (ProtocolType.FTMS, ProtocolType.SPERAX):
            return True
        return None

    @property
    def firmware_version(self) -> str:
        """Firmware string, or empty if unavailable.

        Read from Software Revision String (`0x2A28`) on FTMS devices.
        Returns an empty string for WiLink and Sperax devices (not implemented).
        """
        if self._ftms:
            return self._ftms.firmware_version
        return ""

    # --- Callbacks ---

    def register_status_callback(
        self, callback: Callable[[TreadmillStatus], None]
    ) -> None:
        """Register a callback for status updates.

        The callback receives a TreadmillStatus object whenever the device
        reports new data (FTMS notifications, WiLink polling or Sperax
        polled status).
        """
        self._status_callbacks.append(callback)

    def register_disconnect_callback(self, callback: Callable[[], None]) -> None:
        """Register a callback for disconnect events."""
        self._disconnect_callbacks.append(callback)

    def _on_status_update(self, status: TreadmillStatus) -> None:
        """Internal handler for status updates from the backend."""
        fire_callbacks(
            self._status_callbacks, _LOGGER, "Error in status callback", status
        )

    def _on_disconnect(self) -> None:
        """Internal handler for disconnect events from the backend."""
        _LOGGER.warning("Device disconnected")
        self._connected = False
        fire_callbacks(self._disconnect_callbacks, _LOGGER, "Error in disconnect callback")

    # --- Protocol Detection ---

    def _detect_protocol_from_name(self) -> ProtocolType | None:
        """Detect protocol from the BLE device name.

        Prefers the live ``BLEDevice.name`` but falls back to the configured
        name (``self._name``, e.g. the name stored by the Home Assistant config
        entry). On a restart the BT proxy often hands over a ``BLEDevice`` with
        no name yet; without this fallback the protocol would read UNKNOWN at
        setup, hiding protocol-specific entities until the device is re-added.
        The fallback resolves to the MAC address when no name exists, which
        matches no prefix, so there is no risk of a false positive.

        Returns None if the name doesn't give a definitive answer.
        """
        ble_name = self._ble_device.name or self._name or ""
        for prefix in FTMS_NAME_PREFIXES:
            if ble_name.startswith(prefix):
                _LOGGER.info(
                    "Detected FTMS protocol from BLE name '%s' (prefix '%s')",
                    ble_name,
                    prefix,
                )
                return ProtocolType.FTMS
        for prefix in SPERAX_NAME_PREFIXES:
            if ble_name.startswith(prefix):
                _LOGGER.info(
                    "Detected Sperax protocol from BLE name '%s' (prefix '%s')",
                    ble_name,
                    prefix,
                )
                return ProtocolType.SPERAX
        return None

    def _detect_protocol_from_services(self, service_uuids: set[str]) -> ProtocolType:
        """Determine the protocol based on discovered service UUIDs."""
        has_ftms = FTMS_SERVICE_UUID.lower() in service_uuids
        has_wilink = WILINK_SERVICE_UUID.lower() in service_uuids
        has_sperax = SPERAX_SERVICE_UUID.lower() in service_uuids

        if has_ftms and not has_wilink:
            _LOGGER.info("Detected FTMS protocol (no WiLink service)")
            return ProtocolType.FTMS
        elif has_wilink:
            _LOGGER.info("Detected legacy WiLink protocol")
            return ProtocolType.WILINK
        elif has_sperax:
            _LOGGER.info("Detected Sperax protocol (service 0xFFF0)")
            return ProtocolType.SPERAX
        else:
            # Not final: the probe still checks for the early A1 layout.
            _LOGGER.debug("No known protocol service found")
            return ProtocolType.UNKNOWN

    async def _detect_protocol_from_probe(self) -> ProtocolType:
        """Detect protocol by probing BLE services.

        Returns UNKNOWN only if the device was reachable and offers none of
        the known services.

        Raises:
            BleakError: If the device could not be reached (as for any
                other connection attempt); nothing was learned then.
        """
        _LOGGER.info("Probing protocol for %s", self._ble_device.address)
        client: BleakClient | None = None
        try:
            client = await establish_connection(
                BleakClient,
                self._ble_device,
                self._name,
            )
            service_uuids = {s.uuid.lower() for s in client.services}
            _LOGGER.debug(
                "Probe of %s found services: %s",
                self._ble_device.address,
                ", ".join(sorted(service_uuids)) or "none",
            )
            if FTMS_SERVICE_UUID.lower() in service_uuids:
                self._ftms_seen = True
            protocol = self._detect_protocol_from_services(service_uuids)
            if protocol == ProtocolType.UNKNOWN and is_a1_layout(client.services):
                _LOGGER.info(
                    "Detected early A1 WiLink layout (service 0xFEE7); telemetry only"
                )
                self._remote_control = False
                return ProtocolType.WILINK
            if protocol == ProtocolType.UNKNOWN:
                _LOGGER.warning(
                    "No known protocol detected; services found: %s",
                    ", ".join(sorted(service_uuids)) or "none",
                )
            else:
                # The live connection has the final word (see connect()).
                self._remote_control = True
            return protocol
        except (BleakError, TimeoutError) as err:
            # Not reachable is not "unknown protocol": let the caller see
            # the connection error (and log it) like any other.
            _LOGGER.debug("Protocol probe failed: %s", err)
            raise
        finally:
            if client is not None and client.is_connected:
                try:
                    await client.disconnect()
                except BleakError:
                    pass

    # --- Connection ---

    def set_known_protocol(self, protocol: ProtocolType | str | None) -> None:
        """Use a protocol detected on an earlier connection.

        For callers that persist ``protocol`` (e.g. across restarts): the
        next ``connect()`` then skips the extra probe connection that a
        device without a telling name (WiLink) otherwise needs. Name-based
        detection still wins, and the live connection still checks the GATT
        layout: if it doesn't fit, ``connect()`` probes and continues with
        the detected protocol (see ``protocol`` for the result). A failure
        to reach the device keeps the hint.

        Ignored once the protocol is known from the name, a probe or a
        connection. None or UNKNOWN withdraws an unconfirmed hint.

        Args:
            protocol: A ``ProtocolType`` or its value (e.g. ``"wilink"``).

        Raises:
            ValueError: If ``protocol`` is no ``ProtocolType`` value.
        """
        known = ProtocolType.UNKNOWN if protocol is None else ProtocolType(protocol)
        if (
            self._protocol != ProtocolType.UNKNOWN
            and self._protocol_source != _FROM_HINT
        ):
            return
        self._set_protocol(known, _FROM_HINT)

    def _set_protocol(self, protocol: ProtocolType, source: str) -> None:
        """Use ``protocol``, learned from ``source`` (a _FROM_* value)."""
        self._protocol = protocol
        self._protocol_source = None if protocol == ProtocolType.UNKNOWN else source
        if protocol == ProtocolType.FTMS:
            self._ftms_seen = True

    async def _probe_protocol(self) -> None:
        """Detect the protocol with a probe connection and use it.

        The protocol is UNKNOWN while probing, so a probe that cannot reach
        the device leaves nothing stale behind.
        """
        self._set_protocol(ProtocolType.UNKNOWN, _FROM_PROBE)
        self._set_protocol(await self._detect_protocol_from_probe(), _FROM_PROBE)

    async def connect(self) -> None:
        """Connect to the device, auto-detecting protocol if needed.

        If the live GATT layout doesn't fit the protocol in use, a protocol
        detected by name is kept (the error propagates); any other (stored
        via ``set_known_protocol``, probed, or confirmed by an earlier
        connection) is detected again with one probe per call. A protocol
        that still doesn't fit is forgotten, so the next call probes again.
        FTMS pads can offer the Sperax service 0xFFF0 too: once the device
        was known as FTMS or a service table showed FTMS 0x1826, Sperax is
        never picked automatically (a table with only 0xFFF0 is taken as
        incomplete, FTMS is assumed and ``ProtocolMismatchError`` raised),
        and a known FTMS protocol is only replaced by a successful
        connection with another protocol.

        Raises:
            BleakError: If the BLE connection fails after all retries,
                including a protocol probe that could not reach the device.
            ProtocolMismatchError: If the device was reachable but its GATT
                layout doesn't fit the detected protocol (a ``BleakError``).
            UnknownProtocolError: If the device was reachable but offers
                none of the supported protocols (a ``RuntimeError``).
        """
        async with self._lock:
            if self.connected:
                return
            # The cached flag can be stale after a drop the backend didn't
            # report; close any leftover backend before connecting again.
            await self._close_backend()

            _LOGGER.info("Connecting to %s (%s)", self._name, self._ble_device.address)
            known, known_source = self._protocol, self._protocol_source
            try:
                await self._detect_and_connect()
            except BaseException as err:
                self._keep_ftms_after_failure(known, known_source, err)
                raise

            self._set_protocol(self._protocol, _FROM_CONNECTION)
            self._connected = True
            self._remote_control = getattr(
                self._backend, "supports_remote_control", True
            )
            _LOGGER.info("Connected via %s protocol", self._protocol.value)

    async def _detect_and_connect(self) -> None:
        """Detect the protocol if needed and connect its backend (see connect)."""
        probed = False
        if (
            self._protocol == ProtocolType.UNKNOWN
            or self._protocol_source == _FROM_HINT
        ):
            name_protocol = self._detect_protocol_from_name()
            if name_protocol is not None:
                self._set_protocol(name_protocol, _FROM_NAME)
            elif self._protocol == ProtocolType.UNKNOWN:
                await self._probe_protocol()
                probed = True

        try:
            await self._connect_backend()
        except ProtocolMismatchError as err:
            if self._protocol_source == _FROM_NAME:
                raise
            if probed:
                # Probe and live connection disagree (e.g. a stale GATT
                # cache on one of them): forget the probe result, so the
                # next call probes again instead of failing forever.
                self._set_protocol(ProtocolType.UNKNOWN, _FROM_PROBE)
                raise
            # Reachable, but the protocol learned earlier is stale (e.g.
            # stored by an older version): detect it again.
            _LOGGER.warning(
                "Known protocol %s does not match %s (%s); detecting it again",
                self._protocol.value,
                self._ble_device.address,
                err,
            )
            await self._probe_protocol()
            try:
                await self._connect_backend()
            except ProtocolMismatchError:
                self._set_protocol(ProtocolType.UNKNOWN, _FROM_PROBE)
                raise

    def _keep_ftms_after_failure(
        self, known: ProtocolType, known_source: str | None, err: BaseException
    ) -> None:
        """Let positive FTMS evidence survive a failed ``connect()``.

        A known FTMS protocol only gives way to a successful connection:
        anything inconclusive (incomplete table, unreachable, cancelled)
        keeps it, source included. A refused Sperax connection (see
        ``_connect_sperax``) means FTMS. A name-detected protocol stays.
        """
        if self._protocol_source == _FROM_NAME:
            return
        if known == ProtocolType.FTMS:
            self._set_protocol(known, known_source)
        elif isinstance(err, FtmsOfferedError):
            self._set_protocol(ProtocolType.FTMS, _FROM_PROBE)

    async def _connect_backend(self) -> None:
        """Connect the backend of the current protocol."""
        if self._protocol == ProtocolType.FTMS:
            await self._connect_ftms()
        elif self._protocol == ProtocolType.WILINK:
            await self._connect_wilink()
        elif self._protocol == ProtocolType.SPERAX:
            await self._connect_sperax()
        else:
            raise UnknownProtocolError(
                f"Unknown protocol for device {self._ble_device.address}: it offers "
                "no FTMS, WiLink (incl. early A1) or Sperax service"
            )

    async def _close_backend(self) -> None:
        """Disconnect and forget the current backend, if any."""
        backend = self._backend
        self._ftms = self._wilink = self._sperax = None
        self._connected = False
        if backend is not None:
            # Bleak reports explicit disconnects too; the old backend must
            # not tell our users that the new link dropped, nor forward a
            # late notification as the new link's status.
            backend._disconnect_callbacks.clear()
            backend._status_callbacks.clear()
            try:
                await backend.disconnect()
            except Exception:
                _LOGGER.debug("Error closing previous backend", exc_info=True)

    async def _connect_with_retries(self, label: str, factory, connect):
        """Connect a fresh backend from ``factory``, retrying failed attempts.

        ``connect(backend)`` performs the backend's connect call. Status
        callbacks are registered before connecting; disconnect callbacks
        only once the attempt succeeded, so a failed attempt's link can't
        report a disconnect later. Returns the connected backend.
        """
        last_error: Exception | None = None
        for attempt in range(1, MAX_CONNECT_RETRIES + 1):
            backend = factory()
            backend.register_status_callback(self._on_status_update)
            try:
                await connect(backend)
            except ProtocolMismatchError:
                # The service table won't change on a retry.
                raise
            except (BleakError, TimeoutError) as err:
                last_error = err
                _LOGGER.warning(
                    "%s connection attempt %d/%d failed: %s",
                    label,
                    attempt,
                    MAX_CONNECT_RETRIES,
                    err,
                )
                if attempt < MAX_CONNECT_RETRIES:
                    await asyncio.sleep(RETRY_DELAY_SECONDS)
                continue
            if not backend.connected:
                # Dropped between setup and here; close it and retry.
                await backend.disconnect()
                last_error = BleakError(f"{label}: link dropped right after connecting")
                continue
            backend.register_disconnect_callback(self._on_disconnect)
            return backend
        raise last_error  # type: ignore[misc]

    async def _connect_ftms(self) -> None:
        """Connect using the FTMS protocol with retry logic."""
        self._ftms = await self._connect_with_retries(
            "FTMS",
            FTMSController,
            lambda ftms: ftms.connect(self._ble_device, self._name),
        )

    async def _connect_wilink(self) -> None:
        """Connect using the legacy WiLink protocol (no retries)."""
        from .wilink import WiLinkController

        wilink = WiLinkController()
        wilink.register_status_callback(self._on_status_update)
        wilink.register_disconnect_callback(self._on_disconnect)
        await wilink.connect(self._ble_device)
        # Only a connected backend: after a failed attempt, commands must
        # find no backend instead of a half-set-up one.
        self._wilink = wilink

    async def _connect_sperax(self) -> None:
        """Connect using the Sperax / WLT6200 protocol with retry logic.

        The one place where the FTMS-over-Sperax rule lives: FTMS pads offer
        the Sperax service 0xFFF0 too (e.g. the Z3 Hybrid) and may list it
        without FTMS 0x1826 right after power-on. Once the device was known
        as FTMS or any service table showed 0x1826, Sperax is refused unless
        the name says Sperax (a P3 Max never shows 0x1826).

        Raises:
            FtmsOfferedError: If the device has shown FTMS (here or on the
                link the Sperax backend refused).
        """
        from .sperax import SperaxController

        if self._ftms_seen and self._protocol_source != _FROM_NAME:
            _LOGGER.warning(
                "%s has shown FTMS before; not using Sperax, assuming FTMS "
                "(incomplete service table)",
                self._ble_device.address,
            )
            raise FtmsOfferedError(
                f"{self._ble_device.address} has shown FTMS (0x1826) before; not "
                "connecting via Sperax, assuming FTMS (incomplete service table)"
            )

        async def connect(sperax: SperaxController) -> None:
            try:
                await sperax.connect(self._ble_device)
            finally:
                # The backend sets the flag before it closes the refused
                # link, so the evidence survives a cancellation during that
                # close (which replaces FtmsOfferedError).
                if sperax.ftms_offered:
                    self._ftms_seen = True

        self._sperax = await self._connect_with_retries(
            "Sperax", SperaxController, connect
        )
        # Connected: the backend found no 0x1826 on this live table, and only
        # the name could get us here despite earlier evidence (e.g. a stale
        # FTMS hint before the name was known). Drop that evidence, or the
        # next reconnect (source "connection", not "name") would refuse it.
        self._ftms_seen = False

    async def disconnect(self) -> None:
        """Disconnect from the device.

        Tears down the backend whenever either the cached ``_connected`` flag
        or the backend itself says the link is up. Relying on the flag alone
        misses the case where the firmware dropped the link (so our callback
        cleared the flag) but Bleak still holds an open client to close.
        """
        async with self._lock:
            backend = self._backend
            backend_alive = backend is not None and backend.connected
            if not self._connected and not backend_alive:
                return
            try:
                if backend is not None:
                    await backend.disconnect()
            except Exception:
                _LOGGER.exception("Error during disconnect")
            finally:
                self._connected = False

    # --- Commands ---

    async def start(self) -> bool:
        """Start the treadmill belt.

        For FTMS devices, sends START_OR_RESUME and waits for the belt
        to begin moving.  Does NOT send SET_TARGET_SPEED — the user
        must set speed explicitly via set_speed() (e.g. the HA speed
        slider).  Sending a speed command during motor spin-up crashes
        the BLE connection on KingSmith firmware.

        For WiLink devices, sends the standard start command. Sperax resumes
        at the cached target speed (at least the minimum).

        Returns:
            True if the belt is running (FTMS) or the command was sent.
            False on a lost connection, timeout, rejection or a pause
            during spin-up.
        """
        backend = self._backend
        if backend is not None:
            return await backend.start()

        _LOGGER.warning("No protocol backend available")
        return False

    async def stop(self) -> bool:
        """Stop the treadmill — full session end. Counters reset.

        On FTMS this sends `STOP_OR_PAUSE` with the STOP parameter (0x01).
        On devices that reject STOP while the belt moves (KingSmith R3,
        `KS-AP-*`) it pauses first and sends STOP only once fresh telemetry
        confirms 0 km/h.
        For most user-facing UIs you probably want `pause()` instead — that
        matches the phone-app and physical-remote behaviour where pressing
        the stop button leaves the session live and resumable.

        Returns:
            True if the command was sent successfully.
        """
        backend = self._backend
        if backend is not None:
            return await backend.stop()

        _LOGGER.warning("No protocol backend available")
        return False

    async def pause(self, on_watch: Callable[[], None] | None = None) -> bool:
        """Pause the treadmill — session stays live, can be resumed.

        On FTMS this sends `STOP_OR_PAUSE` with the PAUSE parameter (0x02).
        The device decelerates to zero but preserves session counters
        (time, distance, calories, steps) so a subsequent `start()` resumes
        from where the user left off — same behaviour as pressing the
        physical stop button or the stop button in KS Fit.

        On the legacy WiLink protocol there is no separate pause opcode;
        we fall back to stop() and log a warning.

        Args:
            on_watch: FTMS only. Called once if the device rejected the PAUSE
                and this now only watches for the belt to move (up to 8 s, see
                `FTMSController.pause`). From then on other commands may be
                sent.

        Returns:
            True if the belt is paused or halting. See `FTMSController.pause`
            for the details on FTMS devices.
        """
        if self._ftms:
            return await self._ftms.pause(on_watch)
        elif self._wilink:
            _LOGGER.warning(
                "WiLink protocol has no separate pause; falling back to stop"
            )
            return await self._wilink.stop()
        elif self._sperax:
            # Sperax has its own pause state (counters kept).
            return await self._sperax.pause()

        _LOGGER.warning("No protocol backend available")
        return False

    async def wait_for_pending_pause(self) -> None:
        """Wait until a PAUSE that is just being sent has been answered.

        For callers that use ``on_watch`` and drop a start or speed change if
        a newer halt was requested: wait here, then decide. FTMS only; returns
        at once otherwise.
        """
        if self._ftms:
            await self._ftms.wait_for_pending_pause()

    async def set_speed(self, speed_kmh: float) -> bool:
        """Set the treadmill speed.

        A speed of 0 or less always asks the belt to pause and never starts
        it. Otherwise, per protocol: FTMS sends SET_TARGET_SPEED directly if
        the belt runs, else starts it, waits for motion, then sets the speed;
        WiLink and Sperax send the speed directly.

        Args:
            speed_kmh: Target speed in km/h.

        Returns:
            True if the command was sent successfully.
        """
        if speed_kmh <= 0:
            # 0 km/h means "halt", not "minimum speed" — and must never
            # start a stopped belt.
            # The cached speed can be stale (e.g. 0 right after a reconnect),
            # so always ask the belt to pause; a stopped belt may reject it.
            # A disconnect resets the cached speed to 0, which proves nothing
            # about the belt, so only trust it while still connected.
            paused = await self.pause()
            return paused or (self.connected and self.status.speed == 0)

        if self._ftms:
            # The FTMS backend decides between "set directly" and "start
            # first" under its operation lock (cold-start and run-down
            # invariants, see FTMSController.set_speed).
            return await self._ftms.set_speed(speed_kmh)

        elif self._wilink:
            return await self._wilink.set_target_speed(speed_kmh)

        elif self._sperax:
            # The WLT6200 run command carries the speed directly and there is
            # no cold-start crash to work around, so a single call suffices
            # whether the belt is stopped or already moving.
            return await self._sperax.set_target_speed(speed_kmh)

        _LOGGER.warning("No protocol backend available")
        return False

    async def set_incline(self, incline_step: int) -> bool:
        """Set the incline as a discrete step.

        Only the Sperax / WLT6200 backend supports incline today (steps 0-10).
        FTMS/WiLink backends return False.

        Args:
            incline_step: Incline step (0-10).

        Returns:
            True if the command was sent successfully.
        """
        if self._sperax:
            return await self._sperax.set_target_inclination(incline_step)

        _LOGGER.warning("Incline control not supported on this device")
        return False

    async def set_vibration(self, level: int) -> bool:
        """Set the vibration level (0 = off, 1-4).

        Only the Sperax / WLT6200 backend supports vibration. Note the belt
        and vibration motor are mutually exclusive on the P3 Max. FTMS/WiLink
        backends return False.

        Args:
            level: Vibration level (0 = off, 1-4).

        Returns:
            True if the command was sent successfully.
        """
        if self._sperax:
            return await self._sperax.set_vibration(level)

        _LOGGER.warning("Vibration control not supported on this device")
        return False

    @property
    def supports_sound(self) -> bool:
        """Whether the buzzer can be switched (from the BLE name, also offline).

        Never on a device known to be telemetry-only.
        """
        if self.supports_remote_control is False:
            return False
        return supports_sound(self._ble_device.name or self._name)

    async def set_sound(self, on: bool) -> bool:
        """Turn the buzzer on or off.

        Only KS-HD-* FTMS devices support this today; others return False.

        Returns:
            True once the device reports the requested state.
        """
        if self._ftms:
            return await self._ftms.set_sound(on)

        _LOGGER.warning("Sound control not supported on this device")
        return False

    async def switch_mode(self, mode: OperatingMode) -> bool:
        """Switch the treadmill operating mode.

        FTMS devices don't support auto/manual modes natively.
        STANDBY maps to stop, AUTO maps to start at min speed.

        Args:
            mode: The target operating mode.

        Returns:
            True if the command was sent successfully.
        """
        if self._ftms:
            if mode == OperatingMode.STANDBY:
                return await self._ftms.stop()
            elif mode == OperatingMode.AUTO:
                return await self._ftms.start()
            return True  # MANUAL is the default FTMS state

        elif self._wilink:
            return await self._wilink.switch_mode(mode.value)

        elif self._sperax:
            return await self._sperax.switch_mode(mode.value)

        _LOGGER.warning("No protocol backend available")
        return False

    async def update_state(self) -> None:
        """Request current state from the device.

        For FTMS and Sperax devices, status is pushed (notifications / the
        poll loop), so this fires a synthetic update from cached data. For
        WiLink devices, this polls the device.
        """
        if self._wilink:
            await self._wilink.ask_stats()
            return
        backend = self._backend
        if backend is None:
            return
        if backend.connected:
            self._on_status_update(backend.status)
        else:
            self._connected = False

    def set_name(self, name: str) -> None:
        """Set the name used when the BLEDevice carries none.

        It is the fallback for name-based protocol detection on the next
        ``connect()`` (e.g. a name Home Assistant learned from a scan
        response after setup). The live ``BLEDevice.name`` still wins.
        """
        if name:
            self._name = name

    def update_ble_device(self, ble_device: BLEDevice) -> None:
        """Update the BLE device reference (e.g., after rediscovery).

        Args:
            ble_device: The new BLE device reference.
        """
        self._ble_device = ble_device
