"""A simulated EEBUS wallbox (EVSE) with a pluggable EV, for tests and development.

It offers what a CEM expects from an EVSE (EVSECC) and an EV (EVCC, EVCEM,
OPEV, OSCEV): manufacturer data, operating state, electrical connection
parameters with permitted values, measurements and writable current limits.
With ``plug_in(cevc=True)`` the EV also serves the time series and incentive
table of coordinated EV charging (:class:`SimulatedCEVC`).
"""

from __future__ import annotations

import logging
from typing import Any

from .service import EebusService
from .ship import Identity, TrustStore
from .spine.device import LocalDevice, LocalEntity, Message
from .spine.model import Role, as_list, format_duration, scaled_number, scaled_value

_LOGGER = logging.getLogger(__name__)

PHASES = ("a", "b", "c")


def _sn(value: float) -> dict[str, int]:
    return scaled_number(value)


class Recorder:
    """Records what remote devices ask of a local device: writes, binding and subscription calls."""

    def __init__(self, device: LocalDevice) -> None:
        self.messages: list[tuple[str, str, Any]] = []  # (classifier, function, data)
        inner = device.process_datagram

        def process(datagram: dict[str, Any], remote) -> None:
            header = datagram.get("header") or {}
            classifier = header.get("cmdClassifier")
            for cmd in as_list((datagram.get("payload") or {}).get("cmd")):
                for function, data in cmd.items():
                    if function in ("function", "filter", "manufacturerSpecificExtension", "lastUpdateAt"):
                        continue
                    if classifier in ("write", "call"):
                        self.messages.append((classifier, function, data))
            inner(datagram, remote)

        device.process_datagram = process

    @property
    def writes(self) -> list[tuple[str, Any]]:
        return [(fn, data) for classifier, fn, data in self.messages if classifier == "write"]

    def bindings(self) -> list[dict[str, Any]]:
        """Binding requests (server addresses and feature types)."""
        return [data.get("bindingRequest") or {} for _c, fn, data in self.messages
                if fn == "nodeManagementBindingRequestCall"]

    def subscriptions(self) -> list[dict[str, Any]]:
        return [data.get("subscriptionRequest") or {} for _c, fn, data in self.messages
                if fn == "nodeManagementSubscriptionRequestCall"]


# time series ids of SimulatedCEVC
TS_CONSTRAINTS, TS_PLAN, TS_DEMAND = 1, 2, 3


class SimulatedCEVC:
    """The EV side of coordinated EV charging: TimeSeries and IncentiveTable server features.

    The EV reports its energy demand (``singleDemand``), the power limits it accepts for
    a plan (``constraints``) and its own plan (``plan``); the CEM may write power limits
    and incentives. All data starts empty, as an EVSE serves it before the EV reported.
    """

    def __init__(self, ev: LocalEntity, *, slot_count_max: int = 30, incentive_slots_max: int = 24) -> None:
        self.ev = ev
        self.time_series = f = ev.add_feature("TimeSeries", Role.SERVER)
        f.add_function("timeSeriesDescriptionListData")
        f.add_function("timeSeriesConstraintsListData")
        f.add_function("timeSeriesListData", read=True, write=True)
        f.data["timeSeriesDescriptionListData"] = {}
        f.data["timeSeriesConstraintsListData"] = {}
        f.data["timeSeriesListData"] = {}
        self.incentive_table = f = ev.add_feature("IncentiveTable", Role.SERVER)
        f.add_function("incentiveTableDescriptionData", read=True, write=True)
        f.add_function("incentiveTableConstraintsData")
        f.add_function("incentiveTableData", read=True, write=True)
        f.data["incentiveTableDescriptionData"] = {}
        f.data["incentiveTableConstraintsData"] = {}
        f.data["incentiveTableData"] = {}
        self.slot_count_max, self.incentive_slots_max = slot_count_max, incentive_slots_max

    def describe(self, update_required: bool = False, incentives_required: bool = False) -> None:
        """Descriptions and constraints, as an EV that supports CEVC reports them."""
        self.time_series.set_data("timeSeriesConstraintsListData", {"timeSeriesConstraintsData": [
            {"timeSeriesId": TS_CONSTRAINTS, "slotCountMin": 1, "slotCountMax": self.slot_count_max,
             "slotDurationMin": "PT1M", "slotDurationMax": "PT24H", "slotDurationStepSize": "PT1M"}]})
        self.set_update_required(update_required)
        self.incentive_table.set_data("incentiveTableConstraintsData", {"incentiveTableConstraints": [
            {"tariff": {"tariffId": 1}, "tariffConstraints": {"maxTiersPerTariff": 3},
             "incentiveSlotConstraints": {"slotCountMin": 1, "slotCountMax": self.incentive_slots_max}}]})
        self.set_incentives_required(incentives_required)

    def set_update_required(self, required: bool) -> None:
        """The EV asks the CEM for power limits (time series description ``updateRequired``)."""
        self.time_series.set_data("timeSeriesDescriptionListData", {"timeSeriesDescriptionData": [
            {"timeSeriesId": TS_CONSTRAINTS, "timeSeriesType": "constraints", "timeSeriesWriteable": True,
             "updateRequired": required, "unit": "W"},
            {"timeSeriesId": TS_PLAN, "timeSeriesType": "plan", "timeSeriesWriteable": False, "unit": "W"},
            {"timeSeriesId": TS_DEMAND, "timeSeriesType": "singleDemand", "timeSeriesWriteable": False,
             "unit": "Wh"}]})

    def set_incentives_required(self, required: bool) -> None:
        self.incentive_table.set_data("incentiveTableDescriptionData", {"incentiveTableDescription": [
            {"tariffDescription": {"tariffId": 1, "tariffWriteable": True, "updateRequired": required,
                                   "scopeType": "simpleIncentiveTable"}}]})

    def _series(self) -> dict[int, dict[str, Any]]:
        data = self.time_series.data.get("timeSeriesListData") or {}
        return {i["timeSeriesId"]: i for i in as_list(data.get("timeSeriesData"))}

    def _set_series(self, series_id: int, item: dict[str, Any] | None) -> None:
        series = self._series()
        if item is None:
            series.pop(series_id, None)
        else:
            series[series_id] = {"timeSeriesId": series_id, **item}
        self.time_series.set_data("timeSeriesListData", {"timeSeriesData": [series[k] for k in sorted(series)]})

    def set_energy_demand(self, minimum: float, optimal: float, maximum: float,
                          duration: float | None = None) -> None:
        """Demand in Wh; with ``duration`` (s) the EV has a departure time (timed charging)."""
        slot: dict[str, Any] = {"timeSeriesSlotId": 1, "minValue": scaled_number(minimum),
                                "value": scaled_number(optimal), "maxValue": scaled_number(maximum)}
        if duration is not None:
            slot["duration"] = format_duration(duration)
        self._set_series(TS_DEMAND, {"timePeriod": {"startTime": "PT0S"}, "timeSeriesSlot": [slot]})

    def set_power_constraints(self, slots: list[tuple[float, float]]) -> None:
        """The power the EV accepts per slot: (duration s, max W)."""
        self._set_series(TS_CONSTRAINTS, {"timePeriod": {"startTime": "PT0S"}, "timeSeriesSlot": [
            {"timeSeriesSlotId": i + 1, "duration": format_duration(d), "maxValue": scaled_number(w)}
            for i, (d, w) in enumerate(slots)]})

    def set_charge_plan(self, slots: list[tuple[float, float]]) -> None:
        """The EV's own plan: (duration s, W) per slot, starting now."""
        self._set_series(TS_PLAN, {"timePeriod": {"startTime": "PT0S"}, "timeSeriesSlot": [
            {"timeSeriesSlotId": i + 1, "duration": format_duration(d), "value": scaled_number(w)}
            for i, (d, w) in enumerate(slots)]})

    def set_raw_series(self, series_id: int, item: dict[str, Any] | None) -> None:
        """Any time series item, also a malformed one (tests)."""
        self._set_series(series_id, item)

    def add_use_case(self) -> None:
        self.ev.add_use_case("EV", "coordinatedEvCharging", "1.0.1", [1, 2, 3, 4, 5, 6, 7, 8])


class SimulatedEVSE:
    """EVSE entity ``[1]`` and, while plugged, EV entity ``[1, 1]``."""

    def __init__(self, identity: Identity, *, port: int = 4712, trust: TrustStore | None = None,
                 min_current: float = 6.0, max_current: float = 16.0, phases: int = 3,
                 **node_options: Any) -> None:
        self.service = EebusService(
            identity, brand="pyeebus", model="SimEVSE", serial="0001", device_type="ChargingStation",
            entity_types=("EVSE",), port=port, trust=trust, **node_options)
        self.min_current, self.max_current, self.phases = min_current, max_current, phases
        self.evse: LocalEntity = self.service.entities[0]
        self.ev: LocalEntity | None = None
        self.cevc: SimulatedCEVC | None = None
        self.recorder = Recorder(self.service.device)
        self.limits: dict[str, list[float]] = {"obligation": [max_current] * 3,
                                               "recommendation": [max_current] * 3}
        self._setup_evse()
        self.device.subscribe_events(self._on_event)

    @property
    def device(self):
        return self.service.device

    def _setup_evse(self) -> None:
        f = self.evse.add_feature("DeviceClassification", Role.SERVER)
        f.add_function("deviceClassificationManufacturerData")
        f.data["deviceClassificationManufacturerData"] = {
            "deviceName": "SimEVSE", "deviceCode": "sim-evse", "serialNumber": "0001",
            "softwareRevision": "1.0", "vendorName": "pyeebus", "brandName": "pyeebus"}
        f = self.evse.add_feature("DeviceDiagnosis", Role.SERVER)
        f.add_function("deviceDiagnosisStateData")
        f.data["deviceDiagnosisStateData"] = {"operatingState": "normalOperation"}
        self.evse.add_use_case("EVSE", "evseCommissioningAndConfiguration", "1.0.1", [1, 2])

    # --- EV -----------------------------------------------------------------------------

    def plug_in(self, communication_standard: str = "iec61851", cevc: bool = False) -> LocalEntity:
        if self.ev is not None:
            return self.ev
        ev = self.device.add_entity("EV", (*self.evse.entity, 1), announce=False)
        self.ev = ev
        phases = PHASES[: self.phases]

        f = ev.add_feature("DeviceClassification", Role.SERVER)
        f.add_function("deviceClassificationManufacturerData")
        f.data["deviceClassificationManufacturerData"] = {"deviceName": "SimEV", "brandName": "pyeebus"}

        f = ev.add_feature("DeviceDiagnosis", Role.SERVER)
        f.add_function("deviceDiagnosisStateData")
        f.data["deviceDiagnosisStateData"] = {"operatingState": "normalOperation"}

        f = ev.add_feature("DeviceConfiguration", Role.SERVER)
        f.add_function("deviceConfigurationKeyValueDescriptionListData")
        f.add_function("deviceConfigurationKeyValueListData")
        f.data["deviceConfigurationKeyValueDescriptionListData"] = {"deviceConfigurationKeyValueDescriptionData": [
            {"keyId": 1, "keyName": "communicationsStandard", "valueType": "string"},
            {"keyId": 2, "keyName": "asymmetricChargingSupported", "valueType": "boolean"}]}
        f.data["deviceConfigurationKeyValueListData"] = {"deviceConfigurationKeyValueData": [
            {"keyId": 1, "value": {"string": communication_standard}, "isValueChangeable": False},
            {"keyId": 2, "value": {"boolean": False}, "isValueChangeable": False}]}

        f = ev.add_feature("Identification", Role.SERVER)
        f.add_function("identificationListData")
        f.data["identificationListData"] = {"identificationData": [
            {"identificationId": 0, "identificationType": "eui48", "identificationValue": "02:00:00:00:00:01"}]}

        f = ev.add_feature("ElectricalConnection", Role.SERVER)
        for fn in ("electricalConnectionDescriptionListData", "electricalConnectionParameterDescriptionListData",
                   "electricalConnectionPermittedValueSetListData"):
            f.add_function(fn)
        f.data["electricalConnectionDescriptionListData"] = {"electricalConnectionDescriptionData": [
            {"electricalConnectionId": 0, "powerSupplyType": "ac", "acConnectedPhases": self.phases,
             "positiveEnergyDirection": "consume"}]}
        params, permitted = [], []
        for i, phase in enumerate(phases):
            params.append({"electricalConnectionId": 0, "parameterId": i + 1, "measurementId": i + 1,
                           "voltageType": "ac", "acMeasuredPhases": phase, "acMeasuredInReferenceTo": "neutral",
                           "acMeasurementType": "real", "acMeasurementVariant": "rms"})
            permitted.append({"electricalConnectionId": 0, "parameterId": i + 1, "permittedValueSet": [
                {"value": [_sn(0)], "range": [{"min": _sn(self.min_current), "max": _sn(self.max_current)}]}]})
            params.append({"electricalConnectionId": 0, "parameterId": i + 4, "measurementId": i + 4,
                           "voltageType": "ac", "acMeasuredPhases": phase, "acMeasuredInReferenceTo": "neutral",
                           "acMeasurementType": "real", "acMeasurementVariant": "rms"})
        params.append({"electricalConnectionId": 0, "parameterId": 7, "scopeType": "acPowerTotal"})
        permitted.append({"electricalConnectionId": 0, "parameterId": 7, "permittedValueSet": [
            {"value": [_sn(0)], "range": [{"min": _sn(self.min_current * 230 * self.phases),
                                           "max": _sn(self.max_current * 230 * self.phases)}]}]})
        f.data["electricalConnectionParameterDescriptionListData"] = {
            "electricalConnectionParameterDescriptionData": params}
        f.data["electricalConnectionPermittedValueSetListData"] = {
            "electricalConnectionPermittedValueSetData": permitted}

        f = ev.add_feature("Measurement", Role.SERVER)
        for fn in ("measurementDescriptionListData", "measurementConstraintsListData", "measurementListData"):
            f.add_function(fn)
        descs = []
        for i, _phase in enumerate(phases):
            descs.append({"measurementId": i + 1, "measurementType": "current", "commodityType": "electricity",
                          "unit": "A", "scopeType": "acCurrent"})
            descs.append({"measurementId": i + 4, "measurementType": "power", "commodityType": "electricity",
                          "unit": "W", "scopeType": "acPower"})
        descs.append({"measurementId": 7, "measurementType": "energy", "commodityType": "electricity",
                      "unit": "Wh", "scopeType": "charge"})
        f.data["measurementDescriptionListData"] = {"measurementDescriptionData": descs}
        f.data["measurementConstraintsListData"] = {}
        f.data["measurementListData"] = {"measurementData": self._measurements(0.0, 0.0)}

        f = ev.add_feature("LoadControl", Role.SERVER)
        f.add_function("loadControlLimitDescriptionListData")
        f.add_function("loadControlLimitConstraintsListData")
        f.add_function("loadControlLimitListData", read=True, write=True)
        limit_descs, limits = [], []
        for i, _phase in enumerate(phases):
            limit_descs.append({"limitId": i + 1, "limitType": "maxValueLimit", "limitCategory": "obligation",
                                "measurementId": i + 1, "unit": "A", "scopeType": "overloadProtection"})
            limit_descs.append({"limitId": i + 4, "limitType": "maxValueLimit", "limitCategory": "recommendation",
                                "measurementId": i + 1, "unit": "A", "scopeType": "selfConsumption"})
            limits.append({"limitId": i + 1, "isLimitChangeable": True, "isLimitActive": False,
                           "value": _sn(self.max_current)})
            limits.append({"limitId": i + 4, "isLimitChangeable": True, "isLimitActive": False,
                           "value": _sn(self.max_current)})
        f.data["loadControlLimitDescriptionListData"] = {"loadControlLimitDescriptionData": limit_descs}
        f.data["loadControlLimitConstraintsListData"] = {}
        f.data["loadControlLimitListData"] = {"loadControlLimitData": sorted(limits, key=lambda x: x["limitId"])}
        f.write_approval = self._approve_limits

        ev.add_use_case("EV", "evCommissioningAndConfiguration", "1.0.1", [1, 2, 3, 4, 5, 6, 7, 8])
        ev.add_use_case("EV", "measurementOfElectricityDuringEvCharging", "1.0.1", [1, 2, 3])
        ev.add_use_case("EV", "overloadProtectionByEvChargingCurrentCurtailment", "1.0.1", [1, 2, 3])
        ev.add_use_case("EV", "optimizationOfSelfConsumptionDuringEvCharging", "1.0.1", [1, 2, 3])
        if cevc:
            self.cevc = SimulatedCEVC(ev)
            self.cevc.add_use_case()
        self.device.announce_entity(ev)
        return ev

    def unplug(self) -> None:
        if self.ev is not None:
            self.device.remove_entity(self.ev)
            self.ev = None
            self.cevc = None

    def _measurements(self, current: float, energy: float) -> list[dict[str, Any]]:
        out = []
        for i in range(self.phases):
            out.append({"measurementId": i + 1, "valueType": "value", "value": _sn(current)})
            out.append({"measurementId": i + 4, "valueType": "value", "value": _sn(round(current * 230, 1))})
        out.append({"measurementId": 7, "valueType": "value", "value": _sn(energy)})
        return sorted(out, key=lambda x: x["measurementId"])

    def set_charging(self, current: float, energy_wh: float) -> None:
        """Update the measurements (notifies subscribers)."""
        if self.ev is None:
            return
        f = self.ev.feature("Measurement", Role.SERVER)
        f.set_data("measurementListData", {"measurementData": self._measurements(current, energy_wh)})

    @staticmethod
    def _approve_limits(msg: Message) -> None:
        return None  # accept every limit write

    def _on_event(self, event) -> None:
        if (event.type == "data" and event.classifier == "write" and event.function == "loadControlLimitListData"
                and self.ev is not None):
            data = self.ev.feature("LoadControl", Role.SERVER).data["loadControlLimitListData"]
            for item in data.get("loadControlLimitData", []):
                category = "obligation" if item["limitId"] <= 3 else "recommendation"
                phase = (item["limitId"] - 1) % 3
                if phase < self.phases:
                    value = scaled_value(item.get("value"))
                    if value is not None:
                        self.limits[category][phase] = value
            _LOGGER.info("limits written: %s", self.limits)

    async def start(self) -> None:
        await self.service.start()

    async def stop(self) -> None:
        await self.service.stop()
