"""Constants for the Elli Charger integration."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "elli"

DEFAULT_NAME: Final = "Elli Wallbox"
DEFAULT_PORT: Final = 502
DEFAULT_UNIT_ID: Final = 1
DEFAULT_SCAN_INTERVAL: Final = 5  # s, well below the 15 s default watchdog
MIN_SCAN_INTERVAL: Final = 2
MAX_SCAN_INTERVAL: Final = 60

CONF_UNIT_ID: Final = "unit_id"

MANUFACTURER: Final = "Elli"
MODEL: Final = "Charger 2"
WATCHDOG_MAX_SECONDS: Final = 65

# EEBUS
CONF_CONNECTION: Final = "connection"
CONNECTION_MODBUS: Final = "modbus"
CONNECTION_EEBUS: Final = "eebus"
CONF_SKI: Final = "ski"
DEFAULT_EEBUS_PORT: Final = 4711
FIRST_GEN_EEBUS_PORT: Final = 4712  # SHIP port of the first generation (no Modbus)
EEBUS_NAME: Final = "home-assistant"  # how we appear in the wallbox's list of EEBUS devices
EEBUS_PAIR_TIMEOUT: Final = 30  # s to wait for the wallbox after the user paired
EEBUS_SETUP_WAIT: Final = 15  # s to wait for the first data when the entry is set up

# Estimated state of charge from the car's energy demand (EEBUS, ISO 15118 cars only)
CONF_BATTERY_CAPACITY: Final = "battery_capacity"  # kWh usable, no default: the user knows the car
CONF_CHARGING_EFFICIENCY: Final = "charging_efficiency"  # %, from the wallbox to the battery
DEFAULT_CHARGING_EFFICIENCY: Final = 90
# s to hold an active limit back after a car is plugged in, until it reports its communication
# standard (EEBUS, Elli Charger 2). 0 = off: limits stay as they are.
CONF_HOLD_LIMITS: Final = "hold_limits_after_plug_in"
# Allows the actions that write more to the car than the power limit (EEBUS). Off by default.
CONF_EXPERIMENTAL_WRITES: Final = "experimental_writes"
