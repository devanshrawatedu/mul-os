"""Multi-objective Pareto routing for MUL-OS.

Implements a NAMOA*-style label-setting search (Pareto-Dijkstra) over the
four-dimensional cost vector::

    [effective_time_min, fare_inr, discomfort, road_risk]

Every label that survives dominance pruning is a genuinely non-dominated
journey. From that frontier we surface 3–5 distinct multimodal alternatives,
rank them with the query-time preference vector, and expose an exact
percentage decomposition of each route's weighted score.

Exam / hard-deadline mode adds an asymmetric tail-risk buffer:
    - 97.5 % service-level buffer proportional to summed schedule variance
    - a transfer-coupling ("butterfly effect") penalty for tight connections
and converts the buffer into a recommended safe-departure window.
"""

from __future__ import annotations

import hashlib
import heapq
import itertools
import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

import networkx as nx

from graph_builder import haversine_km
from layers import Context, EdgeMeasurement, measure_edge

IST = timezone(timedelta(hours=5, minutes=30))
Tolerance = Literal["flexible", "strict_exam"]
RouteKind = Literal["pareto", "naive"]

MAX_RETURNED = 5
MAX_EXPANSIONS = 60_000
MAX_LABELS_PER_NODE = 24
MAX_PATH_EDGES = 22
# Generous upper bound used only for A* queue ordering (Delhi corridors rarely
# exceed ~35 km/h); haversine distance at this speed is a lower bound on ride
# time, so the heuristic speeds up long cross-NCR searches without overestimating.
MAX_AVG_SPEED_KMH = 75.0
DOMINANCE_EPS = 1e-7

# Objective scaling used only for the human-facing weighted score.
# Raw Pareto dominance always uses the unnormalised vector.
_SCALE = {"time": 90.0, "fare": 100.0, "comfort": 80.0, "road": 60.0}


@dataclass(frozen=True)
class Weights:
    time: float = 0.40
    fare: float = 0.15
    comfort: float = 0.25
    road: float = 0.20

    def normalised(self) -> "Weights":
        values = [max(0.0, self.time), max(0.0, self.fare), max(0.0, self.comfort), max(0.0, self.road)]
        total = sum(values)
        if total <= 0:
            return Weights(0.25, 0.25, 0.25, 0.25)
        return Weights(*(value / total for value in values))

    def to_dict(self) -> dict[str, float]:
        return {"time": self.time, "fare": self.fare, "comfort": self.comfort, "road": self.road}


@dataclass(frozen=True)
class Label:
    node: str
    vec: tuple[float, float, float, float]
    path: tuple[tuple[str, str, str], ...]
    visited: frozenset[str]
    last_ride: tuple[str, str] | None = None


LabelKey = tuple[str, tuple[str, str] | None]


class NoPathError(ValueError):
    """Raised when the base graph has no feasible connection."""


@dataclass
class _SearchStats:
    expansions: int = 0
    labels_pruned: int = 0
    max_labels_at_node: int = 0
    truncated: bool = False


def _dominates(left: tuple[float, ...], right: tuple[float, ...], strict: bool = True) -> bool:
    """True when ``left`` is no worse in every objective (and better if strict)."""
    # Hand-unrolled four-objective comparison: this is the hottest loop in the
    # search and avoids zip/tuple iterator overhead on every label pair.
    if (
        left[0] > right[0] + DOMINANCE_EPS
        or left[1] > right[1] + DOMINANCE_EPS
        or left[2] > right[2] + DOMINANCE_EPS
        or left[3] > right[3] + DOMINANCE_EPS
    ):
        return False
    better = (
        left[0] < right[0] - DOMINANCE_EPS
        or left[1] < right[1] - DOMINANCE_EPS
        or left[2] < right[2] - DOMINANCE_EPS
        or left[3] < right[3] - DOMINANCE_EPS
    )
    return better or not strict


def _insert_label(labels: dict[LabelKey, list[Label]], label: Label, stats: _SearchStats) -> bool:
    key: LabelKey = (label.node, label.last_ride)
    bucket = labels.setdefault(key, [])
    for existing in bucket:
        # Non-strict dominance also discards identical cost vectors, which
        # keeps the frontier free of duplicate trade-offs.
        if _dominates(existing.vec, label.vec, strict=False):
            stats.labels_pruned += 1
            return False
    kept: list[Label] = []
    for existing in bucket:
        if _dominates(label.vec, existing.vec):
            stats.labels_pruned += 1
            continue
        kept.append(existing)
    kept.append(label)
    if len(kept) > MAX_LABELS_PER_NODE:
        kept.sort(key=lambda item: sum(item.vec))
        kept = kept[:MAX_LABELS_PER_NODE]
    labels[key] = kept
    stats.max_labels_at_node = max(stats.max_labels_at_node, len(kept))
    return True


def _scalar_key(vec: tuple[float, float, float, float]) -> float:
    """Admissible-ish ordering key for the priority queue."""
    return vec[0] + vec[1] / 12.0 + vec[2] / 5.0 + vec[3] / 5.0


def _heuristic_minutes(graph: nx.MultiDiGraph, node: str, target: str) -> float:
    """Haversine lower bound on remaining time (A*-style priority ordering)."""
    a, b = graph.nodes[node], graph.nodes[target]
    distance = haversine_km(a["lat"], a["lon"], b["lat"], b["lon"])
    return distance / MAX_AVG_SPEED_KMH * 60.0


def _queue_key(
    graph: nx.MultiDiGraph,
    node: str,
    target: str,
    vec: tuple[float, float, float, float],
) -> float:
    return _scalar_key(vec) + _heuristic_minutes(graph, node, target)


def _prune_frontier(labels: list[Label]) -> list[Label]:
    """Global non-dominance filter for labels arriving from different states."""
    ordered = sorted(labels, key=lambda item: sum(item.vec))
    frontier: list[Label] = []
    for label in ordered:
        dominated = False
        for existing in frontier:
            if _dominates(existing.vec, label.vec, strict=False):
                dominated = True
                break
        if dominated:
            continue
        frontier = [item for item in frontier if not _dominates(label.vec, item.vec)]
        frontier.append(label)
    return frontier


def pareto_frontier(
    graph: nx.MultiDiGraph,
    source: str,
    target: str,
    measured: dict[tuple[str, str, str], EdgeMeasurement],
) -> tuple[list[Label], _SearchStats]:
    """Enumerate the non-dominated label frontier from source to target.

    Labels are bucketed by ``(node, last_ride)`` because boarding waits make a
    journey arriving on a line cheaper to continue than one arriving on foot.
    Dominance is only evaluated inside a state bucket; the target frontier is
    then pruned globally.
    """
    if source not in graph or target not in graph:
        raise NoPathError("Unknown node in route request")
    stats = _SearchStats()
    start = Label(source, (0.0, 0.0, 0.0, 0.0), (), frozenset({source}), None)
    labels: dict[LabelKey, list[Label]] = {(source, None): [start]}
    counter = itertools.count()
    queue: list[tuple[float, int, Label]] = [(_queue_key(graph, source, target, start.vec), next(counter), start)]

    while queue:
        if stats.expansions >= MAX_EXPANSIONS:
            stats.truncated = True
            break
        _, _, label = heapq.heappop(queue)
        current = labels.get((label.node, label.last_ride), [])
        if not any(item is label for item in current):
            continue  # label was pruned after insertion
        if label.node == target:
            continue
        if len(label.path) >= MAX_PATH_EDGES:
            continue
        stats.expansions += 1

        for u, v, key, attrs in graph.out_edges(label.node, keys=True, data=True):
            if v in label.visited:
                continue
            measurement = measured[(u, v, key)]
            mode = str(attrs.get("mode", "walk"))
            ride_key = None if mode == "walk" else (mode, str(attrs.get("line", mode)))
            boarding = ride_key is not None and ride_key != label.last_ride
            # Waiting is paid once per boarding, not at every stop along a line.
            edge_time = measurement.time_min
            if ride_key is not None and not boarding:
                edge_time -= measurement.wait_min
            new_vec = (
                label.vec[0] + edge_time,
                label.vec[1] + measurement.fare_inr,
                label.vec[2] + measurement.discomfort,
                label.vec[3] + measurement.risk,
            )
            new_label = Label(
                node=v,
                vec=new_vec,
                path=label.path + ((u, v, key),),
                visited=label.visited | {v},
                last_ride=ride_key,
            )
            if _insert_label(labels, new_label, stats):
                heapq.heappush(queue, (_queue_key(graph, v, target, new_vec), next(counter), new_label))

    target_labels: list[Label] = []
    for (node, _state), bucket in labels.items():
        if node == target:
            target_labels.extend(bucket)
    return _prune_frontier(target_labels), stats


# --------------------------------------------------------------------------- #
# Route materialisation, scoring, exam windows
# --------------------------------------------------------------------------- #


def _node_payload(graph: nx.MultiDiGraph, node_id: str) -> dict[str, Any]:
    node = graph.nodes[node_id]
    return {
        "id": node_id,
        "name": node.get("name", node_id),
        "lat": node.get("lat"),
        "lon": node.get("lon"),
        "zone": node.get("zone", ""),
        "kind": node.get("kind", ""),
    }


def _exam_buffer(strict: bool, variance_rms: float, ride_variance: list[tuple[float, str, str]]) -> float:
    """Asymmetric tail buffer: schedule variance + transfer coupling."""
    if not strict:
        return 0.0
    tail = 1.65 * variance_rms
    coupling = 0.0
    for (prev_var, prev_mode, prev_line), (next_var, next_mode, next_line) in zip(
        ride_variance, ride_variance[1:]
    ):
        if (prev_mode, prev_line) == (next_mode, next_line):
            continue  # same vehicle/line — not a transfer
        coupling += 2.5 + 0.9 * min(prev_var, next_var)
        if next_mode in ("bus", "ondc_auto"):
            coupling += 2.0
    return round(min(45.0, tail + coupling), 1)


def _safe_window(
    duration_min: float,
    buffer_min: float,
    target: datetime | None,
    strict: bool,
) -> dict[str, Any]:
    now = datetime.now(IST).replace(second=0, microsecond=0)
    if target is None:
        departure = now
        expected = departure + timedelta(minutes=duration_min)
        latest = expected + timedelta(minutes=buffer_min)
    else:
        expected = target
        departure = target - timedelta(minutes=duration_min + buffer_min)
        latest = target + timedelta(minutes=buffer_min)
    return {
        "target_arrival": expected.isoformat(),
        "target_arrival_display": expected.strftime("%a %H:%M"),
        "recommended_departure": departure.isoformat(),
        "recommended_departure_display": departure.strftime("%H:%M"),
        "latest_departure": (departure + timedelta(minutes=buffer_min)).strftime("%H:%M"),
        "expected_arrival_display": (departure + timedelta(minutes=duration_min)).strftime("%H:%M"),
        "buffered_arrival_display": latest.strftime("%H:%M"),
        "buffer_min": round(buffer_min, 1),
        "service_level": "97.5% (strict exam)" if strict else "expected value",
    }


def _score_contributions(
    weights: Weights,
    duration_min: float,
    fare: float,
    comfort: float,
    risk: float,
) -> tuple[float, dict[str, float], dict[str, float]]:
    raw = {
        "time": weights.time * duration_min / _SCALE["time"],
        "fare": weights.fare * fare / _SCALE["fare"],
        "comfort": weights.comfort * comfort / _SCALE["comfort"],
        "road": weights.road * risk / _SCALE["road"],
    }
    total = sum(raw.values())
    if total <= 1e-9:
        percentages = {"time": 25.0, "fare": 25.0, "comfort": 25.0, "road": 25.0}
    else:
        percentages = {key: round(value / total * 100.0, 1) for key, value in raw.items()}
        # Keep the displayed decomposition summing to exactly 100.0.
        drift = round(100.0 - sum(percentages.values()), 1)
        largest = max(percentages, key=lambda key: percentages[key])
        percentages[largest] = round(percentages[largest] + drift, 1)
    return round(total * 100.0, 2), percentages, {key: round(value, 4) for key, value in raw.items()}


def _route_label(modes: list[str], lines: list[str], transfers: int) -> str:
    mode_set = set(modes)
    if mode_set == {"walk"}:
        return "Walk-only connector"
    if transfers == 0:
        suffix = "direct"
    else:
        suffix = f"{transfers} transfer" + ("s" if transfers > 1 else "")
    unique: list[str] = []
    for line in lines:
        if line and line not in unique:
            unique.append(line)
    metro_lines = [line for line in unique if not line.startswith("DTC") and line not in ("ONDC auto", "Walk")]
    bus_line = next((line for line in unique if line.startswith("DTC")), None)
    metro_name = "/".join(metro_lines[:2])
    if mode_set <= {"metro", "walk"}:
        if len(metro_lines) == 1:
            return f"{metro_lines[0]} Line metro · {suffix}"
        return f"{metro_name} metro · {suffix}"
    if "metro" in mode_set and "bus" in mode_set:
        return f"{metro_name} metro + {bus_line or 'DTC'} · {suffix}"
    if "metro" in mode_set and "ondc_auto" in mode_set:
        return f"{metro_name} metro + ONDC auto · {suffix}"
    if mode_set == {"bus", "walk"}:
        bus_line = next((line for line in lines if line.startswith("DTC")), "DTC")
        return f"{bus_line} surface corridor · {suffix}"
    if mode_set <= {"ondc_auto", "walk"}:
        return f"ONDC auto relay · {suffix}"
    return f"Multimodal mix · {suffix}"


def _materialise_route(
    graph: nx.MultiDiGraph,
    label: Label,
    measured: dict[tuple[str, str, str], EdgeMeasurement],
    weights: Weights,
    strict: bool,
    target: datetime | None,
    kind: RouteKind = "pareto",
) -> dict[str, Any]:
    duration = 0.0
    fare = 0.0
    comfort = 0.0
    risk = 0.0
    base_ride_time = 0.0

    segments: list[dict[str, Any]] = []
    ride_variance: list[tuple[float, str, str]] = []
    ride_sequence: list[str] = []
    prev_ride: tuple[str, str] | None = None
    ride_legs = 0
    walking_min = 0.0
    wait_min = 0.0
    delay_min = 0.0
    variance_sq = 0.0

    for u, v, key in label.path:
        measurement = measured[(u, v, key)]
        attrs = graph.edges[u, v, key]
        mode = str(attrs.get("mode", "walk"))
        line = str(attrs.get("line", mode))
        ride_key = None if mode == "walk" else (mode, line)
        boarding = ride_key is not None and ride_key != prev_ride

        if mode == "walk":
            contribution = measurement.time_min
            walking_min += contribution
            prev_ride = None  # walking breaks line continuity
        else:
            # Waiting is charged once per boarding, not at every stop.
            contribution = measurement.time_min if boarding else measurement.time_min - measurement.wait_min
            if boarding:
                wait_min += measurement.wait_min
                variance_sq += measurement.variance_min**2
                ride_sequence.append(line)
                ride_variance.append((measurement.variance_min, mode, line))
                ride_legs += 1
            prev_ride = ride_key

        duration += contribution
        base_ride_time += float(attrs.get("time_min", 0.0))
        fare += measurement.fare_inr
        comfort += measurement.discomfort
        risk += measurement.risk
        delay_min += measurement.delay_risk_min
        segments.append(
            {
                "from": _node_payload(graph, u),
                "to": _node_payload(graph, v),
                "mode": mode,
                "line": line,
                "time_min": round(contribution, 1),
                "base_time_min": round(attrs.get("time_min", 0.0), 1),
                "wait_min": round(measurement.wait_min if boarding else 0.0, 1),
                "boarding": boarding,
                "fare_inr": round(measurement.fare_inr, 1),
                "distance_km": float(attrs.get("distance_km", 0.0)),
                "surface_type": measurement.surface_type,
                "crowding": measurement.crowding,
                "safety": measurement.safety,
                "headway_variance_min": measurement.variance_min,
                "underpass": bool(attrs.get("underpass", False)),
            }
        )

    transfers = max(0, ride_legs - 1)
    variance_rms = math.sqrt(variance_sq)
    buffer_min = _exam_buffer(strict, variance_rms, ride_variance)
    rank_duration = duration + buffer_min
    score, contributions, points = _score_contributions(weights, rank_duration, fare, comfort, risk)
    window = _safe_window(duration, buffer_min, target, strict)

    nodes: list[dict[str, Any]] = []
    for node_id in [label.path[0][0], *[edge[1] for edge in label.path]] if label.path else [label.node]:
        payload = _node_payload(graph, node_id)
        if not nodes or nodes[-1]["id"] != payload["id"]:
            nodes.append(payload)

    route_id = "route-" + hashlib.sha1(
        "|".join(f"{u}>{v}>{key}" for u, v, key in label.path).encode("utf-8")
    ).hexdigest()[:10]
    modes_used: list[str] = []
    for segment in segments:
        if segment["mode"] not in modes_used:
            modes_used.append(segment["mode"])

    return {
        "id": route_id,
        "label": _route_label(modes_used, ride_sequence, transfers),
        "kind": kind,
        "nodes": nodes,
        "segments": segments,
        "modes_used": modes_used,
        "lines_used": list(dict.fromkeys(ride_sequence)),
        "metrics": {
            "time_min": round(duration, 1),
            "base_ride_time_min": round(base_ride_time, 1),
            "wait_min": round(wait_min, 1),
            "delay_risk_min": round(delay_min, 1),
            "fare_inr": round(fare, 0),
            "discomfort": round(comfort, 1),
            "risk": round(risk, 1),
            "walking_min": round(walking_min, 1),
            "transfers": transfers,
            "variance_min": round(variance_rms, 1),
        },
        "exam": {
            "mode": "strict_exam" if strict else "flexible",
            "buffer_min": buffer_min,
            "buffer_included_time_min": round(rank_duration, 1),
            "window": window,
        },
        "score": score,
        "contributions": contributions,
        "contribution_points": points,
        "badges": [],
        "is_recommended": False,
        "is_baseline": kind == "naive",
    }


def _dedupe_and_select(routes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Pick up to five meaningfully distinct frontier routes."""
    unique: dict[str, dict[str, Any]] = {}
    for route in routes:
        signature = "|".join(f"{seg['mode']}:{seg['line']}" for seg in route["segments"])
        existing = unique.get(signature)
        if existing is None or route["score"] < existing["score"]:
            unique[signature] = route
    candidates = sorted(unique.values(), key=lambda item: item["score"])

    selected: list[dict[str, Any]] = []
    seen_paths: set[str] = set()

    def add(route: dict[str, Any]) -> None:
        # Parallel links between the same anchors are distinct journeys (metro
        # versus bus versus auto), so key on the full mode+line edge path.
        key = "|".join(
            f"{segment['from']['id']}>{segment['to']['id']}:{segment['mode']}:{segment['line']}"
            for segment in route["segments"]
        )
        if key in seen_paths or len(selected) >= MAX_RETURNED:
            return
        seen_paths.add(key)
        selected.append(route)

    if candidates:
        add(candidates[0])
    # Deliberate trade-off anchors: cheapest, fastest, lowest risk, most comfortable.
    for metric, key in (("fare_inr", "cheapest"), ("time_min", "fastest"), ("risk", "lowest_risk"), ("discomfort", "calmest")):
        best = min(candidates, key=lambda item: (item["metrics"][metric], item["score"]))
        if len(selected) >= MAX_RETURNED:
            break
        add(best)
    for route in candidates:
        if len(selected) >= MAX_RETURNED:
            break
        add(route)

    # Badges are relative to the routes actually shown.
    if selected:
        fastest = min(selected, key=lambda item: item["metrics"]["time_min"])
        cheapest = min(selected, key=lambda item: item["metrics"]["fare_inr"])
        calmest = min(selected, key=lambda item: item["metrics"]["discomfort"])
        riskiest = min(selected, key=lambda item: item["metrics"]["risk"])
        best = min(selected, key=lambda item: item["score"])
        fastest.setdefault("badges", []).append("Fastest")
        cheapest.setdefault("badges", []).append("Cheapest")
        calmest.setdefault("badges", []).append("Calmest")
        riskiest.setdefault("badges", []).append("Lowest risk")
        best["is_recommended"] = True
        if best["score"] == fastest["score"]:
            best["badges"].append("Balanced pick")
        else:
            best["badges"].append("Your weighted pick")
    return selected


def _parse_target(value: str | None) -> datetime | None:
    if not value:
        return None
    raw = value.strip()
    now = datetime.now(IST)
    try:
        if ":" in raw and len(raw) <= 8 and "T" not in raw and "-" not in raw:
            parts = [int(part) for part in raw.split(":")]
            while len(parts) < 3:
                parts.append(0)
            candidate = now.replace(hour=parts[0], minute=parts[1], second=parts[2], microsecond=0)
            if candidate <= now:
                candidate += timedelta(days=1)
            return candidate
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=IST)
        return parsed.astimezone(IST)
    except (ValueError, TypeError):
        return None


def _naive_route(
    graph: nx.MultiDiGraph,
    source: str,
    target: str,
    measured: dict[tuple[str, str, str], EdgeMeasurement],
    weights: Weights,
    strict: bool,
    target_time: datetime | None,
) -> dict[str, Any]:
    # Collapse parallel links to their fastest effective moving time, then run
    # ordinary Dijkstra — this is the single-objective behaviour MUL-OS compares
    # itself against, not a Pareto search.
    simple = nx.DiGraph()
    best_key: dict[tuple[str, str], str] = {}
    for u, v, key, _attrs in graph.edges(keys=True, data=True):
        measurement = measured[(u, v, key)]
        travel = max(0.01, measurement.time_min - measurement.wait_min)
        if not simple.has_edge(u, v) or travel < simple[u][v]["travel"]:
            simple.add_edge(u, v, travel=travel)
            best_key[(u, v)] = key
    try:
        path_nodes = nx.dijkstra_path(simple, source, target, weight="travel")
    except nx.NetworkXNoPath as exc:
        raise NoPathError("No feasible path between source and destination") from exc
    edges = tuple((u, v, best_key[(u, v)]) for u, v in zip(path_nodes, path_nodes[1:]))
    label = Label(
        node=target,
        vec=(0.0, 0.0, 0.0, 0.0),
        path=edges,
        visited=frozenset(path_nodes),
        last_ride=None,
    )
    route = _materialise_route(graph, label, measured, weights, strict, target_time, kind="naive")
    route["label"] = "Fastest ETA only · naive baseline"
    route["is_baseline"] = True
    route["is_recommended"] = False
    route["badges"] = ["Standard maps"]
    return route


def _comparison(naive: dict[str, Any], preferred: dict[str, Any]) -> dict[str, Any]:
    n, p = naive["metrics"], preferred["metrics"]
    delta = {
        "time_min": round(p["time_min"] - n["time_min"], 1),
        "fare_inr": round(p["fare_inr"] - n["fare_inr"], 0),
        "discomfort": round(p["discomfort"] - n["discomfort"], 1),
        "risk": round(p["risk"] - n["risk"], 1),
        "score": round(naive["score"] - preferred["score"], 2),
    }
    parts: list[str] = []
    if delta["time_min"] <= -1:
        parts.append(f"saves {abs(delta['time_min']):.0f} min")
    elif delta["time_min"] >= 1:
        parts.append(f"adds {delta['time_min']:.0f} min")
    if delta["risk"] <= -0.5:
        parts.append(f"cuts road/variance risk by {abs(delta['risk']):.1f}")
    if delta["discomfort"] <= -0.5:
        parts.append(f"cuts discomfort by {abs(delta['discomfort']):.1f}")
    if delta["fare_inr"] <= -1:
        parts.append(f"saves ₹{abs(delta['fare_inr']):.0f}")
    if not parts:
        parts.append("matches the naive ETA route at a similar weighted cost")
    return {
        "delta": delta,
        "headline": "MUL-OS " + ", ".join(parts) + ".",
        "risk_reduction_pct": round((n["risk"] - p["risk"]) / n["risk"] * 100, 1) if n["risk"] else 0.0,
        "discomfort_reduction_pct": round((n["discomfort"] - p["discomfort"]) / n["discomfort"] * 100, 1)
        if n["discomfort"]
        else 0.0,
        "score_saving_pct": round((naive["score"] - preferred["score"]) / naive["score"] * 100, 1)
        if naive["score"]
        else 0.0,
    }


@dataclass
class RoutingOptions:
    source: str
    target: str
    weights: Weights = field(default_factory=Weights)
    context: Context = field(default_factory=Context)
    strict_exam: bool = False
    target_arrival: str | None = None
    lateness_tolerance: Tolerance = "flexible"


def route(
    graph: nx.MultiDiGraph,
    options: RoutingOptions,
) -> dict[str, Any]:
    """Compute the Pareto frontier, weighted ranking and naive comparison."""
    started = time.perf_counter()
    weights = options.weights.normalised()
    context = options.context.normalised()
    strict = options.strict_exam or options.lateness_tolerance == "strict_exam"
    target_time = _parse_target(options.target_arrival) if strict else None

    if options.source == options.target:
        raise NoPathError("Source and destination must differ")

    measured: dict[tuple[str, str, str], EdgeMeasurement] = {}
    for u, v, key, attrs in graph.edges(keys=True, data=True):
        measured[(u, v, key)] = measure_edge(attrs, context)

    labels, stats = pareto_frontier(graph, options.source, options.target, measured)
    fallback_used = False
    naive: dict[str, Any] | None = None
    if not labels:
        # Guaranteed fallback: a connected OD pair must never surface as
        # "No feasible path" just because the multi-objective frontier was
        # truncated or exhausted. Single-objective Dijkstra is exhaustive.
        naive = _naive_route(graph, options.source, options.target, measured, weights, strict, target_time)
        selected = [naive]
        fallback_used = True
    else:
        frontier_routes = [
            _materialise_route(graph, label, measured, weights, strict, target_time, kind="pareto")
            for label in labels
        ]
        selected = _dedupe_and_select(frontier_routes)
        naive = _naive_route(graph, options.source, options.target, measured, weights, strict, target_time)
        if not selected:
            selected = [naive]
            fallback_used = True
        elif stats.truncated and naive["id"] not in {item["id"] for item in selected}:
            # The frontier was cut short, so keep the exhaustive fastest path
            # as a visible safety option alongside the Pareto alternatives.
            selected = selected[: MAX_RETURNED - 1] + [naive]
    preferred = next((item for item in selected if item["is_recommended"]), selected[0])
    comparison = _comparison(naive, preferred)

    elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
    return {
        "source": _node_payload(graph, options.source),
        "target": _node_payload(graph, options.target),
        "context": context.to_dict(),
        "weights": {
            "raw": options.weights.to_dict(),
            "normalised": weights.to_dict(),
        },
        "exam": {
            "enabled": strict,
            "tolerance": "strict_exam" if strict else "flexible",
            "target_arrival": target_time.isoformat() if target_time else None,
            "target_arrival_display": target_time.strftime("%a %H:%M") if target_time else None,
        },
        "routes": selected,
        "recommended_route_id": preferred["id"],
        "naive": naive,
        "comparison": comparison,
        "meta": {
            "algorithm": "Pareto label-setting (NAMOA*-style dominance pruning)",
            "objectives": ["effective_time", "fare_inr", "discomfort_crowding", "risk_surface_variance"],
            "frontier_size": len(labels),
            "returned": len(selected),
            "labels_pruned": stats.labels_pruned,
            "expansions": stats.expansions,
            "max_labels_at_node": stats.max_labels_at_node,
            "search_truncated": stats.truncated,
            "fallback_used": fallback_used,
            "elapsed_ms": elapsed_ms,
            "graph_nodes": graph.number_of_nodes(),
            "graph_edges": graph.number_of_edges(),
            "graph_source": graph.graph.get("source", "unknown"),
            "stateless": True,
        },
    }
