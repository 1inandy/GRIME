"""
Tests for the multi-region runner: config validity, region-honesty gating
(width curves + flood regression only where their calibration domain applies),
the region API endpoints (fixture-backed, offline), and — when region outputs
exist — index/file integrity.
"""
import json
import os
import sys

import geopandas as gpd
import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import region_sources as rg

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(ROOT, "scripts", "regions.json")
REGIONS_DIR = os.path.join(ROOT, "mock_data", "regions")


@pytest.fixture(scope="module")
def config():
    return json.load(open(CONFIG_PATH))


# ── config validity ──────────────────────────────────────────────────

def test_config_slugs_unique_and_wellformed(config):
    slugs = [r["slug"] for r in config["regions"]]
    assert len(slugs) == len(set(slugs))
    for s in slugs:
        assert s == s.lower() and " " not in s


def test_config_bboxes_sane(config):
    for r in config["regions"]:
        w, s, e, n = r["bbox"]
        assert w < e and s < n, r["slug"]
        assert (e - w) < 0.5 and (n - s) < 0.3, f"{r['slug']} bbox too large for a tractable run"
        lon, lat = r["center"]
        assert w <= lon <= e and s <= lat <= n, f"{r['slug']} center outside bbox"


def test_config_utm_zone_matches_longitude(config):
    for r in config["regions"]:
        lon = r["center"][0]
        expected = 32600 + int((lon + 180) // 6) + 1
        assert r["utm_epsg"] == expected, f"{r['slug']}: utm {r['utm_epsg']} != {expected}"


def test_config_width_curves_are_verified_bieger(config):
    for r in config["regions"]:
        wc = r["width_curve"]
        assert wc["code"] in rg.BIEGER_WIDTH_CURVES, r["slug"]
        a, b = rg.BIEGER_WIDTH_CURVES[wc["code"]]
        assert wc["a"] == a and wc["b"] == b, f"{r['slug']} curve coefficients drifted"
        assert "Bieger" in wc["source"]


def test_flood_regression_gated_to_nc_piedmont(config):
    """The SIR 2014-5030 HR1 regression must never be applied outside NC —
    the core honesty rule of the multi-region pass."""
    for r in config["regions"]:
        if r["flood_method"] == "sir2014_hr1":
            assert r["state"] == "NC", f"{r['slug']}: HR1 flood outside NC"
    # and the big five are all 'none'
    for slug in ("new-york-city", "chicago", "san-francisco", "los-angeles", "houston"):
        region = next(r for r in config["regions"] if r["slug"] == slug)
        assert region["flood_method"] == "none"


def test_town_science_consistent_with_province(config):
    """Statewide NC towns: Coastal Plain must use the APL width curve and the
    HR4 flood regression (with its NOAA Atlas 14 I24H50Y constant) — never the
    Piedmont-only HR1; Piedmont/Blue Ridge use AHI, and Blue Ridge stays
    flood 'none' (SIR 2014-5030 has no urban Blue Ridge equation)."""
    towns = [r for r in config["regions"] if r.get("tier") == "town"]
    if not towns:
        pytest.skip("no town regions in config")
    for t in towns:
        note = t["notes"].lower()
        code = t["width_curve"]["code"]
        if "coastal plain" in note:
            assert code == "APL", f"{t['slug']}: coastal plain must use APL curve"
            # HR4 since fix-pass-2 Phase 2; 'none' only for a documented
            # I24H50Y fetch failure (e.g. a center over open water).
            assert t["flood_method"] in ("sir2014_hr4", "none"), \
                f"{t['slug']}: coastal-plain town must use HR4 (or documented none)"
            if t["flood_method"] == "sir2014_hr4":
                assert t.get("i24h50y_in"), \
                    f"{t['slug']}: HR4 without its I24H50Y constant"
                assert 5.0 < t["i24h50y_in"] < 15.0, \
                    f"{t['slug']}: implausible I24H50Y {t['i24h50y_in']}"
        elif "blue ridge" in note:
            assert code == "AHI" and t["flood_method"] == "none", t["slug"]
        elif "piedmont" in note:
            assert code == "AHI", t["slug"]
        if t["flood_method"] == "sir2014_hr1":
            assert "piedmont" in note, f"{t['slug']}: HR1 flood but not classified Piedmont"
        if t["flood_method"] == "sir2014_hr4":
            assert "coastal plain" in note, f"{t['slug']}: HR4 flood but not Coastal Plain"


def test_town_bboxes_bounded_and_in_nc(config):
    towns = [r for r in config["regions"] if r.get("tier") == "town"]
    if not towns:
        pytest.skip("no town regions")
    import math
    for t in towns:
        w, s, e, n = t["bbox"]
        lat_mid = (s + n) / 2
        h_km = (n - s) * 111.0
        w_km = (e - w) * 111.0 * math.cos(math.radians(lat_mid))
        assert h_km <= 30 and w_km <= 30, f"{t['slug']} bbox too big ({w_km:.1f}x{h_km:.1f} km)"
        # NC's rough envelope
        assert 33.7 <= lat_mid <= 36.7 and -84.5 <= (w + e) / 2 <= -75.3, f"{t['slug']} outside NC"


def test_durham_region_uses_the_shipped_bbox(config):
    durham = next(r for r in config["regions"] if r["slug"] == "durham")
    assert durham["bbox"] == [-79.05, 35.90, -78.75, 36.05]
    assert durham["parcels"] == "durham"


def test_non_nc_regions_have_region_specific_water_refs(config):
    for r in config["regions"]:
        if r["state"] != "NC":
            assert "Pamlico" not in r["estuary_ref"]["label"], \
                f"{r['slug']}: NC estuary reference leaked outside NC"


# ── regional width curve behavior ────────────────────────────────────

def test_regional_width_dispatch():
    # Same drainage area, different provinces → different (documented) widths
    da = 50.0
    w_ahi = rg.regional_width_m(da, "AHI")
    w_apl = rg.regional_width_m(da, "APL")
    w_ipl = rg.regional_width_m(da, "IPL")
    w_pms = rg.regional_width_m(da, "PMS")
    assert w_ahi == pytest.approx(3.12 * da ** 0.415, rel=1e-9)
    assert w_apl == pytest.approx(2.22 * da ** 0.363, rel=1e-9)
    assert len({round(x, 3) for x in (w_ahi, w_apl, w_ipl, w_pms)}) == 4
    assert rg.regional_width_m(None, "AHI") is None
    with pytest.raises(KeyError):
        rg.regional_width_m(da, "NC_DOLL")  # unknown curve must fail loudly, not guess


def test_flood_q10_hr1_matches_sir_table7():
    da_km2 = 40.0
    da_mi2 = da_km2 * rg.KM2_TO_MI2
    expected = 484.0 * da_mi2 ** 0.5539 * 10 ** (0.0060 * 25.0)
    assert rg.flood_q10_hr1(da_km2, 25.0) == pytest.approx(expected, rel=1e-9)


# ── Municipal litter feeds — max-out step 2 ─────────────────────────

def test_litter_sources_configured_only_where_public(config):
    configured = {r["slug"]: r.get("litter_source") for r in config["regions"]
                  if r.get("litter_source")}
    assert configured == {
        "charlotte": "charlotte_311",
        "raleigh": "raleigh_ask",
        "greensboro": "greensboro_trash_archive",
    }


def test_cross_state_national_inventory_config(config):
    by_slug = {region["slug"]: region for region in config["regions"]}
    assert by_slug["new-york-city"]["source_states"] == ["NY", "NJ"]
    # Home state always leads, and a listed neighbour is a real addition.
    for region in config["regions"]:
        states = region.get("source_states", [region["state"]])
        assert states[0] == region["state"]
        assert len(set(states)) == len(states)
    assert by_slug["charlotte"].get("source_states") is None


def test_charlotte_litter_exact_filter_and_coordinates(monkeypatch):
    seen = []

    def fake(url, params, **kwargs):
        seen.append(params)
        return {"features": [
            {"attributes": {"LATITUDE": 35.22, "LONGITUDE": -80.84,
                            "REQUEST_TYPE": "LITTER/DEBRIS IN STREET"}},
            {"attributes": {"LATITUDE": None, "LONGITUDE": None,
                            "REQUEST_TYPE": "DUMPING IN STREET/ROW"}},
        ]}

    monkeypatch.setattr(rg, "cached_get_json", fake)
    points = rg.municipal_litter_points(
        "charlotte_311", (-80.97, 35.15, -80.71, 35.31))
    assert points == [(35.22, -80.84)]
    assert seen[0]["where"] == (
        "REQUEST_TYPE IN ('LITTER/DEBRIS IN STREET','DUMPING IN STREET/ROW')")


def test_raleigh_litter_filter_is_not_generic_pollution(monkeypatch):
    seen = []

    def fake(url, params, **kwargs):
        seen.append(params)
        return {"features": [
            {"attributes": {"REQUEST_TYPE": "Litter"},
             "geometry": {"x": -78.64, "y": 35.77}},
        ]}

    monkeypatch.setattr(rg, "cached_get_json", fake)
    assert rg.municipal_litter_points(
        "raleigh_ask", (-78.77, 35.69, -78.51, 35.85)) == [(35.77, -78.64)]
    assert seen[0]["where"] == "REQUEST_TYPE = 'Litter'"
    assert "Pollution" not in seen[0]["where"] and "Debris" not in seen[0]["where"]


def test_greensboro_litter_join_deduplicates_cases(monkeypatch):
    def fake(url, params, **kwargs):
        if "/1/query" in url:
            return {"features": [
                {"attributes": {"CaseNumber": "A"}},
                {"attributes": {"CaseNumber": "B"}},
            ]}
        return {"features": [
            {"attributes": {"CaseNumber": "A", "Latitude": 36.07,
                            "Longitude": -79.79}},
            {"attributes": {"CaseNumber": "A", "Latitude": 36.071,
                            "Longitude": -79.791}},       # duplicate violation
            {"attributes": {"CaseNumber": "C", "Latitude": 36.08,
                            "Longitude": -79.80}},        # not a complaint case
        ]}

    monkeypatch.setattr(rg, "cached_get_json", fake)
    points = rg.municipal_litter_points(
        "greensboro_trash_archive", (-79.92, 35.99, -79.66, 36.15))
    assert points == [(36.07, -79.79)]


def test_litter_distance_to_catchment_decay_and_failure(monkeypatch):
    import geopandas as gpd
    from shapely.geometry import Point, Polygon

    catchment = Polygon([(-1, -1), (1, -1), (1, 1), (-1, 1)])
    points = gpd.GeoSeries([Point(0, 0), Point(501, 0)], crs="EPSG:32617")
    # weights 1.0 (inside) + 0.5 (500 m beyond edge), divided by 2 km²
    assert rg.litter_density_from_points(catchment, 2.0, points) == pytest.approx(0.75)
    assert rg.municipal_litter_points("unsupported", (-1, -1, 1, 1)) is None

    monkeypatch.setattr(rg, "cached_get_json", lambda *a, **k: None)
    assert rg.municipal_litter_points("raleigh_ask", (-1, -1, 1, 1)) is None


def test_nbi_paged_failure_discards_partial_pages(monkeypatch):
    """A later NTAD failure makes the whole inventory unknown, never partial."""
    calls = []

    def fake(url, params, **kwargs):
        calls.append(params)
        if params["resultOffset"] == 0:
            return {"features": [{"attributes": {
                "OBJECTID": 1, "LATDD": 36.0, "LONGDD": -78.9,
            }}], "exceededTransferLimit": True}
        return None

    monkeypatch.setattr(rg, "cached_get_json", fake)
    assert rg.nbi_bridge_points_paged(
        (-79.05, 35.90, -78.75, 36.05), page=1) is None
    assert [call["resultOffset"] for call in calls] == [0, 1]
    assert all(call["orderByFields"] == "OBJECTID" for call in calls)
    assert all("OBJECTID" in call["outFields"] for call in calls)


def test_nbi_paged_successful_empty_is_real_empty(monkeypatch, tmp_path):
    monkeypatch.setattr(
        rg, "_cache_path", lambda *a, **k: tmp_path / "not-cached.json")
    monkeypatch.setattr(
        rg, "cached_get_json",
        lambda *a, **k: {"features": [], "exceededTransferLimit": False})
    assert rg.nbi_bridge_points_paged(
        (-79.05, 35.90, -78.75, 36.05)) == []


def test_nbi_paged_page_cap_is_unknown(monkeypatch):
    """A full final page cannot be reported as a complete inventory."""
    monkeypatch.setattr(
        rg, "cached_get_json",
        lambda *a, **k: {"features": [{"attributes": {
            "OBJECTID": 1, "LATDD": 36.0, "LONGDD": -78.9,
        }}], "exceededTransferLimit": True})
    assert rg.nbi_bridge_points_paged(
        (-79.05, 35.90, -78.75, 36.05), page=1, max_pages=1) is None


def test_nbi_reuses_complete_legacy_single_page_cache(monkeypatch, tmp_path):
    cached = tmp_path / "legacy.json"
    cached.write_text(json.dumps({
        "features": [{"attributes": {
            "LATDD": 36.0, "LONGDD": -78.9,
        }}],
    }))
    monkeypatch.setattr(rg, "_cache_path", lambda *a, **k: cached)
    monkeypatch.setattr(
        rg, "cached_get_json",
        lambda *a, **k: pytest.fail("complete legacy cache must avoid network"))
    assert rg.nbi_bridge_points_paged(
        (-79.05, 35.90, -78.75, 36.05), page=2000) == [(36.0, -78.9)]


def test_complete_padus_failure_discards_partial_states(monkeypatch):
    """A cross-state service outage cannot turn one local state into 'all'."""
    import geopandas as gpd
    import scripts.run_regions as rr
    from shapely.geometry import Point

    local = gpd.GeoDataFrame(
        {"designation": ["State Park"]}, geometry=[Point(0, 0)],
        crs="EPSG:32618")
    monkeypatch.setattr(
        rr.rs, "padus_protected_gdf",
        lambda bbox, crs, state_abbr: local if state_abbr == "NY" else None)
    monkeypatch.setattr(rr, "padus_protected_gdf_remote", lambda *a, **k: None)

    got, source = rr.complete_padus_inventory(
        (-74.1, 40.6, -73.9, 40.8), "EPSG:32618", ("NY", "NJ"))
    assert got is None
    assert "NJ state package missing" in source and "service failed" in source


def test_complete_padus_remote_replaces_partial_states(monkeypatch):
    import geopandas as gpd
    import scripts.run_regions as rr
    from shapely.geometry import Point

    local = gpd.GeoDataFrame(
        {"designation": ["Local Park"]}, geometry=[Point(0, 0)],
        crs="EPSG:32618")
    remote = gpd.GeoDataFrame(
        {"designation": ["Remote Park"]}, geometry=[Point(1, 1)],
        crs="EPSG:32618")
    monkeypatch.setattr(
        rr.rs, "padus_protected_gdf",
        lambda bbox, crs, state_abbr: local if state_abbr == "NY" else None)
    monkeypatch.setattr(
        rr, "padus_protected_gdf_remote", lambda *a, **k: remote)

    got, source = rr.complete_padus_inventory(
        (-74.1, 40.6, -73.9, 40.8), "EPSG:32618", ("NY", "NJ"))
    assert list(got["designation"]) == ["Remote Park"]
    assert source == "USGS feature service"


def test_complete_padus_merges_all_local_states(monkeypatch):
    import geopandas as gpd
    import scripts.run_regions as rr
    from shapely.geometry import Point

    def local(bbox, crs, state_abbr):
        return gpd.GeoDataFrame(
            {"designation": [state_abbr]}, geometry=[Point(0, 0)], crs=crs)

    monkeypatch.setattr(rr.rs, "padus_protected_gdf", local)
    monkeypatch.setattr(
        rr, "padus_protected_gdf_remote",
        lambda *a, **k: pytest.fail("complete local states must not query remote"))
    got, source = rr.complete_padus_inventory(
        (-74.1, 40.6, -73.9, 40.8), "EPSG:32618", ("NY", "NJ"))
    assert list(got["designation"]) == ["NY", "NJ"]
    assert source == "state GDB"


def test_measured_provenance_never_calls_zero_measurements_real():
    import scripts.run_regions as rr

    prov = {}
    rr.record_measured_provenance(
        prov, "flow_velocity_ms", "EROM + DEM", 0, 7,
        "no flow data; value remains null")
    assert prov["flow_velocity_ms"] == {
        "kind": "fallback",
        "source": "EROM + DEM",
        "reason": "no flow data; value remains null",
        "n_real": 0,
        "n_fallback": 7,
        "n_sites": 7,
    }

    rr.record_measured_provenance(
        prov, "flow_velocity_ms", "EROM + DEM", 5, 7,
        "no flow data; value remains null")
    assert prov["flow_velocity_ms"]["kind"] == "real"
    assert prov["flow_velocity_ms"]["n_real"] == 5
    assert prov["flow_velocity_ms"]["n_fallback"] == 2
    assert "remains null" in prov["flow_velocity_ms"]["fallback_reason"]


def test_output_provenance_repair_is_metadata_only():
    import copy
    import scripts.run_regions as rr

    doc = {
        "features": [{"geometry": {"coordinates": [-78.9, 36.0]},
                      "properties": {"rank": 1, "composite_score": 42.0}}],
        "provenance": {"parameters": {
            "flow_velocity_ms": {
                "kind": "real", "source": "EROM + DEM",
                "n_real": 0, "n_sites": 3,
            },
            "velocity_transport_favorability": {
                "kind": "derived", "source": "velocity curve",
                "n_real": 0, "n_sites": 3,
            },
            "impervious_pct": {
                "kind": "real", "source": "StreamCat",
                "n_real": 2, "n_sites": 3,
            },
            "flood_q10_cfs": {
                "kind": "real", "source": "SIR regression",
                "n_real": 3, "n_sites": 3,
            },
        }},
    }
    feature_before = copy.deepcopy(doc["features"])
    rr.normalize_output_provenance(doc)
    assert doc["features"] == feature_before
    assert doc["provenance"]["parameters"]["flow_velocity_ms"]["kind"] == "fallback"
    assert doc["provenance"]["parameters"]["flow_velocity_ms"]["n_fallback"] == 3
    assert doc["provenance"]["parameters"][
        "velocity_transport_favorability"]["n_fallback"] == 3
    assert doc["provenance"]["parameters"][
        "flood_q10_cfs"]["n_impervious_fallback"] == 1


def test_start_after_scope_is_strictly_later():
    import scripts.run_regions as rr

    cfg = [
        {"slug": "a", "tier": "metro"},
        {"slug": "b", "tier": "metro"},
        {"slug": "c", "tier": "town"},
    ]
    scoped = rr.scope_supervisor_regions(cfg, start_after="b")
    assert [r["slug"] for r in scoped] == ["c"]
    with pytest.raises(ValueError, match="unknown --start-after"):
        rr.scope_supervisor_regions(cfg, start_after="missing")


def test_flagship_declares_provenance_for_all_27_parameters():
    from core.scoring import ALL_PARAMS
    import scripts.wire_real_data as wr

    declared = set(wr.REAL_SOURCES) | set(wr.FALLBACK_REASONS) | set(
        wr.INHERITED_SOURCES)
    assert declared == set(ALL_PARAMS)


def test_flagship_partial_provenance_is_explicit_and_metadata_only():
    import scripts.wire_real_data as wr

    prov = {
        "land_ownership": {
            "kind": "real", "source": "Durham parcels",
            "n_real": 2, "n_sites": 3,
        },
        "litter_complaint_density": {
            "kind": "fallback", "reason": "no feed", "n_sites": 3,
        },
        "navigable_dist_m": {
            "kind": "real", "source": "computed absence", "n_sites": 3,
        },
        "flow_velocity_ms": {
            "kind": "real", "source": "inherited", "n_real": 3,
            "n_sites": 3,
        },
        "velocity_transport_favorability": {
            "kind": "derived", "source": "velocity curve", "n_sites": 3,
        },
    }
    before_sources = {k: v.get("source") for k, v in prov.items()}
    wr.normalize_flagship_provenance(prov, 3)
    assert prov["land_ownership"]["n_fallback"] == 1
    assert "parcel" in prov["land_ownership"]["fallback_reason"].lower()
    assert prov["litter_complaint_density"]["n_real"] == 0
    assert prov["litter_complaint_density"]["n_fallback"] == 3
    assert prov["navigable_dist_m"]["n_real"] == 3
    assert prov["velocity_transport_favorability"]["n_real"] == 3
    assert {k: v.get("source") for k, v in prov.items()} == before_sources


# ── API endpoints (fixture region, offline) ──────────────────────────

@pytest.fixture()
def fixture_region_api(tmp_path, monkeypatch):
    import api.main as api
    rdir = tmp_path / "regions"
    rdir.mkdir()
    index = {"generated": "2026-07-06", "regions": [
        {"slug": "testville", "name": "Testville, NC", "bbox": [-79.0, 35.9, -78.8, 36.0],
         "center": [-78.9, 35.95], "site_count": 2, "params_varying": 21,
         "scored_date": "2026-07-06", "status": "ok"}]}
    (rdir / "index.json").write_text(json.dumps(index))
    doc = {"type": "FeatureCollection", "note": "fixture",
           "provenance": {"varying": ["a"], "constant": ["b"], "parameters": {}},
           "features": [
               {"type": "Feature", "geometry": {"type": "Point", "coordinates": [-78.9, 35.95]},
                "properties": {"rank": 1, "segment_id": 7, "composite_score": 50.0}},
               {"type": "Feature", "geometry": {"type": "Point", "coordinates": [-78.91, 35.96]},
                "properties": {"rank": 2, "segment_id": 9, "composite_score": 40.0}},
           ]}
    (rdir / "testville.geojson").write_text(json.dumps(doc))
    monkeypatch.setattr(api, "REGIONS_DIR", rdir)
    monkeypatch.setattr(api, "_regions_index_cache", None)
    monkeypatch.setattr(api, "_region_candidates_cache", {})
    return api


def test_api_regions_index(fixture_region_api):
    import asyncio
    out = asyncio.run(fixture_region_api.get_regions())
    assert out["regions"][0]["slug"] == "testville"
    assert out["regions"][0]["params_varying"] == 21


def test_api_region_candidates_and_404(fixture_region_api):
    import asyncio
    api = fixture_region_api
    doc = asyncio.run(api.get_region_candidates("testville"))
    assert len(doc["features"]) == 2
    assert doc["features"][0]["properties"]["rank"] == 1
    for bad in ("nope", "../etc/passwd", "TESTVILLE", "a b"):
        resp = asyncio.run(api.get_region_candidates(bad))
        assert getattr(resp, "status_code", 200) == 404


def test_write_zero_region_is_honest_not_a_failure(tmp_path, monkeypatch):
    """A town with no deployable site writes a valid empty geojson + an ok index
    entry carrying a reason — never a gate loosened or a site fabricated."""
    import scripts.run_regions as rr
    monkeypatch.setattr(rr, "OUT_DIR", tmp_path)
    region = {"slug": "emptyville", "name": "Emptyville, NC", "state": "NC",
              "bbox": [-79.0, 35.9, -78.98, 35.92], "center": [-78.99, 35.91],
              "utm_epsg": 32617, "tier": "town",
              "width_curve": {"code": "APL"}, "flood_method": "none",
              "notes": "coastal plain"}
    entry = rr.write_zero_region(
        region, 3, "all 3 candidate sites removed by the hard gates",
        mask_stats={"pre_mask": 4, "removed": 1},
    )
    assert entry["status"] == "ok" and entry["site_count"] == 0
    assert "hard gates" in entry["zero_reason"]
    doc = json.load(open(tmp_path / "emptyville.geojson"))
    assert doc["features"] == []                       # no fabricated sites
    assert doc["provenance"]["zero_reason"] == entry["zero_reason"]
    assert doc["provenance"]["candidates_pre_gate"] == 3
    assert doc["provenance"]["stream_mask"]["pre_mask"] == 4
    assert doc["provenance"]["stream_mask"]["removed"] == 1


def test_3dep_image_server_request_is_exact_10m_product():
    """The WMS fallback must stay on official 1/3-arc-second 3DEP and request
    a bounded target-UTM raster, never the service's unfiltered dynamic mosaic."""
    from core.pipeline import _image_server_export_params

    params = _image_server_export_params(
        (-79.5147, 35.6856, -79.4126, 35.7685), 10, "EPSG:32617"
    )
    width, height = map(int, params["size"].split(","))
    assert params["bboxSR"] == params["imageSR"] == "32617"
    assert 900 <= width <= 1000 and 900 <= height <= 1000
    assert "USGS 1/3 Arc Second%" in params["mosaicRule"]
    assert params["pixelType"] == "F32"


def test_tourism_source_failure_is_none_not_assumed(monkeypatch):
    """An Overpass outage is a documented caller fallback, never an assumed
    urban amenity density or a per-candidate retry storm."""
    import core.impact as impact
    from shapely.geometry import Point

    monkeypatch.setattr(impact, "_bbox_osm_features", lambda *a, **k: None)
    assert impact.get_tourism_amenity_density(
        Point(700000, 4000000), bbox=(-79.0, 35.9, -78.8, 36.1)
    ) is None


def test_overpass_env_accepts_interpreter_url(monkeypatch):
    """The operator knob normalizes an interpreter URL to the base URL OSMnx
    1.x expects, preventing a silent /interpreter/interpreter endpoint."""
    ox = pytest.importorskip("osmnx")  # requirements-full dep; CI installs the light set
    import scripts.run_regions as rr

    monkeypatch.delattr(rr._configure_osmnx, "_done", raising=False)
    monkeypatch.setenv(
        "GRIME_OVERPASS_ENDPOINT",
        "https://example.test/overpass/api/interpreter/",
    )
    monkeypatch.setenv("GRIME_OVERPASS_RATE_LIMIT", "off")
    old = ox.settings.overpass_endpoint
    old_rate_limit = ox.settings.overpass_rate_limit
    try:
        rr._configure_osmnx()
        assert ox.settings.overpass_endpoint == "https://example.test/overpass/api"
        assert ox.settings.overpass_rate_limit is False
    finally:
        ox.settings.overpass_endpoint = old
        ox.settings.overpass_rate_limit = old_rate_limit
        monkeypatch.delattr(rr._configure_osmnx, "_done", raising=False)


def test_supervisor_resume_skips_built_regions(tmp_path, monkeypatch):
    """The supervisor must not re-run a region that has its output and an ok
    index entry."""
    import types
    import scripts.run_regions as rr
    monkeypatch.setattr(rr, "OUT_DIR", tmp_path)
    (tmp_path / "done.geojson").write_text("{}")
    cfg = {"defaults": {}, "regions": [
        {"slug": "done", "name": "Done, NC", "state": "NC", "bbox": [0, 0, 1, 1],
         "center": [0.5, 0.5], "tier": "town"},
        {"slug": "todo", "name": "Todo, NC", "state": "NC", "bbox": [0, 0, 1, 1],
         "center": [0.5, 0.5], "tier": "town"}]}
    monkeypatch.setattr(rr, "CONFIG", tmp_path / "cfg.json")
    (tmp_path / "cfg.json").write_text(json.dumps(cfg))
    ran = []
    monkeypatch.setattr(rr.subprocess if hasattr(rr, "subprocess") else __import__("subprocess"),
                        "run", lambda *a, **k: types.SimpleNamespace(returncode=0))
    # supervise with a stub run_one by intercepting subprocess.run
    import subprocess as _sp
    monkeypatch.setattr(_sp, "run", lambda cmd, **k: (ran.append(cmd[cmd.index("--only") + 1]), types.SimpleNamespace(returncode=0))[1])
    monkeypatch.setattr(rr, "load_index", lambda: {"generated": None, "regions": [
        {"slug": "done", "status": "ok", "site_count": 0}]})
    monkeypatch.setattr(rr, "upsert", lambda idx, e: None)
    args = types.SimpleNamespace(tier="town", limit=None, timeout=60, pace=0, jitter=0, no_retry=True)
    rr.supervise(args)
    assert "todo" in ran and "done" not in ran      # resume skipped the built region


_SURFACE = {"waterway": "stream", "underground": False}


def test_river_name_matching(tmp_path, monkeypatch):
    """add_river_names assigns each site its nearest NAMED waterway within 1 km,
    preferring a specific name but KEEPING a real generic/type name ('Creek')
    rather than nulling it, and leaves genuinely-far sites null — never a
    fabricated name."""
    import scripts.add_river_names as arn

    # a named creek running east-west at lat 36.00, plus a generic-named ditch
    _ways = [
        ("Ellerbe Creek", [(-78.905, 36.000), (-78.895, 36.000), (-78.885, 36.000)], _SURFACE),
        ("Creek", [(-78.905, 36.050), (-78.895, 36.050)], _SURFACE),   # generic → kept, not nulled
    ]
    monkeypatch.setattr(arn, "named_waterways", lambda bbox: _ways)
    monkeypatch.setattr(arn, "all_waterways", lambda bbox: _ways)
    monkeypatch.setattr(arn, "named_flowlines_nhd", lambda bbox: [])  # no NHD in test
    rdir = tmp_path
    monkeypatch.setattr(arn, "REGIONS", rdir)
    doc = {"type": "FeatureCollection",
           "region": {"bbox": [-79.0, 35.9, -78.8, 36.1], "utm_epsg": 32617},
           "features": [
               # on the creek → Ellerbe Creek
               {"type": "Feature", "geometry": {"type": "Point", "coordinates": [-78.900, 36.0005]},
                "properties": {"segment_id": 1}},
               # ~2 km away from any named water → null
               {"type": "Feature", "geometry": {"type": "Point", "coordinates": [-78.900, 36.020]},
                "properties": {"segment_id": 2}},
               # near the generic 'Creek' → keep the real name 'Creek'
               {"type": "Feature", "geometry": {"type": "Point", "coordinates": [-78.900, 36.0502]},
                "properties": {"segment_id": 3}},
           ]}
    (rdir / "testregion.geojson").write_text(json.dumps(doc))
    slug, n, named, status, stats = arn.add_names("testregion")
    assert status == "ok" and n == 3 and named == 2
    out = json.load(open(rdir / "testregion.geojson"))
    props = [f["properties"]["river_name"] for f in out["features"]]
    assert props[0] == "Ellerbe Creek"
    assert props[1] is None            # >1 km away → no fabricated name
    assert props[2] == "Creek"         # real generic name kept, not nulled


def test_river_name_prefers_specific_over_generic(tmp_path, monkeypatch):
    """When both a specific and a bare generic name are within range, the site
    gets the specific one (unless the generic is much closer)."""
    import scripts.add_river_names as arn
    # specific creek ~60 m south, generic 'Creek' ~30 m north of the site
    _ways = [
        ("Sandy Creek", [(-78.905, 35.99946), (-78.885, 35.99946)], _SURFACE),  # ~60 m
        ("Creek",       [(-78.905, 36.00027), (-78.885, 36.00027)], _SURFACE),  # ~30 m
    ]
    monkeypatch.setattr(arn, "named_waterways", lambda bbox: _ways)
    monkeypatch.setattr(arn, "all_waterways", lambda bbox: _ways)
    monkeypatch.setattr(arn, "named_flowlines_nhd", lambda bbox: [])
    monkeypatch.setattr(arn, "REGIONS", tmp_path)
    doc = {"type": "FeatureCollection",
           "region": {"bbox": [-79.0, 35.9, -78.8, 36.1], "utm_epsg": 32617},
           "features": [{"type": "Feature",
                         "geometry": {"type": "Point", "coordinates": [-78.900, 36.000]},
                         "properties": {"segment_id": 1}}]}
    (tmp_path / "r.geojson").write_text(json.dumps(doc))
    slug, n, named, status, stats = arn.add_names("r")
    out = json.load(open(tmp_path / "r.geojson"))
    assert out["features"][0]["properties"]["river_name"] == "Sandy Creek"


def test_river_name_fetch_failure_keeps_unnamed(tmp_path, monkeypatch):
    import scripts.add_river_names as arn
    monkeypatch.setattr(arn, "named_waterways", lambda bbox: None)        # Overpass failed
    monkeypatch.setattr(arn, "all_waterways", lambda bbox: None)
    monkeypatch.setattr(arn, "named_flowlines_nhd", lambda bbox: None)    # NHD failed
    monkeypatch.setattr(arn, "REGIONS", tmp_path)
    doc = {"type": "FeatureCollection", "region": {"bbox": [-79, 35.9, -78.8, 36.1], "utm_epsg": 32617},
           "features": [{"type": "Feature", "geometry": {"type": "Point", "coordinates": [-78.9, 36.0]},
                         "properties": {"segment_id": 1}}]}
    (tmp_path / "r.geojson").write_text(json.dumps(doc))
    slug, n, named, status, stats = arn.add_names("r")
    assert named == 0 and "failed" in status
    # file not corrupted; no river_name fabricated, no geometry moved, no streams added
    out = json.load(open(tmp_path / "r.geojson"))
    assert "river_name" not in out["features"][0]["properties"]
    assert out["features"][0]["geometry"]["coordinates"] == [-78.9, 36.0]
    assert "streams" not in out


def test_single_source_outage_keeps_file_untouched(tmp_path, monkeypatch):
    """ONE source down must leave the file byte-identical: a partial rebuild
    would delete baked rivers (or swap their geometry to the weaker source)
    while sites keep names/snaps that point at them."""
    import scripts.add_river_names as arn
    monkeypatch.setattr(arn, "REGIONS", tmp_path)
    # First: a healthy both-sources run bakes names + streams + snaps.
    _ways = [("Ellerbe Creek", [(-78.905, 36.000), (-78.885, 36.000)], _SURFACE)]
    monkeypatch.setattr(arn, "named_waterways", lambda bbox: _ways)
    monkeypatch.setattr(arn, "all_waterways", lambda bbox: _ways)
    monkeypatch.setattr(arn, "named_flowlines_nhd", lambda bbox: [])
    doc = {"type": "FeatureCollection",
           "region": {"bbox": [-79.0, 35.9, -78.8, 36.1], "utm_epsg": 32617},
           "features": [{"type": "Feature",
                         "geometry": {"type": "Point", "coordinates": [-78.900, 36.0005]},
                         "properties": {"segment_id": 1}}]}
    (tmp_path / "r.geojson").write_text(json.dumps(doc))
    arn.add_names("r")
    healthy = (tmp_path / "r.geojson").read_text()
    assert "Ellerbe Creek" in healthy and "streams" in healthy
    # Then: NHD down (OSM still up) → nothing may change.
    monkeypatch.setattr(arn, "named_flowlines_nhd", lambda bbox: None)
    slug, n, named, status, stats = arn.add_names("r")
    assert "nhd fetch failed" in status and named == 1   # kept count reported
    assert (tmp_path / "r.geojson").read_text() == healthy
    # And: the all-waterways geometry fetch down → nothing may change either.
    monkeypatch.setattr(arn, "named_flowlines_nhd", lambda bbox: [])
    monkeypatch.setattr(arn, "all_waterways", lambda bbox: None)
    slug, n, named, status, stats = arn.add_names("r")
    assert "overpass-all fetch failed" in status
    assert (tmp_path / "r.geojson").read_text() == healthy
    # And: the naming fetch down → nothing may change either.
    monkeypatch.setattr(arn, "all_waterways", lambda bbox: _ways)
    monkeypatch.setattr(arn, "named_waterways", lambda bbox: None)
    slug, n, named, status, stats = arn.add_names("r")
    assert "overpass-names fetch failed" in status
    assert (tmp_path / "r.geojson").read_text() == healthy


def test_no_named_waterways_unsnaps_and_clears_markers(tmp_path, monkeypatch):
    """When both sources succeed but return nothing named, a previously-snapped
    site must return to its DEM position with the dem_/snap_ markers removed —
    never a snapped coordinate pointing at a river that is no longer drawn."""
    import scripts.add_river_names as arn
    monkeypatch.setattr(arn, "REGIONS", tmp_path)
    _ways = [("Ellerbe Creek", [(-78.905, 36.000), (-78.885, 36.000)], _SURFACE)]
    monkeypatch.setattr(arn, "named_waterways", lambda bbox: _ways)
    monkeypatch.setattr(arn, "all_waterways", lambda bbox: _ways)
    monkeypatch.setattr(arn, "named_flowlines_nhd", lambda bbox: [])
    doc = {"type": "FeatureCollection",
           "region": {"bbox": [-79.0, 35.9, -78.8, 36.1], "utm_epsg": 32617},
           "features": [{"type": "Feature",
                         "geometry": {"type": "Point", "coordinates": [-78.900, 36.0005]},
                         "properties": {"segment_id": 1}}]}
    (tmp_path / "r.geojson").write_text(json.dumps(doc))
    arn.add_names("r")
    snapped = json.load(open(tmp_path / "r.geojson"))["features"][0]
    assert "snap_dist_m" in snapped["properties"]
    # Re-run with all sources HEALTHY but empty.
    monkeypatch.setattr(arn, "named_waterways", lambda bbox: [])
    monkeypatch.setattr(arn, "all_waterways", lambda bbox: [])
    slug, n, named, status, stats = arn.add_names("r")
    assert status == "no named waterways in bbox"
    out = json.load(open(tmp_path / "r.geojson"))
    f = out["features"][0]
    assert f["geometry"]["coordinates"] == [-78.900, 36.0005]   # back at DEM position
    assert f["properties"]["river_name"] is None
    for k in ("dem_lat", "dem_lon", "snap_dist_m"):
        assert k not in f["properties"]
    assert out["streams"]["features"] == []


def test_streams_baked_and_sites_snapped(tmp_path, monkeypatch):
    """add_river_names bakes the FULL network — merged surface line per named
    river, its long culverted reaches as a separate dashed (underground:1)
    feature, unnamed ways as context — and snaps sites onto drawn geometry
    within 150 m (unnamed sites onto unnamed ways, flagged), preserving the
    DEM coordinate and changing NO score/rank property."""
    import scripts.add_river_names as arn
    culvert = {"waterway": "stream", "underground": True}
    _ways = [
        # two connectable segments of the same creek → must merge into ONE line
        ("Ellerbe Creek", [(-78.905, 36.000), (-78.895, 36.000)], _SURFACE),
        ("Ellerbe Creek", [(-78.895, 36.000), (-78.885, 36.000)], _SURFACE),
        # a long culverted reach (~180 m) → drawn as a SEPARATE underground feature
        ("Ellerbe Creek", [(-78.885, 36.000), (-78.883, 36.000)], culvert),
        # a far river with no site → drawn as named context
        ("Eno River", [(-78.905, 36.090), (-78.885, 36.090)], _SURFACE),
        # an unnamed stream (~1.8 km, passes the 120 m gate) → unnamed context
        ("", [(-78.905, 36.020), (-78.885, 36.020)], _SURFACE),
    ]
    monkeypatch.setattr(arn, "named_waterways",
                        lambda bbox: [w for w in _ways if w[0]])
    monkeypatch.setattr(arn, "all_waterways", lambda bbox: _ways)
    monkeypatch.setattr(arn, "named_flowlines_nhd", lambda bbox: [])
    monkeypatch.setattr(arn, "REGIONS", tmp_path)
    doc = {"type": "FeatureCollection",
           "region": {"bbox": [-79.0, 35.9, -78.8, 36.1], "utm_epsg": 32617},
           "features": [
               # ~55 m north of the creek → named + snapped onto the line
               {"type": "Feature", "geometry": {"type": "Point", "coordinates": [-78.900, 36.0005]},
                "properties": {"segment_id": 1, "rank": 1, "composite_score": 57.5}},
               # ~890 m north → named (within 1 km) but NOT snapped (>150 m)
               {"type": "Feature", "geometry": {"type": "Point", "coordinates": [-78.900, 36.008]},
                "properties": {"segment_id": 2, "rank": 2, "composite_score": 42.0}},
               # ~2.2 km from any NAMED water but ~55 m from the unnamed stream
               # → stays null-named, snaps onto the unnamed way, gets flagged
               {"type": "Feature", "geometry": {"type": "Point", "coordinates": [-78.900, 36.0205]},
                "properties": {"segment_id": 3, "rank": 3, "composite_score": 40.0}},
           ]}
    (tmp_path / "r.geojson").write_text(json.dumps(doc))
    slug, n, named, status, stats = arn.add_names("r")
    assert status == "ok" and named == 2
    assert stats["snapped"] == 2 and stats["snap_unnamed"] == 1
    out = json.load(open(tmp_path / "r.geojson"))

    feats = out["streams"]["features"]
    ell_surf = [f for f in feats if f["properties"]["name"] == "Ellerbe Creek"
                and not f["properties"]["underground"]]
    ell_under = [f for f in feats if f["properties"]["name"] == "Ellerbe Creek"
                 and f["properties"]["underground"]]
    eno = [f for f in feats if f["properties"]["name"] == "Eno River"]
    unnamed = [f for f in feats if f["properties"]["name"] is None]
    assert len(ell_surf) == 1 and len(ell_under) == 1 and len(eno) == 1 and len(unnamed) == 1
    assert ell_surf[0]["properties"]["n_sites"] == 2
    assert ell_surf[0]["geometry"]["type"] == "LineString"   # merged into one
    xs = [c[0] for c in ell_surf[0]["geometry"]["coordinates"]]
    assert max(xs) <= -78.885 + 1e-6         # surface stops where the culvert starts
    assert eno[0]["properties"]["n_sites"] == 0

    # site 1: snapped onto the creek (lat == 36.000), DEM preserved, scores untouched
    f1 = out["features"][0]
    assert abs(f1["geometry"]["coordinates"][1] - 36.000) < 1e-4
    assert f1["properties"]["dem_lat"] == 36.0005 and f1["properties"]["dem_lon"] == -78.900
    assert 0 < f1["properties"]["snap_dist_m"] <= 150
    assert f1["properties"]["composite_score"] == 57.5 and f1["properties"]["rank"] == 1

    # site 2: named but unsnapped — geometry unchanged, no dem_/snap_ markers
    f2 = out["features"][1]
    assert f2["geometry"]["coordinates"] == [-78.900, 36.008]
    assert "dem_lat" not in f2["properties"] and "snap_dist_m" not in f2["properties"]
    assert f2["properties"]["composite_score"] == 42.0

    # site 3: null-named, snapped onto the unnamed way, flagged for the UI
    f3 = out["features"][2]
    assert f3["properties"]["river_name"] is None
    assert f3["properties"]["on_unnamed_waterway"] is True
    assert abs(f3["geometry"]["coordinates"][1] - 36.020) < 1e-4
    assert f3["properties"]["composite_score"] == 40.0


def test_snap_is_idempotent(tmp_path, monkeypatch):
    """Re-running the script must re-derive the snap from dem_lat/dem_lon, not
    from the already-snapped coordinate — output is byte-identical on a re-run."""
    import scripts.add_river_names as arn
    _ways = [("Ellerbe Creek", [(-78.905, 36.000), (-78.885, 36.000)], _SURFACE)]
    monkeypatch.setattr(arn, "named_waterways", lambda bbox: _ways)
    monkeypatch.setattr(arn, "all_waterways", lambda bbox: _ways)
    monkeypatch.setattr(arn, "named_flowlines_nhd", lambda bbox: [])
    monkeypatch.setattr(arn, "REGIONS", tmp_path)
    doc = {"type": "FeatureCollection",
           "region": {"bbox": [-79.0, 35.9, -78.8, 36.1], "utm_epsg": 32617},
           "features": [{"type": "Feature",
                         "geometry": {"type": "Point", "coordinates": [-78.900, 36.0005]},
                         "properties": {"segment_id": 1}}]}
    (tmp_path / "r.geojson").write_text(json.dumps(doc))
    arn.add_names("r")
    first = (tmp_path / "r.geojson").read_text()
    arn.add_names("r")
    second = (tmp_path / "r.geojson").read_text()
    assert first == second


def test_api_regions_empty_when_unbuilt(tmp_path, monkeypatch):
    import asyncio
    import api.main as api
    monkeypatch.setattr(api, "REGIONS_DIR", tmp_path / "absent")
    monkeypatch.setattr(api, "_regions_index_cache", None)
    out = asyncio.run(api.get_regions())
    assert out["regions"] == []


# ── built-output integrity (runs only once regions exist) ────────────

def _built_index():
    p = os.path.join(REGIONS_DIR, "index.json")
    return json.load(open(p)) if os.path.exists(p) else None


@pytest.mark.skipif(_built_index() is None, reason="regions not built yet")
def test_built_regions_match_index():
    idx = _built_index()
    for entry in idx["regions"]:
        if not entry["status"].startswith("ok"):
            continue
        path = os.path.join(REGIONS_DIR, f"{entry['slug']}.geojson")
        assert os.path.exists(path), entry["slug"]
        doc = json.load(open(path))
        assert len(doc["features"]) == entry["site_count"], entry["slug"]
        prov = doc["provenance"]
        assert len(prov["varying"]) == entry["params_varying"], entry["slug"]
        assert prov["n_parameters"] == 27
        # ranks are unique and 1-based (the API detail contract)
        ranks = [f["properties"]["rank"] for f in doc["features"]]
        assert ranks == sorted(ranks) and len(set(ranks)) == len(ranks)
        if ranks:
            assert ranks[0] == 1
        # every parameter records provenance, and no parameter is undocumented
        documented = set(prov["parameters"].keys())
        assert documented == set(prov["varying"]) | set(prov["constant"]) or \
            documented >= set(prov["varying"]), entry["slug"]


def test_stream_mask_union_and_gate(monkeypatch):
    """The stream mask is the union of OSM+NHD geometry; a candidate within
    150 m is kept, one farther is removed, and a source outage returns None
    (the runner aborts rather than running unmasked)."""
    import geopandas as gpd
    from shapely.geometry import Point
    import scripts.run_regions as rr
    import scripts.add_river_names as arn
    region = {"slug": "t", "bbox": [-79.0, 35.9, -78.8, 36.1], "utm_epsg": 32617}
    monkeypatch.setattr(arn, "all_waterways", lambda bbox: [
        ("", [(-78.905, 36.000), (-78.885, 36.000)], {"waterway": "stream", "underground": False})])
    monkeypatch.setattr(arn, "named_flowlines_nhd", lambda bbox: [])
    mask = rr.stream_mask_union(region)
    assert mask is not None and not mask.is_empty
    utm = "EPSG:32617"
    cands = gpd.GeoDataFrame(
        {"which": ["near", "far"]},
        geometry=[Point(-78.900, 36.0005), Point(-78.900, 36.05)],
        crs="EPSG:4326").to_crs(utm)
    kept = rr.apply_stream_mask(cands, mask)        # the gate run_region uses
    assert list(kept["which"]) == ["near"]          # ~55 m kept, ~5.5 km removed
    # empty mask (healthy sources, no waterways) → everything removed
    from shapely.geometry import GeometryCollection
    assert len(rr.apply_stream_mask(cands, GeometryCollection())) == 0
    # unnamed CULVERT must not hold a site in the mask (never drawn)
    monkeypatch.setattr(arn, "all_waterways", lambda bbox: [
        ("", [(-78.905, 36.000), (-78.885, 36.000)],
         {"waterway": "stream", "underground": True})])
    m2 = rr.stream_mask_union(region)
    assert len(rr.apply_stream_mask(cands, m2)) == 0
    # outage → None → caller refuses to run unmasked
    monkeypatch.setattr(arn, "named_flowlines_nhd", lambda bbox: None)
    assert rr.stream_mask_union(region) is None


def test_failed_tiger_page_is_unknown_not_a_short_inventory(monkeypatch):
    full = {"features": [{"type": "Feature", "properties": {"GEOID": f"37063{i:07d}"},
                          "geometry": {"type": "Point", "coordinates": [-78.9, 36.0]}}
                         for i in range(1000)]}
    monkeypatch.setattr(rg, "cached_get_json",
                        lambda url, params=None, **k: full if params["resultOffset"] == 0 else None)
    assert rg._tiger_blockgroups_bbox((-79, 35, -78, 36)) is None


def test_missing_acs_county_is_unknown_not_zero_population(monkeypatch):
    from shapely.geometry import box
    bg = gpd.GeoDataFrame({"GEOID": ["370010001001", "370630001001"]},
                          geometry=[box(-79, 36, -78.9, 36.1), box(-78.9, 36, -78.8, 36.1)],
                          crs="EPSG:4326")
    row = {c: "10" for c in ["B01003_001E", "B03002_001E", "B03002_003E"]
           + [f"C17002_00{i}E" for i in range(1, 8)]}
    monkeypatch.setattr(rg, "_tiger_blockgroups_bbox", lambda bbox: bg)
    monkeypatch.setattr(rg, "_acs_county_rows", lambda st, cty:
                        pd.DataFrame([{**row, "GEOID": "370010001001"}]) if cty == "001" else None)
    assert rg.census_blockgroups_for_bbox((-79, 36, -78.8, 36.1), "EPSG:32617") is None


def test_empty_block_group_keeps_its_density_and_has_no_index(monkeypatch):
    from shapely.geometry import box
    ids = ["370010001001", "370010001002", "370010001003"]
    bg = gpd.GeoDataFrame({"GEOID": ids}, crs="EPSG:4326", geometry=[
        box(-79 + i / 10, 36, -78.9 + i / 10, 36.1) for i in range(3)])
    acs = pd.DataFrame({"GEOID": ids, "B01003_001E": ["100", "200", "0"],
                        "B03002_001E": ["100", "200", "0"], "B03002_003E": ["90", "20", "0"],
                        "C17002_001E": ["100", "200", "0"],
                        **{f"C17002_00{i}E": ["1", "20", "0"] for i in range(2, 8)}})
    monkeypatch.setattr(rg, "_tiger_blockgroups_bbox", lambda bbox: bg)
    monkeypatch.setattr(rg, "_acs_county_rows", lambda st, cty: acs.copy())
    now, before = (rg.census_blockgroups_for_bbox((-79, 36, -78.7, 36.1), "EPSG:32617",
                                                  rank_empty=r) for r in (False, True))
    assert list(now["demo_index"][:2]) == [0.5, 1.0] and pd.isna(now["demo_index"][2])
    assert before["demo_index"].notna().all()
    assert list(now["density"]) == list(before["density"]) and now["density"][2] == 0


def test_border_city_lists_every_state_it_covers():
    from shapely.geometry import box
    from scripts.build_expansion_config import source_states
    polys = {"MO": box(-95, 38, -94.6, 40), "KS": box(-96, 38, -95, 40),
             "IA": box(-96, 39.999, -94, 41), "CA": box(-120, 35, -118, 37)}
    assert source_states((-95.1, 39, -94.7, 40), "MO", polys) == ["MO", "KS"]  # IA is a sliver


def test_configured_border_regions_carry_their_neighbours():
    cfg = {r["slug"]: r for r in json.loads(
        open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "scripts", "regions.json")).read())["regions"]}
    assert cfg["washington-dc"]["source_states"] == ["DC", "MD", "VA"]
    assert cfg["lexington-ky"]["name"] == "Lexington, KY"


# ── zero regions, worker crashes, config rebuilds ────────────────────

_ZERO_REGION = {"slug": "t", "name": "T, NC", "state": "NC", "tier": "town",
                "bbox": [-79.0, 35.9, -78.98, 35.92], "center": [-78.99, 35.91],
                "utm_epsg": 32617, "flood_method": "none", "notes": "n",
                "width_curve": {"code": "AHI", "source": "Bieger"}}
_DEFAULTS = {"resolution_m": 10, "threshold_cells": 20000, "spacing_m": 200,
             "sensitivity_n": 2, "seed": 1}


def _stub_pipeline(monkeypatch, tmp_path, elevation, cands=None):
    import numpy as np
    import core.pipeline as pipeline
    import scripts.run_regions as rr
    hydrology = (None, None, np.full((20, 20), 7), elevation, (10.0, 0, 0, 0, -10.0, 0))
    monkeypatch.setattr(pipeline, "fetch_dem", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "process_hydrology", lambda *a, **k: hydrology)
    monkeypatch.setattr(rr, "run_pipeline", lambda **k: (None, cands, hydrology))
    monkeypatch.setattr(rr, "_configure_osmnx", lambda: None)
    monkeypatch.setattr(rr, "OUT_DIR", tmp_path / "out")
    monkeypatch.setattr(rr, "WORK_DIR", tmp_path / "work")
    return rr


def test_no_streams_is_a_zero_only_on_a_usable_dem(tmp_path, monkeypatch):
    import numpy as np
    from core.pipeline import UnusableDEM
    good = np.add.outer(np.arange(20.0), np.arange(20.0))
    rr = _stub_pipeline(monkeypatch, tmp_path, good)
    entry = rr.run_region(dict(_ZERO_REGION), _DEFAULTS)
    assert entry["status"] == "ok" and entry["site_count"] == 0
    doc = json.loads((tmp_path / "out" / "t.geojson").read_text())
    assert doc["provenance"]["dem"] == {"finite_fraction": 1.0,
                                        "max_accumulation_cells": 7}
    (tmp_path / "out" / "t.geojson").unlink()
    for bad in (good * np.nan, good * 0):
        rr = _stub_pipeline(monkeypatch, tmp_path, bad)
        with pytest.raises(UnusableDEM):
            rr.run_region(dict(_ZERO_REGION), _DEFAULTS)
        assert not (tmp_path / "out" / "t.geojson").exists()


def test_hard_gate_zero_names_every_gate_and_counts_navigable(tmp_path, monkeypatch):
    import numpy as np
    from shapely.geometry import Point
    cands = gpd.GeoDataFrame({"navigable_dist_m": [40.0, 900.0]},
                             geometry=[Point(0, 0), Point(1, 1)], crs="EPSG:32617")
    rr = _stub_pipeline(monkeypatch, tmp_path, np.zeros((20, 20)), cands)
    monkeypatch.setattr(rr, "stream_mask_union", lambda r: Point(0, 0).buffer(10))
    monkeypatch.setattr(rr, "wire_region_parameters", lambda c, r: (c, {}))
    monkeypatch.setattr(rr, "sensitivity_analysis", lambda w, **k: w.iloc[0:0])
    entry = rr.run_region(dict(_ZERO_REGION), _DEFAULTS)
    assert "(velocity/width/ownership/navigability)" in entry["zero_reason"]
    doc = json.loads((tmp_path / "out" / "t.geojson").read_text())
    assert doc["provenance"]["gated_navigable"] == 1


def test_killed_worker_is_a_failure_and_is_retried(tmp_path, monkeypatch, capsys):
    import types
    import scripts.run_regions as rr
    out = tmp_path / "out"
    out.mkdir()
    (out / "t.geojson").write_text(json.dumps({"features": []}))
    (tmp_path / "cfg.json").write_text(json.dumps(
        {"defaults": _DEFAULTS, "regions": [_ZERO_REGION]}))
    monkeypatch.setattr(rr, "_ROOT", str(tmp_path))
    monkeypatch.setattr(rr, "OUT_DIR", out)
    monkeypatch.setattr(rr, "INDEX", out / "index.json")
    monkeypatch.setattr(rr, "CONFIG", tmp_path / "cfg.json")
    rr.save_index({"regions": [{"slug": "t", "status": "ok", "site_count": 3}]})
    runs = []
    monkeypatch.setattr("subprocess.run", lambda cmd, **k: (
        runs.append(cmd), types.SimpleNamespace(returncode=-9))[1])
    rr.supervise(types.SimpleNamespace(tier=None, limit=None, timeout=60, pace=0,
                                       jitter=0, no_retry=False, force=True))
    assert len(runs) == 2                                # first try + retry pass
    entry = rr.load_index()["regions"][0]
    assert entry["status"] == "ok" and entry["site_count"] == 3      # still served
    assert entry["rerun_failed"] == "failed: worker exit -9"
    assert "1 failed: ['t']" in capsys.readouterr().out


def test_nc_config_rebuild_keeps_what_later_steps_added(tmp_path, monkeypatch):
    import scripts.build_nc_config as nc
    places = [{"geoid": str(i), "name": n, "lsad": "43", "aland_km2": 4.0, "lat": lat,
               "lon": -78.0, "population": pop}
              for i, (n, lat, pop) in enumerate([("Alpha", 35.0, 900), ("Beta", 35.5, 800)])]
    monkeypatch.setattr(nc, "CONFIG", tmp_path / "cfg.json")
    monkeypatch.setattr(nc, "load_places", lambda: [dict(p) for p in places])
    monkeypatch.setattr(nc, "join_population", lambda t: t)
    monkeypatch.setattr(nc, "load_provinces", lambda: [])
    monkeypatch.setattr(nc, "classify", lambda *a: "Coastal Plain")
    monkeypatch.setattr(sys, "argv", ["build_nc_config.py"])
    metro = {"slug": "metro", "bbox": [-80.0, 36.0, -79.9, 36.1]}
    nc.CONFIG.write_text(json.dumps({"regions": [metro]}))
    nc.main()
    cfg = json.loads(nc.CONFIG.read_text())
    assert [r["slug"] for r in cfg["regions"]] == ["metro", "alpha", "beta"]
    alpha = cfg["regions"][1]
    alpha.update(source_states=["NC", "SC"], flood_method="sir2014_hr4",
                 i24h50y_in=7.5, notes="NC Coastal Plain (HR4)")
    # Later tiers sit on top of a town and after it in the file.
    cfg["regions"].append({"slug": "cdp", "tier": "cdp", "bbox": alpha["bbox"]})
    nc.CONFIG.write_text(json.dumps(cfg, indent=1) + "\n")
    before = nc.CONFIG.read_text()
    nc.main()
    assert nc.CONFIG.read_text() == before


def test_flood_note_keeps_place_text(config):
    from scripts.build_flood_config import note_suffix
    assert note_suffix({"tier": "town", "merged_places": ["A", "B"]}) == (
        "; merged nearby towns: A, B")
    assert note_suffix({"tier": "town"}) == ""
    for r in config["regions"]:
        if r.get("tier") in ("town", "cdp"):
            assert r["notes"].endswith(note_suffix(r)), r["slug"]


# ── what may name a river ────────────────────────────────────────────

def test_structures_never_name_a_river(monkeypatch):
    import scripts.add_river_names as arn
    line = [{"lon": -78.9, "lat": 36.0}, {"lon": -78.8, "lat": 36.0}]
    kinds = ["stream", "river", "fairway", "dam", "weir", "pressurised", "dock",
             "lock_gate", "link", "fish_pass", "boatyard", "fuel", "put_in",
             "floodgate", "flow_control"]
    monkeypatch.setattr(arn, "_cached_elements", lambda q, kind: [
        {"geometry": line, "tags": {"waterway": k, "name": k}} for k in kinds])
    assert [w[0] for w in arn.named_waterways((-79, 35.9, -78.8, 36.1))] == [
        "stream", "river", "fairway"]


@pytest.mark.parametrize("source", ["osm", "nhd"])
def test_unnamed_creeks_are_drawn_without_any_named_river(tmp_path, monkeypatch, source):
    import scripts.add_river_names as arn
    line = [(-78.905, 36.000), (-78.885, 36.000)]
    monkeypatch.setattr(arn, "named_waterways", lambda bbox: [])
    monkeypatch.setattr(arn, "all_waterways", lambda bbox:
                        [("", line, _SURFACE)] if source == "osm" else [])
    monkeypatch.setattr(arn, "named_flowlines_nhd", lambda bbox: [
        ("", {"type": "LineString", "coordinates": line})] if source == "nhd" else [])
    monkeypatch.setattr(arn, "REGIONS", tmp_path)
    (tmp_path / "r.geojson").write_text(json.dumps({
        "type": "FeatureCollection",
        "region": {"bbox": [-79.0, 35.9, -78.8, 36.1], "utm_epsg": 32617},
        "features": [{"type": "Feature",
                      "geometry": {"type": "Point", "coordinates": [-78.9, 36.0005]},
                      "properties": {"segment_id": 1}}]}))
    _slug, n, named, status, stats = arn.add_names("r")
    assert (n, named, status, stats["snap_unnamed"]) == (1, 0, "ok", 1)
    out = json.loads((tmp_path / "r.geojson").read_text())
    assert len(out["streams"]["features"]) == 1
    assert out["features"][0]["properties"]["river_name"] is None
    assert out["features"][0]["properties"]["on_unnamed_waterway"] is True


def test_region_run_stores_missing_velocity_as_null_and_reaches_all_intakes(monkeypatch):
    import numpy as np
    import scripts.run_regions as rr
    from core.region_sources import haversine_km
    from core.scoring import compute_composite_score
    from shapely.geometry import Point

    asked = {}
    stubs = {"comid_for_point": lambda lat, lon: "1" if lon > -81.95 else None,
             "erom_for_comids": lambda ids: {"1": {"q": 5.0}},
             "streamcat_impervious": lambda ids: {}, "erom_mean_q_cfs": lambda p: p.get("q"),
             "erom_seasonal_cv": lambda p: None, "erom_drainage_km2": lambda p: None,
             "nc_surface_intake_points": lambda box: asked.update(box=box) or [],
             "nc_parcel_owner_at": lambda lat, lon: "WAKE COUNTY",
             "nwn_navigable_union": lambda *a, **k: None}
    for name in ("tri_facility_points", "npdes_outfall_points", "cso_outfall_points",
                 "sems_superfund_points"):
        stubs[name] = lambda *a, **k: []
    for name, fn in stubs.items():
        monkeypatch.setattr(rr.rs, name, fn)
    monkeypatch.setattr(rr.rg, "census_blockgroups_for_bbox", lambda *a: None)
    monkeypatch.setattr(rr.rg, "nbi_bridge_points_paged", lambda *a: [])
    monkeypatch.setattr(rr, "complete_padus_inventory", lambda *a: (None, ""))
    monkeypatch.setattr(rr, "compute_bank_slopes_nc_lidar", lambda c, s: [None] * len(c))
    monkeypatch.setattr(rr, "osm_drive_graph", lambda *a, **k: None)
    monkeypatch.setattr(rr, "get_tourism_amenity_density", lambda *a, **k: None)
    cands = gpd.GeoDataFrame({
        "lat": [36.4] * 2, "lon": [-81.99, -81.9], "catchment_area_km2": [4.0, 5.0],
        "pixel_row": [2, 3], "pixel_col": [2, 3], "stream_order": [1, 2]},
        geometry=[Point(0, 0), Point(5000, 0)], crs="EPSG:32617")
    region = {"slug": "x", "name": "X", "state": "NC", "bbox": [-82.0, 36.3, -81.8, 36.5],
              "utm_epsg": 32617, "width_curve": {"code": "AHI"}, "flood_method": None,
              "estuary_ref": {"lat": 35, "lon": -76, "label": "e"},
              "beach_ref": {"lat": 34, "lon": -77, "label": "b"}, "notes": "",
              "_dem": np.add.outer(np.arange(9.0), np.arange(9.0)), "_streams": None,
              "_transform": (10, 0, 0, 0, -10, 0), "_fdir": None}
    gdf, prov = rr.wire_region_parameters(cands, region)
    assert list(gdf["flow_velocity_ms"].isna()) == [True, False]
    assert list(gdf["velocity_feasibility"].isna()) == [True, False]
    assert list(gdf["land_ownership"]) == [1.0, 1.0]
    for name in ("flow_velocity_ms", "velocity_feasibility", "velocity_transport_favorability"):
        assert (prov[name]["n_real"], prov[name]["n_fallback"]) == (1, 1)
        assert "remains null" in prov[name]["fallback_reason"]
    assert haversine_km(36.5, -82.0, 36.5, asked["box"][0]) >= 50
    assert len(compute_composite_score(gdf)) == 2          # the gate keeps both
