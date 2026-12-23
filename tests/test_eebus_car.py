"""What the car reports over EEBUS (read-only coordinated EV charging), its minimum charging
power and the estimated state of charge, against the simulated Elli Charger 2."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

from custom_components.elli._vendor.ellieebus import DemandBaseline
from custom_components.elli._vendor.ellieebus.pause_test import PauseTest
from custom_components.elli._vendor.ellieebus.simulator import SimulatedElli
from custom_components.elli._vendor.pyeebus.ship import Identity
from custom_components.elli._vendor.pyeebus.spine import Role
from custom_components.elli._vendor.pyeebus.usecases import CEVC
import pytest

from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PORT
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er

from custom_components.elli.const import CONF_SKI, DOMAIN
from custom_components.elli.diagnostics import async_get_config_entry_diagnostics
from custom_components.elli.eebus import state_dir
from custom_components.elli.soc import SOURCE_DEMAND, SOURCE_INTERPOLATED, estimate_soc

IEC_MINIMUM = 6 * 3 * 230  # W: 6 A per phase, 3 phases, no voltage reported


async def _wait(condition, timeout=10.0):
    for _ in range(int(timeout / 0.05)):
        if condition():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition not met in time")


async def _pair(hass, elli: SimulatedElli, result) -> dict:
    """What pairing in the wallbox UI does (the simulator also needs our certificate)."""
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "pair"
    cert = (state_dir(hass, elli.ski) / "cert.pem").read_bytes()
    elli.service.trust(result["description_placeholders"]["our_ski"], cert)
    return await hass.config_entries.flow.async_configure(result["flow_id"], {})


@pytest.fixture(autouse=True)
def no_zeroconf():
    with patch("custom_components.elli.eebus.async_get_zeroconf", return_value=None):
        yield


@pytest.fixture
async def elli(socket_enabled):
    sim = SimulatedElli(Identity.create("elli"), port=0, announce=False, discover=False, host="127.0.0.1")
    await sim.start()
    yield sim
    await sim.stop()


@pytest.fixture
async def entry(hass, elli):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "eebus"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_NAME: "Elli Wallbox", CONF_HOST: "127.0.0.1", CONF_PORT: elli.service.node.port, CONF_SKI: elli.ski},
    )
    result = await _pair(hass, elli, result)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    await hass.async_block_till_done()
    await _wait(lambda: entry.runtime_data.data is not None and entry.runtime_data.data.max_power is not None)
    yield entry
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


def entity_id(hass, entry, platform: str, key: str) -> str | None:
    return er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{entry.unique_id}_{key}")


def state(hass, entry, platform: str, key: str):
    eid = entity_id(hass, entry, platform, key)
    return hass.states.get(eid) if eid else None


async def set_options(hass, entry, **options) -> None:
    values = {"charging_efficiency": 90, "hold_limits_after_plug_in": 0, **options}
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], values)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()


CEVC_SENSORS = ("energy_demand_min", "energy_demand_optimal", "energy_demand_max", "charge_strategy",
                "charge_plan", "estimated_soc")


async def test_car_without_iso15118(hass, elli, entry):
    """As recorded: IEC 61851, no demand or plan, so no such entities."""
    for key in ("communication_standard", "effective_min_power", *CEVC_SENSORS):
        assert entity_id(hass, entry, "sensor", key) is None, key  # nothing reported without a car
    elli.plug_in()
    await _wait(lambda: state(hass, entry, "sensor", "effective_min_power") is not None)
    await _wait(lambda: state(hass, entry, "sensor", "communication_standard") is not None)
    assert state(hass, entry, "sensor", "communication_standard").state == "iec61851"
    minimum = state(hass, entry, "sensor", "effective_min_power")
    assert float(minimum.state) == IEC_MINIMUM and minimum.attributes["unit_of_measurement"] == "W"
    assert state(hass, entry, "sensor", "pv_mode").state == "GridSurplusOnly"
    assert state(hass, entry, "binary_sensor", "plan_requested").state == "off"
    for key in CEVC_SENSORS:
        assert entity_id(hass, entry, "sensor", key) is None, key

    elli.unplug()
    await _wait(lambda: state(hass, entry, "sensor", "effective_min_power").state == "unknown")


async def test_limit_below_the_car_minimum_is_rejected(hass, elli, entry):
    number = entity_id(hass, entry, "number", "power_limit")
    switch = entity_id(hass, entry, "switch", "power_limit_active")
    await hass.services.async_call("number", "set_value", {"entity_id": number, "value": 5000}, blocking=True)
    await hass.services.async_call("switch", "turn_on", {"entity_id": switch}, blocking=True)
    assert elli.limit == (5000, True)
    elli.plug_in()
    await _wait(lambda: state(hass, entry, "sensor", "effective_min_power") is not None)

    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call("number", "set_value", {"entity_id": number, "value": 3500}, blocking=True)
    assert err.value.translation_key == "limit_below_minimum"
    assert err.value.translation_placeholders == {"power": "3500", "minimum": "4140", "current": "6",
                                                  "phases": "3", "standard": "iec61851"}
    assert elli.limit == (5000, True)  # not sent
    assert float(hass.states.get(number).state) == 5000  # the target stays

    await hass.services.async_call("number", "set_value", {"entity_id": number, "value": 0}, blocking=True)
    assert elli.limit == (0, True)  # pausing is allowed
    await _wait(lambda: state(hass, entry, "binary_sensor", "limit_below_minimum") is not None)
    assert state(hass, entry, "binary_sensor", "limit_below_minimum").state == "off"


async def test_iso15118_car_and_estimated_soc(hass, elli, entry):
    elli.plug_in("iso15118-2ed2")
    elli.cevc.describe(update_required=True)
    elli.cevc.set_energy_demand(0, 0, 25000)
    await _wait(lambda: state(hass, entry, "sensor", "energy_demand_max") is not None)
    demand = state(hass, entry, "sensor", "energy_demand_max")
    assert float(demand.state) == 25 and demand.attributes["unit_of_measurement"] == "kWh"
    assert state(hass, entry, "sensor", "charge_strategy").state == "no_demand"
    assert state(hass, entry, "binary_sensor", "plan_requested").state == "on"
    assert entity_id(hass, entry, "sensor", "estimated_soc") is None  # no capacity set

    client = entry.runtime_data.client
    await set_options(hass, entry, battery_capacity=37)
    assert entry.runtime_data.client is client  # no reconnect
    await _wait(lambda: state(hass, entry, "sensor", "estimated_soc") is not None)
    soc = state(hass, entry, "sensor", "estimated_soc")
    assert float(soc.state) == pytest.approx(100 * (1 - 25000 / 37000), abs=0.1)
    assert soc.attributes["estimated"] is True and soc.attributes["source"] == SOURCE_DEMAND
    assert soc.attributes["usable_capacity_kwh"] == 37

    elli.set_session_energy(5000)  # 4500 Wh at the battery with 90 %
    await _wait(lambda: state(hass, entry, "sensor", "estimated_soc").attributes["source"] == SOURCE_INTERPOLATED)
    soc = state(hass, entry, "sensor", "estimated_soc")
    assert float(soc.state) == pytest.approx(100 * (1 - 20500 / 37000), abs=0.1)

    elli.cevc.set_charge_plan([(1800, 0), (3600, 11000)])
    await _wait(lambda: state(hass, entry, "sensor", "charge_plan") is not None)
    plan = state(hass, entry, "sensor", "charge_plan")
    assert [slot["power_w"] for slot in plan.attributes["slots"]] == [0, 11000]
    assert plan.attributes["planned_energy_wh"] == 11000


async def test_diagnostics_and_nothing_written(hass, elli, entry):
    elli.plug_in("iso15118-2ed2")
    elli.cevc.describe(update_required=True, incentives_required=True)
    elli.cevc.set_energy_demand(1000, 5000, 25000)
    await _wait(lambda: state(hass, entry, "sensor", "energy_demand_max") is not None)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["cevc"]["energy_demand"]["max"] == 25000
    assert diagnostics["cevc"]["raw"]["timeSeriesListData"]["timeSeriesData"]
    assert set(diagnostics["cevc"]["raw"]) == set(CEVC.FUNCTIONS)
    assert diagnostics["status"]["effective_min_power"] == IEC_MINIMUM
    text = json.dumps(diagnostics, default=str)
    assert elli.ski not in text and "Elli-00099999" not in text  # SKI and device id redacted

    # phase 1 only reads: no time series, incentives or bindings written to the car
    written = {fn for fn, _data in elli.recorder.writes}
    assert not written & {"timeSeriesListData", "incentiveTableDescriptionData", "incentiveTableData"}
    assert not [b for b in elli.recorder.bindings() if b.get("serverFeatureType") in ("TimeSeries",
                                                                                         "IncentiveTable")]


async def test_hold_option_reaches_the_client(hass, elli, entry):
    client = entry.runtime_data.client
    assert client.hold_limits_after_plug_in is None
    await set_options(hass, entry, hold_limits_after_plug_in=60)
    assert entry.runtime_data.client is client and client.hold_limits_after_plug_in == 60
    await set_options(hass, entry, hold_limits_after_plug_in=0)
    assert client.hold_limits_after_plug_in is None


async def charging_iso_car(hass, elli, entry) -> None:
    elli.plug_in("iso15118-2ed2", min_current=1.5)
    elli.cevc.describe()
    elli.set_demand(11000)
    await _wait(lambda: entry.runtime_data.client.status().power == 11000
                and entry.runtime_data.client.status().effective_min_power)


async def pause(hass, entry, method: str) -> dict:
    return await hass.services.async_call(
        DOMAIN, "test_pause", {"config_entry_id": entry.entry_id, "method": method, "pause": 30},
        blocking=True, return_response=True)


@pytest.fixture
def quick_pause():
    """The action allows 30 s and more; the test does not wait that long."""
    init = PauseTest.__init__

    def quick(self, elli, method, **_times):
        init(self, elli, method, pause=0.6, resume_timeout=1.0, settle=0.2)
    with patch.object(PauseTest, "__init__", quick), patch.object(PauseTest, "poll", 0.05):
        yield


async def test_pause_action_is_off_by_default(hass, elli, entry):
    await charging_iso_car(hass, elli, entry)
    with pytest.raises(ServiceValidationError) as err:
        await pause(hass, entry, "ev_current")
    assert err.value.translation_key == "experimental_writes_off"
    assert elli.recorder.writes == []


@pytest.mark.parametrize("method", ["ev_current", "pv_current", "pv_power", "plan"])
async def test_pause_action(hass, elli, entry, quick_pause, method):
    await set_options(hass, entry, experimental_writes=True)
    await charging_iso_car(hass, elli, entry)
    result = await pause(hass, entry, method)
    assert result["outcome"] == "works" and result["restored"] and result["timeline"]
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["pause_test"] == result

    elli.reactions[method] = "error"
    assert (await pause(hass, entry, method))["outcome"] == "fell_back"
    with pytest.raises(HomeAssistantError, match="not ISO 15118"):  # the car fell back
        await pause(hass, entry, method)


async def test_pause_test_puts_back_when_unloaded(hass, elli, entry):
    await set_options(hass, entry, experimental_writes=True)
    await charging_iso_car(hass, elli, entry)
    limits = elli.ev.feature("LoadControl", Role.SERVER).data
    call = hass.async_create_task(pause(hass, entry, "ev_current"))
    await _wait(lambda: elli.power == 0)
    assert await hass.config_entries.async_reload(entry.entry_id)
    with pytest.raises(HomeAssistantError, match="stopped"):
        await call
    assert not any(i["isLimitActive"] for i in limits["loadControlLimitListData"]["loadControlLimitData"])
    assert elli.power == 11000


def test_estimate_soc():
    assert estimate_soc(None, 37, None, None, 90) is None
    assert estimate_soc(25000, None, None, None, 90) is None
    assert estimate_soc(25000, 0, None, None, 90) is None
    est = estimate_soc(25000, 37, None, 1000, 90)
    assert est.soc == pytest.approx(32.4) and est.source == SOURCE_DEMAND
    base = DemandBaseline(25000, 1000, 0)
    est = estimate_soc(25000, 37, base, 6000, 90)
    assert est.soc == pytest.approx(44.6) and est.source == SOURCE_INTERPOLATED and est.energy_since_demand == 4500
    assert estimate_soc(25000, 37, base, 500, 90).energy_since_demand == 0  # new session
    assert estimate_soc(25000, 37, DemandBaseline(30000, 0, 0), 6000, 90).source == SOURCE_DEMAND  # new demand
    assert estimate_soc(50000, 37, None, None, 90).soc == 0
    assert estimate_soc(25000, 37, base, 100000, 90).soc == 100
