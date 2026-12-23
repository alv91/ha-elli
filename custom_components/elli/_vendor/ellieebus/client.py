"""Elli Charger over EEBUS.

Elli Charger 2 (current firmware) offers power limitation (LPC) and power
monitoring (MPC). The first generation (Elli Charger Connect/Pro) offers the
EV charging use cases with per phase current limits (OPEV, EVCEM, EVCC).
:class:`ElliEebus` hides the difference and works around known firmware bugs.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Self

from ..pyeebus.service import EebusService
from ..pyeebus.ship import Identity, RemoteAbortError, ShipError, TrustStore, normalize_ski
from ..pyeebus.spine import Change, Event, EventType, RemoteDevice, RemoteEntity, Role
from ..pyeebus.spine.device import partial_filter
from ..pyeebus.spine.model import scaled_number, scaled_value
from ..pyeebus.usecases import (
    CEVC,
    EVCC,
    EVCEM,
    EVSECC,
    LPC,
    MPC,
    OPEV,
    OSCEV,
    ClientFeature,
    DataNotAvailable,
    Demand,
    LoadLimit,
    PhaseLimit,
)
from ..pyeebus.usecases.base import configuration_value

from .pause_test import CHARGING_POWER, MAX_PAUSE, PauseMethod, PauseTest, PauseTestResult

_LOGGER = logging.getLogger(__name__)

DEFAULT_PORT = 4711  # the Elli's SHIP port
NOMINAL_VOLTAGE = 230.0


class ElliError(Exception):
    """The wallbox is not connected or does not support the request."""


class LimitBelowMinimum(ElliError, ValueError):
    """A non-zero limit below the lowest power the plugged-in car charges with.

    The car would get 0 A instead (Elli Charger 2: Modbus state B1), so the limit is
    not sent. 0 W (pause) is always accepted.
    """

    def __init__(self, watts: float, minimum: float, min_current: float, phases: int,
                 communication_standard: str | None) -> None:
        self.watts, self.minimum, self.min_current, self.phases = watts, minimum, min_current, phases
        self.communication_standard = communication_standard
        standard = f", {communication_standard}" if communication_standard else ""
        super().__init__(
            f"{watts:.0f} W is below the {minimum:.0f} W the car needs to charge "
            f"({min_current:g} A x {phases} phase{'s' if phases != 1 else ''}{standard}); "
            f"use 0 W to pause or at least {minimum:.0f} W")


@dataclass(frozen=True)
class MinimumPower:
    """The lowest non-zero power the plugged-in car charges with."""

    watts: float
    current: float  # A per phase, as the car reports it
    phases: int


@dataclass(frozen=True)
class PlanSlot:
    """A slot of the car's charge plan."""

    start: float  # epoch seconds
    end: float | None  # epoch seconds, None if open
    power: float | None  # W


@dataclass(frozen=True)
class DemandBaseline:
    """The car's maximum energy demand when it last changed, and the session energy then.

    Cars report their demand at plug-in (and on renegotiation); the energy charged since
    tells how much of it is met.
    """

    max_demand: float  # Wh
    session_energy: float | None  # Wh, None while the wallbox has not reported it
    at: float  # epoch seconds


@dataclass(frozen=True)
class ElliStatus:
    """A snapshot of what the wallbox reported over EEBUS. ``None`` = not reported."""

    connected: bool = False
    profile: str | None = None  # "lpc" (Elli Charger 2) or "opev" (first generation)
    brand: str | None = None
    model: str | None = None
    serial: str | None = None
    software: str | None = None
    operating_state: str | None = None  # normalOperation, standby, failure, ...
    error_code: str | None = None
    power: float | None = None  # W, total
    currents: tuple[float, ...] | None = None  # A per phase
    voltages: tuple[float, ...] | None = None  # V per phase
    energy: float | None = None  # Wh (meter or this session, see energy_scope)
    energy_scope: str | None = None  # "total" or "session"
    power_limit: float | None = None  # W (LPC)
    power_limit_active: bool | None = None
    power_limit_until: float | None = None  # epoch seconds, set by this client
    current_limits: tuple[float, ...] | None = None  # A per phase (OPEV)
    failsafe_power: float | None = None  # W
    failsafe_duration: float | None = None  # s
    nominal_max_power: float | None = None  # W
    min_power: float | None = None  # W, lowest power the wallbox reports (not what the car needs)
    max_power: float | None = None  # W
    min_current: float | None = None  # A per phase
    max_current: float | None = None  # A per phase
    # The wallboxes report the EV only while a car is plugged in. None: no car seen yet on an
    # Elli Charger 2 (it shows no EV without a car).
    vehicle_connected: bool | None = None
    charge_state: str | None = None  # active, paused, finished, error, unplugged, unknown
    # Current is flowing. "active" comes already while the car waits for authorization.
    charging: bool | None = None
    heartbeat_ok: bool | None = None  # the wallbox is alive (EEBUS heartbeat)
    # The car while plugged in (EVCC): iec61851 (no ISO 15118 communication, so no demand or
    # plan from the car), iso15118-2ed1 or iso15118-2ed2.
    communication_standard: str | None = None
    # W, lowest non-zero power the plugged-in car charges with: its minimum current per phase
    # (6 A with IEC 61851, less with ISO 15118) x phases x voltage. Below it the car gets 0 A.
    effective_min_power: float | None = None
    power_limit_below_minimum: bool | None = None  # the active limit is non-zero but below it
    limit_held: bool | None = None  # limits held back after plug-in (hold_limits_after_plug_in)
    pv_mode: str | None = None  # Elli specific setting of the wallbox app, e.g. GridSurplusOnly
    # Coordinated EV charging (CEVC), only with ISO 15118: what the car reports.
    energy_demand_min: float | None = None  # Wh to the minimum SoC setting
    energy_demand_optimal: float | None = None  # Wh to the SoC of the timer setting
    energy_demand_max: float | None = None  # Wh until the battery is full
    energy_demand_baseline: DemandBaseline | None = None
    charge_strategy: str | None = None  # no_demand, direct_charging, min_soc, timed_charging
    charge_plan: tuple[PlanSlot, ...] | None = None
    plan_requested: bool | None = None  # the car asks for power limits (updateRequired)
    incentives_requested: bool | None = None  # the car asks for an incentive table


Listener = Callable[[ElliStatus], None]


@dataclass
class _State:
    """Persisted between restarts (state.json)."""

    limit_until: float | None = None
    # First generation: the current limit (A per phase) the user wants, None = unrestricted.
    # Its limits live on the EV entity, which the wallbox recreates on every plug-in.
    current_limit: float | None = None
    # Elli Charger 2 with hold_limits_after_plug_in: the active limit (W) lifted at plug-in,
    # written again once the car reports its communication standard.
    held_limit: float | None = None
    extra: dict[str, Any] = field(default_factory=dict)


class ElliEebus:
    """Connection to one Elli wallbox as EEBUS energy manager.

        elli = ElliEebus("<SKI of the wallbox>", state_dir="~/.config/elli-eebus", host="192.168.1.50")
        await elli.start()                 # pair "elli-eebus" in the wallbox UI the first time
        await elli.wait_connected()
        print(elli.status())
        await elli.set_power_limit(4200, duration=3600)
        await elli.clear_power_limit()
        await elli.stop()
    """

    # An EV seen this soon (s) after the wallbox appeared was plugged in before we connected.
    DISCOVERY_GRACE = 10.0

    def __init__(
        self,
        ski: str,
        *,
        state_dir: str | Path,
        host: str | None = None,
        port: int = DEFAULT_PORT,
        local_port: int = 4712,
        name: str = "elli-eebus",
        zeroconf: Any = None,
        announce: bool = True,
        hold_limits_after_plug_in: float | None = None,
    ) -> None:
        self.remote_ski = normalize_ski(ski)
        self.host, self.port = host, port
        self.state_dir = Path(state_dir).expanduser()
        identity = Identity.load_or_create(self.state_dir, name)
        trust = TrustStore.load(self.state_dir / "trust.json")
        self.service = EebusService(
            identity, brand=name, model=name, serial=identity.ski[:8], ship_id=f"{name}-{identity.ski[:8]}",
            port=local_port, trust=trust, auto_connect=host is None, zeroconf=zeroconf,
            announce=announce, discover=host is None)
        cem = self.service.entities[0]
        self._evsecc = EVSECC(cem, self._on_event).setup()
        self._evcc = EVCC(cem, self._on_event).setup()
        self._ev_seen = False  # the wallbox has shown an EV entity: no EV = unplugged
        self._evcem = EVCEM(cem, self._on_event).setup()
        self._opev = OPEV(cem, self._on_event).setup()
        self._lpc = LPC(cem, self._on_event).setup()
        self._mpc = MPC(cem, self._on_event).setup()
        # The Elli expects an energy manager to offer self-consumption (OSCEV) and cost-optimized
        # charging (CEVC). Without them it logs 0x401029/0x40102A and refuses power limits below
        # its minimum, so it can't be paused with a 0 W limit.
        self._oscev = OSCEV(cem, self._on_event).setup()
        # Announced as before (actor CEM, scenarios 1 to 8), as the Elli accepts it; it only reads.
        self._cevc = CEVC(cem, self._on_event, actor="CEM", scenario_ids=(1, 2, 3, 4, 5, 6, 7, 8)).setup()
        self._baseline: DemandBaseline | None = None
        self._listeners: list[Listener] = []
        self._connected = asyncio.Event()
        self._dialer: asyncio.Task | None = None
        self._release: asyncio.Task | None = None
        self._state = self._load_state()
        self._state_lock = threading.Lock()
        self._saves: set[asyncio.Future] = set()  # state being written in the background
        self._reapply = False  # first generation: write the wanted limit once the EV is readable
        self._reapply_task: asyncio.Task | None = None
        self._last_status: ElliStatus | None = None
        # Elli Charger 2: seconds to hold limits back after a plug-in until the car reports
        # its communication standard (None: off, limits stay as they are).
        self.hold_limits_after_plug_in = hold_limits_after_plug_in
        self._holding = False
        self._hold_task: asyncio.Task | None = None
        self._evse_seen_at = 0.0  # monotonic
        self._pause_test_running = False
        self.service.device.subscribe_events(self._on_spine_event)
        self.service.node.on_connected = self._wrap_connected(self.service.node.on_connected)
        self.service.node.on_disconnected = self._wrap_disconnected(self.service.node.on_disconnected)

    # --- lifecycle ------------------------------------------------------------------------

    @property
    def our_ski(self) -> str:
        """Our SKI, to find "elli-eebus" in the wallbox UI when pairing."""
        return self.service.ski

    @property
    def connected(self) -> bool:
        return self._device() is not None

    async def start(self) -> None:
        await self.service.start()
        self.service.trust(self.remote_ski)
        self._resume_release()
        if self._state.held_limit is not None:  # restarted while holding: write it back
            self._hold_task = asyncio.create_task(self._restore_held_limit())
        if self.host:
            self._dialer = asyncio.create_task(self._dial_loop())

    async def stop(self) -> None:
        for task in (self._dialer, self._release, self._reapply_task, self._hold_task):
            if task is not None:
                task.cancel()
        await self.service.stop()
        if self._saves:
            await asyncio.wait(self._saves)

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.stop()

    async def wait_connected(self, timeout: float | None = None) -> None:
        """Wait until the wallbox has described itself (SPINE discovery done)."""
        async def ready() -> None:
            while self._evse() is None:
                await asyncio.sleep(0.1)
        await asyncio.wait_for(ready(), timeout)

    def add_listener(self, listener: Listener) -> Callable[[], None]:
        """Called with a new :class:`ElliStatus` whenever the wallbox reports something."""
        self._listeners.append(listener)

        def remove() -> None:
            with contextlib.suppress(ValueError):
                self._listeners.remove(listener)
        return remove

    async def _dial_loop(self) -> None:
        delay = 5.0
        while True:
            if self.remote_ski in self.service.node.connections:
                await self.service.node.connections[self.remote_ski].wait_closed()
                delay = 5.0
            try:
                conn = await self.service.node.connect(self.host, self.port, self.remote_ski)
                delay = 5.0
                await conn.wait_closed()
            except RemoteAbortError:
                _LOGGER.info("wallbox rejected us: pair %s (SKI %s) in its UI", self.service.device.brand, self.our_ski)
                delay = 15.0
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - network, TLS, SHIP: retry
                _LOGGER.debug("connecting to the wallbox failed: %r", err)
                delay = min(delay * 2, 60.0)
            await asyncio.sleep(delay)

    def _wrap_connected(self, inner):
        def on_connected(conn):
            result = inner(conn)
            self._connected.set()
            return result
        return on_connected

    def _wrap_disconnected(self, inner):
        def on_disconnected(ski):
            inner(ski)
            self._connected.clear()
            self._notify()
        return on_disconnected

    # --- entities ---------------------------------------------------------------------------

    def _device(self) -> RemoteDevice | None:
        return self.service.remote_devices.get(self.remote_ski)

    def _evse(self) -> RemoteEntity | None:
        device = self._device()
        return next((e for e in device.entities if e.type == "EVSE"), None) if device else None

    def _ev(self) -> RemoteEntity | None:
        device = self._device()
        return next((e for e in device.entities if e.type == "EV"), None) if device else None

    def _require_evse(self) -> RemoteEntity:
        evse = self._evse()
        if evse is None:
            raise ElliError("wallbox not connected")
        return evse

    @property
    def profile(self) -> str | None:
        """"lpc" if the wallbox offers power limitation (Elli Charger 2), "opev" if it
        offers per phase current limits for the EV (first generation), else None."""
        evse, ev = self._evse(), self._ev()
        if evse is not None and evse.feature("LoadControl", Role.SERVER) is not None:
            return "lpc"
        if ev is not None and ev.feature("LoadControl", Role.SERVER) is not None:
            return "opev"
        device = self._device()
        if device is not None and any(
                info.get("actor") == "EV" and any(s.get("useCaseName") == OPEV.name
                                                  for s in info.get("useCaseSupport") or [])
                for info in device.use_cases()):
            return "opev"
        if evse is not None:
            # The EVSE's features arrive with it: no LoadControl there means the limits live
            # on the EV entity, which only exists while a vehicle is plugged in (ha-elli #3).
            return "opev"
        return None

    # --- status -------------------------------------------------------------------------------

    def _on_event(self, _ski: str, entity: RemoteEntity | None, event: str) -> None:
        if entity is not None and entity.type == "EV" and event in (
                CEVC.DATA_UPDATE_ENERGY_DEMAND, EVCEM.DATA_UPDATE_ENERGY_CHARGED):
            self._update_baseline(entity)
        self._notify()

    def _update_baseline(self, ev: RemoteEntity) -> None:
        try:
            demand: Demand = self._cevc.energy_demand(ev)
        except DataNotAvailable:
            return
        try:
            energy: float | None = self._evcem.energy_charged(ev)
        except DataNotAvailable:
            energy = None
        base = self._baseline
        if base is None or base.max_demand != demand.max:
            self._baseline = DemandBaseline(demand.max, energy, time.time())
        elif base.session_energy is None and energy is not None:
            self._baseline = DemandBaseline(base.max_demand, energy, base.at)

    def _on_spine_event(self, event: Event) -> None:
        # The use cases do not read the EVSE's permitted values (power/current
        # range); do it here.
        if event.type == EventType.ENTITY and event.change == Change.ADD and event.entity is not None \
                and event.entity.type == "EVSE":
            self._evse_seen_at = time.monotonic()
            f = ClientFeature.find("ElectricalConnection", self.service.entities[0], event.entity)
            if f is not None:
                f.request("electricalConnectionParameterDescriptionListData",
                          "electricalConnectionPermittedValueSetListData")
        elif event.type == EventType.DATA and event.function and event.function.startswith("electricalConnection"):
            self._notify()
        if event.type == EventType.ENTITY and event.change == Change.ADD and event.entity is not None \
                and event.entity.type == "EV":
            self._reapply = True
            self._ev_seen = True
            self._baseline = None
            self._start_hold()
        elif event.type == EventType.ENTITY and event.change == Change.REMOVE and event.entity is not None \
                and event.entity.type == "EV":
            self._baseline = None
        if self._reapply and event.type == EventType.DATA and event.entity is not None \
                and event.entity.type == "EV" and event.function in (
                    "loadControlLimitListData", "electricalConnectionPermittedValueSetListData") \
                and (self._reapply_task is None or self._reapply_task.done()):
            self._reapply_task = asyncio.create_task(self._apply_current_limit())

    # --- holding limits after plug-in (Elli Charger 2, optional) -------------------------------

    def _start_hold(self) -> None:
        """Lift an active limit at plug-in and write it again once the car has reported its
        communication standard (or after the timeout).

        Seen on an Elli Charger 2: a car plugged in under an active low limit charged with
        IEC 61851 (6 A minimum per phase) instead of ISO 15118. Whether the limit caused it
        is not confirmed yet, so this is off unless ``hold_limits_after_plug_in`` is set.
        """
        timeout = self.hold_limits_after_plug_in
        evse = self._evse()
        if not timeout or evse is None or self.profile != "lpc" or self._holding:
            return
        if time.monotonic() - self._evse_seen_at < self.DISCOVERY_GRACE:
            return  # the car was plugged in before we connected: nothing to hold back
        try:
            limit = self._lpc.consumption_limit(evse)
        except (DataNotAvailable, KeyError, IndexError, TypeError, ValueError):
            limit = None
        lift = limit is not None and limit.is_active
        self._holding = True
        if lift:
            self._state.held_limit = limit.value
            self._save_state()
        self._hold_task = asyncio.create_task(self._hold(timeout, lift))

    async def _hold(self, timeout: float, lift: bool) -> None:
        started = time.monotonic()
        try:
            if lift:
                _LOGGER.info("car plugged in: holding the %.0f W limit back until it reports its "
                             "communication standard (at most %.0f s)", self._state.held_limit, timeout)
                try:
                    await self._lift_limit(self._require_evse())
                except Exception as err:  # noqa: BLE001 - the limit stays as it was
                    _LOGGER.warning("could not lift the limit after plug-in: %s", err)
            standard = "unknown"
            while time.monotonic() - started < timeout:
                ev = self._ev()
                if ev is None:
                    standard = "unplugged"
                    break
                standard = self._evcc.communication_standard(ev)
                if standard != "unknown":
                    break
                await asyncio.sleep(0.2)
            _LOGGER.info("car reports %s after %.1f s", "nothing" if standard == "unknown" else standard,
                         time.monotonic() - started)
        finally:
            self._holding = False
        await self._restore_held_limit()

    async def _restore_held_limit(self) -> None:
        """Write the held limit back, retrying until the wallbox accepts it."""
        while (watts := self._state.held_limit) is not None:
            await self.wait_connected()
            minimum = self.minimum_power()
            if watts > 0 and minimum is not None and watts < minimum.watts - 0.5:
                # Not rejected: the user set it before the car was known. Reported in the status.
                _LOGGER.warning("the %.0f W limit is below the %.0f W the car needs: it will not charge",
                                watts, minimum.watts)
            try:
                await self._lpc.write_consumption_limit(self._require_evse(), LoadLimit(watts, True))
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - network, SPINE: retry
                _LOGGER.debug("writing the held limit failed (%s), retrying", err)
                await asyncio.sleep(2)
                continue
            _LOGGER.info("limit of %.0f W written again", watts)
            if self._state.held_limit == watts:
                self._state.held_limit = None
                self._save_state()
        self._notify()

    async def _lift_limit(self, evse: RemoteEntity) -> None:
        # Elli firmware rejects isLimitActive=false unless the value is 0
        desc = self._lpc._limit_description(evse)
        feature = ClientFeature("LoadControl", self.service.entities[0], evse)
        await feature.write("loadControlLimitListData", {"loadControlLimitData": [
            {"limitId": desc["limitId"], "isLimitActive": False, "value": scaled_number(0)}]},
            [partial_filter()])

    async def _apply_current_limit(self) -> None:
        """First generation: after a plug-in or reconnect the wallbox starts the EV at its
        minimum current until an energy manager writes a limit (ha-elli #3). Write the
        wanted limit, or the maximum (unrestricted)."""
        ev = self._ev()
        if ev is None or self.profile != "opev":
            return
        wanted = self._state.current_limit
        try:
            self._opev.load_control_limits(ev)
            high = self._known_max(ev)
        except DataNotAvailable:
            return  # not all read yet: the next data event tries again
        if wanted is None and high is None:
            return  # the maximum is not known (yet): leave the wallbox alone (ha-elli #4)
        self._reapply = False
        try:
            await self._opev.write_load_control_limits(
                ev, [PhaseLimit(p, wanted if wanted is not None else h) for p, h in zip("abc", high)])
        except Exception as err:  # noqa: BLE001 - retried on the next plug-in
            _LOGGER.warning("could not set the charging current after plug-in: %s", err)

    def _known_max(self, ev) -> list[float] | None:
        """The per phase maximum current, or None while the wallbox has not said it.

        "Unrestricted" is written as an active limit at this maximum, so it must never be
        guessed: the 1st gen Elli sends empty permitted values right after plug-in, and
        writing those as 0 A stopped charging (ha-elli #4).
        """
        try:
            _low, high, _default = self._opev.current_limits(ev)
        except DataNotAvailable:
            return None
        if len(high) != 3 or min(high) < 6:  # below the IEC 61851 minimum: not a real maximum
            return None
        return high

    def _notify(self) -> None:
        status = self.status()
        if status == self._last_status:
            return
        self._last_status = status
        for listener in list(self._listeners):
            try:
                listener(status)
            except Exception:
                _LOGGER.exception("status listener failed")

    def status(self) -> ElliStatus:
        evse, ev = self._evse(), self._ev()
        if evse is None:
            return ElliStatus(connected=False)
        values: dict[str, Any] = {"connected": True, "profile": self.profile}

        def get(fn, *args):
            try:
                return fn(*args)
            except (DataNotAvailable, KeyError, IndexError, TypeError, ValueError):
                return None

        if (m := get(self._evsecc.manufacturer_data, evse)) is not None:
            values.update(brand=m.get("brandName") or m.get("vendorName"), model=m.get("deviceName"),
                          serial=m.get("serialNumber"), software=m.get("softwareRevision") or None)
        if (s := get(self._evsecc.operating_state, evse)) is not None:
            values.update(operating_state=s[0], error_code=s[1] or None)
        if (v := get(self._mpc.power, evse)) is not None:
            values["power"] = v
        if v := get(self._mpc.current_per_phase, evse):
            values["currents"] = tuple(v)
        if v := get(self._mpc.voltage_per_phase, evse):
            values["voltages"] = tuple(v)
        if (v := get(self._mpc.energy_consumed, evse)) is not None:
            values.update(energy=v, energy_scope="total")
        if (lim := get(self._lpc.consumption_limit, evse)) is not None:
            values.update(power_limit=lim.value, power_limit_active=lim.is_active)
            if lim.is_active and self._state.limit_until:
                values["power_limit_until"] = self._state.limit_until
        if (v := get(self._lpc.failsafe_consumption_limit, evse)) is not None:
            values["failsafe_power"] = v
        if (v := get(self._lpc.failsafe_duration_minimum, evse)) is not None:
            values["failsafe_duration"] = v
        if (v := get(self._lpc.consumption_nominal_max, evse)) is not None:
            values["nominal_max_power"] = v
        if (rng := get(self._power_range, evse)) is not None:
            values.update(min_power=rng[0], max_power=rng[1])
        if (rng := get(self._current_range, evse)) is not None:
            values.update(min_current=rng[0], max_current=rng[1])
        diagnosis = evse.feature("DeviceDiagnosis", Role.SERVER)
        # The first generation serves the heartbeat function but never fills it: unknown.
        values["heartbeat_ok"] = self._lpc.is_heartbeat_within(evse) if diagnosis is not None \
            and (diagnosis.data.get("deviceDiagnosisHeartbeatData") or {}) else None

        if ev is not None:
            values["vehicle_connected"] = True
            values["charge_state"] = self._evcc.charge_state(ev)
            if (v := get(self._evcem.current_per_phase, ev)) and "currents" not in values:
                values["currents"] = tuple(v)
            if (v := get(self._evcem.power_per_phase, ev)) and "power" not in values:
                values["power"] = sum(v)
            if (v := get(self._evcem.energy_charged, ev)) is not None and "energy" not in values:
                values.update(energy=v, energy_scope="session")
            values.update(self._cevc_values(ev, get))
            if (minimum := get(self.minimum_power)) is not None:
                values["effective_min_power"] = minimum.watts
                if values.get("power_limit_active") and values.get("power_limit") is not None:
                    values["power_limit_below_minimum"] = 0 < values["power_limit"] < minimum.watts - 0.5
            lims = get(self._opev.load_control_limits, ev)
            rng = get(self._opev.current_limits, ev)
            if lims is not None:
                values["current_limits"] = tuple(lim.value for lim in lims)
            if rng is not None and "min_current" not in values:
                values.update(min_current=min(rng[0]), max_current=max(rng[1]))
            if lims and rng is not None and "power_limit" not in values:
                # First generation: the per phase current limit as power. An active limit at
                # the maximum restricts nothing (that is how "unrestricted" is written).
                amps = min(lim.value for lim in lims)
                values["power_limit"] = amps * NOMINAL_VOLTAGE * len(lims)
                values["power_limit_active"] = any(
                    lim.is_active and lim.value < high - 0.05 for lim, high in zip(lims, rng[1]))
        elif self.profile == "opev" or self._ev_seen:
            values.update(vehicle_connected=False, charge_state="unplugged")
        if self.hold_limits_after_plug_in and self.profile == "lpc":
            values["limit_held"] = self._holding
        if values.get("vehicle_connected") is False:
            values["charging"] = False
        elif values.get("currents") is not None:
            values["charging"] = max(values["currents"]) >= 1.0
        elif values.get("vehicle_connected"):
            values["charging"] = False  # no current reported (yet)
        if "power" not in values and values.get("currents"):
            # The first generation reports currents but no power (evcc computes it the same way).
            voltages = values.get("voltages") or ()
            values["power"] = round(sum(
                amps * (voltages[i] if i < len(voltages) and voltages[i] else NOMINAL_VOLTAGE)
                for i, amps in enumerate(values["currents"])), 1)
        return ElliStatus(**values)

    def _cevc_values(self, ev: RemoteEntity, get) -> dict[str, Any]:
        values: dict[str, Any] = {}
        standard = self._evcc.communication_standard(ev)
        if standard != "unknown":
            values["communication_standard"] = standard
        if (mode := get(configuration_value, self.service.entities[0], ev, "d:_i:3210_pvMode", "string")):
            values["pv_mode"] = mode
        if (demand := get(self._cevc.energy_demand, ev)) is not None:
            values.update(energy_demand_min=demand.min, energy_demand_optimal=demand.optimal,
                          energy_demand_max=demand.max, energy_demand_baseline=self._baseline)
        if (strategy := self._cevc.charge_strategy(ev)) != "unknown":
            values["charge_strategy"] = str(strategy)
        if (plan := get(self._cevc.charge_plan, ev)) is not None:
            values["charge_plan"] = tuple(
                PlanSlot(s.start.timestamp(), s.end.timestamp() if s.end else None, s.value) for s in plan)
        if ev.feature("TimeSeries", Role.SERVER) is not None:
            values["plan_requested"] = self._cevc.power_limits_update_required(ev)
        if ev.feature("IncentiveTable", Role.SERVER) is not None:
            values["incentives_requested"] = self._cevc.incentives_update_required(ev)
        return values

    def cevc_details(self) -> dict[str, Any] | None:
        """Coordinated EV charging as the car reports it, parsed and raw (diagnostics)."""
        ev = self._ev()
        if ev is None:
            return None

        def get(fn):
            try:
                return fn(ev)
            except (DataNotAvailable, KeyError, IndexError, TypeError, ValueError):
                return None

        def plain(value: Any) -> Any:
            if isinstance(value, list):
                return [plain(v) for v in value]
            if hasattr(value, "__dataclass_fields__"):
                return {k: plain(getattr(value, k)) for k in value.__dataclass_fields__}
            return value.isoformat() if hasattr(value, "isoformat") else value

        received = self._cevc.time_series_received(ev)
        return {
            "energy_demand": plain(get(self._cevc.energy_demand)),
            "charge_strategy": str(self._cevc.charge_strategy(ev)),
            "time_slot_constraints": plain(get(self._cevc.time_slot_constraints)),
            "charge_plan_constraints": plain(get(self._cevc.charge_plan_constraints)),
            "charge_plan": plain(get(self._cevc.charge_plan)),
            "incentive_constraints": plain(get(self._cevc.incentive_constraints)),
            "power_limits_update_required": self._cevc.power_limits_update_required(ev),
            "incentives_update_required": self._cevc.incentives_update_required(ev),
            "time_series_received": received.isoformat() if received else None,
            "demand_baseline": plain(self._baseline),
            "raw": self._cevc.raw_data(ev),
        }

    def _parameters(self, evse: RemoteEntity) -> tuple[ClientFeature, list[dict], list[dict]]:
        f = ClientFeature("ElectricalConnection", self.service.entities[0], evse)
        params = f.items("electricalConnectionParameterDescriptionListData",
                         "electricalConnectionParameterDescriptionData")
        sets = f.items("electricalConnectionPermittedValueSetListData", "electricalConnectionPermittedValueSetData")
        return f, params, sets

    def _range(self, sets: list[dict], parameter_id: Any) -> tuple[float, float] | None:
        for item in sets:
            if item.get("parameterId") != parameter_id:
                continue
            for value_set in item.get("permittedValueSet") or []:
                for rng in value_set.get("range") or []:
                    low, high = scaled_value(rng.get("min")), scaled_value(rng.get("max"))
                    if low is not None and high is not None:
                        return low, high
        return None

    def _power_range(self, evse: RemoteEntity) -> tuple[float, float] | None:
        _f, params, sets = self._parameters(evse)
        for p in params:
            if p.get("scopeType") in ("acPowerTotal",) and (rng := self._range(sets, p.get("parameterId"))):
                return rng
        return None

    def _current_range(self, evse: RemoteEntity) -> tuple[float, float] | None:
        _f, _params, sets = self._parameters(evse)
        for item in sets:
            rng = self._range(sets, item.get("parameterId"))
            if rng and rng[1] <= 80:  # amps, not watts
                return rng
        return None

    # --- control ------------------------------------------------------------------------------

    async def set_power_limit(self, watts: float, duration: float | None = None) -> None:
        """Limit the charging power (W); 0 pauses charging. With ``duration`` (s) the limit is lifted afterwards.

        Elli firmware ignores limits that carry a duration, so the limit is sent
        without one and lifted by this client when the time is up (also after a
        restart). If this client is gone, the wallbox falls back to its failsafe
        limit after missing heartbeats.
        """
        evse = self._require_evse()
        if self.profile == "opev":
            await self.set_current_limit(watts / NOMINAL_VOLTAGE / max(self._phases(), 1), duration)
            return
        if watts > 0 and (minimum := self.minimum_power()) is not None and watts < minimum.watts - 0.5:
            raise self._below_minimum(watts, minimum)
        await self._write_power_limit(evse, watts, duration)

    async def _write_power_limit(self, evse: RemoteEntity, watts: float, duration: float | None) -> None:
        if self._holding:  # written once the car has reported its communication standard
            self._state.held_limit = watts
            self._schedule_release(duration)
            _LOGGER.info("holding the %.0f W limit until the car reports its communication standard", watts)
            self._notify()
            return
        await self._lpc.write_consumption_limit(evse, LoadLimit(watts, True))
        self._schedule_release(duration)

    def minimum_power(self) -> MinimumPower | None:
        """The lowest non-zero power the plugged-in car charges with, None without a car.

        The car's minimum current per phase decides it (IEC 61851: 6 A, ISO 15118 cars may
        report less), not the wallbox's minimum power, which stays the same either way.
        """
        ev = self._ev()
        if ev is None:
            return None
        try:
            low, _high, _default = self._opev.current_limits(ev)
        except (DataNotAvailable, KeyError, IndexError, TypeError, ValueError):
            return None
        low = [amps for amps in low[:max(self._phases(), 1)] if amps and amps > 0]
        if not low:
            return None
        try:
            voltages = self._mpc.voltage_per_phase(self._require_evse())
        except (DataNotAvailable, ElliError, KeyError, IndexError, TypeError, ValueError):
            voltages = []
        watts = sum(amps * (voltages[i] if i < len(voltages) and voltages[i] else NOMINAL_VOLTAGE)
                    for i, amps in enumerate(low))
        return MinimumPower(round(watts, 1), max(low), len(low))

    def _below_minimum(self, watts: float, minimum: MinimumPower) -> LimitBelowMinimum:
        ev = self._ev()
        standard = self._evcc.communication_standard(ev) if ev is not None else None
        return LimitBelowMinimum(watts, minimum.watts, minimum.current, minimum.phases,
                                 standard if standard != "unknown" else None)

    async def clear_power_limit(self) -> None:
        """Lift the limit (charge with the maximum power)."""
        evse = self._require_evse()
        self._schedule_release(None)
        if self._holding:
            self._state.held_limit = None  # lifted while holding already
            self._save_state()
            self._notify()
            return
        if self.profile == "opev":
            self._state.current_limit = None
            self._save_state()
            ev = self._ev()
            if ev is not None and (high := self._known_max(ev)) is not None:
                # Written as an active limit at the maximum: an inactive limit lets the first
                # generation fall back to its minimum current (ha-elli #3).
                await self._opev.write_load_control_limits(ev, [PhaseLimit(p, h) for p, h in zip("abc", high)])
            elif ev is not None:
                self._reapply = True  # written once the wallbox reports its maximum
            return
        await self._lift_limit(evse)

    async def set_current_limit(self, amps: float, duration: float | None = None) -> None:
        """Limit the charging current per phase (A).

        First generation: per phase current limits (OPEV). Without a vehicle the limit is
        remembered and written on the next plug-in.
        Elli Charger 2: converted to a power limit (A x 230 V x phases).
        """
        if self.profile == "opev":
            ev = self._ev()
            if ev is not None and amps > 0 and (minimum := self.minimum_power()) is not None \
                    and amps < minimum.current - 0.01:
                raise self._below_minimum(amps * NOMINAL_VOLTAGE * minimum.phases, minimum)
            self._state.current_limit = amps
            self._save_state()  # applied again on every plug-in
            if ev is None:
                self._schedule_release(duration)
                return  # written when a vehicle is plugged in
            await self._opev.write_load_control_limits(ev, [PhaseLimit(p, amps) for p in "abc"])
            self._schedule_release(duration)
            return
        evse = self._require_evse()
        watts = amps * NOMINAL_VOLTAGE * self._phases()
        if amps > 0 and (minimum := self.minimum_power()) is not None and amps < minimum.current - 0.01:
            raise self._below_minimum(watts, minimum)
        await self._write_power_limit(evse, watts, duration)

    async def test_pause(self, method: PauseMethod | str, pause: float = 120.0, *,
                         resume_timeout: float = 180.0, settle: float = 20.0) -> PauseTestResult:
        """Hold the charging car once with ``method`` for ``pause`` seconds, let it go on and
        report how it took it (Elli Charger 2, ISO 15118).

        This writes to the wallbox. It is an experiment: a car that does not take the pause
        may have to be plugged in again. See :mod:`ellieebus.pause_test`.
        """
        method = PauseMethod(method)
        if not 0 < pause <= MAX_PAUSE:
            raise ValueError(f"the pause must be between 0 and {MAX_PAUSE:.0f} s")
        self._require_evse()
        if self._pause_test_running:
            raise ElliError("a pause test is already running")
        status = self.status()
        if self.profile != "lpc" or not status.vehicle_connected:
            raise ElliError("no car plugged in to an Elli Charger 2")
        if not (status.communication_standard or "").startswith("iso15118"):
            raise ElliError(f"the car communicates with {status.communication_standard or 'an unknown standard'}, "
                            "not ISO 15118: plug it in again")
        if (status.power or 0) < CHARGING_POWER:
            raise ElliError("the car is not charging: start charging first")
        self._pause_test_running = True
        try:
            return await PauseTest(self, method, pause=pause, resume_timeout=resume_timeout, settle=settle).run()
        finally:
            self._pause_test_running = False

    async def set_failsafe(self, watts: float | None = None, duration: float | None = None) -> None:
        """Set the failsafe power limit (W) and/or its minimum duration (s, 2 to 24 h)."""
        evse = self._require_evse()
        if self.profile == "opev":
            raise ElliError("first-generation wallboxes have no failsafe limit")
        if watts is not None:
            await self._lpc.write_failsafe_consumption_limit(evse, watts)
        if duration is not None:
            await self._lpc.write_failsafe_duration_minimum(evse, duration)

    def _phases(self) -> int:
        evse = self._evse()
        if evse is None:
            return 3
        try:
            f = ClientFeature("ElectricalConnection", self.service.entities[0], evse)
        except DataNotAvailable:
            return 3
        for item in f.items("electricalConnectionDescriptionListData", "electricalConnectionDescriptionData"):
            if item.get("acConnectedPhases"):
                return int(item["acConnectedPhases"])
        return 3

    # --- limit release ----------------------------------------------------------------------

    def _schedule_release(self, duration: float | None) -> None:
        if self._release is not None:
            self._release.cancel()
            self._release = None
        self._state.limit_until = time.time() + duration if duration else None
        self._save_state()
        if duration:
            self._release = asyncio.create_task(self._release_later(self._state.limit_until))

    async def _release_later(self, until: float) -> None:
        await asyncio.sleep(max(until - time.time(), 0))
        while True:
            await self.wait_connected()
            try:
                await self.clear_power_limit()
                return
            except (TimeoutError, ElliError, DataNotAvailable, ShipError) as err:
                _LOGGER.debug("lifting the limit failed (%s), retrying", err)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("lifting the limit failed: %s", err)
            await asyncio.sleep(2)

    def _resume_release(self) -> None:
        """After a restart: lift a limit whose time is up, or keep waiting for it."""
        until = self._state.limit_until
        if until and (self._release is None or self._release.done()):
            self._release = asyncio.create_task(self._release_later(until))

    def _load_state(self) -> _State:
        path = self.state_dir / "state.json"
        try:
            data = json.loads(path.read_text())
            return _State(limit_until=data.get("limit_until"), current_limit=data.get("current_limit"),
                          held_limit=data.get("held_limit"))
        except (OSError, ValueError):
            return _State()

    def _save_state(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._write_state()
        else:  # not on the event loop (Home Assistant flags blocking file access)
            save = loop.run_in_executor(None, self._write_state)
            self._saves.add(save)
            save.add_done_callback(self._saves.discard)

    def _write_state(self) -> None:
        # Always the current state, and never a half written file: saves may overlap.
        with contextlib.suppress(OSError), self._state_lock:
            text = json.dumps({"limit_until": self._state.limit_until, "current_limit": self._state.current_limit,
                               "held_limit": self._state.held_limit})
            self.state_dir.mkdir(parents=True, exist_ok=True)
            part = self.state_dir / "state.json.part"
            part.write_text(text)
            part.replace(self.state_dir / "state.json")
