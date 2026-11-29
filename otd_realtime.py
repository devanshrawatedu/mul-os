"""Delhi OTD GTFS-Realtime ingestion with graceful degradation.

Resolution order for every refresh:
1. **live** — ``OTD_RT_URL?key=OTD_API_KEY`` with a 5 s timeout.
2. **cache** — the last successful ``data/vehicle_positions.pb`` snapshot.
3. **simulated** — deterministic peak-hour activity so the demo never breaks.

The monitor only counts active vehicles per route and derives an operational
headway / delay-dispersion factor. Those factors modulate the bus measurement
layer; they never change graph topology.
"""

from __future__ import annotations

import logging
import os
import random
import statistics
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
from google.transit import gtfs_realtime_pb2

logger = logging.getLogger("mulos.realtime")

ROOT = Path(__file__).resolve().parent
DATA_DIR = Path("/tmp/data") if os.environ.get("VERCEL") else ROOT / "data"
CACHE_PB = DATA_DIR / "vehicle_positions.pb"
CACHE_META = DATA_DIR / "vehicle_positions.meta.json"
IST = timezone(timedelta(hours=5, minutes=30))

DEFAULT_RT_URL = "https://otd.delhi.gov.in/api/realtime/VehiclePositions.pb"
DEMO_ROUTES = [
    "DTC 114",
    "DTC 120",
    "DTC 234",
    "DTC 405",
    "DTC 493",
    "DTC 522",
    "DTC 764",
    "DTC 783",
    "DTC 347",
    "DTC 463",
    "DTC 511",
    "DTC 47A",
]


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _age_seconds(iso_timestamp: str | None) -> float:
    if not iso_timestamp:
        return 1e9
    try:
        stamp = datetime.fromisoformat(iso_timestamp)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return max(0.0, (_utc_now() - stamp).total_seconds())
    except ValueError:
        return 1e9


def _derive_operational_factors(route_counts: dict[str, int]) -> dict[str, float]:
    """Turn per-route active counts into conservative bus-layer factors."""
    counts = [count for count in route_counts.values() if count > 0]
    if not counts:
        return {
            "estimated_headway_min": 8.0,
            "delay_variance_min": 4.0,
            "bus_wait_factor": 1.1,
            "bus_variance_factor": 1.2,
        }
    mean = statistics.fmean(counts)
    median = statistics.median(counts)
    stdev = statistics.pstdev(counts) if len(counts) > 1 else 0.0
    cv = stdev / mean if mean else 1.0

    # More vehicles per active route ⇒ shorter waits. Dispersion ⇒ uncertainty.
    headway = _clamp(24.0 / max(mean, 1.0), 2.5, 18.0)
    return {
        "estimated_headway_min": round(headway, 1),
        "delay_variance_min": round(_clamp(1.4 + 3.2 * cv, 1.5, 6.5), 1),
        "bus_wait_factor": round(_clamp(1.22 - 0.042 * mean, 0.82, 1.20), 3),
        "bus_variance_factor": round(_clamp(0.78 + 0.38 * cv, 0.85, 1.45), 3),
        "median_vehicles_per_route": round(median, 1),
    }


def _parse_feed(payload: bytes) -> dict[str, Any]:
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.ParseFromString(payload)
    route_counts: dict[str, int] = {}
    for entity in feed.entity:
        if not entity.HasField("vehicle"):
            continue
        route_id = (entity.vehicle.trip.route_id or "").strip() or "unassigned"
        route_counts[route_id] = route_counts.get(route_id, 0) + 1
    if not route_counts:
        raise ValueError("Feed parsed but contained no vehicle positions")
    return {
        "route_counts": route_counts,
        "feed_timestamp": int(feed.header.timestamp or 0),
    }


def _top_routes(route_counts: dict[str, int], limit: int = 10) -> list[dict[str, Any]]:
    ordered = sorted(route_counts.items(), key=lambda item: (-item[1], item[0]))[:limit]
    return [{"route_id": route_id, "active_vehicles": count} for route_id, count in ordered]


@dataclass
class _Attempt:
    at: float
    ok: bool
    detail: str = ""


class RealtimeMonitor:
    """Thread-safe live/cached/simulated GTFS-RT monitor."""

    def __init__(
        self,
        url: str | None = None,
        api_key: str | None = None,
        refresh_seconds: float | None = None,
        timeout_seconds: float = 5.0,
    ) -> None:
        self.url = url or os.getenv("OTD_RT_URL", DEFAULT_RT_URL)
        self.api_key = api_key if api_key is not None else os.getenv("OTD_API_KEY", "")
        self.refresh_seconds = refresh_seconds or _env_float("OTD_REFRESH_SECONDS", 75.0)
        self.timeout_seconds = timeout_seconds
        self.enabled = os.getenv("MULOS_REALTIME", "1") != "0"
        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._last_attempt: _Attempt | None = None
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self._snapshot: dict[str, Any] = self._load_initial_snapshot()

    # ------------------------------------------------------------------ #
    # Snapshot construction
    # ------------------------------------------------------------------ #
    def _load_initial_snapshot(self) -> dict[str, Any]:
        cached = self._read_cache()
        if cached is not None:
            age = _age_seconds(cached.get("fetched_at"))
            if age < 86_400:
                cached["age_seconds"] = round(age, 1)
                cached["source"] = "cache"
                cached["note"] = "Last cached OTD snapshot; live refresh pending."
                return cached
        return self._simulate("Boot-time deterministic simulation; live refresh pending.")

    def _read_cache(self) -> dict[str, Any] | None:
        try:
            if not CACHE_PB.exists():
                return None
            payload = CACHE_PB.read_bytes()
            parsed = _parse_feed(payload)
            stat = CACHE_PB.stat()
            factors = _derive_operational_factors(parsed["route_counts"])
            return {
                "ok": True,
                "source": "cache",
                "fetched_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
                "vehicle_count": sum(parsed["route_counts"].values()),
                "active_routes": len(parsed["route_counts"]),
                "top_routes": _top_routes(parsed["route_counts"]),
                **factors,
            }
        except Exception as exc:  # corrupt cache must not crash the app
            logger.warning("Unreadable realtime cache: %s", exc)
            return None

    def _write_cache(self, payload: bytes) -> None:
        try:
            tmp = CACHE_PB.with_name(CACHE_PB.name + ".part")
            tmp.write_bytes(payload)
            tmp.replace(CACHE_PB)
        except OSError as exc:
            logger.warning("Could not persist realtime cache: %s", exc)

    def _simulate(self, note: str = "") -> dict[str, Any]:
        now = datetime.now(IST)
        hour = now.hour
        if 7 <= hour < 11 or 17 <= hour < 21:
            regime, base = "peak", 4_350
        elif hour >= 23 or hour < 5:
            regime, base = "late_night", 720
        else:
            regime, base = "afternoon", 2_600

        rng = random.Random(f"{now.date().isoformat()}-{hour}-{regime}")
        counts: dict[str, int] = {}
        remaining = base
        for route in DEMO_ROUTES:
            count = min(remaining, rng.randint(6, 30))
            counts[route] = max(1, count)
            remaining -= counts[route]
        # Fill the long tail of routes with small fleets so the aggregate
        # vehicle count and per-route median stay in the range of the real feed.
        hidden_index = 0
        while remaining > 0:
            hidden_index += 1
            count = min(remaining, rng.randint(1, 8))
            counts[f"sim-{hidden_index:04d}"] = count
            remaining -= count
        factors = _derive_operational_factors(counts)
        if regime == "peak":
            factors["bus_wait_factor"] = round(min(1.25, factors["bus_wait_factor"] + 0.06), 3)
            factors["bus_variance_factor"] = round(min(1.5, factors["bus_variance_factor"] + 0.08), 3)
        elif regime == "late_night":
            factors["bus_wait_factor"] = round(min(1.55, factors["bus_wait_factor"] + 0.18), 3)
            factors["bus_variance_factor"] = round(min(1.6, factors["bus_variance_factor"] + 0.15), 3)
        return {
            "ok": True,
            "source": "simulated",
            "simulation_regime": regime,
            "fetched_at": _utc_now().isoformat(),
            "vehicle_count": sum(counts.values()),
            "active_routes": len(counts),
            "top_routes": _top_routes(counts),
            **factors,
            "note": note or f"Deterministic {regime} simulation; OTD feed unavailable.",
        }

    def _live_snapshot(self) -> dict[str, Any]:
        if not self.enabled:
            raise RuntimeError("Live feed disabled via MULOS_REALTIME=0")
        if not self.api_key:
            raise RuntimeError("OTD_API_KEY is not configured")
        started = time.perf_counter()
        response = requests.get(
            self.url,
            params={"key": self.api_key},
            timeout=self.timeout_seconds,
            headers={"User-Agent": "MUL-OS/0.2 (research MVP)"},
        )
        response.raise_for_status()
        latency_ms = (time.perf_counter() - started) * 1000
        payload = response.content
        parsed = _parse_feed(payload)
        self._write_cache(payload)
        factors = _derive_operational_factors(parsed["route_counts"])
        snapshot = {
            "ok": True,
            "source": "live",
            "fetched_at": _utc_now().isoformat(),
            "latency_ms": round(latency_ms, 1),
            "vehicle_count": sum(parsed["route_counts"].values()),
            "active_routes": len(parsed["route_counts"]),
            "top_routes": _top_routes(parsed["route_counts"]),
            **factors,
            "note": "Live OTD GTFS-Realtime vehicle positions.",
        }
        self._update_cache_meta(snapshot)
        return snapshot

    def _update_cache_meta(self, snapshot: dict[str, Any]) -> None:
        try:
            import json

            CACHE_META.write_text(json.dumps(snapshot, indent=2), encoding="utf-8")
        except OSError:
            pass

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #
    def refresh(self, force: bool = False) -> dict[str, Any]:
        with self._refresh_lock:
            last = self._last_attempt
            if (
                not force
                and last is not None
                and last.ok
                and (time.monotonic() - last.at) < self.refresh_seconds
            ):
                return self.snapshot()
            try:
                snapshot = self._live_snapshot()
                attempt = _Attempt(time.monotonic(), True)
            except Exception as exc:
                detail = f"{type(exc).__name__}: {exc}"
                logger.info("Live OTD refresh failed — falling back: %s", detail)
                cached = self._read_cache()
                if cached is not None and _age_seconds(cached.get("fetched_at")) < 86_400:
                    cached["source"] = "cache"
                    cached["note"] = f"OTD unreachable ({detail[:90]}); using cached .pb snapshot."
                    cached["age_seconds"] = round(_age_seconds(cached.get("fetched_at")), 1)
                    snapshot = cached
                else:
                    snapshot = self._simulate(
                        f"OTD unreachable ({detail[:90]}); deterministic simulation active."
                    )
                attempt = _Attempt(time.monotonic(), False, detail)
            with self._lock:
                self._snapshot = snapshot
                self._last_attempt = attempt
                return self._copy(snapshot)

    def refresh_async(self) -> None:
        """Warm the feed without blocking startup or route requests."""
        if not self.enabled:
            return
        threading.Thread(target=self.refresh, kwargs={"force": True}, name="otd-refresh", daemon=True).start()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            snap = self._copy(self._snapshot)
        snap["age_seconds"] = round(_age_seconds(snap.get("fetched_at")), 1)
        return snap

    @staticmethod
    def _copy(snapshot: dict[str, Any]) -> dict[str, Any]:
        copied = dict(snapshot)
        copied["top_routes"] = [dict(item) for item in snapshot.get("top_routes", [])]
        return copied

    def context_factors(self) -> dict[str, float]:
        snap = self.snapshot()
        return {
            "bus_wait_factor": float(snap.get("bus_wait_factor", 1.0)),
            "bus_variance_factor": float(snap.get("bus_variance_factor", 1.0)),
            "bus_variance_min": float(snap.get("bus_variance_min", 0.0)),
        }

    def status(self, force: bool = False) -> dict[str, Any]:
        snap = self.refresh(force=force)
        snap["refresh_seconds"] = self.refresh_seconds
        snap["api_configured"] = bool(self.api_key)
        snap["endpoint"] = self.url
        snap["live_enabled"] = self.enabled
        if self._last_attempt and not self._last_attempt.ok:
            snap["last_error"] = self._last_attempt.detail[:180]
        return snap
