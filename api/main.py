"""
GRIME API — FastAPI backend
Serves scored candidate sites, score breakdowns, and real-time updates via WebSocket.

Run: uvicorn api.main:app --reload --port 8000
"""

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
import json
import asyncio
from pathlib import Path
from typing import Optional
import os
import time

load_dotenv()

app = FastAPI(
    title="GRIME API",
    description="Garbage River Interception and Modeling Engine",
    version="4.11.0",
    docs_url="/api/swagger",
    redoc_url="/api/redoc",
)

# CORS (M8). Open by default for the public-data local demo. Before grime.world
# serves this API publicly, set GRIME_ALLOWED_ORIGIN (comma-separated) to lock it
# to the deploy origin(s) instead of "*".
_allowed = os.getenv("GRIME_ALLOWED_ORIGIN", "").strip()
_origins = [o.strip() for o in _allowed.split(",") if o.strip()] or ["*"]
# Region geojsons now carry the full baked waterway network (~1-2 MB raw for a
# metro); gzip cuts that ~8-10x on the wire (also compresses places.json).
# Level 5: about a quarter of level 9's CPU on places.json for ~4% more bytes.
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5)


class EdgeMiddleware:
    """Upgrade proxied http:// visits to https and set the security headers.

    The upgrade keys on the platform router's X-Forwarded-Proto, which local
    runs never send. /healthz is exempt so probes always get a direct answer.
    """

    # The Mapbox token is URL-restricted, so the browser must keep sending an
    # origin referrer (never no-referrer).
    HEADERS = {
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "SAMEORIGIN",
        "Referrer-Policy": "strict-origin-when-cross-origin",
    }

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).update(self.HEADERS)
            await send(message)

        app = self.app
        request = Request(scope)
        if (request.headers.get("x-forwarded-proto") == "http"
                and scope["path"] != "/healthz"):
            app = RedirectResponse(str(request.url.replace(scheme="https")), 308)
        await app(scope, receive, send_with_headers)


app.add_middleware(EdgeMiddleware)
# Added last, so it is outermost: a cross-origin caller of an http:// API URL
# can only follow the upgrade redirect if that carries the CORS headers too.
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Data paths ───────────────────────────────────────────────────────
# Resolve relative to the project root (one level up from api/)
BASE_DIR = Path(__file__).resolve().parent.parent
MOCK_DIR = BASE_DIR / "mock_data"

# Data changes only on deploy: reuse a copy briefly, then revalidate (ETag/304).
DATA_CACHE_CONTROL = "public, max-age=300, must-revalidate"

# Cache loaded candidates in memory, with the mtime of the file they came from
_candidates_cache = None
_candidates_mtime_ns = None


def load_candidates(force_mock=False):
    """Load the scored candidates GeoJSON — ``candidates.geojson``, the frozen
    live-pipeline output (fix-pass-2 Phase 5 removed the phantom
    ``scored_candidates.geojson`` override slot that nothing ever wrote).
    """
    global _candidates_cache, _candidates_mtime_ns
    if _candidates_cache is not None and not force_mock:
        return _candidates_cache

    paths = [
        MOCK_DIR / "candidates.geojson",
    ]
    for p in paths:
        if p.exists():
            mtime_ns = p.stat().st_mtime_ns
            with open(p) as f:
                _candidates_cache = json.load(f)
            _candidates_mtime_ns = mtime_ns
            print(f"Loaded candidates from {p}")
            return _candidates_cache

    # No data at all — serve an empty collection, but say so loudly instead of
    # letting every endpoint silently report zero candidates.
    print(f"[warn] no candidates file found under {MOCK_DIR} — serving an "
          "empty FeatureCollection (run scripts/score_candidates.py, or "
          "restore mock_data/candidates.geojson)")
    return {"type": "FeatureCollection", "features": []}


def refresh_candidates():
    """Reload the candidates if the file changed since it was read. While the
    file is missing or half-written, the data already loaded stays in use."""
    global _candidates_cache, _candidates_mtime_ns
    path = MOCK_DIR / "candidates.geojson"
    try:
        mtime_ns = path.stat().st_mtime_ns
        if _candidates_cache is not None and mtime_ns == _candidates_mtime_ns:
            return
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        print(f"[warn] candidates not reloaded from {path}: {e}")
        return
    _candidates_cache, _candidates_mtime_ns = data, mtime_ns


_file_server = StaticFiles(directory=str(BASE_DIR))


def serve_file(path, request, cache_control, media_type=None):
    """Serve a file from disk, answering conditional requests with a 304
    (If-None-Match, then If-Modified-Since). ``path`` must be trusted.

    The headers and body come from one open handle, so a file replaced
    mid-request still goes out whole. Range is ignored: the gzip middleware
    would compress a slice of the uncompressed file."""
    with open(path, "rb") as f:
        response = _file_server.file_response(path, os.fstat(f.fileno()), request.scope)
        if response.status_code != 304:
            body = b"" if request.method == "HEAD" else f.read()
            response = Response(body, headers=dict(response.headers))
            response.headers["Accept-Ranges"] = "none"
            if media_type:
                response.headers["Content-Type"] = media_type
    response.headers["Cache-Control"] = cache_control
    return response


# ── REST Endpoints ───────────────────────────────────────────────────

@app.api_route("/healthz", methods=["GET", "HEAD"], include_in_schema=False)
async def healthcheck():
    """Lightweight liveness check for the hosting platform."""
    return {"status": "ok"}


@app.get("/api/config")
def get_config():
    token = os.getenv("MAPBOX_TOKEN", "")
    if not token:
        raise HTTPException(status_code=500, detail="Mapbox token not configured")
    return {"mapbox_token": token}


@app.get("/dashboard/config.js", include_in_schema=False)
def get_dashboard_config():
    """Serve deployment config without requiring a tracked token file."""
    token = os.getenv("MAPBOX_TOKEN", "")
    return Response(
        content=f"const MAPBOX_TOKEN = {json.dumps(token)};\n",
        media_type="application/javascript",
        headers={"Cache-Control": "no-store"},
    )


def _numeric_property(feature, key):
    """A feature's numeric property value, or None if absent, null or non-numeric."""
    v = (feature.get("properties") or {}).get(key)
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


@app.get("/api/candidates")
async def get_candidates(
    min_score: Optional[float] = Query(None, description="Minimum composite score"),
    top_n: Optional[int] = Query(None, ge=0, description="Return top N candidates"),
    subscore: Optional[str] = Query(None, description="Sort by this sub-score instead"),
):
    """
    Return all scored candidate sites as GeoJSON.
    Optional filters: min_score, top_n, subscore sort.
    """
    data = load_candidates()
    # Sorting must not mutate the shared cache (list copied before sort).
    features = list(data.get("features", []))

    # Checked before filtering, so a high min_score cannot make a real field
    # look unknown.
    if subscore and features and all(
        _numeric_property(f, subscore) is None for f in features
    ):
        raise HTTPException(status_code=422, detail="unknown subscore field")

    if min_score is not None:
        features = [
            f for f in features
            if (_numeric_property(f, "composite_score") or 0) >= min_score
        ]

    sort_key = subscore or "composite_score"

    def sort_value(f):
        v = _numeric_property(f, sort_key)
        return float("-inf") if v is None else v  # nulls last

    features.sort(key=sort_value, reverse=True)

    if top_n is not None:
        features = features[:top_n]

    return {
        "type": "FeatureCollection",
        "features": features,
        "metadata": {
            "total": len(features),
            "sort_by": sort_key,
            # A feature's durable identifier is its `rank` property (1-based,
            # by composite score in the shipped dataset) — list positions in a
            # sorted/filtered response are NOT identifiers.
            "id_field": "rank",
            "detail_endpoint": "/api/candidates/{rank}",
        },
        # Dataset-level honesty passthrough (fix-pass-2 Phase 4 / plan P3.5):
        # the source file's note + per-parameter live/fallback provenance block
        # travel with the data, so an integrator can always tell which of the
        # 27 parameters were live in the run that produced these scores.
        "note": data.get("note"),
        "provenance": data.get("provenance"),
    }


@app.get("/api/candidates/{candidate_id}")
async def get_candidate_detail(candidate_id: int):
    """Return detailed score breakdown for a single candidate.

    ``candidate_id`` is the candidate's ``rank`` property (1-based; rank 1 =
    highest composite in the shipped dataset), NOT a position in the (re-
    sortable) /api/candidates list. ``segment_id`` cannot serve as the key:
    several candidates can sit on the same stream segment.
    """
    data = load_candidates()
    features = data.get("features", [])

    feature = next(
        (f for f in features
         if f.get("properties", {}).get("rank") == candidate_id),
        None,
    )
    if feature is None:
        return JSONResponse(status_code=404, content={
            "error": "Candidate not found",
            "hint": "candidate_id is the feature's 'rank' property "
                    f"(1-based); this dataset has {len(features)} candidates",
        })

    props = feature.get("properties", {})

    breakdown = {
        "candidate_id": candidate_id,
        "rank": props.get("rank"),
        "segment_id": props.get("segment_id"),
        "composite_score": props.get("composite_score", 0),
        "subscores": {
            "generation": {
                "score": props.get("generation_score", 0),
                "weight": 0.30,
                "parameters": {
                    k: props.get(k, 0)
                    for k in [
                        "population_density", "impervious_pct", "road_density_km_km2",
                        "tri_facility_density", "npdes_points", "cso_density",
                        "litter_complaint_density",
                    ]
                },
            },
            "flow": {
                "score": props.get("flow_score", 0),
                "weight": 0.25,
                "parameters": {
                    k: props.get(k, 0)
                    for k in [
                        "usgs_mean_q_cfs", "flow_velocity_ms", "stream_order",
                        "catchment_area_km2", "flood_q10_cfs", "seasonal_cv",
                        "runoff_coeff_C",
                    ]
                },
            },
            "impact": {
                "score": props.get("impact_score", 0),
                "weight": 0.30,
                "parameters": {
                    k: props.get(k, 0)
                    for k in [
                        "water_intake_score", "protected_area_score", "ej_index",
                        "estuary_dist_km", "beach_dist_km", "tourism_amenity_density",
                        "superfund_score",
                    ]
                },
            },
            "feasibility": {
                "score": props.get("feasibility_score", 0),
                "weight": 0.15,
                "parameters": {
                    k: props.get(k, 0)
                    for k in [
                        "road_access_score", "channel_width_score",
                        "velocity_feasibility", "land_ownership",
                        "bank_slope_score", "bridge_proximity_bonus",
                    ]
                },
            },
        },
        "location": feature.get("geometry", {}).get("coordinates", []),
    }

    return breakdown


NOMINAL_PARAMETER_WEIGHTS = {
    "generation": {
        "population_density": 0.18, "impervious_pct": 0.20,
        "road_density_km_km2": 0.10, "tri_facility_density": 0.18,
        "npdes_points": 0.12, "cso_density": 0.12,
        "litter_complaint_density": 0.10,
    },
    "flow": {
        "usgs_mean_q_cfs": 0.22, "flow_velocity_ms": 0.16,
        "stream_order": 0.14, "catchment_area_km2": 0.18,
        "flood_q10_cfs": 0.14, "seasonal_cv": 0.10,
        "runoff_coeff_C": 0.06,
    },
    "impact": {
        "water_intake_score": 0.22, "protected_area_score": 0.16,
        "ej_index": 0.18, "estuary_dist_km": 0.14,
        "beach_dist_km": 0.12, "tourism_amenity_density": 0.10,
        "superfund_score": 0.08,
    },
    "feasibility": {
        "road_access_score": 0.25, "channel_width_score": 0.20,
        "velocity_feasibility": 0.20, "land_ownership": 0.15,
        "bank_slope_score": 0.10, "bridge_proximity_bonus": 0.10,
    },
}


def compute_effective_weights(features):
    """Mirror core.scoring.compute_subscore's constant-column handling: a
    parameter that is constant (or missing) across the served dataset is
    dropped and the surviving weights renormalized — so its effective weight
    on the served scores is 0.0. Returns (effective_weights, inert_params),
    or (None, None) when there is no data to derive them from."""
    if not features:
        return None, None
    effective, inert = {}, {}
    for fam, weights in NOMINAL_PARAMETER_WEIGHTS.items():
        varying = {}
        for param, w in weights.items():
            values = {f.get("properties", {}).get(param) for f in features}
            if len(values) > 1:
                varying[param] = w
        total = sum(varying.values())
        effective[fam] = {
            p: (round(w / total, 6) if p in varying and total else 0.0)
            for p, w in weights.items()
        }
        inert[fam] = sorted(p for p in weights if p not in varying)
    return effective, inert


@app.get("/api/weights")
async def get_weights():
    """Return scoring weights — both nominal (the model.json design weights)
    and effective (what actually drove the served dataset).

    core.scoring drops constant columns and renormalizes the survivors, so a
    parameter that was a constant fallback in the served run (dead endpoint,
    single-gauge broadcast, ...) contributed nothing regardless of its design
    weight. `parameter_weights` keeps the nominal values for backward
    compatibility; read `parameter_weights_effective` to understand the
    served scores.
    """
    effective, inert = compute_effective_weights(
        load_candidates().get("features", [])
    )
    return {
        "subscore_weights": {
            "generation": 0.30,
            "flow": 0.25,
            "impact": 0.30,
            "feasibility": 0.15,
        },
        "parameter_weights": NOMINAL_PARAMETER_WEIGHTS,
        "parameter_weights_note": (
            "Nominal design weights (match model.json). See "
            "parameter_weights_effective for what drove the served scores."
        ),
        "parameter_weights_effective": effective,
        "inert_parameters": inert,
        "effective_note": (
            "Effective weights after core.scoring dropped constant columns "
            "and renormalized the survivors for the currently served "
            "dataset; inert_parameters lists the dropped (constant-fallback) "
            "parameters per family. flow_velocity_ms enters the Flow "
            "sub-score through a peaked transport-favorability curve, not "
            "raw (see model.json)."
        ),
    }


@app.get("/api/stats")
async def get_stats():
    """Return summary statistics of the scored candidates."""
    data = load_candidates()
    features = data.get("features", [])

    if not features:
        return {"total": 0}

    scores = [f.get("properties", {}).get("composite_score", 0) for f in features]

    return {
        "total_candidates": len(features),
        "score_range": [min(scores), max(scores)],
        "score_mean": sum(scores) / len(scores),
        "top_5": [
            {
                "rank": f.get("properties", {}).get("rank", i + 1),
                "segment_id": f.get("properties", {}).get("segment_id"),
                "score": f.get("properties", {}).get("composite_score", 0),
                "location": f.get("geometry", {}).get("coordinates", []),
                "generation": f.get("properties", {}).get("generation_score", 0),
                "flow": f.get("properties", {}).get("flow_score", 0),
                "impact": f.get("properties", {}).get("impact_score", 0),
                "feasibility": f.get("properties", {}).get("feasibility_score", 0),
            }
            for i, f in enumerate(
                sorted(features, key=lambda x: x.get("properties", {}).get("composite_score", 0), reverse=True)[:5]
            )
        ],
    }


# ── Multi-region scored datasets (mock_data/regions/) ───────────────

import re as _re

REGIONS_DIR = MOCK_DIR / "regions"
_regions_index_cache = None
_region_candidates_cache = {}  # unused: regions are read from disk (tests patch the name)

_SLUG_RE = _re.compile(r"[a-z0-9-]{1,64}")


@app.get("/api/regions")
async def get_regions(request: Request = None):
    """Index of precomputed real-pipeline regions (slug, name, bbox, site count,
    scored date, params-varying count). Empty list when no regions are built."""
    global _regions_index_cache
    index_path = REGIONS_DIR / "index.json"
    if request is not None and index_path.is_file():
        return serve_file(index_path, request, DATA_CACHE_CONTROL, "application/json")
    if _regions_index_cache is None:
        if index_path.exists():
            with open(index_path) as f:
                _regions_index_cache = json.load(f)
        else:
            _regions_index_cache = {"generated": None, "regions": []}
    return _regions_index_cache


@app.get("/api/regions/{slug}/candidates")
async def get_region_candidates(slug: str, request: Request = None):
    """Full scored GeoJSON for one region (same schema as candidates_v2:
    per-parameter provenance block + ranked features).

    Read from disk per request: with hundreds of regions, holding every parsed
    file in memory would grow without bound. Direct (non-HTTP) callers get the
    parsed document."""
    path = REGIONS_DIR / f"{slug}.geojson"
    if not _SLUG_RE.fullmatch(slug) or not path.is_file():
        return JSONResponse(status_code=404, content={"error": "Region not found"})
    if request is None:
        with open(path) as f:
            return json.load(f)
    return serve_file(path, request, DATA_CACHE_CONTROL, "application/json")


# ── WebSocket for real-time updates ──────────────────────────────────

connected_clients = set()

# Minimum gap between refreshes on one socket: each re-sends the whole snapshot
REFRESH_MIN_INTERVAL_S = 1.0

_snapshot_source = None
_snapshot_text = None


def snapshot_message():
    """The serialized candidates message, re-encoded only when the data changes."""
    global _snapshot_source, _snapshot_text
    data = load_candidates()
    if _snapshot_text is None or _snapshot_source is not data:
        _snapshot_text = json.dumps(
            {"type": "candidates", "data": data},
            separators=(",", ":"), ensure_ascii=False,
        )
        _snapshot_source = data
    return _snapshot_text


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    """Serve the current scored snapshot over a WebSocket.

    What this endpoint actually does: sends the static candidates GeoJSON
    once on connect, answers {"type": "ping"} with a pong, and re-sends the
    snapshot on {"type": "refresh"} (at most once a second per socket),
    re-reading the file only if it changed on disk. Nothing in the repo calls
    broadcast(), so no unsolicited "live pipeline" updates are ever pushed —
    this is a snapshot + ping/refresh channel, not a real-time feed.
    """
    await websocket.accept()
    connected_clients.add(websocket)
    try:
        await websocket.send_text(snapshot_message())
        last_refresh = None

        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                break
            msg = message.get("text")
            # A malformed frame must not leak the socket out of connected_clients
            # (the old code let JSONDecodeError propagate past the discard).
            # Binary frames, oversized integers and extreme nesting count too.
            try:
                if msg is None:
                    raise ValueError("binary frame")
                cmd = json.loads(msg)
            except (ValueError, RecursionError):
                await websocket.send_json({"type": "error", "error": "invalid JSON"})
                continue
            if not isinstance(cmd, dict):
                await websocket.send_json({"type": "error", "error": "expected a JSON object"})
                continue

            if cmd.get("type") == "ping":
                await websocket.send_json({"type": "pong"})

            elif cmd.get("type") == "refresh":
                now = time.monotonic()
                if last_refresh is not None and now - last_refresh < REFRESH_MIN_INTERVAL_S:
                    await websocket.send_json({
                        "type": "error", "error": "refresh is limited to one per second",
                    })
                    continue
                last_refresh = now
                refresh_candidates()
                await websocket.send_text(snapshot_message())

    except WebSocketDisconnect:
        pass
    finally:
        connected_clients.discard(websocket)


async def broadcast(message):
    """Broadcast a message to all connected WebSocket clients.

    Currently unused: no pipeline producer is wired to this — kept as the
    hook a future live pipeline would call."""
    for ws in connected_clients.copy():
        try:
            await ws.send_json(message)
        except Exception:
            connected_clients.discard(ws)


# ── Serve dashboard & static files ───────────────────────────────────

class SiteFiles(StaticFiles):
    """Static files under serve_file's rules: HTML always revalidates, and
    Range is ignored because responses may be gzipped."""

    async def __call__(self, scope, receive, send):
        headers = [(k, v) for k, v in scope["headers"] if k != b"range"]
        await super().__call__({**scope, "headers": headers}, receive, send)

    def file_response(self, full_path, *args, **kwargs):
        response = super().file_response(full_path, *args, **kwargs)
        response.headers["Accept-Ranges"] = "none"
        if str(full_path).endswith(".html"):
            response.headers["Cache-Control"] = "no-cache"
        return response


class DataFiles(SiteFiles):
    """Static data files with an explicit browser cache lifetime."""

    def file_response(self, full_path, *args, **kwargs):
        response = super().file_response(full_path, *args, **kwargs)
        # places.json is 6 MB and near-static, so it is kept longer.
        response.headers["Cache-Control"] = (
            "public, max-age=3600" if os.path.basename(full_path) == "places.json"
            else DATA_CACHE_CONTROL
        )
        return response


mock_dir = MOCK_DIR
if mock_dir.exists():
    app.mount("/mock_data", DataFiles(directory=str(mock_dir)), name="mock_data")

dashboard_dir = BASE_DIR / "dashboard"


def serve_page(path, request, missing):
    """Serve an HTML page, or a JSON 404 carrying ``missing``."""
    if path.exists():
        # no-cache: browsers heuristically cached the HTML and kept serving a
        # stale app shell (old version badge / old JS) after deploys.
        return serve_file(path, request, "no-cache")
    return JSONResponse(status_code=404, content={"error": missing})


@app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
async def serve_landing(request: Request):
    """Landing page — serves the dashboard."""
    return serve_page(dashboard_dir / "index.html", request, "Landing page not found")


@app.api_route("/dashboard", methods=["GET", "HEAD"], include_in_schema=False)
async def serve_dashboard(request: Request):
    """Dashboard page."""
    return serve_page(dashboard_dir / "index.html", request, "Dashboard not found")


@app.api_route("/map", methods=["GET", "HEAD"], include_in_schema=False)
async def serve_map(request: Request):
    """Alias that serves the dashboard HTML (documented in README §11)."""
    return serve_page(dashboard_dir / "index.html", request, "Dashboard not found")


@app.api_route("/explore", methods=["GET", "HEAD"], include_in_schema=False)
async def serve_explore(request: Request):
    """App / map explorer."""
    return serve_page(dashboard_dir / "explore" / "index.html", request, "Explorer not found")


@app.api_route("/docs", methods=["GET", "HEAD"], include_in_schema=False)
async def serve_docs(request: Request):
    """GRIME technical documentation."""
    return serve_page(dashboard_dir / "docs" / "index.html", request, "Docs not found")


# Static assets for dashboard (images, etc.)
if dashboard_dir.exists():
    app.mount("/dashboard", SiteFiles(directory=str(dashboard_dir), html=True), name="dashboard_static")

# Explore static assets
explore_dir = dashboard_dir / "explore"
if explore_dir.exists():
    app.mount("/explore/static", SiteFiles(directory=str(explore_dir)), name="explore_static")

# Docs static assets
docs_dir = dashboard_dir / "docs"
if docs_dir.exists():
    app.mount("/docs/static", SiteFiles(directory=str(docs_dir)), name="docs_static")
