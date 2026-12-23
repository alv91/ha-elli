"""Try out how a car takes a pause that does not come from the wallbox's power limit.

A 0 W power limit (LPC) or 0 A over Modbus ends the ISO 15118 session of some cars: they
report a missing power supply, fall back to IEC 61851 and need to be plugged in again. The
Elli Charger 2 offers other ways to hold the car. Which of them the car takes as a normal
pause can only be found out with the car, so this runs one of them once and reports what
happened. What was changed is put back in any case.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from ..pyeebus.ship import ShipError
from ..pyeebus.spine import SpineError
from ..pyeebus.spine.device import partial_filter
from ..pyeebus.spine.model import scaled_number
from ..pyeebus.usecases import ClientFeature, DataNotAvailable, DurationSlotValue

if TYPE_CHECKING:
    from .client import ElliEebus, ElliStatus

_LOGGER = logging.getLogger(__name__)

CHARGING_POWER = 500.0  # W, above it the car charges
PAUSED_POWER = 100.0  # W, below it the car is paused
PLAN_SAFETY = 600.0  # s the 0 W slot of a plan outlasts the pause; then the plan itself frees the car
PLAN_END = 86400.0  # s, how long the plan goes on with full power
MAX_PAUSE = 600.0  # s


class PauseMethod(StrEnum):
    """How to hold the car."""

    EV_CURRENT = "ev_current"  # 0 A per phase for the car, overload protection (OPEV)
    PV_CURRENT = "pv_current"  # 0 A per phase for the car, self-consumption (OSCEV)
    PV_POWER = "pv_power"  # 0 W for the car, self-consumption (Elli Charger 2)
    PLAN = "plan"  # a power limit curve for the car's charge plan (CEVC)


class PauseOutcome(StrEnum):
    WORKS = "works"  # paused, kept ISO 15118 and charged again by itself
    IGNORED = "ignored"  # accepted by the wallbox, but the car went on charging
    REJECTED = "rejected"  # the wallbox did not take it
    FELL_BACK = "fell_back"  # the car lost ISO 15118 or reported an error
    NOT_RESUMED = "not_resumed"  # paused, but did not charge again
    INTERRUPTED = "interrupted"  # unplugged or disconnected meanwhile


@dataclass(frozen=True)
class PauseTestResult:
    method: PauseMethod
    outcome: PauseOutcome
    detail: str
    restored: bool  # everything that was written is put back
    paused_after: float | None = None  # s from the write to 0 W
    resumed_after: float | None = None  # s from putting it back to charging
    timeline: tuple[dict[str, Any], ...] = field(default=())

    def as_dict(self) -> dict[str, Any]:
        return {"method": str(self.method), "outcome": str(self.outcome), "detail": self.detail,
                "restored": self.restored, "paused_after": self.paused_after,
                "resumed_after": self.resumed_after, "timeline": list(self.timeline)}


class _Interrupted(Exception):
    def __init__(self, outcome: PauseOutcome, detail: str) -> None:
        super().__init__(detail)
        self.outcome = outcome


class PauseTest:
    """One run of one method."""

    poll = 0.5  # s
    restore_timeout = 60.0  # s to put everything back, also across a reconnect

    def __init__(self, elli: ElliEebus, method: PauseMethod, *, pause: float, resume_timeout: float,
                 settle: float) -> None:
        self.elli, self.method = elli, PauseMethod(method)
        self.pause, self.resume_timeout, self.settle = pause, resume_timeout, settle
        self.standard: str | None = None
        self._before: list[dict[str, Any]] = []
        self._started = time.monotonic()
        self._timeline: list[dict[str, Any]] = []
        self._last: tuple | None = None

    # --- what is written --------------------------------------------------------------------

    def _limits(self) -> tuple[ClientFeature, list[dict[str, Any]]]:
        """The car's limits of this method, as the wallbox reports them now."""
        ev = self.elli._ev()
        if ev is None:
            raise DataNotAvailable("no car")
        wanted = {PauseMethod.EV_CURRENT: ("obligation", "overloadProtection", "A"),
                  PauseMethod.PV_CURRENT: ("recommendation", "selfConsumption", "A"),
                  PauseMethod.PV_POWER: ("recommendation", "selfConsumption", "W")}[self.method]
        f = ClientFeature("LoadControl", self.elli.service.entities[0], ev)
        ids = {d.get("limitId") for d in f.items("loadControlLimitDescriptionListData",
                                                 "loadControlLimitDescriptionData")
               if (d.get("limitCategory"), d.get("scopeType"), d.get("unit")) == wanted
               and d.get("limitType") == "maxValueLimit"}
        items = [i for i in f.items("loadControlLimitListData", "loadControlLimitData")
                 if i.get("limitId") in ids and i.get("isLimitChangeable") is not False]
        if not items:
            raise DataNotAvailable("the wallbox offers no such limit for this car")
        return f, items

    async def _write_limits(self, items: list[dict[str, Any]]) -> None:
        f, _current = self._limits()
        await f.write("loadControlLimitListData", {"loadControlLimitData": items}, [partial_filter()])

    async def _write_plan(self, slots: list[tuple[float, float]]) -> None:
        ev = self.elli._ev()
        limits = self.elli._cevc.time_slot_constraints(ev)
        fitted = []
        for duration, watts in slots:
            step = limits.slot_duration_step_size or 1
            duration = -(-duration // step) * step
            duration = max(duration, limits.min_slot_duration)
            fitted.append(DurationSlotValue(min(duration, limits.max_slot_duration or duration), watts))
        await self.elli._cevc.write_power_limits(ev, fitted)

    def _full_power(self) -> float:
        status = self.elli.status()
        return status.max_power or status.nominal_max_power or 11000.0

    async def _hold(self) -> None:
        if self.method is PauseMethod.PLAN:
            # A second slot with full power: should we go away, the car is not held for good.
            await self._write_plan([(self.pause + PLAN_SAFETY, 0), (PLAN_END, self._full_power())])
            return
        _f, items = self._limits()
        self._before = [{k: i[k] for k in ("limitId", "isLimitActive", "value") if k in i} for i in items]
        await self._write_limits([{"limitId": i["limitId"], "isLimitActive": True, "value": scaled_number(0)}
                                  for i in items])

    async def _release(self) -> None:
        if self.method is PauseMethod.PLAN:
            await self._write_plan([(PLAN_END, self._full_power())])
            return
        if not self._before:
            return
        try:
            await self._write_limits(self._before)
        except SpineError:
            # The Elli takes "inactive" only with the value 0.
            await self._write_limits([i if i.get("isLimitActive") else {**i, "value": scaled_number(0)}
                                      for i in self._before])

    async def _restore(self) -> bool:
        end = time.monotonic() + self.restore_timeout
        while True:
            try:
                if self.elli._ev() is None and self.elli.connected:
                    return True  # the limits and plans of a car go when it is unplugged
                await self._release()
                return True
            except (SpineError, ShipError, TimeoutError, DataNotAvailable, ValueError) as err:
                _LOGGER.warning("putting back %s failed: %s", self.method, err)
            if time.monotonic() > end:
                return False
            await asyncio.sleep(self.poll)

    # --- what the car does --------------------------------------------------------------------

    def _look(self) -> ElliStatus:
        s = self.elli.status()
        seen = {"charge_state": s.charge_state, "communication_standard": s.communication_standard,
                "power": None if s.power is None else round(s.power, -2), "error_code": s.error_code,
                "power_limit": s.power_limit if s.power_limit_active else None, "connected": s.connected}
        if (key := tuple(seen.values())) != self._last:
            self._last = key
            self._note(**seen)
        return s

    def _note(self, **what: Any) -> None:
        entry = {"t": round(time.monotonic() - self._started, 1), **what}
        self._timeline.append(entry)
        _LOGGER.info("pause test %s: %s", self.method, entry)

    def _check(self, s: ElliStatus) -> None:
        if not s.connected:
            raise _Interrupted(PauseOutcome.INTERRUPTED, "the connection to the wallbox was lost")
        if s.vehicle_connected is False:
            raise _Interrupted(PauseOutcome.INTERRUPTED, "the car was unplugged")
        if s.charge_state == "error":
            raise _Interrupted(PauseOutcome.FELL_BACK, "the car reported an error")
        if s.communication_standard != self.standard:
            raise _Interrupted(PauseOutcome.FELL_BACK, f"the car went from {self.standard} to "
                                                       f"{s.communication_standard or 'no known communication'}")

    async def _watch_pause(self) -> float | None:
        """Hold for the whole pause; when the car stopped, None if it did not."""
        start, paused = time.monotonic(), None
        while (now := time.monotonic()) - start < self.pause:
            s = self._look()
            self._check(s)
            if (s.power or 0) >= PAUSED_POWER:
                paused = None
            elif paused is None:
                paused = now - start
            await asyncio.sleep(self.poll)
        return paused

    async def _watch_resume(self) -> float | None:
        """When the car charged again and kept on for ``settle`` seconds."""
        start, since = time.monotonic(), None
        while (now := time.monotonic()) - start < self.resume_timeout + self.settle:
            s = self._look()
            self._check(s)
            if (s.power or 0) < CHARGING_POWER:
                since = None
                if now - start >= self.resume_timeout:
                    return None
            else:
                since = now if since is None else since
                if now - since >= self.settle:
                    return since - start
            await asyncio.sleep(self.poll)
        return None

    # --- the run ------------------------------------------------------------------------------

    async def run(self) -> PauseTestResult:
        self.standard = self._look().communication_standard
        outcome, detail, restored = PauseOutcome.WORKS, "", True
        paused = resumed = None
        written = False
        try:
            try:
                written = True
                await self._hold()
                self._note(event="held")
                paused = await self._watch_pause()
                if paused is None:
                    outcome, detail = PauseOutcome.IGNORED, "the car went on charging"
            except _Interrupted as err:
                outcome, detail = err.outcome, str(err)
            except (DataNotAvailable, ValueError) as err:
                written = bool(self._before)  # refused by us, nothing was sent
                outcome, detail = PauseOutcome.REJECTED, str(err)
            except (SpineError, ShipError, TimeoutError) as err:
                outcome, detail = PauseOutcome.REJECTED, f"the wallbox did not take it: {err!r}"
        finally:
            if written:
                restored = await self._restore()
                self._note(event="put back" if restored else "could not be put back")
        if outcome is PauseOutcome.WORKS:
            try:
                resumed = await self._watch_resume()
                if resumed is None:
                    outcome, detail = PauseOutcome.NOT_RESUMED, "the car did not charge again"
                else:
                    detail = "the car paused and charged again by itself"
            except _Interrupted as err:
                outcome, detail = err.outcome, f"{err} (after the pause)"
        if not restored:
            detail += "; the change could not be taken back: unplug the car and plug it in again"
        self._look()
        self._note(event=f"result: {outcome}")
        return PauseTestResult(self.method, outcome, detail, restored,
                               None if paused is None else round(paused, 1),
                               None if resumed is None else round(resumed, 1), tuple(self._timeline))
