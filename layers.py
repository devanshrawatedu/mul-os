"""Independent measurement layers for MUL-OS.

``L_i = f(x, y, t)`` — every layer reads the base edge attributes and the
current context, returning a measured cost. Layers never mutate the graph:
toggling peak hour, monsoon, or a live-feed correction only changes the
measurements applied during a query.

The router consumes the four-dimensional vector

    [effective_time_min, fare_inr, discomfort, risk]

where
    discomfort = crowding exposure + safety disutility
    risk       = road-surface/weather risk + schedule-variance risk
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Any, Literal

TimeRegime = Literal["peak_morning", "afternoon", "late_night"]
WeatherRegime = Literal["normal", "monsoon"]

TIME_REGIMES: tuple[TimeRegime, ...] = ("peak_morning", "afternoon", "late_night")
WEATHER_REGIMES: tuple[WeatherRegime, ...] = ("normal", "monsoon")

MODE_LABELS = {
    "metro": "DMRC metro",
    "bus": "DTC bus",
    "ondc_auto": "ONDC auto",
    "walk": "Walk",
}

_SURFACE_BASE_RISK = {"pakka": 0.35, "semi_pakka": 2.2, "kaccha": 5.2}

# Time multipliers per regime, keyed by mode.
_TIME_MULT: dict[TimeRegime, dict[str, float]] = {
    "peak_morning": {"metro": 1.06, "bus": 1.55, "ondc_auto": 1.62, "walk": 1.0},
    "afternoon": {"metro": 1.0, "bus": 1.0, "ondc_auto": 1.0, "walk": 1.0},
    "late_night": {"metro": 1.04, "bus": 1.30, "ondc_auto": 1.15, "walk": 1.10},
}

# Boarding wait is half the effective headway. Sparse late-night service hurts.
_HEADWAY_MULT: dict[TimeRegime, dict[str, float]] = {
    "peak_morning": {"metro": 0.90, "bus": 0.85, "ondc_auto": 0.90, "walk": 0.0},
    "afternoon": {"metro": 1.0, "bus": 1.0, "ondc_auto": 1.0, "walk": 0.0},
    "late_night": {"metro": 1.80, "bus": 2.30, "ondc_auto": 1.40, "walk": 0.0},
}

_CROWDING_MULT: dict[TimeRegime, dict[str, float]] = {
    "peak_morning": {"metro": 1.35, "bus": 1.25, "ondc_auto": 1.05, "walk": 0.80},
    "afternoon": {"metro": 1.0, "bus": 1.0, "ondc_auto": 1.0, "walk": 1.0},
    "late_night": {"metro": 0.55, "bus": 0.50, "ondc_auto": 0.70, "walk": 0.90},
}

# Safety deviation from the base measurement (positive is safer).
_SAFETY_DELTA: dict[TimeRegime, dict[str, float]] = {
    "peak_morning": {"metro": 0.0, "bus": 0.0, "ondc_auto": 0.0, "walk": -0.02},
    "afternoon": {"metro": 0.0, "bus": 0.0, "ondc_auto": 0.0, "walk": 0.0},
    "late_night": {"metro": 0.02, "bus": -0.08, "ondc_auto": -0.15, "walk": -0.30},
}

_MODE_DISCOMFORT = {"metro": 0.5, "bus": 1.5, "ondc_auto": 1.0, "walk": 0.8}


@dataclass(frozen=True)
class Context:
    """Preference-independent query context (time + weather + live feeds)."""

    time_regime: TimeRegime = "peak_morning"
    weather_regime: WeatherRegime = "normal"
    bus_wait_factor: float = 1.0
    bus_variance_factor: float = 1.0
    realtime_source: str = "simulated"

    def normalised(self) -> "Context":
        time_regime: TimeRegime = self.time_regime if self.time_regime in TIME_REGIMES else "peak_morning"
        weather: WeatherRegime = self.weather_regime if self.weather_regime in WEATHER_REGIMES else "normal"
        return Context(
            time_regime=time_regime,
            weather_regime=weather,
            bus_wait_factor=max(0.6, min(1.6, float(self.bus_wait_factor))),
            bus_variance_factor=max(0.6, min(1.8, float(self.bus_variance_factor))),
            realtime_source=self.realtime_source,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class EdgeMeasurement:
    """Measured edge cost + the components needed for explainability."""

    time_min: float
    fare_inr: float
    discomfort: float
    risk: float

    base_time_min: float
    wait_min: float
    delay_risk_min: float
    crowding: float
    safety: float
    crowding_penalty: float
    safety_penalty: float
    surface_risk: float
    variance_min: float
    variance_risk: float
    surface_type: str


def measure_edge(attrs: dict[str, Any], context: Context, distance_km: float | None = None) -> EdgeMeasurement:
    """Apply all active measurement layers to one base edge."""
    ctx = context.normalised()
    mode = str(attrs.get("mode", "walk"))
    surface = str(attrs.get("surface_type", "pakka"))
    base_time = float(attrs.get("time_min", 0.0))
    fare = float(attrs.get("fare_inr", 0.0))
    base_crowding = float(attrs.get("base_crowding", 0.4))
    base_safety = float(attrs.get("base_safety", 0.7))
    base_variance = float(attrs.get("headway_variance_min", 1.0))
    headway = float(attrs.get("headway_min", 4.0))
    underpass = bool(attrs.get("underpass", False))

    # ---- Layer: time of day -------------------------------------------------
    time_mult = _TIME_MULT[ctx.time_regime].get(mode, 1.0)

    # ---- Layer: weather (only exposed surfaces are affected) ----------------
    if ctx.weather_regime == "monsoon":
        if mode != "metro":
            if surface == "semi_pakka":
                time_mult *= 1.32
            elif surface == "kaccha":
                time_mult *= 1.62
            if underpass:
                time_mult *= 1.18
            if mode == "walk":
                time_mult *= 1.12

    # ---- Layer: realtime headway + schedule variance ------------------------
    headway_mult = _HEADWAY_MULT[ctx.time_regime].get(mode, 1.0)
    variance_mult = 1.0
    if mode == "bus":
        headway_mult *= ctx.bus_wait_factor * (1.22 if ctx.weather_regime == "monsoon" else 1.0)
        variance_mult = ctx.bus_variance_factor * (1.25 if ctx.weather_regime == "monsoon" else 1.0)
    elif mode == "ondc_auto":
        headway_mult *= 1.28 if ctx.weather_regime == "monsoon" else 1.0
        variance_mult = 1.3 if ctx.weather_regime == "monsoon" else 1.0
    # DMRC is grade-separated: weather leaves its measurements untouched.
    elif mode == "metro":
        variance_mult = 1.0

    variance_eff = base_variance * variance_mult
    wait_min = 0.0 if mode == "walk" else 0.5 * headway * headway_mult
    delay_risk_min = 0.30 * variance_eff
    effective_time = base_time * time_mult + wait_min + delay_risk_min

    # ---- Layer: crowding ----------------------------------------------------
    crowding = max(0.0, min(1.0, base_crowding * _CROWDING_MULT[ctx.time_regime].get(mode, 1.0)))
    crowding_penalty = 12.0 * crowding + _MODE_DISCOMFORT.get(mode, 0.8)

    # ---- Layer: safety ------------------------------------------------------
    safety = base_safety + _SAFETY_DELTA[ctx.time_regime].get(mode, 0.0)
    if ctx.weather_regime == "monsoon" and mode != "metro":
        safety -= 0.04 if not underpass else 0.06
    safety = max(0.05, min(0.99, safety))
    safety_penalty = 8.0 * (1.0 - safety)
    discomfort = crowding_penalty + safety_penalty

    # ---- Layer: road surface + underpass risk -------------------------------
    if mode == "metro":
        surface_risk = 0.0
    else:
        surface_risk = _SURFACE_BASE_RISK.get(surface, 1.0)
        if ctx.weather_regime == "monsoon":
            if surface == "semi_pakka":
                surface_risk *= 3.0
            elif surface == "kaccha":
                surface_risk *= 3.6
            else:
                surface_risk *= 1.35
            if underpass:
                surface_risk += 3.6
            if mode == "walk":
                surface_risk += 0.4
    variance_risk = 0.9 * variance_eff
    risk = surface_risk + variance_risk

    return EdgeMeasurement(
        time_min=round(effective_time, 4),
        fare_inr=round(fare, 2),
        discomfort=round(discomfort, 4),
        risk=round(risk, 4),
        base_time_min=base_time,
        wait_min=round(wait_min, 3),
        delay_risk_min=round(delay_risk_min, 3),
        crowding=round(crowding, 3),
        safety=round(safety, 3),
        crowding_penalty=round(crowding_penalty, 3),
        safety_penalty=round(safety_penalty, 3),
        surface_risk=round(surface_risk, 3),
        variance_min=round(variance_eff, 3),
        variance_risk=round(variance_risk, 3),
        surface_type=surface,
    )


def vector(measurement: EdgeMeasurement) -> tuple[float, float, float, float]:
    """The four objective dimensions used by the Pareto engine."""
    return (measurement.time_min, measurement.fare_inr, measurement.discomfort, measurement.risk)


def active_modulators(context: Context) -> list[dict[str, str]]:
    """Human-readable summary of the active layers (shown in the UI)."""
    ctx = context.normalised()
    labels = {
        "peak_morning": "Peak morning (08:00–11:00)",
        "afternoon": "Afternoon (12:00–17:00)",
        "late_night": "Late night (22:00–06:00)",
    }
    weather_labels = {"normal": "Clear weather", "monsoon": "Monsoon"}
    mods = [
        {"layer": "time_regime", "label": labels[ctx.time_regime], "effect": "bus/auto time · metro crowding · night safety"},
        {"layer": "weather_regime", "label": weather_labels[ctx.weather_regime], "effect": "surface + underpass penalties; metro unaffected"},
        {"layer": "gtfs_realtime", "label": f"Live feed: {ctx.realtime_source}", "effect": "bus headway & variance correction"},
    ]
    return mods
