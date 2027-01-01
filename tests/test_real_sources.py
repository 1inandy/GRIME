"""
Tests for core.real_sources — the real per-site data fetchers/parsers wired in by
scripts/wire_real_data.py. Network calls are monkeypatched with recorded fixtures
(shapes captured from the live endpoints on 2026-07-06), so these run offline and
in CI. The regression fixtures below pin the two things most likely to break
silently: the EROM cfs (no cms conversion) and the TRI longitude-sign fix.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import real_sources as rs


# ── flood Q10 — USGS SIR 2014-5030 Table 7 HR1 (verified coefficients) ──

def test_flood_q10_matches_sir2014_hr1_equations():
    # small basin (DA ≤ 3 mi²): 381·DA^0.7536·10^(0.0076·IMP)
    da_km2 = 5.0                    # 1.93 mi²
    da_mi2 = da_km2 * rs.KM2_TO_MI2
    exp_small = 381.0 * da_mi2 ** 0.7536 * 10 ** (0.0076 * 30.0)
    assert rs.flood_q10_cfs_sir2014(da_km2, 30.0) == pytest.approx(exp_small, rel=1e-6)

    # large basin (3 < DA ≤ 436 mi²): 484·DA^0.5539·10^(0.0060·IMP)
    da_km2 = 40.0                   # 15.4 mi²
    da_mi2 = da_km2 * rs.KM2_TO_MI2
    exp_large = 484.0 * da_mi2 ** 0.5539 * 10 ** (0.0060 * 25.0)
    assert rs.flood_q10_cfs_sir2014(da_km2, 25.0) == pytest.approx(exp_large, rel=1e-6)


def test_flood_q10_monotonic_and_guarded():
    assert rs.flood_q10_cfs_sir2014(None, 30) is None
    assert rs.flood_q10_cfs_sir2014(0, 30) is None
    # more impervious → larger flood; more area → larger flood
    assert rs.flood_q10_cfs_sir2014(40, 50) > rs.flood_q10_cfs_sir2014(40, 10)
    assert rs.flood_q10_cfs_sir2014(80, 20) > rs.flood_q10_cfs_sir2014(10, 20)


# ── channel width — Bieger 2015 Table 3 (AHI division, metric) ──

def test_bieger_width_curve():
    # W(m) = 3.12·DA(km²)^0.415
    assert rs.bankfull_width_m_bieger(1.0) == pytest.approx(3.12, rel=1e-9)
    assert rs.bankfull_width_m_bieger(100.0) == pytest.approx(3.12 * 100 ** 0.415, rel=1e-9)
    # physically sensible for the Ellerbe catchment range (2–116 km² → ~4–22 m)
    assert 3.5 < rs.bankfull_width_m_bieger(2.0) < 5.0
    assert 18 < rs.bankfull_width_m_bieger(116.0) < 25
    assert rs.bankfull_width_m_bieger(None) is None


# ── EROM parsers: qe_ma is ALREADY cfs (regression against a cms bug) ──

_EROM_PROPS = {  # recorded shape for COMID 8778141 (Ellerbe Creek)
    "comid": 8778141, "gnis_name": "Ellerbe Creek", "totdasqkm": 15.5502,
    "qe_ma": 7.881, "va_ma": 0.83,
    "qe_01": 10.9, "qe_02": 11.8, "qe_03": 12.1, "qe_04": 8.2, "qe_05": 5.9,
    "qe_06": 4.4, "qe_07": 4.0, "qe_08": 3.7, "qe_09": 4.6, "qe_10": 5.2,
    "qe_11": 8.4, "qe_12": 9.6,
}


def test_erom_mean_q_is_cfs_not_cms():
    # 7.881 cfs, NOT 7.881×35.31 — a 15.5 km² creek is a single-digit-to-tens cfs stream
    q = rs.erom_mean_q_cfs(_EROM_PROPS)
    assert q == pytest.approx(7.881, rel=1e-9)
    assert q < 60  # would be ~278 under the cms bug


def test_erom_seasonal_cv_from_monthly():
    cv = rs.erom_seasonal_cv(_EROM_PROPS)
    assert 0.2 < cv < 0.6           # monthly-mean CV, not daily
    assert rs.erom_seasonal_cv({"qe_01": 5.0}) is None  # incomplete → None


def test_erom_drainage_km2():
    assert rs.erom_drainage_km2(_EROM_PROPS) == pytest.approx(15.5502)
    assert rs.erom_drainage_km2({}) is None


# ── TRI: current DataMap endpoint, open filter, DMS + sign fixes ──

def test_tri_open_filter_packed_dms_sign_and_bbox(monkeypatch):
    fixture = [
        {"fac_closed_ind": "0", "pref_latitude": 36.0,
         "pref_longitude": 78.891667},               # positive magnitude → west
        {"fac_closed_ind": "0", "pref_latitude": None,
         "pref_longitude": None, "fac_latitude": 355930,
         "fac_longitude": 785400},                   # packed DDMMSS fallback
        {"fac_closed_ind": "1", "pref_latitude": 36.01,
         "pref_longitude": 78.9},                    # closed → dropped
        {"fac_closed_ind": "0", "pref_latitude": None,
         "pref_longitude": None, "fac_latitude": 356130,
         "fac_longitude": 786100},                   # invalid minutes → dropped
        {"fac_closed_ind": "0", "pref_latitude": 41.0,
         "pref_longitude": 74.0},                    # outside bbox → dropped
    ]
    calls = []
    monkeypatch.setattr(
        rs, "cached_get_json",
        lambda url, **kwargs: calls.append((url, kwargs)) or fixture)
    pts = rs.tri_facility_points("nc", (-79.05, 35.90, -78.75, 36.05))
    assert calls[0][0].endswith(
        "/tri.tri_facility/state_abbr/equals/NC/1:9999/json")
    assert pts == [(36.0, -78.891667), (35 + 59 / 60 + 30 / 3600, -78.9)]


def test_tri_distinguishes_failure_from_real_empty(monkeypatch):
    monkeypatch.setattr(rs, "cached_get_json", lambda *a, **k: None)
    assert rs.tri_facility_points("NC", (-79.05, 35.90, -78.75, 36.05)) is None
    # Frozen flagship wrapper retains its historical list return contract.
    assert rs.tri_points_durham() == []


# ── land ownership classifier ──

@pytest.mark.parametrize("owner,expected", [
    ("CITY OF DURHAM", 1.0),
    ("DURHAM COUNTY", 1.0),
    ("NC DEPT OF TRANSPORTATION", 1.0),
    ("Duke University", 1.0),
    ("SMITH, JOHN & JANE", 0.5),
    ("ACME PROPERTIES LLC", 0.5),
    # whole words only: a surname or first name is not a public body
    ("STILL SUSAN M", 0.5),
    ("PARKER WILLIAM B  GRACE T", 0.5),
    ("ALEXANDER S PARKS & LINDA", 0.5),
    ("PHAZE TRANSITION LLC", 0.5),
    # companies and associations with a public word in the name
    ("REYNOLDS PARK LLC", 0.5),
    ("COUNTRY BLUE WATER L.L.C.", 0.5),
    ("HOMESTEAD PARK HOMEOWNERS ASSOC INC", 0.5),
    ("AFTON RIDGE BUSINESS PARK", 0.5),
    ("BRANNAN NORTH CAROLINA TRUST", 0.5),
    ("NORTH CAROLINA RAILROAD CO", 0.5),
    # longer forms of the same public construct
    ("DURHAM PARKS & RECREATION", 1.0),
    ("ASHEVILLE WATERSHED", 1.0),
    ("CARRBORO TOWN OF INC ", 1.0),
    ("NC GLOBAL TRANSPARK", 1.0),
    ("CABARRUS CO BOARD OF EDUCATION", 1.0),
    ("DURHAM PUBLIC SCHOOLS", 1.0),
    ("UNITED STATES OF AMERICA,", 1.0),
    # the county itself, not every name that mentions one
    ("WAKE COUNTY", 1.0),
    (" MECKLENBURG COUNTY", 1.0),
    ("New Hanover County", 1.0),
    ("THE UNION COUNTY NC", 1.0),
    ("WAKE COUNTY FARM BUREAU", 0.5),
    ("SMITH WAKE COUNTY", 0.5),
    ("HABITAT FOR HUMANITY OF WAKE COUNTY", 0.5),
    ("MECKLENBURG COUNTY LLC", 0.5),
    ("HANOVER COUNTY", 0.5),
    ("WAKE, COUNTY", 0.5),
    # state agencies as the parcel rolls write them
    ("NCDOT", 1.0),
    ("N C DEPT OF TRANSPORTATION", 1.0),
    ("N C DOT", 1.0),
    # Park is a surname; a public park says so
    ("PARK JAE", 0.5),
    ("PARK, MIN", 0.5),
    ("CHUL SOO PARK", 0.5),
    ("PARKS JAMES", 0.5),
    ("LIFE ESTATE PARK OLIVIA", 0.5),
    ("PARKS DEPRIEST", 0.5),
    ("PARKS DEPAUL J", 0.5),
    ("PARK & RECTOR JOHN", 0.5),
    ("PARK AND RECINOS", 0.5),
    ("PARKS & RECINOS MARIA", 0.5),
    ("FREEDOM PARK", 0.5),
    ("PARKS & REC", 1.0),
    ("PARKS & RECREATION COMM", 1.0),
    ("PARKS AND RECREATIO", 1.0),
    ("PARKS DEPT", 1.0),
    ("PARKS DEPARTMENT", 1.0),
    ("PARK & RECREATION COMMISSION", 1.0),
    ("PARK SERVICES", 1.0),
    ("PARK AUTHORITY", 1.0),
    ("PILOT MTN STATE PARK", 1.0),
    ("GUILFORD NATIONAL MILITARY PARK", 1.0),
    ("DENTON TOWN PARK", 1.0),
    ("NATIONAL PARK SERVICE", 1.0),
    (None, 0.5),
    ("", 0.5),
])
def test_land_ownership_classifier(owner, expected):
    assert rs.land_ownership_from_owner(owner) == expected


# ── NBI DMS→DD guard ──

def test_dms_to_dd():
    # NBI raw format DDMMSSSS (seconds ×100): 36°01'23.40" → 36012340
    assert rs._dms_to_dd(36012340) == pytest.approx(36 + 1 / 60 + 23.40 / 3600, rel=1e-6)


def test_nbi_parses_decimal_degrees(monkeypatch):
    fixture = {"features": [
        {"attributes": {"LAT_016": 36.02, "LONG_017": -78.90}},
        {"attributes": {"LAT_016": 35.99, "LONG_017": 78.91}},   # positive lon → flipped
        {"attributes": {"LAT_016": None, "LONG_017": None}},       # dropped
    ]}
    monkeypatch.setattr(rs, "cached_get_json", lambda *a, **k: fixture)
    pts = rs.nbi_bridge_points((-79.05, 35.90, -78.75, 36.05))
    assert len(pts) == 2
    assert all(lon < 0 for _, lon in pts)


# ── ECHO NPDES/CSO: active outfalls and real-zero semantics ──

def _zip_bytes():
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("outfalls.csv", "A\n1\n")
    return buf.getvalue()


class _EchoReply:
    status_code = 200

    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_content(self, size):
        yield self.body


@pytest.mark.parametrize("cached", [None, b"<html>maintenance</html>"])
def test_echo_keeps_only_a_real_zip(monkeypatch, tmp_path, cached):
    monkeypatch.setattr(rs, "_ECHO_CACHE_DIR", tmp_path)
    monkeypatch.setattr(rs.time, "sleep", lambda s: None)
    if cached:
        (tmp_path / "x.zip").write_bytes(cached)
    replies = [b"<html>maintenance</html>", _zip_bytes()]
    monkeypatch.setattr(rs.requests, "get", lambda *a, **k: _EchoReply(replies.pop(0)))
    got = rs.echo_bulk_download("https://echo.test/x.zip", "x.zip")
    assert got.read_bytes() == _zip_bytes() and replies == []
    assert [p.name for p in tmp_path.iterdir()] == ["x.zip"]


def test_echo_gives_up_without_storing_a_bad_reply(monkeypatch, tmp_path):
    monkeypatch.setattr(rs, "_ECHO_CACHE_DIR", tmp_path)
    monkeypatch.setattr(rs.time, "sleep", lambda s: None)
    monkeypatch.setattr(rs.requests, "get", lambda *a, **k: _EchoReply(b"<html>"))
    assert rs.echo_bulk_download("https://echo.test/x.zip", "x.zip") is None
    assert list(tmp_path.iterdir()) == []


def test_echo_bulk_download_reuses_stable_named_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(rs, "_ECHO_CACHE_DIR", tmp_path)
    cached = tmp_path / "npdes_outfalls_layer.zip"
    cached.write_bytes(_zip_bytes())
    monkeypatch.setattr(
        rs.requests, "get",
        lambda *a, **k: pytest.fail("stable cache hit must not re-download"))
    got = rs.echo_bulk_download(
        "https://echo.epa.gov/files/echodownloads/npdes_outfalls_layer.zip",
        "npdes_outfalls_layer.zip")
    assert got == cached


def test_npdes_filters_status_type_and_uses_outfall_coordinates(monkeypatch):
    rows = [
        {"PERMIT_TYPE_CODE": "NPD", "PERMIT_STATUS_CODE": "EFF",
         "LATITUDE83": "36.00", "LONGITUDE83": "-78.90"},
        {"PERMIT_TYPE_CODE": "GPC", "PERMIT_STATUS_CODE": "ADC",
         "LATITUDE83": "36.01", "LONGITUDE83": "-78.91"},
        {"PERMIT_TYPE_CODE": "NGP", "PERMIT_STATUS_CODE": "EXP",
         "LATITUDE83": "36.02", "LONGITUDE83": "-78.92"},
        {"PERMIT_TYPE_CODE": "NPD", "PERMIT_STATUS_CODE": "TRM",
         "LATITUDE83": "36.00", "LONGITUDE83": "-78.90"},
        {"PERMIT_TYPE_CODE": "NPD", "PERMIT_STATUS_CODE": "PND",
         "LATITUDE83": "36.00", "LONGITUDE83": "-78.90"},
        {"PERMIT_TYPE_CODE": "IIU", "PERMIT_STATUS_CODE": "EFF",
         "LATITUDE83": "36.00", "LONGITUDE83": "-78.90"},
        # No outfall coordinate: facility proxies must not be substituted.
        {"PERMIT_TYPE_CODE": "NPD", "PERMIT_STATUS_CODE": "EFF",
         "LATITUDE83": "", "LONGITUDE83": "", "FAC_LAT": "36.00",
         "FAC_LONG": "-78.90"},
    ]
    monkeypatch.setattr(rs, "echo_bulk_download", lambda *a, **k: "npdes.zip")
    monkeypatch.setattr(rs, "_load_zip_member_csv", lambda *a, **k: (rows, "outfall.csv"))
    assert rs.npdes_outfall_points((-79.05, 35.90, -78.75, 36.05)) == [
        (36.0, -78.9), (36.01, -78.91), (36.02, -78.92)]


def test_npdes_distinguishes_failure_from_real_empty(monkeypatch):
    monkeypatch.setattr(rs, "echo_bulk_download", lambda *a, **k: None)
    assert rs.npdes_outfall_points(
        (-79.05, 35.90, -78.75, 36.05), state_abbrs={"NY", "NJ"}) is None
    monkeypatch.setattr(rs, "_load_zip_member_csv", lambda *a, **k: ([], "outfall.csv"))
    assert rs.npdes_outfall_points(
        (-79.05, 35.90, -78.75, 36.05), state_abbrs={"NY", "NJ"}) == []


def test_npdes_optional_ny_nj_state_filter(monkeypatch):
    def row(state, lat):
        return {"STATE_CODE": state, "PERMIT_TYPE_CODE": "NPD",
                "PERMIT_STATUS_CODE": "EFF", "LATITUDE83": str(lat),
                "LONGITUDE83": "-74.0"}

    rows = [row("NY", 40.70), row("NJ", 40.71), row("CT", 40.72)]
    monkeypatch.setattr(rs, "echo_bulk_download", lambda *a, **k: "npdes.zip")
    monkeypatch.setattr(rs, "_load_zip_member_csv", lambda *a, **k: (rows, "outfall.csv"))
    bbox = (-74.2, 40.6, -73.8, 40.8)
    assert rs.npdes_outfall_points(bbox, state_abbrs={"ny", "NJ"}) == [
        (40.70, -74.0), (40.71, -74.0)]
    assert len(rs.npdes_outfall_points(bbox)) == 3  # bbox-only compatibility

def test_cso_download_failure_is_none_not_zero(monkeypatch):
    monkeypatch.setattr(rs, "echo_bulk_download", lambda *a, **k: None)
    assert rs.cso_outfall_points(
        (-79.05, 35.90, -78.75, 36.05), state_abbrs=("NY", "NJ")) is None


def test_cso_uses_permitted_feature_coordinates_and_excludes_closed(monkeypatch):
    rows = [
        {"PF_CHARACTER": "CSO", "PF_LAT": "36.00", "PF_LON": "-78.90"},
        {"PF_CHARACTER": "DSW|TCS", "PF_LAT": "36.01", "PF_LON": "-78.91"},
        {"PF_CHARACTER": "CLS", "PF_LAT": "36.02", "PF_LON": "-78.92"},
        {"PF_CHARACTER": "CLS|CSO", "PF_LAT": "36.03", "PF_LON": "-78.93"},
        {"PF_CHARACTER": "DSW", "PF_LAT": "36.00", "PF_LON": "-78.90"},
        # Facility proxy is in-bbox, but the actual outfall is not.
        {"PF_CHARACTER": "CSO", "PF_LAT": "41.0", "PF_LON": "-74.0",
         "FACILITY_LAT": "36.0", "FACILITY_LON": "-78.9"},
    ]
    monkeypatch.setattr(rs, "echo_bulk_download", lambda *a, **k: "cso.zip")
    monkeypatch.setattr(rs, "_load_zip_member_csv", lambda *a, **k: (rows, "cso.csv"))
    expected = [(36.0, -78.9), (36.01, -78.91)]
    assert rs.cso_outfall_points((-79.05, 35.90, -78.75, 36.05)) == expected
    assert rs.cso_points_nc((-79.05, 35.90, -78.75, 36.05)) == expected


def test_cso_optional_ny_nj_state_filter_and_field_fallback(monkeypatch):
    rows = [
        {"PERMITTING_STATE": "NY", "STATE_CODE": "CT", "PF_CHARACTER": "CSO",
         "PF_LAT": "40.70", "PF_LON": "-74.0"},
        {"PERMITTING_STATE": "", "STATE_CODE": "NJ", "PF_CHARACTER": "TCS",
         "PF_LAT": "40.71", "PF_LON": "-74.0"},
        {"PERMITTING_STATE": "CT", "STATE_CODE": "NY", "PF_CHARACTER": "CSO",
         "PF_LAT": "40.72", "PF_LON": "-74.0"},
    ]
    monkeypatch.setattr(rs, "echo_bulk_download", lambda *a, **k: "cso.zip")
    monkeypatch.setattr(rs, "_load_zip_member_csv", lambda *a, **k: (rows, "cso.csv"))
    bbox = (-74.2, 40.6, -73.8, 40.8)
    assert rs.cso_outfall_points(bbox, state_abbrs=["ny", "NJ"]) == [
        (40.70, -74.0), (40.71, -74.0)]
    assert len(rs.cso_outfall_points(bbox)) == 3  # bbox-only compatibility


# ── SEMS (Superfund) — fix-pass-2 Phase 1 (shapes recorded 2026-07-10) ──

def test_sems_dmap_active_sign_bbox_and_null_handling(monkeypatch):
    fixture = [
        # in-bbox, longitude sign dropped by Envirofacts → must be flipped
        {"name": "IN-BBOX SIGNFIX", "fk_ref_state_code": "NC",
         "primary_latitude_decimal_val": "35.99",
         "primary_longitude_decimal_val": "78.90"},
        # in-bbox, correct sign
        {"name": "IN-BBOX OK", "fk_ref_state_code": "NC",
         "primary_latitude_decimal_val": "36.01",
         "primary_longitude_decimal_val": "-78.95"},
        # archived inventory record → not an active Superfund proxy
        {"name": "ARCHIVED", "fk_ref_state_code": "NC", "archived_ind": "Y",
         "primary_latitude_decimal_val": "36.00",
         "primary_longitude_decimal_val": "-78.90"},
        # no coordinates (2/3 of SEMS rows) → skipped, not fabricated
        {"name": "NO COORDS", "fk_ref_state_code": "NC",
         "primary_latitude_decimal_val": None,
         "primary_longitude_decimal_val": None},
        # out of bbox
        {"name": "CHARLOTTE", "fk_ref_state_code": "NC",
         "primary_latitude_decimal_val": "35.23",
         "primary_longitude_decimal_val": "-80.84"},
    ]
    calls = []
    monkeypatch.setattr(
        rs, "cached_get_json",
        lambda url, **kwargs: calls.append((url, kwargs)) or fixture)
    pts = rs.sems_superfund_points("NC", (-79.05, 35.90, -78.75, 36.05))
    assert calls[0][0].endswith(
        "/sems.envirofacts_site/fk_ref_state_code/equals/NC/1:9999/json")
    assert pts == [(35.99, -78.90), (36.01, -78.95)]


def test_sems_none_when_endpoint_dead(monkeypatch):
    # None (unreachable) must be distinguishable from [] (no sites in bbox):
    # the wiring keeps the documented fallback only for None.
    monkeypatch.setattr(rs, "cached_get_json", lambda *a, **k: None)
    assert rs.sems_superfund_points("NC", (-79.05, 35.90, -78.75, 36.05)) is None


# ── SWAP surface intakes — fix-pass-2 Phase 1 ──

def test_surface_intake_parse(monkeypatch):
    fixture = {"features": [
        {"attributes": {"source_typ": "Surface Water"},
         "geometry": {"x": -79.406, "y": 36.127}},
        {"attributes": {"source_typ": "Surface Water"},
         "geometry": {}},                                   # no geometry → skip
    ]}
    monkeypatch.setattr(rs, "cached_get_json", lambda *a, **k: fixture)
    assert rs.nc_surface_intake_points((-80, 35, -79, 37)) == [(36.127, -79.406)]


def test_surface_intake_none_when_endpoint_dead(monkeypatch):
    monkeypatch.setattr(rs, "cached_get_json", lambda *a, **k: None)
    assert rs.nc_surface_intake_points((-80, 35, -79, 37)) is None


# ── PAD-US local clip — fix-pass-2 Phase 1 ──

def test_padus_missing_gdb_returns_none(monkeypatch):
    monkeypatch.setattr(rs, "_PADUS_GDB", rs.Path("/nonexistent/padus.gdb"))
    monkeypatch.setattr(rs, "_padus_cache", {"gdf": None, "loaded": False})
    assert rs.padus_protected_gdf((-79.05, 35.90, -78.75, 36.05), "EPSG:32617") is None


def test_padus_protected_area_score_math():
    # The scoring math itself (shipped curve, science-frozen): substring
    # designation match with 0.2 default, 1/(1+d_km/5) decay, 20 km buffer.
    import geopandas as gpd
    from shapely.geometry import Point, Polygon
    from core.impact import protected_area_score_from_gdf

    sq = Polygon([(4500, -500), (5500, -500), (5500, 500), (4500, 500)])  # centroid 5 km
    far = Polygon([(60000, 0), (61000, 0), (61000, 1000), (60000, 1000)])  # >20 km → excluded
    gdf = gpd.GeoDataFrame(
        {"designation": ["State Park Land", "National Park"]},
        geometry=[sq, far], crs="EPSG:32617")
    got = protected_area_score_from_gdf(Point(0, 0), gdf)
    assert got == pytest.approx(0.7 * (1 / (1 + 5.0 / 5)), rel=1e-9)  # substring 'State Park'
    empty = gpd.GeoDataFrame({"designation": []}, geometry=[], crs="EPSG:32617")
    assert protected_area_score_from_gdf(Point(0, 0), empty) == 0.0


# ── SIR 2014-5030 HR4 (Coastal Plain) flood — fix-pass-2 Phase 2 ──

def test_flood_q10_hr4_matches_sir2014_equation():
    da_km2 = 10.0
    da_mi2 = da_km2 * rs.KM2_TO_MI2
    exp = 51.8 * da_mi2 ** 0.6004 * 10 ** (0.0101 * 20.0) * 10 ** (0.0666 * 8.5)
    assert rs.flood_q10_cfs_sir2014_hr4(da_km2, 20.0, 8.5) == pytest.approx(exp, rel=1e-9)


def test_flood_q10_hr4_guards_and_domain():
    assert rs.flood_q10_cfs_sir2014_hr4(None, 20, 8.5) is None
    assert rs.flood_q10_cfs_sir2014_hr4(0, 20, 8.5) is None
    # no I24H50Y constant → None (documented fallback, never a guess)
    assert rs.flood_q10_cfs_sir2014_hr4(10.0, 20, None) is None
    # domain clamps (HR1 convention): below 0.10 mi2 and above 53.5 mi2
    lo = rs.flood_q10_cfs_sir2014_hr4(0.01, 0, 8.0)
    assert lo == pytest.approx(51.8 * 0.10 ** 0.6004 * 10 ** (0.0666 * 8.0), rel=1e-9)
    hi = rs.flood_q10_cfs_sir2014_hr4(1000.0, 0, 8.0)
    assert hi == pytest.approx(51.8 * 53.5 ** 0.6004 * 10 ** (0.0666 * 8.0), rel=1e-9)
    # wetter design storm → larger flood
    assert (rs.flood_q10_cfs_sir2014_hr4(10, 10, 11.0)
            > rs.flood_q10_cfs_sir2014_hr4(10, 10, 7.0))


def test_noaa_atlas14_parser(monkeypatch):
    text = (
        "Point precipitation frequency estimates (inches)\n"
        "by duration for ARI (years):, 1,2,5,10,25,50,100,200,500,1000\n"
        "12-hr:, 3.28,3.99,5.14,6.16,7.69,9.06,10.6,12.4,15.1,17.5\n"
        "24-hr:, 3.84,4.66,6.04,7.24,9.10,10.8,12.6,14.8,18.1,21.1\n"
        "2-day:, 4.54,5.48,7.03,8.38,10.4,12.3,14.3,16.6,20.2,23.3\n")
    monkeypatch.setattr(rs, "cached_get_text", lambda *a, **k: text)
    assert rs.noaa_atlas14_24h50y_in(34.22, -77.94) == pytest.approx(10.8)
    monkeypatch.setattr(rs, "cached_get_text", lambda *a, **k: None)
    assert rs.noaa_atlas14_24h50y_in(34.22, -77.94) is None


# ── NC DPS/OneMap 3.125-ft lidar DEM bank profiles — max-out step 1 ──

def test_nc_lidar_samples_parse_resolution_source_and_order(monkeypatch):
    calls = []

    def fake_post(url, payload, **kwargs):
        calls.append((url, payload))
        # locationId is local to each chunk. Deliberately reverse response order.
        return {"samples": [
            {"locationId": 1, "value": "300.0", "resolution": 4.0,
             "attributes": {"name": "coarse-overview"}},
            {"locationId": 0, "value": "291.203674316", "resolution": 3.125,
             "attributes": {"name": "Durham_2024_QL1_03ft_CountywideRaster"}},
        ]}

    monkeypatch.setattr(rs, "cached_post_form_json", fake_post)
    got = rs.nc_lidar_elevations([(2033454.49, 824484.42),
                                  (2033457.62, 824484.42)])
    assert len(calls) == 1
    assert calls[0][1]["geometryType"] == "esriGeometryMultipoint"
    assert got[0]["elevation_m"] == pytest.approx(291.203674316 * rs.FT_TO_M)
    assert got[0]["source"].startswith("Durham_2024_QL1")
    assert got[1] is None                 # coarse response is never called ~1 m


def test_nc_lidar_samples_failure_is_documented_fallback(monkeypatch):
    monkeypatch.setattr(rs, "cached_post_form_json", lambda *a, **k: None)
    assert rs.nc_lidar_elevations([(1.0, 2.0), (3.0, 4.0)]) == [None, None]


def test_bank_profile_metric_discriminates_and_guards():
    import math
    import numpy as np
    from core.feasibility import bank_slope_from_profile, bank_slope_score

    d = np.linspace(0.0, 50.0, 101)
    center = 25.0
    symmetric = np.abs(d - center) * math.tan(math.radians(20.0))
    assert bank_slope_from_profile(d, symmetric) == pytest.approx(20.0, abs=0.05)

    asymmetric = np.where(
        d < center, (center - d) * math.tan(math.radians(10.0)),
        (d - center) * math.tan(math.radians(30.0)))
    assert bank_slope_from_profile(d, asymmetric) == pytest.approx(20.0, abs=0.05)
    assert bank_slope_from_profile(d, np.zeros_like(d)) == pytest.approx(0.0)
    assert bank_slope_from_profile([0, 1], [10, 11]) is None

    # Frozen shipped curve boundaries; the new work changes inputs, not math.
    assert bank_slope_score(14.999) == 1.0
    assert bank_slope_score(15.0) == 0.5
    assert bank_slope_score(30.0) == 0.2
    assert bank_slope_score(45.0) == 0.1


# ── statewide land-ownership extension — fix-pass-2 Phase 2 ──

def test_land_ownership_statewide_hints():
    assert rs.land_ownership_from_owner("BOONE TOWN OF") == 1.0
    assert rs.land_ownership_from_owner("TOWN OF CHAPEL HILL") == 1.0
    assert rs.land_ownership_from_owner("VILLAGE OF PINEHURST") == 1.0
    assert rs.land_ownership_from_owner("DOE JOHN & JANE") == 0.5
    assert rs.land_ownership_from_owner(None) == 0.5


def test_nc_parcel_owner_parse(monkeypatch):
    fixture = {"features": [{"attributes": {"ownname": "BOONE TOWN OF"}}]}
    monkeypatch.setattr(rs, "cached_get_json", lambda *a, **k: fixture)
    assert rs.nc_parcel_owner_at(36.2017, -81.6526) == "BOONE TOWN OF"
    monkeypatch.setattr(rs, "cached_get_json", lambda *a, **k: None)
    assert rs.nc_parcel_owner_at(36.2017, -81.6526) is None


# ── NHDPlus flowlines: USGS Fabric OGC API (GeoServer WFS retired, HTTP 410) ──

def _flowline_page(comids, matched):
    return {"type": "FeatureCollection", "numberMatched": matched,
            "numberReturned": len(comids),
            "features": [{"type": "Feature", "geometry": None,
                          "properties": {"comid": c, "gnis_name": None}}
                         for c in comids]}


def test_erom_uses_fabric_service_and_keys_by_comid(monkeypatch):
    calls = []

    def fake(url, params=None, **k):
        calls.append((url, params))
        return _flowline_page([11, 12], 2)
    monkeypatch.setattr(rs, "cached_get_json", fake)
    out = rs.erom_for_comids([12, 11, None, 11])
    assert set(out) == {11, 12}
    url, params = calls[0]
    assert "geoserver" not in url and url.endswith("/nhdflowline_network/items")
    assert params["filter"] == "comid IN (11,12)"
    assert params["limit"] >= 40      # a full comid chunk must fit in one page


def test_flowlines_in_bbox_pages_until_complete(monkeypatch):
    monkeypatch.setattr(rs, "NHD_PAGE", 2)
    pages = {0: [1, 2], 2: [3, 4], 4: [5]}
    monkeypatch.setattr(rs, "cached_get_json",
                        lambda url, params=None, **k: _flowline_page(pages[params["offset"]], 5))
    got = rs.nhd_flowlines_in_bbox((-79, 35, -78, 36))
    assert [f["properties"]["comid"] for f in got] == [1, 2, 3, 4, 5]


@pytest.mark.parametrize("pages", [
    {0: _flowline_page([1, 2], 4), 2: None},                        # page failed
    {0: _flowline_page([1, 2], 4), 2: _flowline_page([], 4)},       # ran dry early
    {0: _flowline_page([1, 2], 4), 2: _flowline_page([2, 3], 4),
     4: _flowline_page([], 4)},                                  # overlap = one missing
    {0: {"code": "InvalidParameterValue"}},                         # error body
])
def test_flowlines_in_bbox_never_returns_a_partial_pool(monkeypatch, pages):
    monkeypatch.setattr(rs, "NHD_PAGE", 2)
    monkeypatch.setattr(rs, "cached_get_json",
                        lambda url, params=None, **k: pages[params["offset"]])
    assert rs.nhd_flowlines_in_bbox((-79, 35, -78, 36)) is None


def test_flowlines_in_bbox_empty_area_is_a_real_empty(monkeypatch):
    monkeypatch.setattr(rs, "cached_get_json",
                        lambda url, params=None, **k: _flowline_page([], 0))
    assert rs.nhd_flowlines_in_bbox((-79, 35, -78, 36)) == []


# ── HTTP helpers: visible failures, cache-only mode ──────────────────

@pytest.mark.parametrize("call,method", [
    (lambda: rs.cached_get_json("https://example.test/x"), "get"),
    (lambda: rs.cached_post_form_json("https://example.test/x", {}), "post"),
])
def test_non_200_prints_a_warning(monkeypatch, tmp_path, capsys, call, method):
    import types
    monkeypatch.setattr(rs, "_CACHE_DIR", tmp_path)
    monkeypatch.setattr(rs.requests, method,
                        lambda *a, **k: types.SimpleNamespace(status_code=410))
    assert call() is None
    out = capsys.readouterr().out
    assert "[warn]" in out and "HTTP 410" in out and "https://example.test/x" in out


def test_warnings_never_print_an_api_key(monkeypatch, tmp_path, capsys):
    def fail(url, params=None, **kwargs):
        raise OSError(f"Max retries exceeded with url: /data?get=x&key={params['key']}")
    monkeypatch.setattr(rs, "_CACHE_DIR", tmp_path)
    monkeypatch.setattr(rs.requests, "get", fail)
    monkeypatch.setattr(rs.time, "sleep", lambda s: None)
    assert rs.cached_get_json("https://example.test/x", {"key": "s3cret"}) is None
    out = capsys.readouterr().out
    assert "gave up" in out and "s3cret" not in out


def test_offline_mode_reads_the_cache_and_never_the_network(monkeypatch, tmp_path):
    def network(*a, **k):
        raise AssertionError("network used in offline mode")
    monkeypatch.setattr(rs, "_CACHE_DIR", tmp_path)
    monkeypatch.setattr(rs, "_ECHO_CACHE_DIR", tmp_path / "echo")
    monkeypatch.setattr(rs.requests, "get", network)
    monkeypatch.setattr(rs.requests, "post", network)
    monkeypatch.setattr(rs, "OFFLINE", True)
    monkeypatch.setattr(rs, "offline_misses", 0)
    url = "https://example.test/x"
    rs._cache_path("get", url + "?{}").write_text('{"hit": 1}')
    assert rs.cached_get_json(url) == {"hit": 1} and rs.offline_misses == 0
    assert rs.cached_get_json(url, {"a": 1}) is None
    assert rs.cached_post_form_json(url, {}) is None
    assert rs.cached_download(url) is None
    assert rs.echo_bulk_download(url, "x.zip") is None
    assert rs.cached_get_text(url) is None
    assert rs.offline_misses == 5


def test_no_fetch_refuses_to_write_from_an_incomplete_cache(monkeypatch, tmp_path):
    import scripts.wire_real_data as wire
    monkeypatch.setattr(rs, "OFFLINE", False)
    monkeypatch.setattr(rs, "offline_misses", 0)
    monkeypatch.setattr(wire, "OUT", tmp_path / "v2.geojson")
    monkeypatch.setattr(wire, "load_v1", lambda: ([], ""))

    def wired(gdf):
        assert rs.OFFLINE
        rs.offline_misses += 2
        return None, None
    monkeypatch.setattr(wire, "fetch_and_wire", wired)
    monkeypatch.setattr(sys, "argv", ["wire_real_data.py", "--no-fetch"])
    with pytest.raises(SystemExit, match="2 lookups"):
        wire.main()
    assert not (tmp_path / "v2.geojson").exists()


def test_owner_rule_only_narrows_the_hint_match():
    """Collapsing punctuation must not create a public match across it."""
    for owner in ("NORTH, CAROLINA J", "UNITED, STATES", "TOWN, OF"):
        assert rs.land_ownership_from_owner(owner) == 0.5


def test_hint_check_agrees_with_every_public_value():
    """names_public_hint is the cheap pre-check, so it must never miss one."""
    assert len(set(rs._NC_COUNTIES)) == 100
    for owner in [f"{c} COUNTY" for c in rs._NC_COUNTIES] + ["NCDOT", "N C DEPT OF ENR"]:
        assert rs.names_public_hint(owner) and rs.land_ownership_from_owner(owner) == 1.0
    assert not rs.names_public_hint("WAKE COUNTY FARM BUREAU")


@pytest.mark.parametrize("bbox", [(-78.9, 35.7, -78.5, 36.0), (-82.0, 36.3, -81.8, 36.55)])
def test_intake_query_reaches_50_km_on_every_side(bbox):
    from core.region_sources import haversine_km
    w, s, e, n = bbox
    qw, qs, qe, qn = rs.intake_query_bbox(bbox)
    for lat in (s, n):
        assert 50 <= haversine_km(lat, w, lat, qw) < 56
        assert 50 <= haversine_km(lat, e, lat, qe) < 56
    assert haversine_km(s, w, qs, w) >= 50 and haversine_km(n, w, qn, w) >= 50


def test_points_on_parcels_like_respects_holes_and_partial_answers(monkeypatch):
    ring = lambda a, b: [[a, a], [b, a], [b, b], [a, b], [a, a]]      # noqa: E731
    reply = {"features": [{"attributes": {"ownname": "WAKE COUNTY"},
                           "geometry": {"rings": [ring(0, 10), ring(4, 6)]}}]}
    sent = {}
    monkeypatch.setattr(rs, "cached_post_form_json",
                        lambda url, payload, **k: sent.update(payload) or reply)
    points = [(1, 1), (5, 5), (20, 20)]               # inside, in the hole, outside
    assert rs.points_on_parcels_like(points, ("COUNTY", "NCDOT")) == [0]
    assert sent["where"] == ("UPPER(ownname) LIKE '%COUNTY%' OR "
                             "UPPER(ownname) LIKE '%NCDOT%'")
    reply["exceededTransferLimit"] = True
    assert rs.points_on_parcels_like(points, ("COUNTY",)) is None


def test_seed_cache_is_copied_from_and_never_written(monkeypatch, tmp_path):
    seed, mine = tmp_path / "seed", tmp_path / "mine"
    monkeypatch.setattr(rs, "_CACHE_DIR", seed)
    rs._cache_path("get", "u?{}").write_text('{"v": 1}')
    monkeypatch.setattr(rs, "_CACHE_DIR", mine)
    monkeypatch.setattr(rs, "_CACHE_SEED", str(seed))
    monkeypatch.setattr(rs, "OFFLINE", True)
    before = {p: p.read_bytes() for p in seed.rglob("*.json")}
    assert rs.cached_get_json("u") == {"v": 1}
    assert rs.cached_get_json("other") is None
    assert {p: p.read_bytes() for p in seed.rglob("*.json")} == before
    assert len(list(mine.rglob("*.json"))) == 1
