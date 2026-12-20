"""Binary sensors."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from elli2modbus import ChargerStatus
from ._vendor.ellieebus import ElliStatus

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import ElliConfigEntry, ElliCoordinator
from .eebus import EebusCoordinator, EebusEntity, add_when_reported
from .entity import ElliEntity


@dataclass(frozen=True, kw_only=True)
class ElliBinaryDescription(BinarySensorEntityDescription):
    value_fn: Callable[[ChargerStatus], bool]


BINARY_SENSORS = (
    ElliBinaryDescription(
        key="vehicle_connected",
        device_class=BinarySensorDeviceClass.PLUG,
        value_fn=lambda d: d.vehicle_connected,
    ),
    ElliBinaryDescription(
        key="charging",
        device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
        value_fn=lambda d: d.charging,
    ),
    ElliBinaryDescription(
        key="problem",
        device_class=BinarySensorDeviceClass.PROBLEM,
        value_fn=lambda d: d.problem,
    ),
)


@dataclass(frozen=True, kw_only=True)
class EebusBinaryDescription(BinarySensorEntityDescription):
    value_fn: Callable[[ElliStatus], bool | None]
    optional: bool = False


EEBUS_BINARY_SENSORS = (
    EebusBinaryDescription(
        key="connected",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.connected,
    ),
    EebusBinaryDescription(
        key="problem",
        device_class=BinarySensorDeviceClass.PROBLEM,
        value_fn=lambda d: None if d.operating_state is None
        else d.operating_state not in ("normalOperation", "standby"),
    ),
    EebusBinaryDescription(
        key="vehicle_connected",
        device_class=BinarySensorDeviceClass.PLUG,
        optional=True,
        value_fn=lambda d: d.vehicle_connected,
    ),
    EebusBinaryDescription(
        # current flowing; "Charge state" is already "active" while the car waits to start
        key="charging",
        device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
        optional=True,
        value_fn=lambda d: d.charging,
    ),
    EebusBinaryDescription(
        # the car asks the energy manager for power limits or incentives (CEVC updateRequired)
        key="plan_requested",
        entity_category=EntityCategory.DIAGNOSTIC,
        optional=True,
        value_fn=lambda d: None if d.plan_requested is None and d.incentives_requested is None
        else bool(d.plan_requested or d.incentives_requested),
    ),
    EebusBinaryDescription(
        # the active limit is non-zero but below what the car needs: it gets 0 A
        key="limit_below_minimum",
        device_class=BinarySensorDeviceClass.PROBLEM,
        optional=True,
        value_fn=lambda d: d.power_limit_below_minimum,
    ),
    EebusBinaryDescription(
        # hold_limits_after_plug_in: the limit is lifted until the car reports its standard
        key="limit_held",
        entity_category=EntityCategory.DIAGNOSTIC,
        optional=True,
        value_fn=lambda d: d.limit_held,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ElliConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    if isinstance(coordinator, EebusCoordinator):
        add_when_reported(coordinator, entry, async_add_entities, EEBUS_BINARY_SENSORS, EebusBinarySensor)
        return
    async_add_entities(ElliBinarySensor(coordinator, d) for d in BINARY_SENSORS)


class ElliBinarySensor(ElliEntity, BinarySensorEntity):
    entity_description: ElliBinaryDescription

    def __init__(
        self, coordinator: ElliCoordinator, description: ElliBinaryDescription
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool:
        return self.entity_description.value_fn(self.coordinator.data)


class EebusBinarySensor(EebusEntity, BinarySensorEntity):
    entity_description: EebusBinaryDescription

    def __init__(self, coordinator: EebusCoordinator, description: EebusBinaryDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def available(self) -> bool:
        if self.entity_description.key == "connected":
            return self.coordinator.last_update_success
        return super().available

    @property
    def is_on(self) -> bool | None:
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict | None:
        if self.entity_description.key != "plan_requested" or self.coordinator.data is None:
            return None
        return {"power_limits": self.coordinator.data.plan_requested,
                "incentives": self.coordinator.data.incentives_requested}
