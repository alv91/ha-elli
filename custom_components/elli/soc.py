"""Estimated state of charge from the car's energy demand (coordinated EV charging).

Over ISO 15118 the car reports how much energy it needs until the battery is full (the
maximum demand). With the usable capacity this gives the state of charge. Cars report the
demand at plug-in and on renegotiation only, so in between the energy charged since the
last report (times the charging efficiency) is taken off the demand.
"""

from __future__ import annotations

from dataclasses import dataclass

from ._vendor.ellieebus import DemandBaseline

SOURCE_DEMAND = "demand"  # straight from the car's last report
SOURCE_INTERPOLATED = "interpolated"  # the last report minus what was charged since


@dataclass(frozen=True)
class SocEstimate:
    soc: float  # %
    source: str
    energy_since_demand: float  # Wh at the battery since the car reported its demand


def estimate_soc(max_demand: float | None, capacity_kwh: float | None, baseline: DemandBaseline | None,
                 session_energy: float | None, efficiency_pct: float) -> SocEstimate | None:
    """The estimated state of charge, None without a demand or a capacity."""
    if max_demand is None or not capacity_kwh or capacity_kwh <= 0 or max_demand < 0:
        return None
    capacity = capacity_kwh * 1000
    charged = 0.0
    if (baseline is not None and baseline.max_demand == max_demand and baseline.session_energy is not None
            and session_energy is not None):
        # A session energy below the baseline means a new session: nothing charged since.
        charged = max(session_energy - baseline.session_energy, 0.0) * max(min(efficiency_pct, 100), 0) / 100
    remaining = max(max_demand - charged, 0.0)
    soc = min(max(100 * (1 - remaining / capacity), 0.0), 100.0)
    return SocEstimate(round(soc, 1), SOURCE_INTERPOLATED if charged >= 1 else SOURCE_DEMAND, round(charged, 1))
