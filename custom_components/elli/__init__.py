"""Elli Charger over local Modbus TCP or EEBUS."""

from __future__ import annotations

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from .const import CONF_CONNECTION, CONNECTION_EEBUS, DOMAIN
from .coordinator import ElliConfigEntry, ElliCoordinator
from .eebus import EebusCoordinator, connection_of
from .services import async_setup_services

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.NUMBER,
    Platform.SENSOR,
    Platform.SWITCH,
]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ElliConfigEntry) -> bool:
    if entry.data.get(CONF_CONNECTION) == CONNECTION_EEBUS:
        coordinator = EebusCoordinator(hass, entry)
    else:
        coordinator = ElliCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ElliConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        if isinstance(entry.runtime_data, EebusCoordinator):
            await entry.runtime_data.async_shutdown()
        else:
            await entry.runtime_data.charger.close()
    return unloaded


async def _async_reload(hass: HomeAssistant, entry: ElliConfigEntry) -> None:
    coordinator = entry.runtime_data
    if isinstance(coordinator, EebusCoordinator) and coordinator.connection == connection_of(entry.data):
        # EEBUS options apply without reconnecting.
        coordinator.apply_options()
        coordinator.async_update_listeners()
        return
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_entry(hass: HomeAssistant, entry: ElliConfigEntry) -> None:
    """Forget what Home Assistant wanted from this wallbox (charging on/off, current)."""
    await Store(hass, 1, f"{DOMAIN}.{entry.entry_id}").async_remove()
