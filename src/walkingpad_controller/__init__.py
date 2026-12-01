"""walkingpad-controller — Python library for controlling WalkingPad treadmills over BLE.

Supports FTMS (Fitness Machine Service), legacy WiLink (including the
telemetry-only early A1), and the Sperax / wi-linktech (WLT6200) protocols.
Protocol is auto-detected based on the BLE device name and services.

Quick start:

    from bleak import BleakScanner
    from walkingpad_controller import WalkingPadController

    device = await BleakScanner.find_device_by_name("KS-HD-Z1D")
    controller = WalkingPadController(ble_device=device)
    await controller.connect()
    await controller.start()
    print(controller.status)
    await controller.stop()
    await controller.disconnect()
"""

from .const import (
    A1_SERVICE_UUID,
    FTMS_NAME_PREFIXES,
    FTMS_SERVICE_UUID,
    SPERAX_NAME_PREFIXES,
    SPERAX_SERVICE_UUID,
    WILINK_SERVICE_UUID,
    BeltState,
    FTMSOpcode,
    FTMSResultCode,
    OperatingMode,
    ProtocolType,
)
from .controller import WalkingPadController
from .exceptions import ProtocolMismatchError, UnknownProtocolError
from .ftms import FTMSController
from .models import DeviceCapabilities, SpeedRange, TreadmillStatus
from .sperax import SperaxController
from .wilink import WiLinkController

__version__ = "1.2.1b1"

__all__ = [
    # Main controller
    "WalkingPadController",
    # Protocol-specific controllers
    "FTMSController",
    "WiLinkController",
    "SperaxController",
    # Data models
    "TreadmillStatus",
    "SpeedRange",
    "DeviceCapabilities",
    # Enums
    "BeltState",
    "OperatingMode",
    "ProtocolType",
    "FTMSOpcode",
    "FTMSResultCode",
    # Exceptions
    "ProtocolMismatchError",
    "UnknownProtocolError",
    # Constants
    "FTMS_SERVICE_UUID",
    "WILINK_SERVICE_UUID",
    "A1_SERVICE_UUID",
    "SPERAX_SERVICE_UUID",
    "FTMS_NAME_PREFIXES",
    "SPERAX_NAME_PREFIXES",
]
