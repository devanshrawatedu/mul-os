"""MUL-OS — Mobility Unification Layer (Delhi NCR MVP).

Stateless FastAPI surface over a layered multimodal graph:

    graph_builder  →  existential base graph
    layers         →  independent time/weather/realtime measurements
    pareto_router  →  Pareto frontier + exam-safe ranking + explainability
    otd_realtime   →  GTFS-Realtime feed with cache/simulation fallback

Run with:  uvicorn main:app --reload
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from graph_builder import build_graph, ensure_gtfs_cache, feed_cache_status
from layers import (
    Context,
    TimeRegime,
    WeatherRegime,
    active_modulators,
)
from otd_realtime import RealtimeMonitor
from pareto_router import NoPathError, RoutingOptions, Weights, route as compute_route

ROOT = Path(__file__).resolve().parent
STATIC_DIR = ROOT / "static"

load_dotenv(ROOT / ".env")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("mulos.api")

GRAPH = build_graph()
MONITOR = RealtimeMonitor()

PRESETS: list[dict[str, str]] = [
    {
        "id": "rohini-iiit",
        "label": "Rohini Sec-18 → IIIT-Delhi (Okhla)",
        "source": "rohini18",
        "target": "iiit_delhi",
        "note": "Cross-city: north-west metro + south-east last mile",
    },
    {
        "id": "kashmere-noida",
        "label": "Kashmere Gate → Noida Sec-18",
        "source": "kashmere_gate",
        "target": "noida18",
        "note": "Blue Line trunk versus DTC / Pink Line alternatives",
    },
    {
        "id": "dwarka-hauzkhas",
        "label": "Dwarka Sec-21 → Hauz Khas",
        "source": "dwarka21",
        "target": "hauz_khas",
        "note": "Airport express, Magenta and Blue Line trade-offs",
    },
    {
        "id": "kalkaji-rajiv",
        "label": "Kalkaji Mandir → Rajiv Chowk",
        "source": "kalkaji_mandir",
        "target": "rajiv_chowk",
        "note": "Violet Line versus surface corridors via Nehru Place",
    },
    {
        "id": "iiit-botanical",
        "label": "IIIT-Delhi → Botanical Garden",
        "source": "iiit_delhi",
        "target": "botanical_garden",
        "note": "Short hop: DTC, ONDC auto, or Magenta + Blue",
    },
]

BENCHMARK_PAIRS = PRESETS  # five deterministic Delhi NCR OD pairs

MODES_META = {
    "metro": {"label": "DMRC metro", "color": "#2f6edb"},
    "bus": {"label": "DTC bus", "color": "#d97706"},
    "ondc_auto": {"label": "ONDC auto", "color": "#7c3aed"},
    "walk": {"label": "Walk", "color": "#64748b"},
}

BALANCED_WEIGHTS = Weights(time=0.30, fare=0.20, comfort=0.30, road=0.20)
EXAM_WEIGHTS = Weights(time=0.25, fare=0.10, comfort=0.35, road=0.30)

_benchmark_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_benchmark_lock = threading.Lock()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if os.getenv("MULOS_DOWNLOAD_GTFS", "1") != "0":
        ensure_gtfs_cache(background=True)
    MONITOR.refresh_async()
    logger.info(
        "MUL-OS ready · graph=%s (%d nodes / %d edges) · realtime=%s",
        GRAPH.graph.get("source"),
        GRAPH.number_of_nodes(),
        GRAPH.number_of_edges(),
        "configured" if MONITOR.api_key else "simulated",
    )
    yield


app = FastAPI(
    title="MUL-OS · Delhi NCR Pareto Routing Engine",
    description="Stateless multimodal mobility intelligence over a layered urban graph.",
    version="0.2.0",
    lifespan=lifespan,
)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


class WeightsIn(BaseModel):
    time: float = Field(default=0.40, ge=0.0, le=1.0)
    fare: float = Field(default=0.15, ge=0.0, le=1.0)
    comfort: float = Field(default=0.25, ge=0.0, le=1.0)
    road: float = Field(default=0.20, ge=0.0, le=1.0)

    def to_weights(self) -> Weights:
        return Weights(time=self.time, fare=self.fare, comfort=self.comfort, road=self.road)


class RouteRequest(BaseModel):
    source: str = Field(min_length=1)
    target: str = Field(min_length=1)
    weights: WeightsIn = Field(default_factory=WeightsIn)
    time_regime: TimeRegime = "peak_morning"
    weather_regime: WeatherRegime = "normal"
    exam_mode: bool = False
    target_arrival_time: str | None = None
    lateness_tolerance: Literal["flexible", "strict_exam"] = "flexible"


def _node_payload(node_id: str) -> dict[str, Any]:
    return dict(GRAPH.nodes[node_id])


def _context_for(time_regime: TimeRegime, weather_regime: WeatherRegime) -> Context:
    snapshot = MONITOR.snapshot()
    return Context(
        time_regime=time_regime,
        weather_regime=weather_regime,
        bus_wait_factor=float(snapshot.get("bus_wait_factor", 1.0)),
        bus_variance_factor=float(snapshot.get("bus_variance_factor", 1.0)),
        realtime_source=str(snapshot.get("source", "simulated")),
    ).normalised()


def _realtime_brief() -> dict[str, Any]:
    snap = MONITOR.snapshot()
    return {
        "source": snap.get("source"),
        "fetched_at": snap.get("fetched_at"),
        "vehicle_count": snap.get("vehicle_count"),
        "active_routes": snap.get("active_routes"),
        "estimated_headway_min": snap.get("estimated_headway_min"),
        "delay_variance_min": snap.get("delay_variance_min"),
        "bus_wait_factor": snap.get("bus_wait_factor"),
        "bus_variance_factor": snap.get("bus_variance_factor"),
        "age_seconds": snap.get("age_seconds"),
        "note": snap.get("note"),
    }


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    index_file = STATIC_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=500, detail="Frontend not built: static/index.html missing")
    return FileResponse(index_file)


@app.get("/api/nodes")
def api_nodes() -> dict[str, Any]:
    nodes = [
        {
            "id": node_id,
            "name": data.get("name", node_id),
            "lat": data.get("lat"),
            "lon": data.get("lon"),
            "zone": data.get("zone", ""),
            "kind": data.get("kind", ""),
        }
        for node_id, data in GRAPH.nodes(data=True)
    ]
    nodes.sort(key=lambda item: (item["zone"], item["name"]))
    return {
        "graph": {
            "name": GRAPH.graph.get("name"),
            "source": GRAPH.graph.get("source"),
            "version": GRAPH.graph.get("version"),
            "node_count": GRAPH.number_of_nodes(),
            "edge_count": GRAPH.number_of_edges(),
        },
        "nodes": nodes,
        "presets": PRESETS,
        "modes": MODES_META,
        "time_regimes": [
            {"id": "peak_morning", "label": "Peak morning", "hint": "08:00–11:00"},
            {"id": "afternoon", "label": "Afternoon", "hint": "12:00–17:00"},
            {"id": "late_night", "label": "Late night", "hint": "22:00–06:00"},
        ],
        "weather_regimes": [
            {"id": "normal", "label": "Clear"},
            {"id": "monsoon", "label": "Monsoon"},
        ],
        "default_weights": WeightsIn().model_dump(),
        "stateless": True,
    }


@app.get("/api/realtime-status")
def api_realtime_status(force: bool = Query(default=False)) -> dict[str, Any]:
    status = MONITOR.status(force=force)
    status["feed_cache"] = feed_cache_status()
    status["graph"] = {
        "source": GRAPH.graph.get("source"),
        "node_count": GRAPH.number_of_nodes(),
        "edge_count": GRAPH.number_of_edges(),
    }
    status["objectives"] = ["time", "fare", "comfort", "road"]
    return status


@app.post("/api/route")
def api_route(request: RouteRequest) -> dict[str, Any]:
    for node_id in (request.source, request.target):
        if node_id not in GRAPH:
            raise HTTPException(status_code=422, detail=f"Unknown node: {node_id}")
    if request.source == request.target:
        raise HTTPException(status_code=422, detail="Source and destination must differ")

    context = _context_for(request.time_regime, request.weather_regime)
    options = RoutingOptions(
        source=request.source,
        target=request.target,
        weights=request.weights.to_weights(),
        context=context,
        strict_exam=request.exam_mode,
        target_arrival=request.target_arrival_time,
        lateness_tolerance=request.lateness_tolerance,
    )
    try:
        result = compute_route(GRAPH, options)
    except NoPathError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    result["request"] = request.model_dump()
    result["active_layers"] = active_modulators(context)
    result["realtime"] = _realtime_brief()
    result["modes"] = MODES_META
    result["stateless"] = True
    return result


def _run_benchmark_config(
    source: str,
    target: str,
    weights: Weights,
    context: Context,
    strict: bool,
    target_arrival: str | None,
) -> dict[str, Any]:
    options = RoutingOptions(
        source=source,
        target=target,
        weights=weights,
        context=context,
        strict_exam=strict,
        target_arrival=target_arrival,
        lateness_tolerance="strict_exam" if strict else "flexible",
    )
    return compute_route(GRAPH, options)


def _percentile(values: list[float], percentile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(percentile / 100.0 * len(ordered)) - 1))
    return round(ordered[index], 2)


@app.get("/api/benchmark")
def api_benchmark(
    time_regime: TimeRegime = Query(default="peak_morning"),
    weather_regime: WeatherRegime = Query(default="normal"),
) -> dict[str, Any]:
    cache_key = f"{time_regime}:{weather_regime}"
    with _benchmark_lock:
        cached = _benchmark_cache.get(cache_key)
        if cached and (time.time() - cached[0]) < 120:
            return cached[1]

    started = time.perf_counter()
    context = _context_for(time_regime, weather_regime)
    rows: list[dict[str, Any]] = []
    latencies: list[float] = []

    for preset in BENCHMARK_PAIRS:
        balanced = _run_benchmark_config(
            preset["source"], preset["target"], BALANCED_WEIGHTS, context, False, None
        )
        exam = _run_benchmark_config(
            preset["source"], preset["target"], EXAM_WEIGHTS, context, True, "09:30"
        )
        naive_route = balanced["naive"]
        balanced_route = next(
            item for item in balanced["routes"] if item["id"] == balanced["recommended_route_id"]
        )
        exam_route = next(item for item in exam["routes"] if item["id"] == exam["recommended_route_id"])
        latencies.extend(
            [
                balanced["meta"]["elapsed_ms"],
                exam["meta"]["elapsed_ms"],
            ]
        )
        rows.append(
            {
                "id": preset["id"],
                "label": preset["label"],
                "source": preset["source"],
                "target": preset["target"],
                "naive": {
                    "time_min": naive_route["metrics"]["time_min"],
                    "fare_inr": naive_route["metrics"]["fare_inr"],
                    "discomfort": naive_route["metrics"]["discomfort"],
                    "risk": naive_route["metrics"]["risk"],
                    "score": naive_route["score"],
                    "label": naive_route["label"],
                },
                "balanced": {
                    "route_id": balanced_route["id"],
                    "label": balanced_route["label"],
                    "time_min": balanced_route["metrics"]["time_min"],
                    "fare_inr": balanced_route["metrics"]["fare_inr"],
                    "discomfort": balanced_route["metrics"]["discomfort"],
                    "risk": balanced_route["metrics"]["risk"],
                    "score": balanced_route["score"],
                    "time_delta": round(
                        balanced_route["metrics"]["time_min"] - naive_route["metrics"]["time_min"], 1
                    ),
                    "risk_delta": round(balanced_route["metrics"]["risk"] - naive_route["metrics"]["risk"], 1),
                    "score_saving_pct": round(
                        (naive_route["score"] - balanced_route["score"]) / naive_route["score"] * 100, 1
                    )
                    if naive_route["score"]
                    else 0.0,
                },
                "exam": {
                    "route_id": exam_route["id"],
                    "label": exam_route["label"],
                    "time_min": exam_route["metrics"]["time_min"],
                    "fare_inr": exam_route["metrics"]["fare_inr"],
                    "discomfort": exam_route["metrics"]["discomfort"],
                    "risk": exam_route["metrics"]["risk"],
                    "score": exam_route["score"],
                    "buffer_min": exam_route["exam"]["buffer_min"],
                    "target_arrival": exam_route["exam"]["window"]["target_arrival_display"],
                    "recommended_departure": exam_route["exam"]["window"]["recommended_departure_display"],
                    "latest_departure": exam_route["exam"]["window"]["latest_departure"],
                },
                "frontier_size": balanced["meta"]["frontier_size"],
            }
        )

    elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
    p95 = _percentile(latencies, 95)
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "time_regime": time_regime,
        "weather_regime": weather_regime,
        "weights": {
            "balanced": BALANCED_WEIGHTS.to_dict(),
            "exam": EXAM_WEIGHTS.to_dict(),
        },
        "rows": rows,
        "meta": {
            "pairs": len(rows),
            "elapsed_ms": elapsed_ms,
            "route_p50_ms": _percentile(latencies, 50),
            "route_p95_ms": p95,
            "under_150ms_p95": p95 < 150.0,
            "algorithm": "Pareto label-setting + preference ranking",
            "exam_target": "09:30 (next occurrence)",
            "stateless": True,
        },
        "realtime": _realtime_brief(),
    }
    with _benchmark_lock:
        _benchmark_cache[cache_key] = (time.time(), payload)
    return payload


@app.get("/api/graph")
def api_graph() -> dict[str, Any]:
    """Full base graph for debugging / map overlays (read-only)."""
    nodes = [_node_payload(node_id) for node_id in GRAPH.nodes]
    edges = [
        {
            "from": u,
            "to": v,
            "key": key,
            "mode": data.get("mode"),
            "line": data.get("line"),
            "time_min": data.get("time_min"),
            "fare_inr": data.get("fare_inr"),
            "surface_type": data.get("surface_type"),
        }
        for u, v, key, data in GRAPH.edges(keys=True, data=True)
    ]
    return {"nodes": nodes, "edges": edges, "meta": dict(GRAPH.graph)}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="127.0.0.1", port=8000, reload=True)
