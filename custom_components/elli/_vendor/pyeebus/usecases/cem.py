"""CEM use cases for EV charging (port of eebus-go's usecases/cem).

* :class:`EVSECC` EVSE commissioning and configuration
* :class:`EVCC` EV commissioning and configuration
* :class:`EVCEM` measurement of electricity during EV charging
* :class:`OPEV` overload protection by EV charging current curtailment
* :class:`OSCEV` optimization of self consumption during EV charging
* :class:`EVSOC` EV state of charge
* :class:`CEVC` coordinated EV charging (reading the EV's demand, constraints and plan)
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from ..spine.device import Change, Event, EventType, RemoteEntity, partial_filter
from ..spine.model import (
    Role,
    as_list,
    filter_items,
    format_duration,
    parse_datetime,
    parse_duration,
    scaled_number,
    scaled_value,
    utcnow,
)
from .base import (
    DEVICE_CLASSIFICATION,
    DEVICE_CONFIGURATION,
    DEVICE_DIAGNOSIS,
    ELECTRICAL_CONNECTION,
    IDENTIFICATION,
    INCENTIVE_TABLE,
    LOAD_CONTROL,
    MEASUREMENT,
    PHASES,
    TIME_SERIES,
    ClientFeature,
    DataNotAvailable,
    Scenario,
    UseCase,
    adjust_to_permitted,
    configuration_value,
    diagnosis_state,
    manufacturer_data,
    measurements,
    parameter_descriptions,
    permitted_values,
)

FN_MANUFACTURER = "deviceClassificationManufacturerData"
FN_DIAGNOSIS_STATE = "deviceDiagnosisStateData"
FN_DIAGNOSIS_HEARTBEAT = "deviceDiagnosisHeartbeatData"
FN_CONFIG_DESCRIPTIONS = "deviceConfigurationKeyValueDescriptionListData"
FN_CONFIG_VALUES = "deviceConfigurationKeyValueListData"
FN_EC_DESCRIPTIONS = "electricalConnectionDescriptionListData"
FN_EC_PARAMETERS = "electricalConnectionParameterDescriptionListData"
FN_EC_PERMITTED = "electricalConnectionPermittedValueSetListData"
FN_IDENTIFICATION = "identificationListData"
FN_LIMIT_DESCRIPTIONS = "loadControlLimitDescriptionListData"
FN_LIMIT_CONSTRAINTS = "loadControlLimitConstraintsListData"
FN_LIMITS = "loadControlLimitListData"
FN_MEAS_DESCRIPTIONS = "measurementDescriptionListData"
FN_MEAS_CONSTRAINTS = "measurementConstraintsListData"
FN_MEASUREMENTS = "measurementListData"
FN_TS_DESCRIPTIONS = "timeSeriesDescriptionListData"
FN_TS_CONSTRAINTS = "timeSeriesConstraintsListData"
FN_TS_DATA = "timeSeriesListData"
FN_IT_DESCRIPTIONS = "incentiveTableDescriptionData"
FN_IT_CONSTRAINTS = "incentiveTableConstraintsData"
FN_IT_DATA = "incentiveTableData"

_LOGGER = logging.getLogger(__name__)


def _add_diagnosis_server(uc: UseCase) -> None:
    feature = uc.local.add_feature(DEVICE_DIAGNOSIS, Role.SERVER)
    feature.add_function(FN_DIAGNOSIS_STATE, read=True)
    if FN_DIAGNOSIS_STATE not in feature.data:
        feature.data[FN_DIAGNOSIS_STATE] = {"operatingState": "normalOperation"}
    feature.add_function(FN_DIAGNOSIS_HEARTBEAT, read=True)


def set_operating_state(uc: UseCase, failure: bool) -> None:
    feature = uc.local.feature(DEVICE_DIAGNOSIS, Role.SERVER)
    if feature is not None:
        feature.set_data(FN_DIAGNOSIS_STATE, {"operatingState": "failure" if failure else "normalOperation"})


# --- EVSECC ------------------------------------------------------------------------------


class EVSECC(UseCase):
    name = "evseCommissioningAndConfiguration"
    version = "1.0.1"
    scenarios = (Scenario(1, server_features=(DEVICE_CLASSIFICATION,)),
                 Scenario(2, True, (DEVICE_DIAGNOSIS,)))
    valid_actors = ("EVSE", "EV")  # Porsche PMCC uses EV here
    valid_entity_types = ("EVSE",)
    client_features = (DEVICE_CLASSIFICATION, DEVICE_DIAGNOSIS)

    EVSE_CONNECTED = "EvseConnected"
    EVSE_DISCONNECTED = "EvseDisconnected"
    DATA_UPDATE_MANUFACTURER_DATA = "DataUpdateManufacturerData"
    DATA_UPDATE_OPERATING_STATE = "DataUpdateOperatingState"

    def handle_entity_event(self, event: Event) -> None:
        if self.is_entity_added(event):
            if f := ClientFeature.find(DEVICE_CLASSIFICATION, self.local, event.entity):
                f.request(FN_MANUFACTURER)
            if f := ClientFeature.find(DEVICE_DIAGNOSIS, self.local, event.entity):
                f.subscribe()
                f.request(FN_DIAGNOSIS_STATE)
            self._emit(event.ski, event.entity, self.EVSE_CONNECTED)
        elif self.is_entity_removed(event):
            self._emit(event.ski, event.entity, self.EVSE_DISCONNECTED)
        elif self.is_data_update(event, FN_MANUFACTURER):
            self._emit(event.ski, event.entity, self.DATA_UPDATE_MANUFACTURER_DATA)
        elif self.is_data_update(event, FN_DIAGNOSIS_STATE):
            self._emit(event.ski, event.entity, self.DATA_UPDATE_OPERATING_STATE)

    def manufacturer_data(self, entity: RemoteEntity) -> dict[str, Any]:
        return manufacturer_data(self.local, entity)

    def operating_state(self, entity: RemoteEntity) -> tuple[str, str]:
        """(operatingState, lastErrorCode)"""
        state = diagnosis_state(self.local, entity)
        return state.get("operatingState", "normalOperation"), state.get("lastErrorCode", "")


# --- EVCC ---------------------------------------------------------------------------------


class EVCC(UseCase):
    name = "evCommissioningAndConfiguration"
    version = "1.0.1"
    scenarios = (
        Scenario(1, True), Scenario(2, True, (DEVICE_CONFIGURATION,)),
        Scenario(3, True, (DEVICE_CONFIGURATION,)), Scenario(4, server_features=(IDENTIFICATION,)),
        Scenario(5, server_features=(DEVICE_CLASSIFICATION,)),
        Scenario(6, server_features=(ELECTRICAL_CONNECTION,)),
        Scenario(7, server_features=(DEVICE_DIAGNOSIS,)), Scenario(8, True))
    valid_actors = ("EV",)
    valid_entity_types = ("EV",)
    client_features = (DEVICE_CONFIGURATION, IDENTIFICATION, DEVICE_CLASSIFICATION,
                       ELECTRICAL_CONNECTION, DEVICE_DIAGNOSIS)

    EV_CONNECTED = "EvConnected"
    EV_DISCONNECTED = "EvDisconnected"
    DATA_UPDATE_COMMUNICATION_STANDARD = "DataUpdateCommunicationStandard"
    DATA_UPDATE_ASYMMETRIC_CHARGING = "DataUpdateAsymmetricChargingSupport"
    DATA_UPDATE_IDENTIFICATIONS = "DataUpdateIdentifications"
    DATA_UPDATE_MANUFACTURER_DATA = "DataUpdateManufacturerData"
    DATA_UPDATE_CURRENT_LIMITS = "DataUpdateCurrentLimits"
    DATA_UPDATE_OPERATING_STATE = "DataUpdateOperatingState"

    def handle_entity_event(self, event: Event) -> None:
        entity = event.entity
        if self.is_entity_added(event):
            if f := ClientFeature.find(DEVICE_CLASSIFICATION, self.local, entity):
                f.subscribe()
                f.request(FN_MANUFACTURER)
            if f := ClientFeature.find(DEVICE_CONFIGURATION, self.local, entity):
                f.subscribe()
                f.request(FN_CONFIG_DESCRIPTIONS)
            if f := ClientFeature.find(DEVICE_DIAGNOSIS, self.local, entity):
                f.subscribe()
                f.request(FN_DIAGNOSIS_STATE)
            if f := ClientFeature.find(ELECTRICAL_CONNECTION, self.local, entity):
                f.subscribe()
                f.request(FN_EC_PARAMETERS, FN_EC_PERMITTED)
            if f := ClientFeature.find(IDENTIFICATION, self.local, entity):
                f.subscribe()
                f.request(FN_IDENTIFICATION)
            self._emit(event.ski, entity, self.EV_CONNECTED)
        elif self.is_entity_removed(event):
            self._emit(event.ski, entity, self.EV_DISCONNECTED)
        elif self.is_data_update(event, FN_CONFIG_DESCRIPTIONS):
            if f := ClientFeature.find(DEVICE_CONFIGURATION, self.local, entity):
                f.request(FN_CONFIG_VALUES)
        elif self.is_data_update(event, FN_CONFIG_VALUES):
            self._emit(event.ski, entity, self.DATA_UPDATE_COMMUNICATION_STANDARD)
            self._emit(event.ski, entity, self.DATA_UPDATE_ASYMMETRIC_CHARGING)
        elif self.is_data_update(event, FN_DIAGNOSIS_STATE):
            self._emit(event.ski, entity, self.DATA_UPDATE_OPERATING_STATE)
        elif self.is_data_update(event, FN_MANUFACTURER):
            self._emit(event.ski, entity, self.DATA_UPDATE_MANUFACTURER_DATA)
        elif self.is_data_update(event, FN_EC_PARAMETERS):
            if f := ClientFeature.find(ELECTRICAL_CONNECTION, self.local, entity):
                f.request(FN_EC_PERMITTED)
        elif self.is_data_update(event, FN_EC_PERMITTED):
            self._emit(event.ski, entity, self.DATA_UPDATE_CURRENT_LIMITS)
        elif self.is_data_update(event, FN_IDENTIFICATION):
            self._emit(event.ski, entity, self.DATA_UPDATE_IDENTIFICATIONS)

    def charge_state(self, entity: RemoteEntity | None) -> str:
        """unplugged, active, paused, error, finished or unknown"""
        if entity is None or entity.type != "EV":
            return "unplugged"
        try:
            state = diagnosis_state(self.local, entity).get("operatingState")
        except DataNotAvailable:
            return "unknown"
        return {"normalOperation": "active", "standby": "paused", "failure": "error",
                "finished": "finished"}.get(state or "", "unknown")

    def ev_connected(self, entity: RemoteEntity | None) -> bool:
        return (entity is not None and entity.device.entity(entity.entity) is entity
                and self.charge_state(entity) != "unknown")

    def communication_standard(self, entity: RemoteEntity) -> str:
        """iso15118-2ed1, iso15118-2ed2, iec61851 or unknown"""
        try:
            return configuration_value(self.local, entity, "communicationsStandard", "string")
        except DataNotAvailable:
            return "unknown"

    def asymmetric_charging_support(self, entity: RemoteEntity) -> bool:
        return bool(configuration_value(self.local, entity, "asymmetricChargingSupported", "boolean"))

    def identifications(self, entity: RemoteEntity) -> list[tuple[str, str]]:
        """[(identificationType, identificationValue)], e.g. the EV's MAC address"""
        f = ClientFeature.find(IDENTIFICATION, self.local, entity)
        if f is None:
            raise DataNotAvailable("no identification feature")
        return [(i.get("identificationType", ""), str(i.get("identificationValue", "")))
                for i in f.items(FN_IDENTIFICATION, "identificationData")]

    def manufacturer_data(self, entity: RemoteEntity) -> dict[str, Any]:
        return manufacturer_data(self.local, entity)

    def charging_power_limits(self, entity: RemoteEntity) -> tuple[float, float, float]:
        """(min, max, standby) power in W"""
        params = parameter_descriptions(self.local, entity, scopeType="acPowerTotal")
        if not params or params[0].get("parameterId") is None:
            raise DataNotAvailable("no power limits")
        low, high, standby = permitted_values(self.local, entity, params[0]["parameterId"])
        return low or 0.0, high or 0.0, standby or 0.0

    def is_in_sleep_mode(self, entity: RemoteEntity) -> bool:
        return diagnosis_state(self.local, entity).get("operatingState") == "standby"


# --- EVCEM ----------------------------------------------------------------------------------


class EVCEM(UseCase):
    name = "measurementOfElectricityDuringEvCharging"
    version = "1.0.1"
    scenarios = tuple(Scenario(i, server_features=(ELECTRICAL_CONNECTION, MEASUREMENT)) for i in (1, 2, 3))
    valid_actors = ("EV",)
    valid_entity_types = ("EV",)
    client_features = (ELECTRICAL_CONNECTION, MEASUREMENT)

    DATA_UPDATE_PHASES_CONNECTED = "DataUpdatePhasesConnected"
    DATA_UPDATE_CURRENT_PER_PHASE = "DataUpdateCurrentPerPhase"
    DATA_UPDATE_POWER_PER_PHASE = "DataUpdatePowerPerPhase"
    DATA_UPDATE_ENERGY_CHARGED = "DataUpdateEnergyCharged"

    def handle_entity_event(self, event: Event) -> None:
        entity = event.entity
        if self.is_entity_added(event):
            if f := ClientFeature.find(ELECTRICAL_CONNECTION, self.local, entity):
                f.subscribe()
                f.request(FN_EC_DESCRIPTIONS, FN_EC_PARAMETERS)
            if f := ClientFeature.find(MEASUREMENT, self.local, entity):
                f.subscribe()
                f.request(FN_MEAS_DESCRIPTIONS, FN_MEAS_CONSTRAINTS)
        elif self.is_data_update(event, FN_EC_DESCRIPTIONS):
            if any(i.get("acConnectedPhases") is not None
                   for i in as_list((event.data or {}).get("electricalConnectionDescriptionData"))):
                self._emit(event.ski, entity, self.DATA_UPDATE_PHASES_CONNECTED)
        elif self.is_data_update(event, FN_MEAS_DESCRIPTIONS):
            if f := ClientFeature.find(MEASUREMENT, self.local, entity):
                f.request(FN_MEASUREMENTS)
        elif self.is_data_update(event, FN_MEASUREMENTS):
            f = ClientFeature.find(MEASUREMENT, self.local, entity)
            if f is None:
                return
            descs = f.items(FN_MEAS_DESCRIPTIONS, "measurementDescriptionData")
            ids = {m.get("measurementId") for m in as_list((event.data or {}).get("measurementData"))}
            scopes = {d.get("scopeType") for d in descs if d.get("measurementId") in ids}
            for scope, name in (("acCurrent", self.DATA_UPDATE_CURRENT_PER_PHASE),
                                ("acPower", self.DATA_UPDATE_POWER_PER_PHASE),
                                ("charge", self.DATA_UPDATE_ENERGY_CHARGED)):
                if scope in scopes:
                    self._emit(event.ski, entity, name)

    def phases_connected(self, entity: RemoteEntity) -> int:
        f = ClientFeature.find(ELECTRICAL_CONNECTION, self.local, entity)
        if f is None:
            raise DataNotAvailable("no electrical connection feature")
        for item in f.items(FN_EC_DESCRIPTIONS, "electricalConnectionDescriptionData"):
            if item.get("electricalConnectionId") is not None and item.get("acConnectedPhases") is not None:
                return int(item["acConnectedPhases"])
        return 0

    def _per_phase(self, entity: RemoteEntity, **description: Any) -> list[float]:
        data = measurements(self.local, entity, commodityType="electricity", **description)
        params = parameter_descriptions(self.local, entity)
        phase_of = {p.get("measurementId"): p.get("acMeasuredPhases") for p in params}
        result = []
        for phase in PHASES:
            for item in data:
                value = scaled_value(item.get("value"))
                if value is not None and phase_of.get(item.get("measurementId")) == phase:
                    result.append(value)
        return result

    def current_per_phase(self, entity: RemoteEntity) -> list[float]:
        """Charging current per phase in A"""
        return self._per_phase(entity, measurementType="current", scopeType="acCurrent")

    def power_per_phase(self, entity: RemoteEntity) -> list[float]:
        """Charging power per phase in W"""
        return self._per_phase(entity, measurementType="power", scopeType="acPower")

    def energy_charged(self, entity: RemoteEntity) -> float:
        """Energy charged in this session in Wh"""
        data = measurements(self.local, entity, measurementType="energy", commodityType="electricity",
                            scopeType="charge")
        value = scaled_value(data[0].get("value"))
        if value is None:
            raise DataNotAvailable("no energy value")
        return value


# --- OPEV / OSCEV ---------------------------------------------------------------------------


@dataclass
class PhaseLimit:
    phase: str
    value: float
    is_active: bool = True
    is_changeable: bool = True


class _LimitUseCase(UseCase):
    """Shared logic of OPEV (obligation) and OSCEV (recommendation)."""

    valid_actors = ("EV",)
    valid_entity_types = ("EV",)
    client_features = (LOAD_CONTROL, ELECTRICAL_CONNECTION)
    limit_category = ""
    limit_scope = ""

    DATA_UPDATE_LIMIT = "DataUpdateLimit"
    DATA_UPDATE_CURRENT_LIMITS = "DataUpdateCurrentLimits"

    @property
    def _limit_filter(self) -> dict[str, Any]:
        return {"limitType": "maxValueLimit", "limitCategory": self.limit_category,
                "unit": "A", "scopeType": self.limit_scope}

    def add_features(self) -> None:
        super().add_features()
        _add_diagnosis_server(self)

    def handle_entity_event(self, event: Event) -> None:
        entity = event.entity
        if self.is_data_update(event, FN_EC_PERMITTED):
            self._emit(event.ski, entity, self.DATA_UPDATE_CURRENT_LIMITS)
        elif self.is_data_update(event, FN_LIMITS):
            f = ClientFeature.find(LOAD_CONTROL, self.local, entity)
            if f is None:
                return
            descs = filter_items(f.items(FN_LIMIT_DESCRIPTIONS, "loadControlLimitDescriptionData"),
                                 {k: v for k, v in self._limit_filter.items() if k != "unit"})
            ids = {d.get("limitId") for d in descs}
            if any(i.get("limitId") in ids for i in as_list((event.data or {}).get("loadControlLimitData"))):
                self._emit(event.ski, entity, self.DATA_UPDATE_LIMIT)

    def _limit_descriptions(self, entity: RemoteEntity) -> list[dict[str, Any]]:
        f = ClientFeature.find(LOAD_CONTROL, self.local, entity)
        if f is None:
            raise DataNotAvailable("no load control feature")
        descs = filter_items(f.items(FN_LIMIT_DESCRIPTIONS, "loadControlLimitDescriptionData"),
                             self._limit_filter)
        if not descs:
            raise DataNotAvailable("no limit descriptions")
        return descs

    def _phase_params(self, entity: RemoteEntity) -> dict[str, tuple[dict, dict]]:
        """phase -> (parameter description, limit description)"""
        descs = self._limit_descriptions(entity)
        out = {}
        for phase in PHASES:
            for param in parameter_descriptions(self.local, entity, acMeasuredPhases=phase):
                if param.get("measurementId") is None:
                    continue
                limit = next((d for d in descs if d.get("measurementId") == param["measurementId"]), None)
                if limit is not None:
                    out[phase] = (param, limit)
                    break
        return out

    def current_limits(self, entity: RemoteEntity) -> tuple[list[float], list[float], list[float]]:
        """Per phase (min, max, default) charging current in A"""
        lows, highs, defaults = [], [], []
        for param, _limit in self._phase_params(entity).values():
            try:
                low, high, default = permitted_values(self.local, entity, param["parameterId"])
            except (DataNotAvailable, KeyError):
                continue
            if high is None:
                # An empty permitted value set: the 1st gen Elli sends these right after
                # plug-in. A missing maximum is unknown, not 0 A (ha-elli #4).
                continue
            lows.append(low or 0.0)
            highs.append(high)
            defaults.append(default or 0.0)
        if not lows:
            raise DataNotAvailable("no current limits")
        return lows, highs, defaults

    def load_control_limits(self, entity: RemoteEntity) -> list[PhaseLimit]:
        f = ClientFeature.find(LOAD_CONTROL, self.local, entity)
        if f is None:
            raise DataNotAvailable("no load control feature")
        data = f.items(FN_LIMITS, "loadControlLimitData")
        result = []
        for phase, (param, desc) in self._phase_params(entity).items():
            item = next((i for i in data if i.get("limitId") == desc.get("limitId")), None)
            if item is None:
                raise DataNotAvailable("no limit data")
            value = scaled_value(item.get("value"))
            if value is None or item.get("isLimitActive") is False:
                try:
                    value = permitted_values(self.local, entity, param.get("parameterId"))[1]
                except DataNotAvailable:
                    continue
                if value is None:
                    continue
            result.append(PhaseLimit(phase, value or 0.0, bool(item.get("isLimitActive")),
                                     bool(item.get("isLimitChangeable"))))
        if not result:
            raise DataNotAvailable("no limits")
        return result

    async def write_load_control_limits(self, entity: RemoteEntity, limits: list[PhaseLimit],
                                        timeout: float | None = None) -> None:
        """Write per phase current limits (A); raises SpineError if the EVSE rejects them."""
        f = ClientFeature.find(LOAD_CONTROL, self.local, entity)
        if f is None:
            raise DataNotAvailable("no load control feature")
        params = self._phase_params(entity)
        current = f.items(FN_LIMITS, "loadControlLimitData")
        data = []
        for limit in limits:
            if limit.phase not in params:
                continue
            param, desc = params[limit.phase]
            existing = next((i for i in current if i.get("limitId") == desc.get("limitId")), {})
            if existing.get("isLimitChangeable") is False:
                continue
            value = adjust_to_permitted(self.local, entity, limit.value, param.get("parameterId"))
            data.append({"limitId": desc["limitId"], "isLimitActive": limit.is_active,
                         "value": scaled_number(value)})
        if not data:
            raise DataNotAvailable("no writable limits")
        ops = f.remote.operations.get(FN_LIMITS)
        if ops is not None and ops.write_partial:
            await f.write(FN_LIMITS, {"loadControlLimitData": data},
                                         [partial_filter()], timeout)
        else:
            # full write: merge into the known list
            merged = {i.get("limitId"): dict(i) for i in current}
            for item in data:
                merged.setdefault(item["limitId"], {}).update(item)
            await f.write(FN_LIMITS,
                                         {"loadControlLimitData": list(merged.values())}, None, timeout)

    def set_operating_state(self, failure: bool) -> None:
        set_operating_state(self, failure)


class OPEV(_LimitUseCase):
    name = "overloadProtectionByEvChargingCurrentCurtailment"
    version = "1.0.1"
    scenarios = (Scenario(1, True, (LOAD_CONTROL, ELECTRICAL_CONNECTION)), Scenario(2, True),
                 Scenario(3, True))
    limit_category = "obligation"
    limit_scope = "overloadProtection"

    def handle_entity_event(self, event: Event) -> None:
        entity = event.entity
        if self.is_entity_added(event):
            if f := ClientFeature.find(LOAD_CONTROL, self.local, entity):
                f.subscribe()
                f.bind()
                f.request(FN_LIMIT_DESCRIPTIONS, FN_LIMIT_CONSTRAINTS)
        elif self.is_data_update(event, FN_LIMIT_DESCRIPTIONS):
            if f := ClientFeature.find(LOAD_CONTROL, self.local, entity):
                f.request(FN_LIMITS)
        else:
            super().handle_entity_event(event)


class OSCEV(_LimitUseCase):
    name = "optimizationOfSelfConsumptionDuringEvCharging"
    version = "1.0.1"
    scenarios = (Scenario(1, True, (LOAD_CONTROL, ELECTRICAL_CONNECTION)), Scenario(2, True),
                 Scenario(3, True))
    limit_category = "recommendation"
    limit_scope = "selfConsumption"


# --- EVSOC ------------------------------------------------------------------------------------


class EVSOC(UseCase):
    name = "evStateOfCharge"
    version = "1.0.0"
    scenarios = (Scenario(1, True, (MEASUREMENT,)),)
    valid_actors = ("EV",)
    valid_entity_types = ("EV",)
    client_features = (ELECTRICAL_CONNECTION, MEASUREMENT)

    DATA_UPDATE_STATE_OF_CHARGE = "DataUpdateStateOfCharge"

    def handle_entity_event(self, event: Event) -> None:
        if self.is_data_update(event, FN_MEASUREMENTS):
            try:
                self.state_of_charge(event.entity)
            except DataNotAvailable:
                return
            self._emit(event.ski, event.entity, self.DATA_UPDATE_STATE_OF_CHARGE)

    def state_of_charge(self, entity: RemoteEntity) -> float:
        data = measurements(self.local, entity, scopeType="stateOfCharge")
        value = scaled_value(data[0].get("value"))
        if value is None:
            raise DataNotAvailable("no state of charge")
        return value


# --- CEVC -------------------------------------------------------------------------------------


class ChargeStrategy(StrEnum):
    """How the EV wants to charge, derived from its energy demand (eebus-go EVChargeStrategyType)."""

    UNKNOWN = "unknown"
    NO_DEMAND = "no_demand"
    DIRECT_CHARGING = "direct_charging"
    MIN_SOC = "min_soc"
    TIMED_CHARGING = "timed_charging"


@dataclass(frozen=True)
class Demand:
    """The EV's energy demand (CEVC scenario 1)."""

    min: float  # Wh to reach the minimum SoC setting, 0 if not set
    optimal: float  # Wh to reach the SoC of the timer setting
    max: float  # Wh the battery can take until it is full
    duration_until_start: float  # s from the time series' reception until charging starts
    duration_until_end: float | None  # s until min/optimal has to be reached, None if not given


@dataclass(frozen=True)
class TimeSlotConstraints:
    """What a power limit plan must look like (CEVC scenario 2); 0 means not given."""

    min_slots: int = 0
    max_slots: int = 0
    min_slot_duration: float = 0.0  # s
    max_slot_duration: float = 0.0  # s
    slot_duration_step_size: float = 0.0  # s


@dataclass(frozen=True)
class IncentiveSlotConstraints:
    """How many incentive slots the EV accepts (CEVC scenario 3); 0 means not given."""

    min_slots: int = 0
    max_slots: int = 0


@dataclass(frozen=True)
class DurationSlotValue:
    duration: float  # s
    value: float  # W (power limits) or price (incentives)


@dataclass(frozen=True)
class ChargePlanSlot:
    """A slot of the EV's charge plan (CEVC scenario 4); powers in W."""

    start: dt.datetime
    end: dt.datetime | None
    value: float | None = None
    min_value: float | None = None
    max_value: float | None = None


def _int(value: Any) -> int:
    """A slot count; SPINE sends numbers, be lenient with strings."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _seconds(value: Any) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return parse_duration(value)
    except ValueError:
        return None


def _time(value: Any, anchor: dt.datetime) -> dt.datetime | None:
    """An AbsoluteOrRelativeTimeType: a duration relative to ``anchor``, or an absolute time."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.lstrip("-").startswith("P"):
        seconds = _seconds(text)
        return None if seconds is None else anchor + dt.timedelta(seconds=seconds)
    try:
        moment = parse_datetime(text)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=dt.UTC)


def _value(number: Any) -> float | None:
    """A scaled number as float, None if it is missing or malformed."""
    if not isinstance(number, dict) or isinstance(number.get("number"), bool) \
            or not isinstance(number.get("number"), int | float) \
            or not isinstance(number.get("scale", 0), int | None):
        return None
    try:
        value = scaled_value(number)
    except (TypeError, ValueError, OverflowError):
        return None
    return float(value) if isinstance(value, int | float) else None


class CEVC(UseCase):
    """Coordinated EV charging as energy broker (port of eebus-go's cem/cevc).

    Reads what the EV reports through the EVSE: its energy demand, the constraints for a
    power limit plan and for incentives, its own charge plan, and whether it asks the
    energy manager for a plan (``updateRequired``). On its own it only reads: it subscribes
    and requests data. It binds and writes only when :meth:`write_power_limits` is called.

    The Elli Charger expects the use case with actor ``CEM`` and scenarios 1 to 8; pass
    ``actor`` and ``scenario_ids`` to announce it like that instead of as eebus-go does.
    """

    actor = "EnergyBroker"
    name = "coordinatedEvCharging"
    version = "1.0.1"
    scenarios = (
        Scenario(1, server_features=(TIME_SERIES,)),
        Scenario(2, True, (TIME_SERIES,)),
        Scenario(3, True, (INCENTIVE_TABLE,)),
        Scenario(4, True, (TIME_SERIES,)),
        Scenario(6, True),
        Scenario(8, True),
    )
    valid_actors = ("EV",)
    valid_entity_types = ("EV",)
    client_features = (DEVICE_CONFIGURATION, TIME_SERIES, INCENTIVE_TABLE)

    DATA_UPDATE_ENERGY_DEMAND = "DataUpdateEnergyDemand"
    DATA_UPDATE_TIME_SLOT_CONSTRAINTS = "DataUpdateTimeSlotConstraints"
    DATA_UPDATE_INCENTIVE_TABLE = "DataUpdateIncentiveTable"
    DATA_REQUESTED_INCENTIVE_TABLE_DESCRIPTION = "DataRequestedIncentiveTableDescription"
    DATA_REQUESTED_POWER_LIMITS_AND_INCENTIVES = "DataRequestedPowerLimitsAndIncentives"
    DATA_UPDATE_CHARGE_PLAN_CONSTRAINTS = "DataUpdateChargePlanConstraints"
    DATA_UPDATE_CHARGE_PLAN = "DataUpdateChargePlan"

    FUNCTIONS = (FN_TS_DESCRIPTIONS, FN_TS_CONSTRAINTS, FN_TS_DATA,
                 FN_IT_DESCRIPTIONS, FN_IT_CONSTRAINTS, FN_IT_DATA)

    def __init__(self, local_entity, on_event=None, *, actor: str | None = None,
                 scenario_ids: tuple[int, ...] | None = None, clock=utcnow) -> None:
        super().__init__(local_entity, on_event)
        if actor is not None:
            self.actor = actor
        self.scenario_ids = scenario_ids
        self._clock = clock
        # when the time series data of an EV arrived: relative times count from there
        self._received: dict[tuple[str, tuple[int, ...]], dt.datetime] = {}

    def add_features(self) -> None:
        super().add_features()
        _add_diagnosis_server(self)
        self.local.device.log_payloads.update(self.FUNCTIONS)

    def add_use_case(self) -> None:
        ids = list(self.scenario_ids) if self.scenario_ids is not None else [s.id for s in self.scenarios]
        self.local.add_use_case(self.actor, self.name, self.version, ids, self.sub_revision)

    # events
    def handle_event(self, event: Event) -> None:
        if event.type == EventType.DEVICE and event.change == Change.REMOVE:
            self._received = {k: v for k, v in self._received.items() if k[0] != event.ski}
        super().handle_event(event)

    def handle_entity_event(self, event: Event) -> None:
        entity = event.entity
        if self.is_entity_added(event):
            self._ev_connected(entity)
            return
        if self.is_entity_removed(event):
            self._received.pop(self._key(entity), None)
            return
        if event.type == EventType.DATA and event.function in self.FUNCTIONS and event.local_feature is not None:
            _LOGGER.debug("CEVC %s %s of %s: %s", event.classifier, event.function,
                          list(entity.entity), event.data)
        if self.is_data_update(event, FN_TS_DESCRIPTIONS):
            if f := ClientFeature.find(TIME_SERIES, self.local, entity):
                f.request(FN_TS_DATA)
            if self.power_limits_update_required(entity):
                self._emit(event.ski, entity, self.DATA_REQUESTED_POWER_LIMITS_AND_INCENTIVES)
        elif self.is_data_update(event, FN_TS_CONSTRAINTS):
            self._emit(event.ski, entity, self.DATA_UPDATE_TIME_SLOT_CONSTRAINTS)
        elif self.is_data_update(event, FN_TS_DATA):
            self._received[self._key(entity)] = self._clock()
            for getter, name in ((self.energy_demand, self.DATA_UPDATE_ENERGY_DEMAND),
                                 (self.charge_plan_constraints, self.DATA_UPDATE_CHARGE_PLAN_CONSTRAINTS),
                                 (self.charge_plan, self.DATA_UPDATE_CHARGE_PLAN)):
                try:
                    getter(entity)
                except DataNotAvailable:
                    continue
                self._emit(event.ski, entity, name)
        elif self.is_data_update(event, FN_IT_DESCRIPTIONS):
            if f := ClientFeature.find(INCENTIVE_TABLE, self.local, entity):
                f.request(FN_IT_CONSTRAINTS, FN_IT_DATA)
            if self.incentives_update_required(entity):
                self._emit(event.ski, entity, self.DATA_REQUESTED_INCENTIVE_TABLE_DESCRIPTION)
        elif self.is_data_update(event, FN_IT_CONSTRAINTS) or self.is_data_update(event, FN_IT_DATA):
            self._emit(event.ski, entity, self.DATA_UPDATE_INCENTIVE_TABLE)

    def _ev_connected(self, entity: RemoteEntity) -> None:
        if f := ClientFeature.find(DEVICE_CONFIGURATION, self.local, entity):
            f.subscribe()
            f.request(FN_CONFIG_DESCRIPTIONS)
        if f := ClientFeature.find(TIME_SERIES, self.local, entity):
            f.subscribe()
            f.request(FN_TS_DESCRIPTIONS, FN_TS_CONSTRAINTS)
        if f := ClientFeature.find(INCENTIVE_TABLE, self.local, entity):
            f.subscribe()
            f.request(FN_IT_DESCRIPTIONS, FN_IT_CONSTRAINTS)

    @staticmethod
    def _key(entity: RemoteEntity) -> tuple[str, tuple[int, ...]]:
        return entity.device.ski, tuple(entity.entity)

    # data access
    def _time_series(self, entity: RemoteEntity | None) -> ClientFeature:
        if not self.is_compatible(entity):
            raise DataNotAvailable("no EV")
        f = ClientFeature.find(TIME_SERIES, self.local, entity)
        if f is None:
            raise DataNotAvailable("no time series feature")
        return f

    def _incentive_table(self, entity: RemoteEntity | None) -> ClientFeature:
        if not self.is_compatible(entity):
            raise DataNotAvailable("no EV")
        f = ClientFeature.find(INCENTIVE_TABLE, self.local, entity)
        if f is None:
            raise DataNotAvailable("no incentive table feature")
        return f

    def _descriptions(self, entity: RemoteEntity | None, series_type: str) -> list[dict[str, Any]]:
        f = self._time_series(entity)
        return [d for d in f.items(FN_TS_DESCRIPTIONS, "timeSeriesDescriptionData")
                if isinstance(d, dict) and d.get("timeSeriesType") == series_type]

    def _series(self, entity: RemoteEntity | None, series_type: str) -> dict[str, Any]:
        """The first time series of a type, with at least one slot."""
        f = self._time_series(entity)
        ids = {d.get("timeSeriesId") for d in self._descriptions(entity, series_type)}
        for item in f.items(FN_TS_DATA, "timeSeriesData"):
            if isinstance(item, dict) and item.get("timeSeriesId") in ids:
                slots = [s for s in as_list(item.get("timeSeriesSlot")) if isinstance(s, dict)]
                if not slots:
                    raise DataNotAvailable(f"no {series_type} slots")
                return {**item, "timeSeriesSlot": slots}
        raise DataNotAvailable(f"no {series_type} time series")

    def time_series_received(self, entity: RemoteEntity) -> dt.datetime | None:
        """When the EV's time series data last arrived (relative times count from there)."""
        return self._received.get(self._key(entity))

    def _anchor(self, entity: RemoteEntity) -> dt.datetime:
        return self._received.get(self._key(entity)) or self._clock()

    def charge_strategy(self, entity: RemoteEntity | None) -> ChargeStrategy:
        try:
            first = self._series(entity, "singleDemand")["timeSeriesSlot"][0]
        except DataNotAvailable:
            return ChargeStrategy.UNKNOWN
        value, minimum = _value(first.get("value")), _value(first.get("minValue"))
        if first.get("duration") is None:
            # no duration: direct charging if there is demand, maxValue is what the battery could take
            return ChargeStrategy.DIRECT_CHARGING if value and value > 0 else ChargeStrategy.NO_DEMAND
        if _seconds(first.get("duration")) is None:
            return ChargeStrategy.UNKNOWN
        if minimum and minimum > 0:
            return ChargeStrategy.MIN_SOC
        if value is not None:
            return ChargeStrategy.TIMED_CHARGING if value > 0 else ChargeStrategy.NO_DEMAND
        return ChargeStrategy.UNKNOWN

    def energy_demand(self, entity: RemoteEntity | None) -> Demand:
        """The demand of the first singleDemand slot (as eebus-go; the others were always 0)."""
        series = self._series(entity, "singleDemand")
        first = series["timeSeriesSlot"][0]
        values = [_value(first.get(k)) for k in ("minValue", "value", "maxValue")]
        if all(v is None for v in values):
            raise DataNotAvailable("no demand values")
        start = _seconds((series.get("timePeriod") or {}).get("startTime"))
        if start is None:
            start = _seconds((first.get("timePeriod") or {}).get("startTime"))
        return Demand(values[0] or 0.0, values[1] or 0.0, values[2] or 0.0, start or 0.0,
                      _seconds(first.get("duration")))

    def time_slot_constraints(self, entity: RemoteEntity | None) -> TimeSlotConstraints:
        f = self._time_series(entity)
        constraints = [c for c in f.items(FN_TS_CONSTRAINTS, "timeSeriesConstraintsData") if isinstance(c, dict)]
        if not constraints:
            raise DataNotAvailable("no time series constraints")
        ids = {d.get("timeSeriesId") for d in self._descriptions(entity, "constraints")}
        c = next((c for c in constraints if c.get("timeSeriesId") in ids), constraints[0])
        return TimeSlotConstraints(
            _int(c.get("slotCountMin")), _int(c.get("slotCountMax")),
            _seconds(c.get("slotDurationMin")) or 0.0, _seconds(c.get("slotDurationMax")) or 0.0,
            _seconds(c.get("slotDurationStepSize")) or 0.0)

    def power_limits_update_required(self, entity: RemoteEntity | None) -> bool:
        """The EV asks for power limits (and incentives); the CEM is to send them within 20 s."""
        try:
            descs = self._descriptions(entity, "constraints")
        except DataNotAvailable:
            return False
        return bool(descs and descs[0].get("updateRequired"))

    async def write_power_limits(self, entity: RemoteEntity | None, slots: list[DurationSlotValue],
                                 timeout: float | None = None) -> None:
        """Send a power limit curve, (duration s, max W) per slot starting now, for the EV's plan.

        Raises ValueError for slots outside the EV's constraints (nothing is sent),
        DataNotAvailable if the EV takes no curve and SpineError if the EVSE rejects it.
        """
        f = self._time_series(entity)
        descs = [d for d in self._descriptions(entity, "constraints") if d.get("timeSeriesId") is not None]
        if not descs:
            raise DataNotAvailable("the EV describes no power limit time series")
        if descs[0].get("timeSeriesWriteable") is False:
            raise DataNotAvailable("the EV's power limit time series is not writeable")
        self._check_slots(slots, self.time_slot_constraints(entity))
        items, start = [], 0.0
        for index, slot in enumerate(slots):
            period = {"startTime": format_duration(start)}
            start += slot.duration
            if index == len(slots) - 1:
                period["endTime"] = format_duration(start)
            items.append({"timeSeriesSlotId": index, "timePeriod": period, "maxValue": scaled_number(slot.value)})
        data = {"timeSeriesData": [{
            "timeSeriesId": descs[0]["timeSeriesId"],
            "timePeriod": {"startTime": "PT0S", "endTime": format_duration(start)},
            "timeSeriesSlot": items}]}
        ops = f.remote.operations.get(FN_TS_DATA)
        partial = ops is not None and ops.write_partial
        await f.write(FN_TS_DATA, data, [partial_filter()] if partial else None, timeout)

    @staticmethod
    def _check_slots(slots: list[DurationSlotValue], limits: TimeSlotConstraints) -> None:
        if not slots:
            raise ValueError("no slots")
        if limits.min_slots and len(slots) < limits.min_slots:
            raise ValueError(f"{len(slots)} slots, the EV needs at least {limits.min_slots}")
        if limits.max_slots and len(slots) > limits.max_slots:
            raise ValueError(f"{len(slots)} slots, the EV takes at most {limits.max_slots}")
        for slot in slots:
            if slot.value < 0:
                raise ValueError("negative power")
            if slot.duration <= 0 or slot.duration < limits.min_slot_duration:
                raise ValueError(f"slot of {slot.duration:g} s, the EV needs at least {limits.min_slot_duration:g} s")
            if limits.max_slot_duration and slot.duration > limits.max_slot_duration:
                raise ValueError(f"slot of {slot.duration:g} s, the EV takes at most {limits.max_slot_duration:g} s")
            if limits.slot_duration_step_size and slot.duration % limits.slot_duration_step_size:
                raise ValueError(f"slot of {slot.duration:g} s is no multiple of {limits.slot_duration_step_size:g} s")

    def charge_plan_constraints(self, entity: RemoteEntity | None) -> list[DurationSlotValue]:
        """The power limits the EV reports for a plan: (duration s, max W) per slot."""
        series = self._series(entity, "constraints")
        anchor = self._anchor(entity)
        result = []
        for slot in series["timeSeriesSlot"]:
            duration = _seconds(slot.get("duration"))
            if duration is None:
                period = slot.get("timePeriod") or {}
                start, end = _time(period.get("startTime"), anchor), _time(period.get("endTime"), anchor)
                duration = (end - start).total_seconds() if start and end else 0.0
            result.append(DurationSlotValue(duration, _value(slot.get("maxValue")) or 0.0))
        return result

    def charge_plan(self, entity: RemoteEntity | None) -> list[ChargePlanSlot]:
        """The EV's own charge plan; relative times count from when it arrived."""
        series = self._series(entity, "plan")
        anchor = self._anchor(entity)
        plan_start = _time((series.get("timePeriod") or {}).get("startTime"), anchor)
        current_end = plan_start or anchor
        slots = []
        for index, slot in enumerate(series["timeSeriesSlot"]):
            period = slot.get("timePeriod") or {}
            start = _time(period.get("startTime"), anchor)
            if start is None:
                start = plan_start if index == 0 and plan_start is not None else current_end
            end = None
            if (duration := _seconds(slot.get("duration"))) is not None:
                end = start + dt.timedelta(seconds=duration)
            elif (end_time := _time(period.get("endTime"), anchor)) is not None:
                end = end_time  # eebus-go reads startTime here, a bug
            if end is not None:
                current_end = end
            slots.append(ChargePlanSlot(start, end, _value(slot.get("value")), _value(slot.get("minValue")),
                                        _value(slot.get("maxValue"))))
        return slots

    def _tariff_descriptions(self, entity: RemoteEntity | None) -> list[dict[str, Any]]:
        f = self._incentive_table(entity)
        data = f.data(FN_IT_DESCRIPTIONS) or {}
        return [d for d in as_list(data.get("incentiveTableDescription")) if isinstance(d, dict)
                and (d.get("tariffDescription") or {}).get("scopeType") == "simpleIncentiveTable"]

    def incentives_update_required(self, entity: RemoteEntity | None) -> bool:
        """The EV asks for an incentive table description."""
        try:
            descs = self._tariff_descriptions(entity)
        except DataNotAvailable:
            return False
        return bool(descs and (descs[0].get("tariffDescription") or {}).get("updateRequired"))

    def incentive_constraints(self, entity: RemoteEntity | None) -> IncentiveSlotConstraints:
        f = self._incentive_table(entity)
        items = [c for c in as_list((f.data(FN_IT_CONSTRAINTS) or {}).get("incentiveTableConstraints"))
                 if isinstance(c, dict)]
        if not items:
            raise DataNotAvailable("no incentive table constraints")
        slots = items[0].get("incentiveSlotConstraints") or {}
        return IncentiveSlotConstraints(_int(slots.get("slotCountMin")), _int(slots.get("slotCountMax")))

    def raw_data(self, entity: RemoteEntity | None) -> dict[str, Any]:
        """The time series and incentive table functions as the EV served them (diagnostics)."""
        result: dict[str, Any] = {}
        for feature_type, functions in ((TIME_SERIES, self.FUNCTIONS[:3]), (INCENTIVE_TABLE, self.FUNCTIONS[3:])):
            f = ClientFeature.find(feature_type, self.local, entity) if self.is_compatible(entity) else None
            if f is not None:
                result.update({fn: f.data(fn) for fn in functions})
        return result

    def set_operating_state(self, failure: bool) -> None:
        set_operating_state(self, failure)


ALL_EV_USE_CASES = (EVSECC, EVCC, EVCEM, OPEV, OSCEV, EVSOC)

__all__ = ["ALL_EV_USE_CASES", "CEVC", "EVCC", "EVCEM", "EVSECC", "EVSOC", "OPEV", "OSCEV", "ChargePlanSlot",
           "ChargeStrategy", "Demand", "DurationSlotValue", "IncentiveSlotConstraints", "PhaseLimit",
           "TimeSlotConstraints"]
