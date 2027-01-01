"""River-name bake, region output writes, and supervisor resume. All sources are
fakes: nothing here touches the network or mock_data/.

Run:  pytest tests/ -q
"""
import copy
import json
import os
import sys
import types

import geopandas as gpd
import numpy as np
import pytest
from shapely.geometry import LineString, Point

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import scripts.add_river_names as arn
import scripts.run_regions as rr
from core import real_sources as rs

BBOX = [-79.0, 35.9, -78.8, 36.1]


def _way(i, coords, **tags):
    return {"type": "way", "id": i, "tags": tags,
            "geometry": [{"lon": x, "lat": y} for x, y in coords]}


ELEMENTS = [
    _way(1, [(-78.905, 36.0001234), (-78.885, 36.0001234)],
         waterway="stream", name="Ellerbe Creek"),
    _way(2, [(-78.905, 36.02), (-78.885, 36.02)], waterway="stream"),
    _way(3, [(-78.95, 36.05), (-78.94, 36.05)], waterway="fairway", name="Dry Dock 6"),
    _way(4, [(-78.95, 36.06), (-78.94, 36.06)], waterway="dam"),
]


def _site(rank, lat, lon=-78.9, **props):
    return {"type": "Feature", "geometry": {"type": "Point", "coordinates": [lon, lat]},
            "properties": {"rank": rank, "segment_id": rank, "lat": lat, "lon": lon,
                           "composite_score": 60.0 - rank, "seasonal_cv": None, **props}}


def _region_doc(slug="r"):
    return {"type": "FeatureCollection", "note": "n",
            "region": {"slug": slug, "bbox": BBOX, "utm_epsg": 32617},
            "provenance": {"varying": ["a"], "parameters": {"a": {"n_real": 2}}},
            "features": [_site(1, 36.0005), _site(2, 36.0205), _site(3, 36.0505, -78.945)]}


@pytest.fixture()
def bake(tmp_path, monkeypatch):
    """A regions dir plus a fake Overpass; `calls` records each network query."""
    env = types.SimpleNamespace(dir=tmp_path / "regions", calls=[], sleeps=[],
                                answer={"elements": ELEMENTS}, status=200)
    env.dir.mkdir()

    def get(url, params=None, **kwargs):
        env.calls.append((url, params["data"]))
        return types.SimpleNamespace(status_code=env.status, json=lambda: env.answer)

    monkeypatch.setattr(rs, "_CACHE_DIR", tmp_path / "wire")
    monkeypatch.setattr(rs.requests, "get", get)
    monkeypatch.setattr(rs.time, "sleep", env.sleeps.append)
    monkeypatch.setattr(arn, "REGIONS", env.dir)
    monkeypatch.setattr(arn, "named_flowlines_nhd", lambda bbox: [])
    monkeypatch.setattr(arn, "SINGLE_ATTEMPT", False)
    monkeypatch.setattr(arn, "PACE_S", 0.0)
    monkeypatch.setattr(arn, "_last_overpass", None)

    def add(slug, doc=None, shift=0.0):
        doc = doc or _region_doc(slug)
        doc["region"]["bbox"] = [BBOX[0] + shift] + BBOX[1:]   # its own cache key
        arn.write_region_file(env.dir / f"{slug}.geojson", doc)
    env.add = add
    env.read = lambda slug: json.loads((env.dir / f"{slug}.geojson").read_text())
    return env


# ── one query per region ─────────────────────────────────────────────

def test_one_overpass_query_serves_both_pools(bake):
    named, every = arn.named_waterways(BBOX), arn.all_waterways(BBOX)
    assert len(bake.calls) == 1
    assert [w[0] for w in named] == ["Ellerbe Creek", "Dry Dock 6"]    # any named type
    assert [w[0] for w in every] == ["Ellerbe Creek", ""]    # channel types only


def test_answers_cached_before_the_merge_stay_authoritative(bake):
    w, s, e, n = BBOX
    old = (f'[out:json][timeout:120];(way["waterway"~"^(river|stream|canal|drain|'
           f'ditch)$"]({s},{w},{n},{e}););out geom;')
    key = arn.OVERPASS[-1] + "?" + json.dumps({"data": old}, sort_keys=True)
    rs._cache_path("riverall", key).write_text(json.dumps({"elements": ELEMENTS[1:2]}))
    assert [w[0] for w in arn.all_waterways(BBOX)] == [""]
    assert bake.calls == []


def test_bake_names_sites_and_is_free_to_rerun(bake):
    bake.add("r")
    assert arn.regions_missing_names(bake.dir) == ["r"]
    assert arn.main([]) == 0
    first = (bake.dir / "r.geojson").read_bytes()
    out = bake.read("r")
    assert [f["properties"]["river_name"] for f in out["features"]] == [
        "Ellerbe Creek", None, "Dry Dock 6"]
    assert arn.regions_missing_names(bake.dir) == []
    assert arn.main([]) == 0
    assert len(bake.calls) == 1
    assert (bake.dir / "r.geojson").read_bytes() == first


def test_bake_changes_only_display_fields(bake):
    bake.add("r")
    before = _region_doc("r")
    arn.main([])
    out = bake.read("r")
    for k in ("note", "region", "provenance", "type"):
        assert out[k] == before[k]
    for old, new in zip(before["features"], out["features"], strict=True):
        extra = set(new["properties"]) - set(old["properties"])
        assert extra <= set(arn.DISPLAY_PROPS)
        assert {k: new["properties"][k] for k in old["properties"]} == old["properties"]
        assert list(arn._dem_lonlat(new)) == old["geometry"]["coordinates"]
        assert new["properties"].get("snap_dist_m", 0) <= arn.SNAP_M


@pytest.mark.parametrize("tamper", [
    lambda d: d["features"][0]["properties"].update(composite_score=1.0),
    lambda d: d["features"].reverse(),
    lambda d: d["provenance"].update(varying=[]),
    lambda d: d["features"][0]["properties"].update(dem_lat=36.0005, dem_lon=-78.95),
    lambda d: (d["features"][0]["geometry"].update(coordinates=[-78.9, 36.003]),
               d["features"][0]["properties"].update(dem_lat=36.0005, dem_lon=-78.9)),
])
def test_save_refuses_any_scored_change(tmp_path, tamper):
    doc = _region_doc()
    before = arn._scored_content(doc)
    tamper(doc)
    with pytest.raises(AssertionError):
        arn._save_baked(tmp_path / "r.geojson", doc, before)
    assert list(tmp_path.iterdir()) == []


def test_bake_never_overwrites_a_newer_rescore(bake, monkeypatch):
    bake.add("r")
    newer = _region_doc("r")
    newer["features"][0]["properties"]["composite_score"] = 99.0
    monkeypatch.setattr(arn, "named_flowlines_nhd",
                        lambda bbox: bake.add("r", newer) or [])
    assert arn.main([]) == 1
    assert bake.read("r") == newer


def test_unreadable_file_does_not_block_the_others(bake):
    bake.add("r")
    (bake.dir / "broken.geojson").write_text('{"features": [')
    assert arn.regions_missing_names(bake.dir) == ["broken", "r"]
    assert arn.main(["--missing"]) == 1
    assert arn.regions_missing_names(bake.dir) == ["broken"]
    assert (bake.dir / "broken.geojson").read_text() == '{"features": ['


# ── file format ──────────────────────────────────────────────────────

def test_streams_are_compact_and_the_rest_keeps_its_format(bake):
    bake.add("r")
    arn.main([])
    text = (bake.dir / "r.geojson").read_text()
    out = json.loads(text)
    streams = out["streams"]["features"]
    lines = [x for x in text.splitlines() if x.startswith('{"geometry"')]
    assert len(lines) == len(streams) > 0

    def numbers(c):
        return [c] if isinstance(c, float) else [x for part in c for x in numbers(part)]
    assert all(round(v, 5) == v for f in streams
               for v in numbers(f["geometry"]["coordinates"]))
    out["streams"] = 0
    a, b = json.dumps(out, indent=1, sort_keys=True).split('"streams": 0')
    assert text.startswith(a) and text.endswith(b + "\n")


def test_file_without_streams_is_written_as_before(tmp_path):
    doc = _region_doc()
    arn.write_region_file(tmp_path / "r.geojson", doc)
    assert (tmp_path / "r.geojson").read_text() == json.dumps(
        doc, indent=1, sort_keys=True) + "\n"


def test_killed_write_keeps_the_old_file(tmp_path, monkeypatch):
    path = tmp_path / "r.geojson"
    path.write_text("old")

    def boom(*a):
        raise OSError("killed")
    monkeypatch.setattr(arn.os, "replace", boom)
    with pytest.raises(OSError):
        arn.write_region_file(path, _region_doc())
    assert path.read_text() == "old" and list(tmp_path.iterdir()) == [path]


# ── failures, pacing, resume ─────────────────────────────────────────

@pytest.mark.parametrize("status,answer", [
    (429, {}), (504, {}), (403, {}),
    (200, {"elements": ELEMENTS, "remark": "runtime error: Query timed out"}),
])
def test_run_stops_after_three_failures_and_resumes(bake, status, answer):
    for i in range(5):
        bake.add(f"r{i}", shift=i * 0.001)
    before = {p.name: p.read_bytes() for p in bake.dir.iterdir()}
    bake.status, bake.answer = status, answer
    assert arn.main(["--missing"]) == 1
    assert len(bake.calls) == 3                      # one attempt per region, then stop
    assert len({url for url, _ in bake.calls}) == 1  # and no second mirror
    assert {p.name: p.read_bytes() for p in bake.dir.iterdir()} == before

    bake.status, bake.answer, bake.calls[:] = 200, {"elements": ELEMENTS}, []
    assert arn.main(["--missing", "--limit", "2"]) == 0
    # untried regions first, the three failures after them
    assert arn.regions_missing_names(bake.dir) == ["r0", "r1", "r2"]
    assert arn.main(["--missing"]) == 0
    assert arn.regions_missing_names(bake.dir) == [] and len(bake.calls) == 5


def test_regions_that_keep_failing_do_not_block_a_resume(bake, monkeypatch):
    for i in range(6):
        bake.add(f"r{i}", shift=i * 0.001)
    real, tried = arn.add_names, []

    def add_names(slug):
        tried.append(slug)
        if slug in ("r0", "r2", "r4"):
            return slug, 1, 0, "overpass-all fetch failed (kept existing)", {}
        return real(slug)
    monkeypatch.setattr(arn, "add_names", add_names)
    arn.main(["--missing", "--limit", "3"])
    arn.main(["--missing"])
    assert tried == ["r0", "r1", "r2", "r3", "r4", "r5", "r0", "r2"]
    assert arn.regions_missing_names(bake.dir) == ["r0", "r2", "r4"]


def test_only_network_calls_are_paced(bake):
    for i in range(3):
        bake.add(f"r{i}", shift=i * 0.001)
    arn.main([])
    assert len(bake.sleeps) == 2 and all(6.5 < s <= 7.0 for s in bake.sleeps)
    bake.sleeps.clear()
    arn.main([])
    assert bake.sleeps == []


def test_only_takes_a_list_and_rejects_unknown_slugs(bake):
    for i in range(3):
        bake.add(f"r{i}", shift=i * 0.001)
    assert arn.main(["--only", "r0,r2"]) == 0
    assert arn.regions_missing_names(bake.dir) == ["r1"]
    with pytest.raises(SystemExit):
        arn.main(["--only", "r0,nope"])


def test_nhd_outage_spends_no_overpass_call(bake, monkeypatch):
    bake.add("r")
    monkeypatch.setattr(arn, "named_flowlines_nhd", lambda bbox: None)
    assert arn.main([]) == 1
    assert bake.calls == [] and "streams" not in bake.read("r")


# ── re-scoring keeps the bake ────────────────────────────────────────

def test_rescore_with_the_same_sites_keeps_names(bake):
    bake.add("r")
    arn.main([])
    old = bake.read("r")
    new = _region_doc("r")
    new["features"].reverse()                       # ranks may move
    for i, f in enumerate(new["features"], 1):
        f["properties"].update(rank=i, composite_score=90.0 - i)
    scored = arn._scored_content(new)
    assert rr.keep_river_names("r", bake.dir / "r.geojson", new)
    assert arn._scored_content(new) == scored       # new values, old display fields
    assert new["streams"] == old["streams"]
    assert [f["properties"]["river_name"] for f in new["features"]] == [
        "Dry Dock 6", None, "Ellerbe Creek"]


@pytest.mark.parametrize("change", [
    lambda d: d["features"].pop(),
    lambda d: d["features"][0]["geometry"].update(coordinates=[-78.9, 36.0006]),
    lambda d: d["region"].update(bbox=[-79.1, 35.9, -78.8, 36.1]),
])
def test_rescore_with_other_sites_asks_for_a_bake(bake, change, capsys):
    bake.add("r")
    arn.main([])
    new = _region_doc("r")
    change(new)
    expected = copy.deepcopy(new)
    assert not rr.keep_river_names("r", bake.dir / "r.geojson", new)
    assert new == expected
    assert "add_river_names.py --only r" in capsys.readouterr().out


# ── region runner on fakes ───────────────────────────────────────────

REGION = {"slug": "fakeville", "name": "Fakeville, NC", "state": "NC", "bbox": BBOX,
          "center": [-78.9, 36.0], "utm_epsg": 32617, "tier": "town",
          "width_curve": {"code": "AHI", "source": "Bieger 2015"},
          "flood_method": "sir2014_hr1", "notes": "fake",
          "estuary_ref": {"lat": 35.0, "lon": -76.5, "label": "Sound"},
          "beach_ref": {"lat": 34.2, "lon": -77.8, "label": "Beach"}}
DEFAULTS = {"resolution_m": 10, "threshold_cells": 20000, "spacing_m": 1500,
            "sensitivity_n": 20, "seed": 42}


def fake_region_run(monkeypatch, out_dir, work_dir, tri=((36.0, -78.9),)):
    """run_region with every fetch replaced; the arithmetic is the real code."""
    import core.pipeline as pipeline
    n = 6
    lats = [36.0005 + 0.002 * i for i in range(n)]
    pts = gpd.GeoSeries([Point(-78.9, y) for y in lats], crs="EPSG:4326").to_crs(32617)
    cands = gpd.GeoDataFrame({
        "segment_id": range(n), "lat": lats, "lon": [-78.9] * n,
        "stream_order": [2, 3, 2, 4, 3, 2], "pixel_row": range(10, 10 + n),
        "pixel_col": range(10, 10 + n),
        "catchment_area_km2": [2.5, 4.0, 6.5, 9.0, 14.0, 21.0]}, geometry=pts)
    streams = gpd.GeoDataFrame(
        geometry=[LineString([(pts.iloc[0].x, pts.iloc[0].y),
                              (pts.iloc[-1].x, pts.iloc[-1].y)])], crs=32617)
    rows, cols = np.mgrid[0:40, 0:40]
    dem = 100.0 + 0.7 * rows + 0.3 * cols ** 1.2
    hydrology = (None, np.ones((40, 40), int), None, dem, (10.0, 0, 0, 0, -10.0, 0))
    monkeypatch.setattr(pipeline, "fetch_dem", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "process_hydrology", lambda *a, **k: hydrology)
    monkeypatch.setattr(rr, "run_pipeline", lambda **k: (streams, cands, hydrology))
    monkeypatch.setattr(rr, "_configure_osmnx", lambda: None)
    monkeypatch.setattr(rr, "stream_mask_union", lambda region: streams.geometry.iloc[0])
    monkeypatch.setattr(rr, "OUT_DIR", out_dir)
    monkeypatch.setattr(rr, "WORK_DIR", work_dir)
    monkeypatch.setattr(rr, "osm_drive_graph", lambda *a, **k: None)
    monkeypatch.setattr(rr, "get_tourism_amenity_density", lambda *a, **k: 1.25)
    monkeypatch.setattr(rr, "compute_bank_slopes_nc_lidar", lambda c, s: [None] * len(c))
    monkeypatch.setattr(rr, "complete_padus_inventory", lambda *a: (None, "none"))
    erom = {i: {"qe_ma": 3.0 + i, "totdasqkm": 3.0 + 3 * i,
                **{f"qe_{m:02d}": 2.0 + (m * (i + 1)) % 5 for m in range(1, 13)}}
            for i in range(n)}
    order = {y: i for i, y in enumerate(lats)}
    for name, fake in {
            "comid_for_point": lambda lat, lon: order[lat],
            "erom_for_comids": lambda c: erom,
            "streamcat_impervious": lambda c: {i: 12.0 + 5 * i for i in range(n)},
            "tri_facility_points": lambda *a: None if tri is None else list(tri),
            "npdes_outfall_points": lambda *a, **k: [(36.004, -78.9)],
            "cso_outfall_points": lambda *a, **k: [],
            "sems_superfund_points": lambda *a: [(36.006, -78.9)],
            "nc_surface_intake_points": lambda *a: [(36.1, -78.7)],
            "nc_parcel_owner_at": lambda *a: "CITY OF FAKEVILLE",
            "nwn_navigable_union": lambda *a, **k: None}.items():
        monkeypatch.setattr(rs, name, fake)
    monkeypatch.setattr(rr.rg, "census_blockgroups_for_bbox", lambda *a: None)
    monkeypatch.setattr(rr.rg, "nbi_bridge_points_paged", lambda *a: [(36.0005, -78.9)])
    return rr.run_region(dict(REGION), DEFAULTS)


def test_rescore_is_identical_and_keeps_the_bake(bake, tmp_path, monkeypatch):
    path = bake.dir / "fakeville.geojson"
    entry = fake_region_run(monkeypatch, bake.dir, tmp_path / "work")
    raw = path.read_bytes()
    assert entry["status"] == "ok" and entry["site_count"] == 6
    assert entry["source_failures"] == ["census", "osm_drive", "padus"]

    assert arn.main(["--only", "fakeville"]) == 0
    baked = path.read_bytes()
    assert baked != raw
    assert arn._scored_content(json.loads(raw)) == arn._scored_content(json.loads(baked))
    fake_region_run(monkeypatch, bake.dir, tmp_path / "work")
    assert path.read_bytes() == baked


def test_lost_source_is_listed_in_the_index_entry(bake, tmp_path, monkeypatch):
    entry = fake_region_run(monkeypatch, bake.dir, tmp_path / "work", tri=None)
    assert entry["status"] == "ok" and "tri" in entry["source_failures"]


def test_partial_and_unlisted_outages_are_listed(bake, tmp_path, monkeypatch):
    """One failed request among many, for each source asked per site or chunk."""
    def answer(url, **kwargs):
        body = {"features": [{"properties": {"comid": 1}}]} if "ok" in url else {}
        return types.SimpleNamespace(status_code=200 if "ok" in url else 403,
                                     text="", json=lambda: body)
    monkeypatch.setattr(rs.requests, "get", answer)
    monkeypatch.setattr(rs.requests, "post", answer)
    wire, seen = rr.wire_region_parameters, {}

    def wire_with_failures(cands, region):
        for name, kind, get in (("erom_for_comids", "erom", rs.cached_get_json),
                                ("nc_parcel_owner_at", "parcel_nc", rs.cached_get_json),
                                ("streamcat_impervious", "streamcat",
                                 rs.cached_get_json)):
            real = getattr(rs, name)

            def lossy(*a, _real=real, _kind=kind, _get=get):
                if _kind in seen["lose"]:
                    _get("http://x/down", kind=_kind)
                _get("http://x/ok", kind=_kind)
                return _real(*a)
            monkeypatch.setattr(rs, name, lossy)
        monkeypatch.setattr(
            rr, "compute_bank_slopes_nc_lidar",
            lambda c, s: ("nc_lidar_samples" in seen["lose"] and rs.cached_post_form_json(
                "http://x/down", {}, kind="nc_lidar_samples")) or [None] * len(c))
        return wire(cands, region)
    monkeypatch.setattr(rr, "wire_region_parameters", wire_with_failures)
    stubs = {"census", "osm_drive", "padus"}          # fake_region_run's own
    for lose, listed in (({"erom"}, {"erom"}), ({"parcel_nc"}, {"parcels"}),
                         ({"streamcat", "nc_lidar_samples"}, {"streamcat", "nc_lidar"}),
                         (set(), set())):             # and nothing leaks to the next run
        seen["lose"] = lose
        entry = fake_region_run(monkeypatch, bake.dir, tmp_path / "work")
        assert set(entry["source_failures"]) - stubs == listed


def test_point_outside_every_catchment_is_an_answer(bake, monkeypatch):
    reply = types.SimpleNamespace(status_code=404, text="No catchment found at coords")
    monkeypatch.setattr(rs.requests, "get", lambda *a, **k: reply)
    monkeypatch.setattr(rs, "failed_kinds", set())
    assert rs.comid_for_point(33.5, -74.5) is None and rs.failed_kinds == set()
    reply.text = "no such route"
    assert rs.comid_for_point(33.5, -74.5) is None and rs.failed_kinds == {"nldi"}


@pytest.mark.parametrize("reply,lost", [
    ({"elements": []}, set()),
    ({"elements": [], "remark": "runtime error: Query timed out"},
     {"osm_drive", "osm_tourism"}),
    (None, {"osm_drive", "osm_tourism"}),
])
def test_empty_osm_answer_is_not_an_outage(bake, tmp_path, monkeypatch, reply, lost):
    ox = pytest.importorskip("osmnx")
    import core
    from core import impact
    real_drive, real_tourism = core.osm_drive_graph, impact.get_tourism_amenity_density

    def request(data):
        if reply is None:
            raise ConnectionError("down")
        return ox._downloader._parse_response(types.SimpleNamespace(
            url="http://x/", content=b"", status_code=200, json=lambda: reply))
    monkeypatch.setattr(ox._overpass, "_overpass_request", request)
    monkeypatch.setattr(ox._downloader, "_parse_response", ox._downloader._parse_response)
    for name in ("use_cache", "cache_folder", "overpass_rate_limit", "requests_timeout"):
        monkeypatch.setattr(ox.settings, name, getattr(ox.settings, name))
    monkeypatch.setattr(core, "_DRIVE_GRAPH_CACHE", {})
    monkeypatch.setattr(core, "_OSM_EMPTY", set())
    monkeypatch.setattr(impact, "_OSM_FEATURES_CACHE", {})
    monkeypatch.setattr(rr._configure_osmnx, "_done", False, raising=False)
    rr._configure_osmnx()
    wire = rr.wire_region_parameters

    def wire_with_osm(cands, region):
        monkeypatch.setattr(rr, "osm_drive_graph", real_drive)
        monkeypatch.setattr(rr, "get_tourism_amenity_density", real_tourism)
        return wire(cands, region)
    monkeypatch.setattr(rr, "wire_region_parameters", wire_with_osm)
    entry = fake_region_run(monkeypatch, bake.dir, tmp_path / "work")
    assert set(entry["source_failures"]) == {"census", "padus"} | lost
    p = json.loads((bake.dir / "fakeville.geojson").read_text())["features"][0]["properties"]
    assert p["tourism_amenity_density"] == 0.0 and p["road_access_score"] is None


# ── supervisor and index ─────────────────────────────────────────────

@pytest.fixture()
def batch(tmp_path, monkeypatch):
    """A supervised batch whose worker subprocess is a fake."""
    regions = [{"slug": s, "name": s, "state": "NC", "bbox": [0, 0, 1, 1],
                "center": [0.5, 0.5], "tier": "town"} for s in "abc"]
    (tmp_path / "cfg.json").write_text(json.dumps({"defaults": {}, "regions": regions}))
    monkeypatch.setattr(rr, "CONFIG", tmp_path / "cfg.json")
    monkeypatch.setattr(rr, "OUT_DIR", tmp_path / "out")
    monkeypatch.setattr(rr, "INDEX", tmp_path / "out" / "index.json")
    monkeypatch.setattr(rr, "_ROOT", str(tmp_path))
    (tmp_path / "out").mkdir()
    env = types.SimpleNamespace(out=tmp_path / "out", ran=[])

    def worker(cmd, **kwargs):
        slug = cmd[cmd.index("--only") + 1]
        env.ran.append((slug, "--force" in cmd))
        if (env.out / f"{slug}.geojson").exists() and "--force" not in cmd:
            return types.SimpleNamespace(returncode=0)      # "exists, skipping"
        (env.out / f"{slug}.geojson").write_text('{"features": []}')
        rr.upsert(None, {"slug": slug, "status": "ok", "site_count": 0})
        return types.SimpleNamespace(returncode=0)
    monkeypatch.setattr("subprocess.run", worker)
    env.have = lambda slug, **entry: (
        (env.out / f"{slug}.geojson").write_text('{"features": []}'),
        entry and rr.upsert(None, {"slug": slug, "site_count": 0, **entry}))
    env.supervise = lambda **k: rr.supervise(types.SimpleNamespace(
        timeout=1, pace=0, jitter=0, no_retry=False, **k))
    return env


def test_resume_rebuilds_failed_and_unindexed_files(batch):
    batch.have("a", status="ok")
    batch.have("b", status="failed: timeout>1200s")
    batch.have("c")                          # killed between file and index write
    batch.supervise()
    assert batch.ran == [("b", True), ("c", True)]
    assert {r["slug"]: r["status"] for r in rr.load_index()["regions"]} == dict.fromkeys(
        "abc", "ok")


def test_timeout_after_the_file_write_is_retried(batch, monkeypatch):
    import subprocess
    worker, hung = subprocess.run, []

    def hang_once(cmd, **kwargs):
        if not hung:
            hung.append(1)
            (batch.out / "a.geojson").write_text('{"features": []}')
            raise subprocess.TimeoutExpired(cmd, 1)
        return worker(cmd, **kwargs)
    monkeypatch.setattr("subprocess.run", hang_once)
    batch.supervise()
    assert batch.ran == [("b", False), ("c", False), ("a", True)]


def test_region_finished_by_a_second_supervisor_is_not_rerun(batch, monkeypatch):
    import subprocess
    worker = subprocess.run

    def with_other_supervisor(cmd, **kwargs):
        batch.have("b", status="ok")
        return worker(cmd, **kwargs)
    monkeypatch.setattr("subprocess.run", with_other_supervisor)
    batch.supervise()
    assert batch.ran == [("a", False), ("c", False)]


def test_retry_degraded_requeues_only_lost_sources(batch):
    batch.have("a", status="ok")
    batch.have("b", status="ok", source_failures=["osm_tourism"])
    batch.have("c", status="ok")
    batch.supervise()
    assert batch.ran == []
    batch.supervise(retry_degraded=True)
    assert batch.ran == [("b", True)]


def test_failed_rerun_keeps_the_served_region(batch, monkeypatch):
    import subprocess
    good = {"slug": "b", "status": "ok", "site_count": 9, "source_failures": ["tri"]}
    for slug in "ac":
        batch.have(slug, status="ok")
    batch.have(**good)

    def entry():
        return next(r for r in rr.load_index()["regions"] if r["slug"] == "b")

    def down(*a):
        raise RuntimeError("stream-mask geometry sources unavailable")
    monkeypatch.setattr(rr, "run_region", down)
    rr.run_worker(types.SimpleNamespace(only="b", force=True))
    assert entry() == {**good, "rerun_failed":
                       "failed: RuntimeError: stream-mask geometry sources unavailable"}

    worker = subprocess.run

    def hang(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, 1)
    monkeypatch.setattr("subprocess.run", hang)
    batch.supervise(retry_degraded=True)
    assert entry() == {**good, "rerun_failed": "failed: timeout>1s"}

    monkeypatch.setattr("subprocess.run", worker)
    batch.supervise()                       # a plain resume tries it again
    assert batch.ran == [("b", True)] and entry()["status"] == "ok"
    assert "rerun_failed" not in entry()


def test_failed_first_run_is_recorded_as_failed(batch, monkeypatch):
    monkeypatch.setattr(rr, "run_region", lambda *a: 1 / 0)
    rr.run_worker(types.SimpleNamespace(only="a", force=False))
    entry, = rr.load_index()["regions"]
    assert entry["status"].startswith("failed: ZeroDivisionError")
    assert entry["site_count"] == 0


def test_unreadable_index_stops_the_run(batch, monkeypatch):
    rr.INDEX.write_text('{"regions": [{"slug": "a"')
    monkeypatch.setattr(rr, "run_region", lambda *a: pytest.fail("ran without an index"))
    with pytest.raises(RuntimeError, match="unreadable"):
        rr.run_worker(types.SimpleNamespace(only="a", force=True))
    with pytest.raises(RuntimeError, match="unreadable"):
        rr.upsert(None, {"slug": "x", "status": "ok"})
    assert rr.INDEX.read_text() == '{"regions": [{"slug": "a"'


# ── frozen flagship ──────────────────────────────────────────────────

@pytest.mark.parametrize("name", ["candidates.geojson", "candidates_v2.geojson"])
def test_frozen_flagship_is_protected_by_path(name, monkeypatch):
    import scripts.score_candidates as sc
    path = os.path.join(sc._REPO_ROOT, "mock_data", name)
    before = open(path, "rb").read()
    monkeypatch.setattr(sc, "run_live", lambda: pytest.fail("ran before the guard"))
    monkeypatch.setattr(sys, "argv", ["score_candidates.py", "--live", "--out", path])
    with pytest.raises(SystemExit, match="REFUSING"):
        sc.main()
    assert open(path, "rb").read() == before


def test_live_run_keeps_raw_candidates_out_of_mock_data(monkeypatch):
    import core.pipeline as pipeline
    import scripts.score_candidates as sc
    seen = {}

    class Stop(Exception):
        pass

    def run(**kwargs):
        seen.update(kwargs)
        raise Stop
    monkeypatch.setattr(pipeline, "fetch_dem", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "process_hydrology", lambda *a, **k: (None,) * 5)
    monkeypatch.setattr(pipeline, "run_pipeline", run)
    with pytest.raises(Stop):
        sc.run_live()
    assert os.path.relpath(seen["output_dir"], sc._REPO_ROOT) == os.path.join(
        "cache", "live_work")
