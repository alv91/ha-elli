"""EEBUS connection (elli-eebus): coordinator and base entity."""

from __future__ import annotations

import asyncio
from functools import partial
import logging
from pathlib import Path
from typing import Any

from ._vendor.ellieebus import ElliEebus, ElliError, ElliStatus, LimitBelowMinimum
from ._vendor.pyeebus.spine import SpineError
from ._vendor.pyeebus.usecases import DataNotAvailable

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity, DataUpdateCoordinator

from .const import CONF_HOLD_LIMITS, CONF_SKI, DOMAIN, EEBUS_NAME, EEBUS_SETUP_WAIT, MANUFACTURER

_LOGGER = logging.getLogger(__name__)


def state_dir(hass: HomeAssistant, ski: str) -> Path:
    """Where our EEBUS identity (certificate) for this wallbox is kept."""
    return Path(hass.config.path(".storage", DOMAIN, ski))


async def async_get_zeroconf(hass: HomeAssistant) -> Any:
    """Home Assistant's shared zeroconf instance (needed so the wallbox finds us)."""
    from homeassistant.components import zeroconf

    return await zeroconf.async_get_async_instance(hass)


async def async_create_client(hass: HomeAssistant, ski: str, host: str, port: int) -> ElliEebus:
    zc = await async_get_zeroconf(hass)
    # Reads and creates the certificate and trust files: not in the event loop.
    return await hass.async_add_executor_job(
        partial(ElliEebus, ski, state_dir=state_dir(hass, ski), host=host, port=port,
                local_port=0, name=EEBUS_NAME, zeroconf=zc, announce=zc is not None)
    )


def connection_of(data) -> tuple:
    return data.get(CONF_HOST), data.get(CONF_PORT), data.get(CONF_SKI)


class EebusCoordinator(DataUpdateCoordinator[ElliStatus]):
    """Push based: the wallbox reports changes, nothing is polled."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN)
        self.client: ElliEebus | None = None
        self._unsub = None
        self.target_power: float | None = None  # W the user wants while the limit is on
        self._pause_test: asyncio.Task | None = None
        self.last_pause_test: dict[str, Any] | None = None  # for the diagnostics
        self.connection: tuple | None = None  # (host, port, SKI) the client was created with

    async def _async_setup(self) -> None:
        data = self.config_entry.data
        self.connection = connection_of(data)
        self.client = await async_create_client(self.hass, data[CONF_SKI], data[CONF_HOST], data[CONF_PORT])
        self.apply_options()
        self._unsub = self.client.add_listener(self.async_set_updated_data)
        await self.client.start()
        try:
            await self.client.wait_connected(EEBUS_SETUP_WAIT)
            await asyncio.sleep(1)  # first data
        except TimeoutError:
            _LOGGER.warning("Elli wallbox %s did not connect yet, retrying in the background",
                            data[CONF_HOST])

    async def _async_update_data(self) -> ElliStatus:
        assert self.client is not None
        return self.client.status()

    async def async_shutdown(self) -> None:
        if self._pause_test is not None and not self._pause_test.done():
            # puts back what it changed, which needs the connection
            self._pause_test.cancel()
            await asyncio.wait([self._pause_test], timeout=30)
        if self._unsub:
            self._unsub()
            self._unsub = None
        if self.client is not None:
            client, self.client = self.client, None
            await client.stop()
        await super().async_shutdown()

    @callback
    def apply_options(self) -> None:
        """Options the client takes while connected."""
        if self.client is not None:
            self.client.hold_limits_after_plug_in = self.config_entry.options.get(CONF_HOLD_LIMITS) or None

    # control
    async def _call(self, coro) -> None:
        try:
            await coro
        except LimitBelowMinimum as err:
            raise ServiceValidationError(
                str(err),
                translation_domain=DOMAIN,
                translation_key="limit_below_minimum",
                translation_placeholders={
                    "power": f"{err.watts:.0f}",
                    "minimum": f"{err.minimum:.0f}",
                    "current": f"{err.min_current:g}",
                    "phases": str(err.phases),
                    "standard": err.communication_standard or "unknown",
                },
            ) from err
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        except (ElliError, DataNotAvailable) as err:
            raise HomeAssistantError(f"Wallbox not ready: {err}") from err
        except (SpineError, TimeoutError) as err:
            raise HomeAssistantError(f"Wallbox rejected the command: {err!r}") from err
        self.async_set_updated_data(self.client.status())

    async def async_test_pause(self, method: str, pause: int) -> dict[str, Any]:
        """Try out one way to hold the car; the result is also in the diagnostics."""
        result: dict[str, Any] = {}

        async def run() -> None:
            self._pause_test = asyncio.create_task(self.client.test_pause(method, pause))
            try:
                result.update((await self._pause_test).as_dict())
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                raise ElliError("the pause test was stopped") from None

        await self._call(run())
        self.last_pause_test = result
        return result

    @property
    def limit_active(self) -> bool:
        return bool(self.data and self.data.power_limit_active)

    def default_target(self) -> float:
        d = self.data
        if d and d.power_limit_active and d.power_limit:
            return d.power_limit
        return (d.max_power or d.nominal_max_power or 11000.0) if d else 11000.0

    async def async_set_target_power(self, watts: float) -> None:
        previous, self.target_power = self.target_power, watts
        if self.limit_active:
            try:
                await self._call(self.client.set_power_limit(watts))
            except HomeAssistantError:
                self.target_power = previous
                raise
        else:
            self.async_update_listeners()

    async def async_set_limit_active(self, active: bool) -> None:
        if active:
            await self._call(self.client.set_power_limit(
                self.target_power if self.target_power is not None else self.default_target()))
        else:
            await self._call(self.client.clear_power_limit())

    async def async_set_failsafe(self, watts: float | None = None, seconds: float | None = None) -> None:
        await self._call(self.client.set_failsafe(watts, seconds))


def add_when_reported(coordinator: EebusCoordinator, entry: ConfigEntry, async_add_entities,
                      descriptions, factory) -> None:
    """Add the entities, the optional ones as soon as the wallbox reports their value.

    The first generation reports the vehicle, its currents and energy only while a car is
    plugged in, which need not be the case when Home Assistant starts (ha-elli #3).
    """
    added: set[str] = set()

    @callback
    def add_new() -> None:
        status = coordinator.data
        new = [d for d in descriptions if d.key not in added
               and (not d.optional or (status is not None and d.value_fn(status) is not None))]
        if new:
            added.update(d.key for d in new)
            async_add_entities(factory(coordinator, d) for d in new)

    add_new()
    entry.async_on_unload(coordinator.async_add_listener(add_new))


class EebusEntity(CoordinatorEntity[EebusCoordinator]):
    _attr_has_entity_name = True

    def __init__(self, coordinator: EebusCoordinator, key: str) -> None:
        super().__init__(coordinator)
        entry = coordinator.config_entry
        status = coordinator.data
        self._attr_unique_id = f"{entry.unique_id}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.unique_id)},
            name=entry.title,
            manufacturer=(status.brand if status and status.brand else MANUFACTURER),
            model="Charger (EEBUS)",
            serial_number=status.serial if status else None,
            sw_version=status.software if status else None,
        )

    @property
    def available(self) -> bool:
        return super().available and bool(self.coordinator.data and self.coordinator.data.connected)
