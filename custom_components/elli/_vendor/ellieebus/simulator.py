"""A simulated Elli Charger 2 as seen over EEBUS, including its firmware bugs.

The device model (entities, features, data, use cases) follows recordings of
a real Elli Charger 2. Use it to develop against without the wallbox, e.g.
``elli-eebus simulate``.

Known firmware behaviour that is reproduced:

* a power limit written with a duration (``timePeriod``) gets no answer and
  is not applied;
* a limit can only be lifted with ``isLimitActive: false`` and value 0.

:meth:`SimulatedElli.plug_in` adds the EV entity ``[1, 1]`` as recorded with a car
plugged in (``recordings/elli_charger_2_ev_plugged.json``), including the empty
TimeSeries and IncentiveTable of coordinated EV charging; :attr:`SimulatedElli.cevc`
fills them like an ISO 15118 car would.
"""

from __future__ import annotations

import copy
import json
import logging
from functools import cache
from importlib import resources
from typing import Any

from ..pyeebus.service import EebusService
from ..pyeebus.ship import Identity, TrustStore
from ..pyeebus.simulator import TS_CONSTRAINTS, Recorder, SimulatedCEVC
from ..pyeebus.spine import (
    DropMessage,
    Event,
    EventType,
    LocalEntity,
    Message,
    Role,
    SpineError,
    scaled_number,
    scaled_value,
)
from ..pyeebus.spine.model import format_datetime

_LOGGER = logging.getLogger(__name__)

LIMIT_ID = 10
POWER_MEASUREMENT_ID = 8


def _sn(value: float) -> dict[str, int]:
    return scaled_number(value)


# functions of the EV the CEM may write (the recording lists functions without operations)
EV_WRITABLE = frozenset({"loadControlLimitListData", "timeSeriesListData", "incentiveTableDescriptionData",
                         "incentiveTableData"})
SESSION_ENERGY_MEASUREMENT_ID = 7


EV_PHASE_CURRENT_PARAMETERS = (1, 3, 5)  # as recorded: current limits of phases a, b, c


@cache
def recording() -> dict[str, Any]:
    """The sanitized diagnostics of a real Elli Charger 2 with a car plugged in."""
    path = resources.files(__package__) / "recordings" / "elli_charger_2_ev_plugged.json"
    return json.loads(path.read_text(encoding="utf-8"))


class SimulatedElli:
    """Elli Charger 2 with entity ``[1]`` (EVSE) offering LPC and MPC."""

    def __init__(self, identity: Identity, *, serial: str = "00099999", port: int = 4711,
                 trust: TrustStore | None = None, nominal_max: float = 11040.0,
                 failsafe_power: float = 22000.0, quirks: bool = True, **node_options: Any) -> None:
        self.quirks = quirks
        self.service = EebusService(
            identity, brand="Elli", model="Elli", serial=serial, vendor="3210", device_type="ChargingStation",
            entity_types=("EVSE",), port=port, trust=trust, ship_id=f"Elli-Wallbox-{serial}",
            heartbeat_timeout=60.0, **node_options)
        self.nominal_max = nominal_max
        self.demand = 0.0  # W the car would draw without a limit
        self.reactions: dict[str, str] = {}  # how the car takes being held, see _held_by
        self._held: str | None = None
        self._fault = False  # the car gave up until it is plugged in again
        self.evse = self.service.entities[0]
        self.evse.description = "Electric Vehicle Supply Equipment"
        self.ev: LocalEntity | None = None
        self.cevc: SimulatedCEVC | None = None
        self.recorder = Recorder(self.service.device)  # writes, bindings and subscriptions of the CEM
        self._setup(serial, failsafe_power)
        self.service.device.subscribe_events(self._on_event)

    @property
    def device(self):
        return self.service.device

    @property
    def ski(self) -> str:
        return self.service.ski

    def _setup(self, serial: str, failsafe_power: float) -> None:
        e = self.evse
        f = e.add_feature("DeviceClassification", Role.SERVER, "Device Classification for EVSE")
        f.add_function("deviceClassificationManufacturerData")
        f.data["deviceClassificationManufacturerData"] = {
            "deviceName": "EVSE", "serialNumber": serial, "softwareRevision": "", "vendorName": "Elli",
            "vendorCode": "3210", "brandName": "Elli", "manufacturerLabel": "eSystems"}

        f = e.add_feature("DeviceDiagnosis", Role.SERVER, "Device Diagnosis EVSE")
        f.add_function("deviceDiagnosisStateData")
        f.data["deviceDiagnosisStateData"] = {"operatingState": "normalOperation"}
        f.add_function("deviceDiagnosisHeartbeatData")

        e.add_feature("DeviceClassification", Role.CLIENT, "EMS Device Classification")

        f = e.add_feature("DeviceConfiguration", Role.SERVER, "Device Configuration EV")
        f.add_function("deviceConfigurationKeyValueDescriptionListData")
        f.add_function("deviceConfigurationKeyValueListData", read=True, write=True)
        f.data["deviceConfigurationKeyValueDescriptionListData"] = {"deviceConfigurationKeyValueDescriptionData": [
            {"keyId": 1, "keyName": "failsafeConsumptionActivePowerLimit", "valueType": "scaledNumber", "unit": "W"},
            {"keyId": 2, "keyName": "failsafeDurationMinimum", "valueType": "duration"}]}
        f.data["deviceConfigurationKeyValueListData"] = {"deviceConfigurationKeyValueData": [
            {"keyId": 1, "value": {"scaledNumber": _sn(failsafe_power)}, "isValueChangeable": True},
            {"keyId": 2, "value": {"duration": "PT2H"}, "isValueChangeable": True}]}

        e.add_feature("DeviceDiagnosis", Role.CLIENT, "Device Diagnosis Heartbeat")

        f = e.add_feature("Bill", Role.SERVER, "Bill Feature for EVSE")
        f.add_function("billDescriptionListData")
        f.add_function("billConstraintsListData")
        f.add_function("billListData", read=True, write=True)
        f.data["billDescriptionListData"] = {"billDescriptionData": [
            {"billId": 1, "billWriteable": True, "updateRequired": False, "supportedBillType": ["chargingSummary"]}]}
        f.data["billConstraintsListData"] = {"billConstraintsData": [
            {"billId": 1, "positionCountMin": 0, "positionCountMax": 2}]}
        f.data["billListData"] = {"billData": [{}]}

        f = e.add_feature("LoadControl", Role.SERVER, "Load Control EVSE")
        f.add_function("loadControlLimitDescriptionListData")
        f.add_function("loadControlLimitListData", read=True, write=True)
        f.data["loadControlLimitDescriptionListData"] = {"loadControlLimitDescriptionData": [
            {"limitId": LIMIT_ID, "limitType": "signDependentAbsValueLimit", "limitCategory": "obligation",
             "limitDirection": "consume", "measurementId": POWER_MEASUREMENT_ID, "unit": "W",
             "scopeType": "activePowerLimit"}]}
        f.data["loadControlLimitListData"] = {"loadControlLimitData": [
            {"limitId": LIMIT_ID, "isLimitChangeable": True, "isLimitActive": False, "value": _sn(0)}]}
        f.write_approval = self._approve_limit

        f = e.add_feature("Measurement", Role.SERVER, "Measurements EVSE")
        f.add_function("measurementListData")
        f.add_function("measurementDescriptionListData")
        f.data["measurementDescriptionListData"] = {"measurementDescriptionData": [
            {"measurementId": POWER_MEASUREMENT_ID, "measurementType": "power", "commodityType": "electricity",
             "unit": "W", "scopeType": "acPowerTotal"}]}
        f.data["measurementListData"] = {"measurementData": [self._power_item(0)]}

        f = e.add_feature("ElectricalConnection", Role.SERVER, "Electrical Connection")
        for fn in ("electricalConnectionParameterDescriptionListData", "electricalConnectionDescriptionListData",
                   "electricalConnectionCharacteristicListData", "electricalConnectionPermittedValueSetListData"):
            f.add_function(fn)
        f.data["electricalConnectionParameterDescriptionListData"] = {
            "electricalConnectionParameterDescriptionData": [
                {"electricalConnectionId": 0, "parameterId": 8, "measurementId": POWER_MEASUREMENT_ID,
                 "voltageType": "ac", "acMeasuredPhases": "abc", "acMeasuredInReferenceTo": "neutral",
                 "acMeasurementType": "real", "acMeasurementVariant": "rms", "scopeType": "acPowerTotal"}]}
        f.data["electricalConnectionDescriptionListData"] = {"electricalConnectionDescriptionData": [
            {"electricalConnectionId": 0, "powerSupplyType": "ac", "acConnectedPhases": 3,
             "positiveEnergyDirection": "consume"}]}
        f.data["electricalConnectionCharacteristicListData"] = {"electricalConnectionCharacteristicData": [
            {"electricalConnectionId": 1, "parameterId": 1, "characteristicId": 1, "characteristicContext": "entity",
             "characteristicType": "powerConsumptionNominalMax", "value": _sn(self.nominal_max), "unit": "W"},
            {"electricalConnectionId": 1, "parameterId": 1, "characteristicId": 3, "characteristicContext": "entity",
             "characteristicType": "contractualConsumptionNominalMax", "value": _sn(self.nominal_max),
             "unit": "W"}]}
        phase = {"value": [{"number": 100, "scale": -3}], "range": [{"min": _sn(6), "max": _sn(16)}]}
        f.data["electricalConnectionPermittedValueSetListData"] = {"electricalConnectionPermittedValueSetData": [
            {"electricalConnectionId": 0, "parameterId": 1, "permittedValueSet": [phase]},
            {"electricalConnectionId": 0, "parameterId": 3, "permittedValueSet": [phase]},
            {"electricalConnectionId": 0, "parameterId": 5, "permittedValueSet": [phase]},
            {"electricalConnectionId": 0, "parameterId": 8, "permittedValueSet": [
                {"value": [{"number": 100, "scale": -3}],
                 "range": [{"min": _sn(6 * 230 * 3), "max": _sn(self.nominal_max)}]}]}]}

        e.add_use_case("EVSE", "evseCommissioningAndConfiguration", "1.0.1", [1, 2])
        e.add_use_case("EVSE", "evChargingSummary", "1.0.0", [1])
        e.add_use_case("ControllableSystem", "limitationOfPowerConsumption", "1.0.0", [1, 2, 3, 4])
        e.add_use_case("MonitoredUnit", "monitoringOfPowerConsumption", "1.0.0", [1])

    # --- EV ---------------------------------------------------------------------------------

    def plug_in(self, communication_standard: str | None = None, session_energy: float = 0.0,
                min_current: float | None = None) -> LocalEntity:
        """Add the EV entity as recorded (communicationsStandard ``iec61851`` unless given,
        ``unknown`` for not reported yet; minimum current 6 A per phase unless given)."""
        if self.ev is not None:
            return self.ev
        recorded = recording()["eebus"]
        ev = self.device.add_entity("EV", (*self.evse.entity, 1), announce=False)
        entity = next(e for e in recorded["entities"] if e["type"] == "EV")
        for feature in entity["features"]:
            f = ev.add_feature(feature["type"], feature["role"])
            for function in feature["functions"]:
                f.add_function(function, read=True, write=function in EV_WRITABLE)
            f.data.update(copy.deepcopy(feature["data"]))
        for info in recorded["use_cases"]:
            if info["actor"] == "EV":
                for uc in info["useCaseSupport"]:
                    ev.add_use_case("EV", uc["useCaseName"], uc["useCaseVersion"], uc["scenarioSupport"],
                                    uc.get("useCaseDocumentSubRevision", "release"))
        self.ev = ev
        self.cevc = SimulatedCEVC(ev)  # uses the recorded TimeSeries and IncentiveTable features
        if communication_standard is not None:
            self._set_communication_standard(communication_standard, notify=False)
        if min_current is not None:
            self._set_min_current(min_current, notify=False)
        self._set_session_energy(session_energy, notify=False)
        self.device.announce_entity(ev)
        return ev

    def unplug(self) -> None:
        if self.ev is not None:
            self.device.remove_entity(self.ev)
            self.ev = None
            self._held, self._fault = None, False
            self.cevc = None

    def _set_communication_standard(self, value: str, notify: bool = True) -> None:
        f = self.ev.feature("DeviceConfiguration", Role.SERVER)
        data = copy.deepcopy(f.data["deviceConfigurationKeyValueListData"])
        descs = f.data["deviceConfigurationKeyValueDescriptionListData"]["deviceConfigurationKeyValueDescriptionData"]
        key = next(d["keyId"] for d in descs if d["keyName"] == "communicationsStandard")
        items = [item for item in data["deviceConfigurationKeyValueData"] if item["keyId"] != key]
        if value != "unknown":
            items.append({"keyId": key, "value": {"string": value}, "isValueChangeable": False})
        data["deviceConfigurationKeyValueData"] = items
        if notify:
            f.set_data("deviceConfigurationKeyValueListData", data)
        else:
            f.data["deviceConfigurationKeyValueListData"] = data

    def set_communication_standard(self, value: str) -> None:
        """What the car negotiated (iec61851, iso15118-2ed1, iso15118-2ed2; notifies subscribers)."""
        if self.ev is not None:
            self._set_communication_standard(value)

    def _set_min_current(self, amps: float, notify: bool = True) -> None:
        f = self.ev.feature("ElectricalConnection", Role.SERVER)
        data = copy.deepcopy(f.data["electricalConnectionPermittedValueSetListData"])
        for item in data["electricalConnectionPermittedValueSetData"]:
            if item["parameterId"] in EV_PHASE_CURRENT_PARAMETERS:
                for value_set in item["permittedValueSet"]:
                    for rng in value_set.get("range") or []:
                        rng["min"] = _sn(amps)
        if notify:
            f.set_data("electricalConnectionPermittedValueSetListData", data)
        else:
            f.data["electricalConnectionPermittedValueSetListData"] = data

    def set_min_current(self, amps: float) -> None:
        """The car's minimum charging current per phase (6 A with IEC 61851, ISO 15118 cars may
        report less; notifies subscribers)."""
        if self.ev is not None:
            self._set_min_current(amps)

    def _set_session_energy(self, wh: float, notify: bool = True) -> None:
        f = self.ev.feature("Measurement", Role.SERVER)
        data = copy.deepcopy(f.data["measurementListData"])
        for item in data["measurementData"]:
            if item["measurementId"] == SESSION_ENERGY_MEASUREMENT_ID:
                item["value"] = _sn(round(wh))
                item["timestamp"] = format_datetime()
        if notify:
            f.set_data("measurementListData", data)
        else:
            f.data["measurementListData"] = data

    def set_session_energy(self, wh: float) -> None:
        """Energy charged in this session (EV measurement, notifies subscribers)."""
        if self.ev is not None:
            self._set_session_energy(wh)

    # --- behaviour ------------------------------------------------------------------------

    def _approve_limit(self, msg: Message) -> SpineError | None:
        for item in (msg.data or {}).get("loadControlLimitData") or []:
            if self.quirks and item.get("timePeriod"):
                _LOGGER.info("ignoring limit with timePeriod (Elli firmware bug)")
                raise DropMessage
            if self.quirks and item.get("isLimitActive") is False and scaled_value(item.get("value")) != 0:
                return SpineError(1, "Write failed")
        return None

    @property
    def limit(self) -> tuple[float, bool]:
        item = self.evse.feature("LoadControl", Role.SERVER).data["loadControlLimitListData"][
            "loadControlLimitData"][0]
        return scaled_value(item.get("value")) or 0.0, bool(item.get("isLimitActive"))

    @property
    def power(self) -> float:
        if self._held or self._fault:
            return 0.0
        value, active = self.limit
        return min(self.demand, value) if active else self.demand

    # How the car takes being held, per way of ellieebus.pause_test.PauseMethod: "pause" (stops
    # and goes on), "ignore", "error" (reports an error, falls back to IEC 61851 and needs to be
    # plugged in again) or "stuck" (stops and stays stopped). What a real car does is not known;
    # the simulator only plays through the possible answers.
    def _held_by(self) -> set[str]:
        """The ways in which the energy manager holds the car now (0 A, 0 W)."""
        if self.ev is None:
            return set()
        held = set()
        f = self.ev.feature("LoadControl", Role.SERVER)
        descs = f.data["loadControlLimitDescriptionListData"]["loadControlLimitDescriptionData"]
        names = {("overloadProtection", "A"): "ev_current", ("selfConsumption", "A"): "pv_current",
                 ("selfConsumption", "W"): "pv_power"}
        kinds = {d["limitId"]: names.get((d["scopeType"], d["unit"])) for d in descs}
        for item in f.data["loadControlLimitListData"]["loadControlLimitData"]:
            if item.get("isLimitActive") and scaled_value(item.get("value")) == 0:
                held.add(kinds.get(item["limitId"]))
        series = (self.ev.feature("TimeSeries", Role.SERVER).data.get("timeSeriesListData") or {}).get(
            "timeSeriesData") or []
        for item in series:
            if item.get("timeSeriesId") == TS_CONSTRAINTS and item.get("timeSeriesSlot") \
                    and scaled_value(item["timeSeriesSlot"][0].get("maxValue")) == 0:
                held.add("plan")
        return held - {None}

    def _react(self) -> None:
        reactions = {self.reactions.get(way, "pause") for way in self._held_by()}
        if "error" in reactions:
            self._fault = True
            self._set_communication_standard("iec61851")
            self._set_min_current(6)
            self._set_operating_state("failure")
        elif reactions & {"pause", "stuck"}:
            self._held = "stuck" if "stuck" in reactions else "pause"
            self._set_operating_state("standby")
        elif self._held == "pause":
            self._held = None
            self._set_operating_state("normalOperation")
        self._update_power()

    def _set_operating_state(self, state: str) -> None:
        self.ev.feature("DeviceDiagnosis", Role.SERVER).set_data(
            "deviceDiagnosisStateData", {"operatingState": state})

    def set_demand(self, watts: float) -> None:
        """What a connected car would draw; the reported power respects the limit."""
        self.demand = watts
        self._update_power()

    @staticmethod
    def _power_item(watts: float) -> dict[str, Any]:
        return {"measurementId": POWER_MEASUREMENT_ID, "valueType": "value", "timestamp": format_datetime(),
                "value": _sn(round(watts)), "valueSource": "measuredValue", "valueState": "normal"}

    def _update_power(self) -> None:
        self.evse.feature("Measurement", Role.SERVER).set_data(
            "measurementListData", {"measurementData": [self._power_item(self.power)]})

    def _on_event(self, event: Event) -> None:
        if event.type == EventType.DATA and event.classifier == "write" and \
                event.function == "loadControlLimitListData":
            _LOGGER.info("limit now %s", self.limit)
            self._update_power()
        if event.type == EventType.DATA and event.classifier == "write" and self.ev is not None and \
                event.function in ("loadControlLimitListData", "timeSeriesListData"):
            self._react()

    async def start(self) -> None:
        await self.service.start()

    async def stop(self) -> None:
        await self.service.stop()
