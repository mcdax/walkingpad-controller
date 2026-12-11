"""WiLink (legacy) protocol wrapper around ph4-walkingpad.

This module wraps the ph4_walkingpad.pad.Controller to provide the same
interface as FTMSController, using the unified TreadmillStatus model.

The ph4-walkingpad package is an optional dependency. If it is not
installed, creating a WiLinkController raises ImportError.
"""

from __future__ import annotations

import logging
import time
from typing import Callable

from bleak.backends.device import BLEDevice

from ._callbacks import fire_callbacks
from .const import BeltState
from .models import TreadmillStatus

_LOGGER = logging.getLogger(__name__)


class WiLinkController:
    """Controller for legacy WalkingPad devices using the WiLink protocol.

    Wraps ph4_walkingpad.pad.Controller to provide a consistent API.
    Communicates over BLE service 0xFE00, or over 0xFEE7 on the early A1
    (WPA1F, 2019). The A1 layout is telemetry-only: only status queries
    are sent, all control commands return False (see a1.py).
    """

    def __init__(self) -> None:
        try:
            from ._wilink_transport import WiLinkTransport

            self._controller = WiLinkTransport()
        except ImportError:
            raise ImportError(
                "ph4-walkingpad is required for legacy WiLink devices. "
                "Install it with: pip install walkingpad-controller[wilink]"
            )

        self._connected = False
        self._status = TreadmillStatus()
        self._status_callbacks: list[Callable[[TreadmillStatus], None]] = []
        self._disconnect_callbacks: list[Callable[[], None]] = []

        # Register our status handler on the ph4 controller
        self._controller.handler_cur_status = self._on_status_update

    @property
    def connected(self) -> bool:
        """Return whether the device is connected.

        Defers to the underlying BleakClient so an unilateral disconnect
        (firmware drop, range loss) is reflected even if our disconnect
        callback hasn't fired yet.
        """
        if not self._connected:
            return False
        client = getattr(self._controller, "client", None)
        if client is not None and not client.is_connected:
            return False
        return True

    @property
    def status(self) -> TreadmillStatus:
        """Return the current treadmill status."""
        return self._status

    @property
    def supports_remote_control(self) -> bool:
        """Whether control commands are supported (False on the early A1).

        Reflects the GATT layout of the current or last connection; True
        before the first one.
        """
        return not getattr(self._controller, "telemetry_only", False)

    def _refuse_control(self, action: str) -> bool:
        """Log and return True if ``action`` must not be sent."""
        if self.supports_remote_control:
            return False
        _LOGGER.warning("WiLink: %s not sent; this device supports telemetry only", action)
        return True

    @property
    def min_speed(self) -> float:
        """Minimum speed in km/h (fixed for legacy devices)."""
        return 0.5

    @property
    def max_speed(self) -> float:
        """Maximum speed in km/h (fixed for legacy devices)."""
        return 6.0

    @property
    def speed_increment(self) -> float:
        """Speed increment in km/h (fixed for legacy devices)."""
        return 0.1

    def register_status_callback(
        self, callback: Callable[[TreadmillStatus], None]
    ) -> None:
        """Register a callback for status updates."""
        self._status_callbacks.append(callback)

    def register_disconnect_callback(self, callback: Callable[[], None]) -> None:
        """Register a callback for disconnect events."""
        self._disconnect_callbacks.append(callback)

    def _on_status_update(self, sender, data) -> None:
        """Handle status update from ph4_walkingpad Controller."""
        belt_state = (
            data.belt_state
            if data.belt_state in (e.value for e in BeltState)
            else BeltState.UNKNOWN
        )

        self._status = TreadmillStatus(
            belt_state=belt_state,
            speed=data.speed / 10.0,
            mode=data.manual_mode,
            distance=data.dist * 10,  # ph4 reports in 1/100 km, we want meters
            duration=data.time,
            steps=data.steps,
            calories=0,  # Not available via WiLink protocol
            calories_per_hour=0,
            heart_rate=0,
            timestamp=time.time(),
        )

        fire_callbacks(
            self._status_callbacks, _LOGGER, "Error in status callback", self._status
        )

    # --- Connection ---

    async def connect(self, ble_device: BLEDevice) -> None:
        """Connect to the WiLink treadmill.

        Args:
            ble_device: The BLE device to connect to.
        """
        _LOGGER.info("WiLink: Connecting to %s", ble_device.address)
        # A reused instance may still hold the flag of a link that dropped
        # without a callback; until this attempt succeeds nothing is up.
        self._connected = False
        # The disconnect callback lets the upper layers learn about a
        # unilateral BLE drop (range loss, firmware reboot, phone app
        # stealing the link) and trigger a reconnect. Bleak only takes it
        # when the client is created. run() closes the link itself if it
        # fails or is cancelled.
        await self._controller.run(
            ble_device, disconnected_callback=self._on_ble_disconnect
        )
        self._connected = True
        _LOGGER.info("WiLink: Connected to %s", ble_device.address)

    def _on_ble_disconnect(self, client) -> None:
        """Handle BLE disconnect from the underlying ph4 BleakClient.

        Only a link that connect() reported as up can drop: a failed or
        cancelled attempt raises instead, and disconnect() is intended.
        A late callback of an earlier client must not tear down the current
        connection, like in the FTMS and Sperax backends.
        """
        if client is not None and client is not getattr(self._controller, "client", None):
            return
        if not self._connected:
            return
        _LOGGER.warning("WiLink: BLE link dropped")
        self._connected = False
        fire_callbacks(self._disconnect_callbacks, _LOGGER, "Error in disconnect callback")

    async def disconnect(self) -> None:
        """Disconnect from the device."""
        # Before the link closes, so Bleak's callback reports no drop.
        self._connected = False
        try:
            await self._controller.disconnect()
        except Exception:
            _LOGGER.exception("Error during WiLink disconnect")
        finally:
            self._connected = False

    # --- Commands ---

    def _speed_tenths(self, speed_kmh: float) -> int:
        """Clamp to the supported range and convert to 0.1 km/h units.

        Rounds instead of truncating: ``int((0.6 + 0.3) * 10)`` is 8, not 9,
        in floating point.
        """
        speed_kmh = max(self.min_speed, min(self.max_speed, speed_kmh))
        return int(round(speed_kmh * 10))

    async def start(self, target_speed: float | None = None) -> bool:
        """Start the treadmill belt.

        Args:
            target_speed: Optional target speed in km/h. If provided and the
                belt starts successfully, the speed will be set afterward.

        Returns:
            True if the command was sent successfully.
        """
        if self._refuse_control("Start"):
            return False
        try:
            await self._controller.start_belt()
            if target_speed is not None:
                speed_tenths = self._speed_tenths(target_speed)
                await self._controller.change_speed(speed_tenths)
            return True
        except Exception as err:
            _LOGGER.warning("WiLink: Start failed: %s", err)
            return False

    async def stop(self) -> bool:
        """Stop the treadmill belt."""
        if self._refuse_control("Stop"):
            return False
        try:
            await self._controller.stop_belt()
            return True
        except Exception as err:
            _LOGGER.warning("WiLink: Stop failed: %s", err)
            return False

    async def set_target_speed(self, speed_kmh: float) -> bool:
        """Set the belt speed in km/h.

        Args:
            speed_kmh: Target speed in km/h.

        Returns:
            True if the command was sent successfully.
        """
        if self._refuse_control("Set speed"):
            return False
        try:
            speed_tenths = self._speed_tenths(speed_kmh)
            await self._controller.change_speed(speed_tenths)
            return True
        except Exception as err:
            _LOGGER.warning("WiLink: Set speed failed: %s", err)
            return False

    async def switch_mode(self, mode: int) -> bool:
        """Switch the treadmill operating mode.

        Args:
            mode: Operating mode (0=auto, 1=manual, 2=standby).

        Returns:
            True if the command was sent successfully.
        """
        if self._refuse_control("Switch mode"):
            return False
        try:
            await self._controller.switch_mode(mode)
            return True
        except Exception as err:
            _LOGGER.warning("WiLink: Switch mode failed: %s", err)
            return False

    async def ask_stats(self) -> None:
        """Request current status from the treadmill."""
        try:
            await self._controller.ask_stats()
        except Exception as err:
            _LOGGER.warning("WiLink: Ask stats failed: %s", err)
