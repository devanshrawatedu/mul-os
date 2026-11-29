# MUL-OS · Delhi NCR Multimodal Pareto Routing Engine

**Mobility Unification Layer** — a stateless, preference-driven mobility intelligence layer over a layered urban graph. Built from the MUL-OS architectural RFC (v0.2) as a runnable research MVP.

Most navigation tools answer *“how do I get there fastest?”* and hide everything else. MUL-OS answers *“what journey best fits my values?”* It returns the genuine **Pareto frontier** of Delhi NCR journeys across four objectives, then ranks it with a weight vector that exists only for the duration of your request.

- **No accounts. No stored trips. No server-side preference profiles.**
- **4 objectives:** effective time, fare, crowding/safety discomfort, road-surface + schedule-variance risk.
- **Live GTFS-Realtime** from Delhi OTD, with cached and simulated fallbacks.
- **35-node DMRC / DTC / ONDC-auto / walking subgraph** covering Rohini, Kashmere Gate, Rajiv Chowk, Hauz Khas, Kalkaji Mandir, IIIT-Delhi, Dwarka Sec-21 and Noida Sec-18.
- Requires **Python 3.11+**.

---

## Quick start

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
source .venv/bin/activate

pip install -r requirements.txt
uvicorn main:app --reload
```

Open **http://127.0.0.1:8000**.

That is enough. The demo OTD key ships in `.env.example`; `main.py` loads `.env` first and falls back to `.env.example`, so the app is runnable on first launch without extra configuration. To use your own key:

```bash
cp .env.example .env
# edit OTD_API_KEY / OTD_RT_URL
```

### Environment

| Variable | Default | Purpose |
|---|---|---|
| `OTD_API_KEY` | demo key in `.env.example` | Delhi Open Transit Data key |
| `OTD_RT_URL` | `https://otd.delhi.gov.in/api/realtime/VehiclePositions.pb` | GTFS-RT vehicle positions |
| `MULOS_DOWNLOAD_GTFS` | `1` | Background download of DMRC/DTC static archives into `data/` |
| `MULOS_REALTIME` | `1` | Set `0` to skip live OTD calls and use cached/simulated data |
| `OTD_REFRESH_SECONDS` | `75` | Live snapshot TTL |

---

## Architecture

```
static/index.html          single-page dashboard (Leaflet via CDN, CSS stacked bars)
        │
        │  GET /api/nodes · GET /api/realtime-status
        │  POST /api/route · GET /api/benchmark
        ▼
main.py                    stateless FastAPI surface + benchmark harness
        │
        ├── layers.py          independent measurements L_i = f(x, y, t)
        ├── pareto_router.py   NAMOA*-style Pareto label setting + exam buffers
        ├── graph_builder.py   existential base graph + GTFS static cache
        └── otd_realtime.py    live → cached .pb → deterministic simulation
```

The separation mirrors the RFC:

1. **Base graph (existential):** what physically exists — stations, corridors, transfer links.
2. **Measurement layers:** time-of-day, weather, and realtime headway/variance are applied per query. They never mutate topology.
3. **Preference field:** weights are supplied with the request and discarded; the browser owns the persistent copy.
4. **Transparency:** every route exposes exact percentage contributions.

### Graph

The curated graph is deterministic, so the demo is instant and works offline:

- **35 nodes** / **110 undirected links** (220 directed edges), modelled as a `MultiDiGraph`.
- Connectivity invariant: every corridor is added in both directions and `build_graph()` fails fast unless `nx.is_strongly_connected(G)` is true (all 1,190 ordered OD pairs reachable).
- Parallel links are intentional: the same station pair can be connected by a metro line, a DTC route and a walking transfer. Dropping them would erase multimodal trade-offs.
- Edge attributes: `time_min`, `fare_inr`, `distance_km` (haversine), `mode`, `surface_type`, `base_crowding`, `base_safety`, `headway_variance_min`, `headway_min`, `line`, `underpass`.
- Modes: `metro` (Yellow, Blue, Red, Magenta, Violet, Pink, Orange), `bus` (DTC corridors), `ondc_auto`, `walk`.

### Static GTFS cache (`data/`)

On first startup a daemon thread downloads:

- `https://raw.githubusercontent.com/reclaimchennai/India_GTFS/main/delhi/metro-dmrc.zip`
- `.../delhi/bus.zip`

Archives are cached in `data/`; stop/route/trip counts surface in `GET /api/realtime-status`. Routing uses the curated 35-node topology by design — this is the RFC’s “gracefully bootstrap a realistic subgraph so the app runs out of the box in seconds, even offline” path. A missing or failed download never affects routing.

### Realtime

`otd_realtime.py` requests `OTD_RT_URL?key=OTD_API_KEY` with a 5-second timeout, parses the protobuf with `gtfs-realtime-bindings`, and counts active vehicles per route. It derives:

- median vehicles per active route,
- an estimated headway,
- an operational dispersion / delay-variance figure,
- `bus_wait_factor` and `bus_variance_factor` for the bus measurement layer.

Resolution order:

1. **live** OTD feed,
2. **cache** — last successful `data/vehicle_positions.pb` (< 24 h),
3. **simulated** — deterministic peak/afternoon/late-night activity.

Metro measurements are not distorted by the bus feed. The UI shows `LIVE`, `CACHED`, or `SIMULATED`.

---

## Routing engine

### Four-dimensional cost vector

```
[ effective_time_min , fare_inr , discomfort , risk ]
```

- `effective_time` = base time × time-of-day × weather + boarding wait + expected delay.
- `discomfort` = crowding exposure + safety disutility + mode discomfort.
- `risk` = surface/underpass/weather risk + schedule-variance risk.

Waiting is charged **once per boarding**, not once per station. Labels therefore carry `(node, last_ride)` state so a journey already on a line can continue without paying another platform wait.

### Pareto label setting

`pareto_router.py` runs a label-setting search (NAMOA*-style dominance pruning, no scalarisation during search):

- Non-dominated labels are kept per `(node, last_ride)` state.
- A label is pruned when another is no worse in all four objectives and strictly better in one.
- Simple paths are enforced (`MAX_PATH_EDGES = 22`); safety caps: 24 labels per state, 60k expansions.
- Queue ordering adds a haversine lower bound on remaining time (A*-style) so long cross-NCR trips settle quickly.
- A single-objective Dijkstra fallback is always available: if the frontier is exhausted or an expansion cap is hit, the exhaustive fastest path is returned instead of "No feasible path".
- The destination frontier is pruned globally across states.
- 3–5 distinct journeys are surfaced, anchored on the best weighted, cheapest, fastest, calmest and lowest-risk candidates, with full mode+line path deduplication.

The preference vector is applied **after** the frontier exists, so ranking can change instantly without rebuilding or re-searching the graph.

### Explainability

For the human-facing weighted cost, dimensions are scaled to comparable units:

```
score = 100 × ( w_time·time/90 + w_fare·fare/100
              + w_comfort·discomfort/80 + w_road·risk/60 )
```

Each route returns `contributions` as exact percentages of that score plus the raw `contribution_points`. The UI renders them as a stacked bar.

### Baseline comparison

A separate one-dimensional Dijkstra pass (“fastest effective moving time only”) produces the naive standard-maps route. Both routes are scored under the same user weights, and `/api/route` returns `comparison.delta` plus a plain-language headline, for example:

> MUL-OS adds 9 min, cuts road/variance risk by 4.9, cuts discomfort by 31.2, saves ₹125.

### Exam / hard-deadline mode

When `lateness_tolerance="strict_exam"`:

```
tail_buffer = 1.65 × sqrt(Σ per-leg variance²)
coupling    = Σ transfers [2.5 + 0.9·min(prev_var, next_var) + bus/auto surcharge]
buffer      = min(45 min, tail_buffer + coupling)
safe_departure = target_arrival − duration − buffer
latest_departure = safe_departure + buffer
```

The 1.65 multiplier is a ~97.5% one-sided service level. Transfer coupling penalises tight bus/auto connections. The response includes a per-route `safe_departure` window; the UI shows it on the summary card and every route card. `flexible` tolerance keeps the deadline context but uses expected values.

---

## API

### `GET /api/nodes`

Graph metadata, all 35 stations, quick presets, mode colours and default weights.

### `GET /api/realtime-status`

Live/cached/simulated feed snapshot, top routes by active vehicles, derived headway/variance factors, and static GTFS cache status.

### `POST /api/route`

```json
{
  "source": "rohini18",
  "target": "iiit_delhi",
  "weights": { "time": 0.4, "fare": 0.15, "comfort": 0.25, "road": 0.2 },
  "time_regime": "peak_morning",
  "weather_regime": "normal",
  "exam_mode": true,
  "target_arrival_time": "09:30",
  "lateness_tolerance": "strict_exam"
}
```

`time_regime` ∈ `peak_morning | afternoon | late_night`; `weather_regime` ∈ `normal | monsoon`. Weights are normalised server-side; an all-zero vector becomes equal weights.

Response highlights:

```jsonc
{
  "routes": [
    {
      "id": "route-…",
      "label": "Yellow/Violet metro + ONDC auto · 2 transfers",
      "segments": [ /* map-ready coordinates + mode/line per segment */ ],
      "metrics": { "time_min": 89.1, "fare_inr": 255, "discomfort": 138.7, "risk": 17.0, "transfers": 2 },
      "contributions": { "time": 41.2, "fare": 22.7, "comfort": 26.4, "road": 9.7 },
      "exam": { "buffer_min": 21.5, "window": { "recommended_departure": "07:01", … } },
      "score": 99.01,
      "badges": ["Fastest", "Your weighted pick"]
    }
  ],
  "naive": { /* standard-maps baseline */ },
  "comparison": { "delta": { … }, "headline": "MUL-OS …" },
  "meta": { "frontier_size": 47, "returned": 5, "elapsed_ms": 36.7, "algorithm": "Pareto label-setting …" }
}
```

### `GET /api/benchmark`

Runs five fixed Delhi NCR OD pairs against three strategies:

1. **Naive ETA only** — single-objective baseline.
2. **MUL-OS balanced** — weights `0.30 / 0.20 / 0.30 / 0.20`.
3. **MUL-OS exam-safe** — safety-heavy weights, strict 09:30 deadline.

Returns a table-ready payload with per-pair time/fare/risk, risk deltas, exam buffers, safe departures, and p50/p95 latency. Results are cached for 120 seconds per context.

### `GET /api/graph`

Read-only debug dump of nodes and every directed parallel edge.

---

## Performance

The 5-pair benchmark performs 10 full frontier searches (balanced + exam) and measures each router call. Reference run on the development machine (Windows, Python 3.14):

- benchmark router **p50 ≈ 44 ms**, **p95 ≈ 72 ms**
- all-pairs sweep (1,190 ordered OD pairs) **p50 ≈ 52 ms**, **p95 ≈ 115 ms**, zero failures
- end-to-end HTTP route **p95 ≈ 111 ms** (including JSON serialisation and a local loopback request)
- requirement: **p95 < 150 ms**

Latency is data-dependent: the north-west ↔ south-east corridors produce ~47 frontier labels, while short hops produce 3–10 and run faster. The API exposes the measured `elapsed_ms` and the benchmark exposes `under_150ms_p95` rather than hiding it.

---

## Frontend

`static/index.html` is a single self-contained page (no build step):

- Inter + JetBrains Mono, light editorial research layout.
- Source/destination dropdowns with zone grouping, swap, and three quick Delhi presets.
- Time-of-day segmented control, monsoon toggle, exam/hard-deadline controls.
- Four preference sliders; values persist in `localStorage` under `mulos.weights.v1`.
- **“Prefer this route”** nudges local weights toward that route’s relative strengths (time, fare, comfort, road), renormalises them, and reruns the query. The badge **“Stateless Server · Preferences Adapted Locally”** appears in the preference panel (and on the adapted route). Nothing is sent except the ephemeral request body.
- Leaflet map: selected route colour-coded by mode, faint non-selected frontier routes, transfer markers, mode legend, clickable segment popups.
- Stacked explainability bars and a naive-vs-MUL-OS comparison card.
- Benchmark table with five OD pairs and p95 accounting.

Leaflet, CARTO tiles and Google Fonts load from CDNs. If Leaflet is unavailable the map degrades to a placeholder; routing and tables still work.

---

## Project layout

```
.
├── main.py               FastAPI app, validation, benchmark
├── graph_builder.py      35-node MultiDiGraph + GTFS cache/download
├── layers.py             time/weather/realtime measurement layers
├── pareto_router.py      4-D Pareto label setting, exam buffers, scoring
├── otd_realtime.py       GTFS-RT parser, cache, simulation
├── static/index.html     dashboard
├── data/                 downloaded GTFS zips + realtime .pb cache (git-ignored)
├── requirements.txt
├── .env.example
└── MUL-OS-RFC.pdf        source architectural RFC
```

`data/` is created automatically. Archives and `.pb` snapshots are git-ignored; delete the folder to force a clean re-download.

---

## Limitations / non-goals

- The routed topology is a **35-node demonstration subgraph**, not a complete Delhi network; the GTFS archives are cached as supporting data, not converted into a city-scale routable graph.
- The five demonstrated OD pairs return 5 non-dominated routes each. Very short adjacent-station pairs can legitimately have fewer than three when one mode strictly dominates; the API returns only genuine non-dominated journeys.
- Headway and delay figures are derived from aggregate vehicle counts, not stop-level GTFS-RT trip updates.
- Fares are static estimates; ONDC auto prices are illustrative.
- Exam buffers are a transparent heuristic (variance + transfer coupling), not a learned arrival distribution.
- No persistence, accounts, sponsorship, or behavioural analytics — by architectural constraint.

---

## Planned Rust (PyO3) migration

The Python MVP is intentionally a correctness and interaction reference. City-scale GTFS (all ~6,800 DTC stops, full trip patterns, multi-day calendars) turns the label frontier into the bottleneck. The planned migration:

1. **Rust core via PyO3** — CSR adjacency, compact 4-D label storage, SIMD-friendly dominance checks, binary-heap label setting.
2. **Incremental realtime layer** — update only affected edges/headways instead of re-measuring the graph.
3. **Frontier cache keyed by `(OD, context)`** — weights stay outside the cache because ranking is post-search.
4. **Python remains the API/orchestration layer**, keeping the stateless contract and the current JSON shape unchanged.

The measurement-layer and routing interfaces are deliberately separated so the Rust core can replace `pareto_frontier()` without touching FastAPI, the layer semantics, or the frontend.

---
