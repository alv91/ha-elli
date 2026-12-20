"""Sensors."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from elli2modbus import ChargerStatus, ChargingState
from ._vendor.ellieebus import ElliStatus

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .const import CONF_BATTERY_CAPACITY, CONF_CHARGING_EFFICIENCY, DEFAULT_CHARGING_EFFICIENCY
from .coordinator import ElliConfigEntry, ElliCoordinator
from .eebus import EebusCoordinator, EebusEntity, add_when_reported
from .entity import ElliEntity
from .soc import SocEstimate, estimate_soc


@dataclass(frozen=True, kw_only=True)
class ElliSensorDescription(SensorEntityDescription):
    value_fn: Callable[[ChargerStatus], float | int | str | None]


def _current(phase: int) -> ElliSensorDescription:
    return ElliSensorDescription(
        key=f"current_l{phase + 1}",
        device_class=SensorDeviceClass.CURRENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda d: d.currents[phase],
    )


def _voltage(phase: int) -> ElliSensorDescription:
    return ElliSensorDescription(
        key=f"voltage_l{phase + 1}",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.voltages[phase],
    )


SENSORS: tuple[ElliSensorDescription, ...] = (
    ElliSensorDescription(
        key="charging_state",
        device_class=SensorDeviceClass.ENUM,
        options=[s.name.lower() for s in ChargingState] + ["unknown"],
        value_fn=lambda d: d.state.name.lower() if d.state else "unknown",
    ),
    ElliSensorDescription(
        # Register 14 is apparent power (VA); at charging power factor ~1
        # it is used as active power, as evcc does.
        key="power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.power,
    ),
    ElliSensorDescription(
        key="energy_total",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
        value_fn=lambda d: d.energy_total,
    ),
    ElliSensorDescription(
        key="energy_since_power_on",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
        entity_registry_enabled_default=False,
        value_fn=lambda d: d.energy_since_power_on,
    ),
    ElliSensorDescription(
        key="current_limit",
        device_class=SensorDeviceClass.CURRENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda d: d.current_limit,
    ),
    _current(0),
    _current(1),
    _current(2),
    _voltage(0),
    _voltage(1),
    _voltage(2),
    ElliSensorDescription(
        key="pcb_temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        suggested_display_precision=1,
        value_fn=lambda d: d.pcb_temperature,
    ),
)


@dataclass(frozen=True, kw_only=True)
class EebusSensorDescription(SensorEntityDescription):
    value_fn: Callable[[ElliStatus], float | int | str | None]
    optional: bool = False  # only created if the wallbox reports it


def _eebus_phase(kind: str, phase: int) -> EebusSensorDescription:
    current = kind == "current"

    def value(d: ElliStatus) -> float | None:
        values = d.currents if current else d.voltages
        return values[phase] if values and len(values) > phase else None

    return EebusSensorDescription(
        key=f"{kind}_l{phase + 1}",
        device_class=SensorDeviceClass.CURRENT if current else SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE if current else UnitOfElectricPotential.VOLT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1 if current else 0,
        optional=True,
        value_fn=value,
    )


EEBUS_SENSORS: tuple[EebusSensorDescription, ...] = (
    EebusSensorDescription(
        key="power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.power,
    ),
    EebusSensorDescription(
        key="active_power_limit",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.power_limit if d.power_limit_active else None,
    ),
    EebusSensorDescription(
        key="operating_state",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.operating_state,
    ),
    EebusSensorDescription(
        key="energy",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        suggested_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
        optional=True,
        value_fn=lambda d: d.energy,
    ),
    EebusSensorDescription(
        key="charge_state",
        optional=True,
        value_fn=lambda d: d.charge_state,
    ),
    *(_eebus_phase("current", i) for i in range(3)),
    *(_eebus_phase("voltage", i) for i in range(3)),
    # What the car reports (coordinated EV charging); only ISO 15118 cars report a demand.
    EebusSensorDescription(
        key="communication_standard",
        entity_category=EntityCategory.DIAGNOSTIC,
        optional=True,
        value_fn=lambda d: d.communication_standard,
    ),
    EebusSensorDescription(
        # the car's minimum current per phase x phases x voltage: a lower non-zero limit gives
        # 0 A (not the wallbox's minimum power, which stays the same)
        key="effective_min_power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        optional=True,
        value_fn=lambda d: d.effective_min_power,
    ),
    EebusSensorDescription(
        key="pv_mode",
        entity_category=EntityCategory.DIAGNOSTIC,
        optional=True,
        value_fn=lambda d: d.pv_mode,
    ),
    *(
        EebusSensorDescription(
            key=f"energy_demand_{kind}",
            device_class=SensorDeviceClass.ENERGY,
            native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
            suggested_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            suggested_display_precision=1,
            optional=True,
            value_fn=lambda d, kind=kind: getattr(d, f"energy_demand_{kind}"),
        )
        for kind in ("min", "optimal", "max")
    ),
    EebusSensorDescription(
        key="charge_strategy",
        device_class=SensorDeviceClass.ENUM,
        options=["no_demand", "direct_charging", "min_soc", "timed_charging"],
        optional=True,
        value_fn=lambda d: d.charge_strategy,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ElliConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    if isinstance(coordinator, EebusCoordinator):
        add_when_reported(coordinator, entry, async_add_entities, EEBUS_SENSORS, EebusSensor)
        add_when_reported(coordinator, entry, async_add_entities, (
            EebusSensorDescription(key="charge_plan", optional=True, value_fn=lambda d: d.charge_plan),
            EebusSensorDescription(key="estimated_soc", optional=True,
                                   value_fn=lambda d: soc_estimate(d, entry.options)),
        ), lambda c, d: ChargePlanSensor(c) if d.key == "charge_plan" else EstimatedSocSensor(c))
        async_add_entities([EebusEnergySensor(coordinator)])
        return
    async_add_entities(ElliSensor(coordinator, desc) for desc in SENSORS)


class ElliSensor(ElliEntity, SensorEntity):
    entity_description: ElliSensorDescription

    def __init__(
        self, coordinator: ElliCoordinator, description: ElliSensorDescription
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> float | int | str | None:
        return self.entity_description.value_fn(self.coordinator.data)


class EebusSensor(EebusEntity, SensorEntity):
    entity_description: EebusSensorDescription

    def __init__(self, coordinator: EebusCoordinator, description: EebusSensorDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> float | int | str | None:
        return self.entity_description.value_fn(self.coordinator.data)


class EnergyIntegrator:
    """Energy from power samples: each power value holds until the next one (left Riemann sum)."""

    def __init__(self, wh: float = 0.0) -> None:
        self.wh = wh
        self._power: float | None = None
        self._since: datetime | None = None

    def sample(self, power: float | None, now: datetime) -> None:
        """Add the energy since the last sample. None = no data, nothing is counted until the next value."""
        if self._power is not None and self._since is not None and now > self._since:
            self.wh += self._power * (now - self._since).total_seconds() / 3600
        self._power = max(power, 0.0) if power is not None else None
        self._since = now


class EebusEnergySensor(EebusEntity, RestoreSensor):
    """Energy calculated from the charging power, for the Energy dashboard.

    EEBUS wallboxes tested so far report no energy meter. The power is pushed only when it
    changes, so the sum is also advanced every minute.
    """

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.WATT_HOUR
    _attr_suggested_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: EebusCoordinator) -> None:
        super().__init__(coordinator, "energy_calculated")
        self._energy = EnergyIntegrator()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_sensor_data()
        if last is not None and last.native_value is not None:
            try:
                self._energy.wh = float(last.native_value)
            except (TypeError, ValueError):
                pass
        self._sample()
        self.async_on_remove(
            async_track_time_interval(self.hass, self._tick, timedelta(minutes=1))
        )

    def _sample(self) -> None:
        status = self.coordinator.data
        power = status.power if status is not None and status.connected else None
        self._energy.sample(power, dt_util.utcnow())

    @callback
    def _tick(self, _now: datetime) -> None:
        self._sample()
        self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._sample()
        super()._handle_coordinator_update()

    @property
    def native_value(self) -> float:
        return round(self._energy.wh, 1)


def soc_estimate(status: ElliStatus | None, options) -> SocEstimate | None:
    if status is None:
        return None
    return estimate_soc(status.energy_demand_max, options.get(CONF_BATTERY_CAPACITY), status.energy_demand_baseline,
                        status.energy if status.energy_scope == "session" else None,
                        options.get(CONF_CHARGING_EFFICIENCY, DEFAULT_CHARGING_EFFICIENCY))


class EstimatedSocSensor(EebusEntity, SensorEntity):
    """State of charge estimated from the car's energy demand and the usable capacity.

    Not measured: the car reports how much energy it needs until full (ISO 15118), at
    plug-in and on renegotiation; in between the energy charged since is taken off.
    """

    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator: EebusCoordinator) -> None:
        super().__init__(coordinator, "estimated_soc")

    @property
    def _estimate(self) -> SocEstimate | None:
        return soc_estimate(self.coordinator.data, self.coordinator.config_entry.options)

    @property
    def native_value(self) -> float | None:
        estimate = self._estimate
        return estimate.soc if estimate else None

    @property
    def extra_state_attributes(self) -> dict:
        status, estimate = self.coordinator.data, self._estimate
        options = self.coordinator.config_entry.options
        baseline = status.energy_demand_baseline if status else None
        return {
            "estimated": True,
            "source": estimate.source if estimate else None,
            "max_demand_wh": status.energy_demand_max if status else None,
            "demand_reported_at": dt_util.utc_from_timestamp(baseline.at).isoformat() if baseline else None,
            "energy_since_demand_wh": estimate.energy_since_demand if estimate else None,
            "usable_capacity_kwh": options.get(CONF_BATTERY_CAPACITY),
            "charging_efficiency_pct": options.get(CONF_CHARGING_EFFICIENCY, DEFAULT_CHARGING_EFFICIENCY),
        }


class ChargePlanSensor(EebusEntity, SensorEntity):
    """The car's own charge plan: when it plans to start charging, with all slots as attributes."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: EebusCoordinator) -> None:
        super().__init__(coordinator, "charge_plan")

    @property
    def native_value(self) -> datetime | None:
        plan = self.coordinator.data.charge_plan if self.coordinator.data else None
        start = next((slot.start for slot in plan or () if slot.power), None)
        return dt_util.utc_from_timestamp(start) if start is not None else None

    @property
    def extra_state_attributes(self) -> dict:
        plan = self.coordinator.data.charge_plan if self.coordinator.data else None
        if plan is None:
            return {"slots": None}

        def iso(value: float | None) -> str | None:
            return dt_util.utc_from_timestamp(value).isoformat() if value is not None else None

        energy = sum(slot.power * (slot.end - slot.start) / 3600 for slot in plan
                     if slot.power and slot.end is not None)
        return {"slots": [{"start": iso(slot.start), "end": iso(slot.end), "power_w": slot.power}
                          for slot in plan],
                "planned_energy_wh": round(energy, 1)}
