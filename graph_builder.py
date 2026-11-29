"""Delhi NCR base graph construction + GTFS static-feed cache management.

The base graph is the *existential* layer from the MUL-OS RFC: it only describes
what physically exists (stops, corridors, transfer links). Every preference or
measurement lives in ``layers.py`` and is applied at query time, never baked
into this topology.

Topology policy
---------------
MUL-OS ships with a deterministic 35-node Delhi NCR subgraph so that the demo
boots in well under a second, fully offline. When network access is available
the real DMRC / DTC GTFS archives are downloaded into ``data/`` in a background
thread (used for feed metadata + headway calibration and cached for future
runs). If those downloads fail, routing is unaffected: the curated graph is the
fallback by design.
"""

from __future__ import annotations

import os
import logging
import math
import threading
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import networkx as nx
import requests

logger = logging.getLogger("mulos.graph")

Mode = Literal["metro", "bus", "ondc_auto", "walk"]
SurfaceType = Literal["pakka", "semi_pakka", "kaccha"]

ROOT = Path(__file__).resolve().parent
DATA_DIR = Path("/tmp/data") if os.environ.get("VERCEL") else ROOT / "data"

GTFS_FEEDS: dict[str, dict[str, str]] = {
    "metro-dmrc.zip": {
        "url": "https://raw.githubusercontent.com/reclaimchennai/India_GTFS/main/delhi/metro-dmrc.zip",
        "label": "DMRC metro",
    },
    "bus.zip": {
        "url": "https://raw.githubusercontent.com/reclaimchennai/India_GTFS/main/delhi/bus.zip",
        "label": "DTC / cluster bus",
    },
}

GRAPH_SOURCE = "curated-delhi-ncr-35"
GRAPH_VERSION = "2026.11"

# --------------------------------------------------------------------------- #
# Base nodes (stable spatial anchors — no preference meaning)
# --------------------------------------------------------------------------- #

NodeSpec = tuple[str, str, float, float, str, str]
# id, name, lat, lon, zone, kind

NODES: list[NodeSpec] = [
    ("rohini18", "Rohini Sector 18", 28.7420, 77.0711, "North West", "Neighbourhood hub"),
    ("rithala", "Rithala", 28.7206, 77.1020, "North West", "Metro terminus"),
    ("rohini_east", "Rohini East", 28.7079, 77.1041, "North West", "Metro station"),
    ("pitampura", "Pitampura", 28.7030, 77.1311, "North West", "Metro station"),
    ("netaji_subhash", "Netaji Subhash Place", 28.6951, 77.1519, "North West", "Interchange"),
    ("kashmere_gate", "Kashmere Gate ISBT", 28.6679, 77.2280, "Central", "Interchange"),
    ("civil_lines", "Civil Lines", 28.6768, 77.2259, "Central", "Metro station"),
    ("vishwavidyalaya", "Vishwavidyalaya", 28.6949, 77.2146, "North", "Metro station"),
    ("rajiv_chowk", "Rajiv Chowk (Connaught Place)", 28.6328, 77.2197, "Central", "Interchange"),
    ("new_delhi", "New Delhi (NDLS)", 28.6431, 77.2190, "Central", "Rail + metro"),
    ("patel_chowk", "Patel Chowk", 28.6229, 77.2144, "Central", "Metro station"),
    ("central_secretariat", "Central Secretariat", 28.6147, 77.2120, "Central", "Interchange"),
    ("khan_market", "Khan Market", 28.6025, 77.2295, "Central", "Metro station"),
    ("hauz_khas", "Hauz Khas", 28.5433, 77.2066, "South", "Interchange"),
    ("saket", "Saket", 28.5200, 77.2115, "South", "Metro station"),
    ("malviya_nagar", "Malviya Nagar", 28.5282, 77.2097, "South", "Metro station"),
    ("iiit_delhi", "IIIT-Delhi (Okhla)", 28.5453, 77.2731, "South East", "Institution / POI"),
    ("okhla_phase2", "Okhla Phase 2", 28.5525, 77.2751, "South East", "Metro station"),
    ("govindpuri", "Govindpuri", 28.5363, 77.2643, "South East", "Metro station"),
    ("kalkaji_mandir", "Kalkaji Mandir", 28.5494, 77.2591, "South East", "Interchange"),
    ("nehru_place", "Nehru Place", 28.5512, 77.2518, "South East", "Business district"),
    ("jamia", "Jamia Millia Islamia", 28.5625, 77.2802, "South East", "Metro station"),
    ("sarita_vihar", "Sarita Vihar", 28.5282, 77.2881, "South East", "Metro station"),
    ("botanical_garden", "Botanical Garden", 28.5653, 77.3345, "Noida", "Interchange"),
    ("noida18", "Noida Sector 18", 28.5707, 77.3260, "Noida", "City hub"),
    ("noida52", "Noida Sector 52", 28.5864, 77.3556, "Noida", "Metro station"),
    ("yamuna_bank", "Yamuna Bank", 28.6254, 77.2739, "East", "Interchange"),
    ("indraprastha", "Indraprastha", 28.6229, 77.2493, "East", "Metro station"),
    ("dwarka21", "Dwarka Sector 21", 28.5527, 77.0559, "South West", "Interchange / airport"),
    ("dwarka10", "Dwarka Sector 10", 28.5805, 77.0506, "South West", "Metro station"),
    ("dwarka", "Dwarka", 28.6197, 77.0731, "South West", "Metro station"),
    ("janakpuri_west", "Janakpuri West", 28.6291, 77.0780, "West", "Interchange"),
    ("moolchand", "Moolchand", 28.5900, 77.2374, "South", "Metro station"),
    ("ashram", "Ashram", 28.5756, 77.2523, "South East", "Metro station"),
    ("sarai_kale_khan", "Sarai Kale Khan", 28.5890, 77.2554, "South East", "Interchange"),
]

DEFAULT_HEADWAY_MIN: dict[Mode, float] = {
    "metro": 4.0,
    "bus": 9.0,
    "ondc_auto": 3.0,
    "walk": 0.0,
}


@dataclass(frozen=True)
class Link:
    """One traversable transition in the existential layer."""

    u: str
    v: str
    mode: Mode
    time_min: float
    fare_inr: float
    surface: SurfaceType = "pakka"
    crowding: float = 0.45
    safety: float = 0.75
    variance: float = 2.0
    line: str = ""
    underpass: bool = False


def _metro(
    u: str,
    v: str,
    minutes: float,
    fare: int,
    line: str,
    crowding: float = 0.65,
    variance: float = 1.6,
) -> Link:
    return Link(u, v, "metro", minutes, fare, "pakka", crowding, 0.9, variance, line)


def _bus(
    u: str,
    v: str,
    minutes: float,
    fare: int,
    route: str,
    surface: SurfaceType = "semi_pakka",
    crowding: float = 0.8,
    safety: float = 0.62,
    variance: float = 6.0,
    underpass: bool = False,
) -> Link:
    return Link(u, v, "bus", minutes, fare, surface, crowding, safety, variance, route, underpass)


def _auto(
    u: str,
    v: str,
    minutes: float,
    fare: int,
    surface: SurfaceType = "semi_pakka",
    safety: float = 0.72,
    variance: float = 4.0,
    underpass: bool = False,
) -> Link:
    return Link(u, v, "ondc_auto", minutes, fare, surface, 0.3, safety, variance, "ONDC auto", underpass)


def _walk(
    u: str,
    v: str,
    minutes: float,
    safety: float = 0.72,
    crowding: float = 0.5,
) -> Link:
    return Link(u, v, "walk", minutes, 0.0, "pakka", crowding, safety, 0.4, "Walk")


LINKS: list[Link] = [
    # ---------------- DMRC Yellow Line (Samaypur Badli → HUDA City Centre) ----
    _metro("rohini18", "kashmere_gate", 26, 40, "Yellow", 0.84, 1.9),
    _metro("kashmere_gate", "civil_lines", 3, 10, "Yellow", 0.55, 1.2),
    _metro("civil_lines", "vishwavidyalaya", 5, 15, "Yellow", 0.5, 1.2),
    _metro("kashmere_gate", "new_delhi", 6, 20, "Yellow", 0.82, 1.4),
    _metro("new_delhi", "rajiv_chowk", 3, 10, "Yellow", 0.9, 1.4),
    _metro("rajiv_chowk", "patel_chowk", 2, 10, "Yellow", 0.76, 1.1),
    _metro("patel_chowk", "central_secretariat", 2, 10, "Yellow", 0.7, 1.1),
    _metro("central_secretariat", "hauz_khas", 13, 30, "Yellow", 0.72, 1.6),
    _metro("hauz_khas", "malviya_nagar", 3, 10, "Yellow", 0.6, 1.2),
    _metro("malviya_nagar", "saket", 3, 10, "Yellow", 0.62, 1.2),
    # ---------------- Red Line feeder through north-west Delhi -----------------
    _metro("rithala", "rohini_east", 5, 15, "Red", 0.55, 1.3),
    _metro("rohini_east", "pitampura", 7, 20, "Red", 0.6, 1.4),
    _metro("rithala", "pitampura", 12, 30, "Red", 0.58, 1.7),
    _metro("pitampura", "netaji_subhash", 8, 20, "Red", 0.66, 1.4),
    _metro("netaji_subhash", "kashmere_gate", 17, 35, "Red", 0.76, 1.8),
    # ---------------- Blue Line ------------------------------------------------
    _metro("dwarka21", "dwarka10", 6, 20, "Blue", 0.45, 1.3),
    _metro("dwarka10", "dwarka", 7, 20, "Blue", 0.5, 1.3),
    _metro("dwarka", "janakpuri_west", 11, 25, "Blue", 0.6, 1.5),
    _metro("janakpuri_west", "rajiv_chowk", 24, 45, "Blue", 0.86, 1.9),
    _metro("rajiv_chowk", "indraprastha", 5, 15, "Blue", 0.8, 1.2),
    _metro("indraprastha", "yamuna_bank", 4, 15, "Blue", 0.68, 1.2),
    _metro("yamuna_bank", "noida18", 19, 40, "Blue", 0.82, 1.7),
    _metro("noida18", "botanical_garden", 3, 10, "Blue", 0.7, 1.1),
    _metro("botanical_garden", "noida52", 4, 10, "Blue", 0.5, 1.1),
    # ---------------- Magenta Line --------------------------------------------
    _metro("janakpuri_west", "hauz_khas", 33, 50, "Magenta", 0.62, 2.1),
    _metro("hauz_khas", "kalkaji_mandir", 13, 30, "Magenta", 0.7, 1.6),
    _metro("kalkaji_mandir", "jamia", 9, 25, "Magenta", 0.62, 1.5),
    _metro("jamia", "okhla_phase2", 3, 10, "Magenta", 0.55, 1.2),
    _metro("okhla_phase2", "botanical_garden", 12, 30, "Magenta", 0.6, 1.6),
    # ---------------- Violet Line ---------------------------------------------
    _metro("kashmere_gate", "central_secretariat", 14, 35, "Violet", 0.76, 1.7),
    _metro("central_secretariat", "khan_market", 4, 15, "Violet", 0.6, 1.2),
    _metro("khan_market", "moolchand", 9, 25, "Violet", 0.62, 1.5),
    _metro("moolchand", "nehru_place", 4, 15, "Violet", 0.6, 1.2),
    _metro("nehru_place", "kalkaji_mandir", 3, 10, "Violet", 0.58, 1.1),
    _metro("kalkaji_mandir", "govindpuri", 2, 10, "Violet", 0.56, 1.0),
    _metro("govindpuri", "okhla_phase2", 4, 15, "Violet", 0.56, 1.2),
    _metro("okhla_phase2", "sarita_vihar", 5, 15, "Violet", 0.55, 1.2),
    _metro("govindpuri", "sarita_vihar", 8, 20, "Violet", 0.54, 1.3),
    _metro("okhla_phase2", "jamia", 3, 10, "Violet", 0.55, 1.1),
    # ---------------- Pink / Orange / Aqua edges ------------------------------
    _metro("netaji_subhash", "ashram", 23, 45, "Pink", 0.58, 2.0),
    _metro("ashram", "sarai_kale_khan", 2, 10, "Pink", 0.5, 1.0),
    _metro("new_delhi", "dwarka21", 18, 60, "Orange", 0.55, 1.2),
    # ---------------- DTC / cluster bus corridors -----------------------------
    _bus("rohini18", "rithala", 14, 10, "DTC 114", "pakka", 0.7, 0.66, 4.5),
    _bus("rohini18", "netaji_subhash", 26, 15, "DTC 966", "semi_pakka", 0.82, 0.6, 6.5),
    _bus("rohini18", "kashmere_gate", 48, 25, "DTC 120", "semi_pakka", 0.88, 0.58, 7.5),
    _bus("rithala", "rohini_east", 8, 10, "DTC 114", "pakka", 0.68, 0.66, 4.0),
    _bus("rohini_east", "pitampura", 10, 10, "DTC 181", "pakka", 0.7, 0.66, 4.0),
    _bus("rohini_east", "netaji_subhash", 22, 15, "DTC 966", "semi_pakka", 0.82, 0.6, 6.5),
    _bus("rithala", "pitampura", 12, 10, "DTC 102", "pakka", 0.68, 0.66, 4.5),
    _bus("pitampura", "netaji_subhash", 9, 10, "DTC 181", "pakka", 0.7, 0.66, 4.0),
    _bus("netaji_subhash", "kashmere_gate", 20, 15, "DTC 234", "semi_pakka", 0.82, 0.6, 6.0),
    _bus("kashmere_gate", "new_delhi", 14, 10, "DTC 405", "pakka", 0.85, 0.63, 5.5),
    _bus("new_delhi", "rajiv_chowk", 12, 10, "DTC 440", "pakka", 0.86, 0.63, 5.0),
    _bus("kashmere_gate", "civil_lines", 10, 10, "DTC 102", "pakka", 0.66, 0.68, 4.0),
    _bus("vishwavidyalaya", "kashmere_gate", 18, 10, "DTC 106", "pakka", 0.7, 0.66, 4.5),
    _bus("rajiv_chowk", "hauz_khas", 26, 15, "DTC 522", "semi_pakka", 0.85, 0.6, 6.5),
    _bus("rajiv_chowk", "iiit_delhi", 45, 25, "DTC 493", "semi_pakka", 0.82, 0.58, 7.5),
    _bus("kashmere_gate", "iiit_delhi", 58, 30, "DTC 405A", "semi_pakka", 0.84, 0.57, 8.0),
    _bus("hauz_khas", "iiit_delhi", 24, 15, "DTC 511", "semi_pakka", 0.8, 0.6, 6.0),
    _bus("hauz_khas", "kalkaji_mandir", 20, 15, "DTC 427", "semi_pakka", 0.8, 0.6, 6.0),
    _bus("kalkaji_mandir", "iiit_delhi", 16, 10, "DTC 445", "semi_pakka", 0.78, 0.6, 5.5),
    _bus("okhla_phase2", "botanical_garden", 20, 15, "DTC 47A", "kaccha", 0.78, 0.56, 7.0, True),
    _bus("okhla_phase2", "sarita_vihar", 9, 10, "DTC 445", "semi_pakka", 0.76, 0.6, 5.0),
    _bus("sarita_vihar", "iiit_delhi", 14, 10, "DTC 445A", "semi_pakka", 0.76, 0.6, 5.5, True),
    _bus("dwarka21", "janakpuri_west", 20, 15, "DTC 764", "semi_pakka", 0.7, 0.64, 5.0),
    _bus("dwarka", "rajiv_chowk", 42, 25, "DTC 783", "semi_pakka", 0.86, 0.6, 7.0),
    _bus("noida18", "iiit_delhi", 38, 25, "DTC 347", "kaccha", 0.8, 0.55, 8.0, True),
    _bus("noida18", "botanical_garden", 8, 10, "DTC 391", "pakka", 0.75, 0.64, 4.5),
    _bus("saket", "hauz_khas", 11, 10, "DTC 512", "pakka", 0.72, 0.64, 4.5),
    _bus("saket", "khan_market", 26, 15, "DTC 548", "semi_pakka", 0.78, 0.61, 6.0),
    _bus("saket", "iiit_delhi", 28, 15, "DTC 523", "kaccha", 0.76, 0.55, 7.0, True),
    _bus("malviya_nagar", "hauz_khas", 7, 10, "DTC 535", "pakka", 0.68, 0.66, 3.5),
    _bus("sarai_kale_khan", "iiit_delhi", 18, 10, "DTC 433", "semi_pakka", 0.76, 0.6, 5.5),
    _bus("ashram", "iiit_delhi", 17, 10, "DTC 463", "semi_pakka", 0.76, 0.6, 5.5, True),
    _bus("nehru_place", "iiit_delhi", 15, 10, "DTC 445A", "semi_pakka", 0.75, 0.6, 5.0),
    _bus("noida18", "sarai_kale_khan", 32, 20, "DTC 392", "semi_pakka", 0.8, 0.59, 7.0),
    # ---------------- ONDC / app auto transfer links --------------------------
    _auto("rohini18", "rithala", 7, 60, "semi_pakka", 0.7, 3.0),
    _auto("rithala", "rohini_east", 6, 70, "semi_pakka", 0.7, 3.0),
    _auto("rohini_east", "pitampura", 12, 120, "semi_pakka", 0.7, 3.5),
    _auto("netaji_subhash", "rohini18", 24, 240, "semi_pakka", 0.7, 4.5),
    _auto("sarita_vihar", "okhla_phase2", 8, 80, "semi_pakka", 0.72, 3.5, True),
    _auto("sarita_vihar", "iiit_delhi", 12, 120, "semi_pakka", 0.7, 4.0, True),
    _auto("iiit_delhi", "okhla_phase2", 8, 80, "semi_pakka", 0.72, 3.5, True),
    _auto("iiit_delhi", "govindpuri", 9, 90, "semi_pakka", 0.7, 3.5, True),
    _auto("kalkaji_mandir", "iiit_delhi", 12, 120, "semi_pakka", 0.72, 4.0, True),
    _auto("noida18", "botanical_garden", 6, 70, "semi_pakka", 0.74, 3.0),
    _auto("noida18", "iiit_delhi", 30, 260, "kaccha", 0.66, 5.5, True),
    _auto("dwarka21", "dwarka10", 8, 90, "semi_pakka", 0.74, 3.5),
    _auto("dwarka", "janakpuri_west", 13, 130, "semi_pakka", 0.72, 4.0),
    _auto("janakpuri_west", "dwarka", 14, 140, "semi_pakka", 0.72, 4.0),
    _auto("hauz_khas", "iiit_delhi", 20, 210, "semi_pakka", 0.7, 4.5, True),
    _auto("saket", "iiit_delhi", 22, 230, "kaccha", 0.66, 5.0, True),
    _auto("kashmere_gate", "iiit_delhi", 38, 380, "semi_pakka", 0.7, 5.0, True),
    _auto("sarai_kale_khan", "iiit_delhi", 14, 150, "semi_pakka", 0.72, 4.0),
    _auto("ashram", "sarai_kale_khan", 8, 90, "semi_pakka", 0.73, 3.0),
    _auto("kalkaji_mandir", "nehru_place", 6, 70, "pakka", 0.75, 2.5),
    # ---------------- Walking / last-mile links -------------------------------
    _walk("rajiv_chowk", "new_delhi", 18, 0.66, 0.72),
    _walk("new_delhi", "rajiv_chowk", 20, 0.64, 0.75),
    _walk("hauz_khas", "malviya_nagar", 12, 0.7, 0.55),
    _walk("kalkaji_mandir", "nehru_place", 16, 0.68, 0.55),
    _walk("kashmere_gate", "civil_lines", 13, 0.7, 0.5),
    _walk("iiit_delhi", "okhla_phase2", 20, 0.66, 0.45),
    _walk("botanical_garden", "noida18", 15, 0.7, 0.55),
    _walk("dwarka10", "dwarka", 16, 0.72, 0.45),
    _walk("ashram", "sarai_kale_khan", 10, 0.68, 0.5),
    _walk("central_secretariat", "patel_chowk", 7, 0.78, 0.5),
    _walk("khan_market", "central_secretariat", 12, 0.76, 0.5),
    _walk("moolchand", "khan_market", 14, 0.72, 0.45),
    _walk("yamuna_bank", "indraprastha", 11, 0.62, 0.4),
    _walk("netaji_subhash", "pitampura", 13, 0.68, 0.5),
    _walk("saket", "malviya_nagar", 9, 0.7, 0.5),
    _walk("noida52", "botanical_garden", 8, 0.72, 0.4),
]


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in kilometres."""
    radius = 6371.0088
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = phi2 - phi1
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(a))


def _edge_attributes(link: Link, u: str, v: str, graph: nx.MultiDiGraph) -> dict[str, Any]:
    nu, nv = graph.nodes[u], graph.nodes[v]
    distance = haversine_km(nu["lat"], nu["lon"], nv["lat"], nv["lon"])
    return {
        "time_min": float(link.time_min),
        "fare_inr": float(link.fare_inr),
        "distance_km": round(distance, 2),
        "mode": link.mode,
        "surface_type": link.surface if link.mode != "metro" else "pakka",
        "base_crowding": max(0.0, min(1.0, link.crowding)),
        "base_safety": max(0.0, min(1.0, link.safety)),
        "headway_variance_min": float(link.variance),
        "headway_min": DEFAULT_HEADWAY_MIN[link.mode],
        "line": link.line or link.mode,
        "underpass": bool(link.underpass) and link.mode != "metro",
        "direction": f"{u}->{v}",
    }


def connectivity_report(graph: nx.MultiDiGraph) -> dict[str, Any]:
    """Programmatic reachability audit used at startup and in verification."""
    n = graph.number_of_nodes()
    ordered_pairs = n * (n - 1)
    reachable = 0
    for source in graph.nodes:
        reachable += len(nx.descendants(graph, source))
    missing_reverse = [
        (u, v, key)
        for u, v, key in graph.edges(keys=True)
        if not graph.has_edge(v, u, key)
    ]
    return {
        "nodes": n,
        "directed_edges": graph.number_of_edges(),
        "strongly_connected": nx.is_strongly_connected(graph),
        "isolated_nodes": sorted(nx.isolates(graph)),
        "weak_components": nx.number_weakly_connected_components(graph),
        "strong_components": nx.number_strongly_connected_components(graph),
        "ordered_pairs": ordered_pairs,
        "reachable_pairs": reachable,
        "unreachable_pairs": ordered_pairs - reachable,
        "missing_reverse_edge": missing_reverse[:10],
    }


def validate_connectivity(graph: nx.MultiDiGraph) -> dict[str, Any]:
    """Fail fast if any anchor cannot reach every other anchor.

    Every curated corridor is added in both directions by :func:`build_graph`,
    so a disconnected node means a missing link in ``LINKS`` rather than a
    router limitation. Catching it here keeps a dead-end station from shipping
    as a runtime "No feasible path" error.
    """
    report = connectivity_report(graph)
    if not report["strongly_connected"]:
        raise RuntimeError(
            "Graph is not strongly connected: "
            f"isolated={report['isolated_nodes']} "
            f"unreachable_od_pairs={report['unreachable_pairs']} "
            f"missing_reverse={report['missing_reverse_edge']}"
        )
    return report


def build_graph() -> nx.MultiDiGraph:
    """Construct the deterministic 35-node Delhi NCR base graph.

    A MultiDiGraph is required: the same pair of anchors can be connected by a
    metro line, a DTC route and a walking transfer simultaneously. Keeping them
    as parallel edges is what makes genuine multimodal Pareto trade-offs
    possible (the existential layer permits, it does not choose).
    """
    graph = nx.MultiDiGraph()
    for node_id, name, lat, lon, zone, kind in NODES:
        graph.add_node(node_id, id=node_id, name=name, lat=lat, lon=lon, zone=zone, kind=kind)

    for link in LINKS:
        if link.u not in graph or link.v not in graph:
            raise ValueError(f"Edge references unknown node: {link.u} -> {link.v}")
        edge_key = f"{link.mode}:{link.line or link.mode}"
        graph.add_edge(link.u, link.v, key=edge_key, **_edge_attributes(link, link.u, link.v, graph))
        graph.add_edge(link.v, link.u, key=edge_key, **_edge_attributes(link, link.v, link.u, graph))

    validate_connectivity(graph)

    graph.graph.update(
        {
            "name": "Delhi NCR multimodal subgraph",
            "version": GRAPH_VERSION,
            "source": GRAPH_SOURCE,
            "node_count": graph.number_of_nodes(),
            "edge_count": graph.number_of_edges(),
            "built_at": datetime.now(timezone.utc).isoformat(),
            "notes": "Curated DMRC / DTC / ONDC-auto / walking corridor graph. Static feeds cached in data/.",
        }
    )
    logger.info(
        "Built %s: %d nodes, %d directed edges",
        GRAPH_SOURCE,
        graph.number_of_nodes(),
        graph.number_of_edges(),
    )
    return graph


# --------------------------------------------------------------------------- #
# GTFS static feed cache (best-effort, never blocks routing)
# --------------------------------------------------------------------------- #

_gtfs_state: dict[str, Any] = {
    "status": "idle",
    "detail": "Static feeds not requested yet.",
    "started_at": None,
    "finished_at": None,
    "files": {},
}
_gtfs_lock = threading.Lock()
_gtfs_started = False
_zip_summary_cache: dict[str, tuple[float, dict[str, int]]] = {}


def _download_file(url: str, dest: Path, timeout: tuple[float, float] = (4.0, 45.0)) -> int:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    written = 0
    with requests.get(url, stream=True, timeout=timeout) as response:
        response.raise_for_status()
        with tmp.open("wb") as handle:
            for chunk in response.iter_content(chunk_size=262_144):
                if chunk:
                    handle.write(chunk)
                    written += len(chunk)
    if written < 10_000:
        tmp.unlink(missing_ok=True)
        raise ValueError(f"Suspiciously small download ({written} bytes) from {url}")
    tmp.replace(dest)
    return written


def summarise_gtfs_zip(path: Path) -> dict[str, int]:
    """Count stops and routes inside a GTFS archive (cached by mtime)."""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return {}
    cached = _zip_summary_cache.get(path.name)
    if cached and cached[0] == mtime:
        return cached[1]
    summary: dict[str, int] = {}
    try:
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
            for filename, key in (("stops.txt", "stops"), ("routes.txt", "routes"), ("trips.txt", "trips")):
                if filename not in names:
                    continue
                with archive.open(filename) as handle:
                    lines = sum(1 for _ in handle)
                summary[key] = max(0, lines - 1)
    except (zipfile.BadZipFile, OSError) as exc:
        logger.warning("Could not read GTFS archive %s: %s", path.name, exc)
        summary["error"] = 1
    _zip_summary_cache[path.name] = (mtime, summary)
    return summary


def _ensure_gtfs_cache_job() -> None:
    files: dict[str, Any] = {}
    downloaded = 0
    with _gtfs_lock:
        _gtfs_state["status"] = "downloading"
        _gtfs_state["started_at"] = datetime.now(timezone.utc).isoformat()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    for filename, meta in GTFS_FEEDS.items():
        dest = DATA_DIR / filename
        try:
            if dest.exists() and dest.stat().st_size > 10_000:
                source = "cache"
            else:
                _download_file(meta["url"], dest)
                downloaded += 1
                source = "downloaded"
            files[filename] = {
                "label": meta["label"],
                "status": source,
                "size_mb": round(dest.stat().st_size / 1_048_576, 2),
                "summary": summarise_gtfs_zip(dest),
            }
        except Exception as exc:  # network is optional; routing must never fail
            logger.info("GTFS cache miss for %s: %s", filename, exc)
            files[filename] = {
                "label": meta["label"],
                "status": "unavailable",
                "size_mb": round(dest.stat().st_size / 1_048_576, 2) if dest.exists() else 0.0,
                "summary": {},
                "detail": str(exc)[:160],
            }
    with _gtfs_lock:
        _gtfs_state["files"] = files
        _gtfs_state["finished_at"] = datetime.now(timezone.utc).isoformat()
        available = [f for f in files.values() if f["status"] != "unavailable"]
        _gtfs_state["status"] = "ready" if available else "fallback"
        _gtfs_state["detail"] = (
            f"{len(available)} feed(s) cached in data/"
            if available
            else "Static feeds unavailable — using built-in 35-node graph."
        )
        _gtfs_state["downloaded"] = downloaded


def ensure_gtfs_cache(background: bool = True, force: bool = False) -> None:
    """Download missing DMRC / DTC archives without delaying app startup."""
    global _gtfs_started
    if force:
        _gtfs_started = False
    if _gtfs_started:
        return
    _gtfs_started = True
    if background:
        thread = threading.Thread(target=_ensure_gtfs_cache_job, name="gtfs-cache", daemon=True)
        thread.start()
    else:
        _ensure_gtfs_cache_job()


def feed_cache_status() -> dict[str, Any]:
    """Serialisable snapshot of the static-feed cache + graph provenance."""
    with _gtfs_lock:
        state = dict(_gtfs_state)
        state["files"] = {k: dict(v) for k, v in state.get("files", {}).items()}
    state["data_dir"] = str(DATA_DIR)
    state["graph_source"] = GRAPH_SOURCE
    state["graph_version"] = GRAPH_VERSION
    state["curated_nodes"] = len(NODES)
    return state


def current_ist_hour() -> int:
    """Hour of day in IST without requiring tzdata on Windows."""
    from datetime import timedelta

    return (datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)).hour
