"""
GRIME — Downstream Impact Parameters
Drinking water intake proximity, EJ index, protected areas,
ocean/estuary distance, recreational beach proximity, tourism value, superfund.
"""

import math
import requests
import numpy as np
import geopandas as gpd
import pandas as pd
from shapely.geometry import Point
from core import (
    UTM_CRS, WGS84, DURHAM_STATE_FIPS, DURHAM_COUNTY_FIPS,
    safe_call, inverse_distance_score, census_api_key, note_osm_error,
)


# ── 6.1 Drinking Water Intake Proximity (EPA SDWIS/ECHO) ────────────

def get_drinking_water_intakes(state="NC"):
    """Pull surface water intake locations from EPA ECHO API."""
    url = "https://echo.epa.gov/api/facility-search/water-systems"
    params = {
        "output": "JSON",
        "p_st": state,
        "p_source": "SW",  # Surface water
        "qcolumns": "1,2,3,4,5,6,12,13",
    }
    try:
        r = requests.get(url, params=params, timeout=30)
        systems = r.json().get("Results", {}).get("Facilities", [])
        intakes = [s for s in systems if s.get("FacLat") and s.get("FacLon")]
        if not intakes:
            return gpd.GeoDataFrame()
        return gpd.GeoDataFrame(
            intakes,
            geometry=[Point(float(s["FacLon"]), float(s["FacLat"])) for s in intakes],
            crs=WGS84,
        ).to_crs(UTM_CRS)
    except Exception:
        return gpd.GeoDataFrame()


def water_intake_score(candidate_point_utm, intakes_gdf, max_dist_km=50):
    """
    Proximity score to drinking-water intakes.
    L5: this is **omnidirectional proximity, not flow-gated** — it sums exp(-d/10)
    over every intake within 50 km regardless of upstream/downstream direction.
    Flow-gated (network-distance) weighting is future work.
    """
    if intakes_gdf.empty:
        return 0.0
    distances_km = intakes_gdf.geometry.distance(candidate_point_utm) / 1000
    relevant = distances_km[distances_km < max_dist_km]
    return float(sum(math.exp(-d / 10) for d in relevant))


# ── 6.2 Environmental Justice Index (reconstructed from Census ACS) ──
#
# C4: EPA removed EJSCREEN (tool, downloads, and the ejscreenRESTbroker.aspx
# ArcGIS server) on 2025-02-05, and CEJST was pulled 2025-01-22 — there is no
# official live federal endpoint. EJSCREEN's *demographic index* is, by
# definition, percentile-ranked ACS demographics, so we reconstruct it directly
# from the live Census ACS 5-year API (the same plumbing population density uses).
# We implement EJSCREEN's two-component "core" demographic index:
#       demographic index = mean( %low-income , %people-of-color )
# percentile-ranked within the county and area-weighted over the catchment. The
# six-component "supplemental" index (adds limited-English, < HS education, under-5,
# over-64) is a documented extension; the two-component core is EPA's headline.

# Cache of per-county block-group demographics (geometry + demo_index) so we don't
# re-pull the whole county for every candidate.
_EJ_COUNTY_CACHE = {}

# Provenance text for the flagship's ej_index
FLAGSHIP_EJ_SOURCE = ("Census ACS C17002+B03002 low-income/people-of-color demographic "
                      "index, percentile-ranked within Durham County")


def demographic_index(acs, rank_empty=False):
    """Two-component demographic index per ACS block-group row, in [0, 1]: the mean
    of the percentile ranks of % low-income (C17002) and % people of color (B03002).

    A block group with no residents (B03002 total 0) has no demographics, so it is
    NaN and takes no part in the ranking. ``rank_empty=True`` ranks it as 0%
    low-income and 100% people of color, as files scored before that rule did;
    scripts/rescore_regions.py uses it to recognize those files."""
    num = lambda c: pd.to_numeric(acs[c], errors="coerce").fillna(0)
    below_2x = sum(num(f"C17002_00{i}E") for i in range(2, 8))  # ratio < 2.0
    low_income = (below_2x / num("C17002_001E").clip(lower=1)).clip(0, 1)
    residents = num("B03002_001E")
    poc = (1 - num("B03002_003E") / residents.clip(lower=1)).clip(0, 1)
    if not rank_empty:
        low_income, poc = low_income.mask(residents <= 0), poc.mask(residents <= 0)
    return (low_income.rank(pct=True) + poc.rank(pct=True)) / 2


def attach_demographic_index(bg, acs):
    """Block groups with their `demo_index` joined on GEOID. One with no ACS row
    takes the mean; one with no residents stays NaN."""
    out = bg.merge(acs[["GEOID", "demo_index"]], on="GEOID", how="left")
    unmatched = ~out["GEOID"].isin(acs["GEOID"])
    out.loc[unmatched, "demo_index"] = out["demo_index"].mean()
    return out


def _fetch_county_demographics(state_fips, county_fips):
    """Live ACS pull → GeoDataFrame[GEOID, demo_index, geometry] for one county.

    demo_index per block group = mean of the county percentile ranks of
    (% low-income, table C17002) and (% people of color, table B03002).
    Returns None on any failure (caller falls back to the neutral 0.5).
    """
    key = (state_fips, county_fips)
    if key in _EJ_COUNTY_CACHE:
        return _EJ_COUNTY_CACHE[key]

    base = "https://api.census.gov/data/2022/acs/acs5"
    get_vars = (
        "C17002_001E,C17002_002E,C17002_003E,C17002_004E,C17002_005E,"
        "C17002_006E,C17002_007E,B03002_001E,B03002_003E"
    )
    params = {
        "get": get_vars,
        "for": "block group:*",
        "in": f"state:{state_fips} county:{county_fips}",
    }
    api_key = census_api_key()
    if api_key:
        params["key"] = api_key
    try:
        r = requests.get(base, params=params, timeout=30)
        if r.status_code != 200:
            return None
        rows = r.json()
        header, data = rows[0], rows[1:]
    except Exception:
        return None

    df = pd.DataFrame(data, columns=header)
    # County percentile ranks → two-component demographic index in [0, 1]
    df["demo_index"] = demographic_index(df)
    df["GEOID"] = (df["state"] + df["county"] + df["tract"] + df["block group"])

    # Layer 8 = "Census Block Groups" (layer 10 is school districts); STATE/COUNTY
    # are string fields and must be quoted or ArcGIS rejects the query.
    tiger_url = (
        f"https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/"
        f"tigerWMS_ACS2022/MapServer/8/query?"
        f"where=STATE='{state_fips}'+AND+COUNTY='{county_fips}'"
        f"&outFields=GEOID&f=geojson&returnGeometry=true"
    )
    try:
        bg = gpd.read_file(tiger_url).to_crs(UTM_CRS)
    except Exception:
        return None

    bg = attach_demographic_index(bg, df)
    _EJ_COUNTY_CACHE[key] = bg
    return bg


def _area_weighted_index(bg_gdf, catchment_polygon):
    """Area-weighted mean of demo_index over the populated part of the catchment
    (pure; unit-testable). NaN when it holds only block groups with no residents:
    not None, which safe_call would turn into the neutral 0.5."""
    if bg_gdf is None or bg_gdf.empty:
        return None
    catch = gpd.GeoDataFrame({"geometry": [catchment_polygon]}, crs=bg_gdf.crs)
    try:
        inter = gpd.overlay(bg_gdf, catch, how="intersection")
    except Exception:
        inter = bg_gdf[bg_gdf.intersects(catchment_polygon)]
    if inter is None or inter.empty:
        return float(bg_gdf["demo_index"].mean())
    inter = inter[inter["demo_index"].notna()]
    if inter.empty:
        return float("nan")
    w = inter.geometry.area
    if w.sum() <= 0:
        return float(inter["demo_index"].mean())
    return float((inter["demo_index"] * w).sum() / w.sum())


def get_ej_index(catchment_polygon, state_fips=DURHAM_STATE_FIPS,
                 county_fips=DURHAM_COUNTY_FIPS):
    """
    EJSCREEN demographic index reconstructed from live Census ACS, area-weighted
    over `catchment_polygon` (UTM). Returns 0-1, None on failure (→ neutral 0.5 via
    safe_call), or NaN where nobody lives in the catchment (→ no credit). Varies
    across catchments because it area-weights different
    block groups (also supports C2's per-candidate variation).
    """
    bg = _fetch_county_demographics(state_fips, county_fips)
    return _area_weighted_index(bg, catchment_polygon)


def get_ejscreen_index(lat, lon, radius_km=5):
    """DEPRECATED (C4): the EJSCREEN REST broker was decommissioned by EPA on
    2025-02-05 and always fails now. Kept only so old callers degrade gracefully;
    use `get_ej_index` (Census ACS reconstruction) instead."""
    return 0.5  # endpoint dead — neutral fallback


# ── 6.3 Protected Area Proximity (USGS PAD-US) ──────────────────────

PROTECTION_WEIGHTS = {
    "National Park": 1.0,
    "National Wildlife Refuge": 0.9,
    "Wilderness Area": 0.9,
    "State Park": 0.7,
    "State Wildlife": 0.6,
    "Local Park": 0.3,
}


# OSM feature collections (parks, tourism amenities) for the whole bbox, fetched
# once and filtered per candidate — replaces a slow per-candidate features_from_point
# Overpass query (the protected-area one used a 20 km radius).
_OSM_FEATURES_CACHE = {}


def _bbox_osm_features(bbox, tags, label, utm_crs=UTM_CRS):
    """All OSM features matching ``tags`` in ``bbox`` (reprojected to ``utm_crs``),
    cached. None on failure. ``utm_crs`` must match the region's zone."""
    if bbox is None:
        return None
    key = (tuple(round(float(x), 6) for x in bbox), label, str(utm_crs))
    if key in _OSM_FEATURES_CACHE:
        return _OSM_FEATURES_CACHE[key]
    try:
        import osmnx as ox
        west, south, east, north = bbox
        gdf = ox.features_from_bbox(north, south, east, west, tags=tags).to_crs(utm_crs)
        result = gdf
    except Exception as e:
        print(f"  [warn] osm features {label}: {e}")
        note_osm_error(label, bbox, e)
        result = None
    _OSM_FEATURES_CACHE[key] = result
    return result


def protected_area_score_from_gdf(candidate_point_utm, padus_gdf,
                                  distance_km=20,
                                  designation_col="designation"):
    """The shipped PAD-US proximity math on an already-loaded protected-areas
    GeoDataFrame (same CRS as the candidate point): for every area whose
    geometry intersects a ``distance_km`` buffer, weight the designation via
    the PROTECTION_WEIGHTS substring table (0.2 default) and decay by
    centroid distance, score += weight * 1/(1 + d_km/5). This is byte-for-byte
    the formula the original data/padus.gpkg branch shipped — only the data
    plumbing is new (science freeze)."""
    buffer = candidate_point_utm.buffer(distance_km * 1000)
    intersecting = padus_gdf[padus_gdf.intersects(buffer)]
    if intersecting.empty:
        return 0.0
    score = 0.0
    for _, area in intersecting.iterrows():
        designation = str(area.get(designation_col, ""))
        weight = next(
            (w for k, w in PROTECTION_WEIGHTS.items() if k in designation),
            0.2,
        )
        dist = candidate_point_utm.distance(area.geometry.centroid) / 1000
        score += weight * (1 / (1 + dist / 5))
    return score


def get_protected_area_score(candidate_point_utm, distance_km=20, bbox=None):
    """
    Score based on proximity to protected areas.
    Uses PAD-US if cached locally, otherwise estimates from OSM (bbox-cached).
    """
    try:
        # Try PAD-US local cache first
        padus = gpd.read_file("data/padus.gpkg", layer="PADUS3_0Combined_Proclamation")
        padus = padus.to_crs(UTM_CRS)
        return protected_area_score_from_gdf(
            candidate_point_utm, padus,
            distance_km=distance_km, designation_col="Des_Tp")

    except Exception:
        # Fallback: use OSM parks/protected areas (whole-bbox set, cached).
        feats = _bbox_osm_features(
            bbox,
            {"leisure": ["park", "nature_reserve"], "boundary": "protected_area"},
            "protected",
        )
        if feats is not None:
            if feats.empty:
                return 0.0
            near = feats[feats.intersects(candidate_point_utm.buffer(distance_km * 1000))]
            return min(len(near) * 0.1, 1.0)
        # No bbox / fetch failed → per-point OSM query.
        try:
            import osmnx as ox
            pt_wgs = gpd.GeoDataFrame(
                {"geometry": [candidate_point_utm]}, crs=UTM_CRS
            ).to_crs(WGS84).geometry.iloc[0]

            parks = ox.features_from_point(
                (pt_wgs.y, pt_wgs.x),
                dist=distance_km * 1000,
                tags={"leisure": ["park", "nature_reserve"], "boundary": "protected_area"},
            )
            return min(len(parks) * 0.1, 1.0)
        except Exception:
            return 0.2  # assume some nearby green space


# ── 6.4 Superfund Site Proximity ─────────────────────────────────────

_SUPERFUND_CACHE = {}


def get_superfund_sites(catchment_bbox):
    """Pull Superfund (CERCLIS/NPL) sites from EPA FRS API. Cached by bbox (same
    region result for every candidate)."""
    key = tuple(round(float(x), 6) for x in catchment_bbox)
    if key in _SUPERFUND_CACHE:
        return _SUPERFUND_CACHE[key]
    west, south, east, north = catchment_bbox
    url = "https://ofmpub.epa.gov/frs_public2/frs_rest_services.get_facilities"
    params = {
        "bbox": f"{west},{south},{east},{north}",
        "program_acronym": "CERCLIS",
        "output": "JSON",
        "pagesize": 100,
    }
    try:
        r = requests.get(url, params=params, timeout=30)
        data = r.json().get("Results", {}).get("FRSFacility", [])
        if not data:
            result = gpd.GeoDataFrame()
        else:
            result = gpd.GeoDataFrame(
                data,
                geometry=[
                    Point(float(f["Longitude83"]), float(f["Latitude83"]))
                    for f in data if f.get("Longitude83") and f.get("Latitude83")
                ],
                crs=WGS84,
            ).to_crs(UTM_CRS)
    except Exception:
        result = gpd.GeoDataFrame()
    _SUPERFUND_CACHE[key] = result
    return result


def superfund_proximity_score(candidate_point_utm, catchment_bbox):
    """Score based on proximity to Superfund sites."""
    sf = get_superfund_sites(catchment_bbox)
    return inverse_distance_score(candidate_point_utm, sf, half_decay_m=500)


# ── 6.5 Ocean/Estuary and Beach Proximity (H5 — must be distinct) ───

# Reference points (lat, lon). The estuary and beach references are genuinely
# different locations, so the two distances are decorrelated rather than the old
# `beach = estuary * 1.1` copy that double-counted one signal at weight 0.26.
NC_ESTUARY_REF = (35.05, -76.05)   # Pamlico Sound (estuary system)
NC_BEACH_REF = (34.21, -77.79)     # Wrightsville Beach (recreational beach)


def _haversine_km(lat1, lon1, lat2, lon2):
    """Great-circle distance in km."""
    R = 6371.0088
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (math.sin(dlat / 2) ** 2
         + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2))
         * math.sin(dlon / 2) ** 2)
    return 2 * R * math.asin(min(1.0, math.sqrt(a)))


def estimate_estuary_distance_km(lat, lon):
    """
    Great-circle distance to the nearest NC estuary reference (Pamlico Sound).
    H5: a real haversine — the old code set `coast_lat = lat`, killing the dlat
    term so the result was longitude-only and didn't change with latitude.
    """
    return _haversine_km(lat, lon, *NC_ESTUARY_REF)


def estimate_beach_distance_km(lat, lon):
    """
    Great-circle distance to a recreational-beach reference (Wrightsville Beach).
    H5: genuinely distinct from the estuary reference, so estuary_dist and
    beach_dist are no longer perfectly collinear.
    """
    return _haversine_km(lat, lon, *NC_BEACH_REF)


# ── 6.6 Tourism / Recreation Value ──────────────────────────────────

def get_tourism_amenity_density(candidate_point_utm, radius_km=2, bbox=None, utm_crs=UTM_CRS):
    """Count parks, trails, and recreation amenities from OSM.

    A supplied ``bbox`` is fetched once and cached for all candidates.  If that
    real-source query fails, return ``None`` so the caller can record its
    documented fallback.  Do not turn a source outage into a guessed urban
    amenity value or fan it out into one Overpass query per candidate.
    """
    feats = _bbox_osm_features(bbox, {"leisure": True, "tourism": True}, "tourism",
                               utm_crs=utm_crs)
    if feats is not None:
        if feats.empty:
            return 0.0
        near = feats[feats.intersects(candidate_point_utm.buffer(radius_km * 1000))]
        return len(near) / max(radius_km ** 2 * math.pi, 1)
    if bbox is not None:
        return None
    # Legacy callers without a bbox may still make one real per-point query.
    try:
        import osmnx as ox
        pt_wgs = gpd.GeoDataFrame(
            {"geometry": [candidate_point_utm]}, crs=utm_crs
        ).to_crs(WGS84).geometry.iloc[0]

        amenities = ox.features_from_point(
            (pt_wgs.y, pt_wgs.x),
            dist=radius_km * 1000,
            tags={"leisure": True, "tourism": True},
        )
        return len(amenities) / max(radius_km ** 2 * math.pi, 1)
    except Exception:
        return None


# ── Aggregate Impact Features ────────────────────────────────────────

IMPACT_WEIGHTS = {
    "water_intake_score": 0.22,
    "protected_area_score": 0.16,
    "ej_index": 0.18,
    "estuary_dist_km": 0.14,  # inverted: closer = higher
    "beach_dist_km": 0.12,    # inverted
    "tourism_amenity_density": 0.10,
    "superfund_score": 0.08,
}


def compute_impact_features(candidate_row, intakes_gdf=None, bbox=None):
    """Compute all impact features for a single candidate."""
    point_utm = candidate_row.geometry
    lat = candidate_row.get("lat", 36.0)
    lon = candidate_row.get("lon", -78.9)

    if intakes_gdf is None:
        intakes_gdf = gpd.GeoDataFrame()

    # EJ index (C4): reconstructed from live Census ACS, area-weighted over the
    # candidate's catchment. Use an explicit catchment polygon if one was threaded
    # through; otherwise a per-candidate proxy disc sized by the upstream catchment
    # area, so the index varies across candidates rather than being one constant.
    catchment_poly = candidate_row.get("catchment_polygon")
    if catchment_poly is None:
        area_km2 = candidate_row.get("catchment_area_km2", 1.0) or 1.0
        radius_m = max(500.0, (max(area_km2, 0.01) / math.pi) ** 0.5 * 1000.0)
        catchment_poly = point_utm.buffer(radius_m)

    features = {
        "water_intake_score": safe_call(
            water_intake_score, point_utm, intakes_gdf, default=0.0
        ),
        "protected_area_score": safe_call(
            get_protected_area_score, point_utm, bbox=bbox, default=0.2
        ),
        "ej_index": safe_call(
            get_ej_index, catchment_poly, default=0.5
        ),
        "estuary_dist_km": estimate_estuary_distance_km(lat, lon),
        "beach_dist_km": estimate_beach_distance_km(lat, lon),  # H5: distinct reference
        "tourism_amenity_density": safe_call(
            get_tourism_amenity_density, point_utm, bbox=bbox, default=0.0
        ),
        "superfund_score": safe_call(
            superfund_proximity_score, point_utm, bbox, default=0.0
        ) if bbox else 0.0,
    }
    return features
