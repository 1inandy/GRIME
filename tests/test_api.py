"""HTTP and WebSocket regression tests for api/main.py.

The app is driven through its ASGI interface, so routing, validation and
middleware are all exercised without a server or an HTTP client dependency.
"""

import asyncio
import gzip
import importlib.util
import json
import os
from pathlib import Path

import pytest

import api.main as api

ROOT = Path(__file__).resolve().parent.parent


class Reply:
    def __init__(self, messages):
        self.status = messages[0]["status"]
        self.headers = {k.decode(): v.decode() for k, v in messages[0]["headers"]}
        self.body = b"".join(m.get("body", b"") for m in messages[1:])

    def json(self):
        return json.loads(self.body)


def request(path, method="GET", **headers):
    path, _, query = path.partition("?")
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": method, "scheme": "http", "path": path,
        "raw_path": path.encode(), "query_string": query.encode(),
        "root_path": "", "client": ("127.0.0.1", 1), "server": ("grime.test", 80),
        "headers": [(b"host", b"grime.test")] + [
            (k.replace("_", "-").encode(), v.encode()) for k, v in headers.items()],
    }
    sent = []

    async def run():
        body = [{"type": "http.request", "body": b"", "more_body": False}]

        async def receive():
            if not body:                    # like a server: silent until the
                await asyncio.Event().wait()    # client disconnects
            return body.pop()

        async def send(message):
            sent.append(message)

        await api.app(scope, receive, send)

    asyncio.run(run())
    return Reply(sent)


def websocket(*frames):
    """Connect, send ``frames`` (str = text, bytes = binary), then disconnect.
    Returns the JSON messages received; an unhandled server error propagates."""
    scope = {
        "type": "websocket", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "scheme": "ws", "path": "/ws", "raw_path": b"/ws", "query_string": b"",
        "root_path": "", "client": ("127.0.0.1", 1), "server": ("grime.test", 80),
        "headers": [(b"host", b"grime.test")], "subprotocols": [],
    }
    incoming = [{"type": "websocket.connect"}]
    incoming += [
        {"type": "websocket.receive", "bytes" if isinstance(f, bytes) else "text": f}
        for f in frames
    ]
    incoming.append({"type": "websocket.disconnect", "code": 1000})
    sent = []

    async def run():
        async def receive():
            return incoming.pop(0)

        async def send(message):
            sent.append(message)

        await api.app(scope, receive, send)

    asyncio.run(run())
    return [json.loads(m["text"]) for m in sent if m["type"] == "websocket.send"]


@pytest.fixture()
def dataset(tmp_path, monkeypatch):
    """A three-site candidates.geojson in a temporary data directory."""
    path = tmp_path / "candidates.geojson"

    def write(scores, mtime_ns):
        path.write_text(json.dumps({"type": "FeatureCollection", "features": [
            {"type": "Feature", "geometry": {"type": "Point", "coordinates": [0, 0]},
             "properties": {"rank": i + 1, "composite_score": score, "flow_score": i,
                            "source": "x", "all_null": None,
                            "some_null": None if i == 1 else i}}
            for i, score in enumerate(scores)]}))
        os.utime(path, ns=(mtime_ns, mtime_ns))

    write([90, 80, 70], 10**18)
    monkeypatch.setattr(api, "MOCK_DIR", tmp_path)
    monkeypatch.setattr(api, "_candidates_cache", None)
    monkeypatch.setattr(api, "_candidates_mtime_ns", None)
    return write


@pytest.fixture()
def region(tmp_path, monkeypatch):
    rdir = tmp_path / "regions"
    rdir.mkdir()
    doc = {"type": "FeatureCollection", "features": [], "streams": {"pad": "x" * 5000}}
    (rdir / "index.json").write_text(json.dumps({"generated": "t", "regions": []}))
    (rdir / "testville.geojson").write_text(json.dumps(doc))
    (tmp_path / "secret.geojson").write_text("{}")
    monkeypatch.setattr(api, "REGIONS_DIR", rdir)
    return doc


# ── /api/candidates ──────────────────────────────────────────────────

def _ranks(reply):
    assert reply.status == 200
    return [f["properties"]["rank"] for f in reply.json()["features"]]


def test_candidates_sort_puts_nulls_last(dataset):
    assert _ranks(request("/api/candidates")) == [1, 2, 3]
    assert _ranks(request("/api/candidates?subscore=flow_score")) == [3, 2, 1]
    assert _ranks(request("/api/candidates?subscore=some_null")) == [3, 1, 2]


@pytest.mark.parametrize("field", ["bogus", "all_null", "source"])
def test_candidates_rejects_unsortable_field(dataset, field):
    reply = request(f"/api/candidates?subscore={field}")
    assert reply.status == 422
    assert reply.json()["detail"] == "unknown subscore field"


def test_candidates_min_score(dataset):
    dataset([90, None, 70], 10**18)
    # The field check ignores the filter: a real field with no matches is a 200.
    assert _ranks(request("/api/candidates?min_score=999&subscore=flow_score")) == []
    assert _ranks(request("/api/candidates?min_score=75")) == [1]


def test_candidates_top_n_must_not_be_negative(dataset):
    assert request("/api/candidates?top_n=-1").status == 422
    assert _ranks(request("/api/candidates?top_n=0")) == []
    assert _ranks(request("/api/candidates?top_n=2")) == [1, 2]


def test_shipped_candidates_keep_file_order():
    shipped = json.loads((ROOT / "mock_data" / "candidates.geojson").read_text())
    assert request("/api/candidates").json()["features"] == shipped["features"]


# ── Regions ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("path", ["/api/regions", "/api/regions/testville/candidates"])
def test_regions_are_cacheable_and_revalidate(region, path):
    reply = request(path)
    assert reply.status == 200
    assert reply.headers["content-type"] == "application/json"
    assert "max-age=300" in reply.headers["cache-control"]
    for validator in ({"if_none_match": reply.headers["etag"]},
                      {"if_modified_since": reply.headers["last-modified"]}):
        again = request(path, **validator)
        assert (again.status, again.body) == (304, b"")
        assert again.headers["cache-control"] == reply.headers["cache-control"]
    assert request(path, if_none_match='"other"').status == 200


def test_region_body_is_the_file_and_tracks_changes(region):
    path = "/api/regions/testville/candidates"
    assert request(path).json() == region
    zipped = request(path, accept_encoding="gzip")
    assert zipped.headers["content-encoding"] == "gzip"
    assert json.loads(gzip.decompress(zipped.body)) == region
    (api.REGIONS_DIR / "testville.geojson").write_text('{"features": [1]}')
    assert request(path).json() == {"features": [1]}


@pytest.mark.parametrize("size", [10, 9000], ids=["smaller", "larger"])
def test_region_replaced_mid_request_is_sent_whole(region, monkeypatch, size):
    path = api.REGIONS_DIR / "testville.geojson"
    original = path.read_bytes()
    serve_file = api.serve_file

    def replace_after_serving(*args):
        response = serve_file(*args)
        fresh = path.with_suffix(".tmp")
        fresh.write_text("y" * size)
        os.replace(fresh, path)
        return response

    monkeypatch.setattr(api, "serve_file", replace_after_serving)
    reply = request("/api/regions/testville/candidates")
    assert reply.body == original
    assert reply.headers["content-length"] == str(len(original))


@pytest.mark.parametrize("path", [
    "/api/regions/testville/candidates", "/", "/dashboard/",
    "/mock_data/regions/index.json", "/explore/static/index.html",
    "/docs/static/index.html"])
def test_served_files_ignore_range(region, path):
    # A byte range of the file cannot be joined to a gzipped copy of it.
    whole = request(path).body
    for encoding in ("gzip", "identity"):
        reply = request(path, range="bytes=0-1999", accept_encoding=encoding)
        assert reply.status == 200
        assert reply.headers["accept-ranges"] == "none"
        assert "content-range" not in reply.headers
        body = gzip.decompress(reply.body) if encoding == "gzip" else reply.body
        assert body == whole


@pytest.mark.parametrize("slug", [
    "nope", "TESTVILLE", "testville\n", "..", "../secret", "x" * 65])
def test_region_rejects_bad_slugs(region, slug):
    assert request(f"/api/regions/{slug}/candidates").status == 404


# ── Pages, data files and middleware ─────────────────────────────────

PAGES = ["/", "/dashboard", "/map", "/explore", "/docs",
         # the same pages through the static mounts
         "/dashboard/", "/dashboard/explore/", "/dashboard/docs/",
         "/explore/static/index.html", "/docs/static/index.html"]


@pytest.mark.parametrize("path", PAGES)
def test_pages_revalidate_and_answer_head(path):
    reply = request(path)
    assert reply.status == 200
    assert reply.headers["cache-control"] == "no-cache"
    again = request(path, if_none_match=reply.headers["etag"])
    assert (again.status, again.headers["cache-control"]) == (304, "no-cache")
    assert request(path, if_modified_since=reply.headers["last-modified"]).status == 304
    head = request(path, method="HEAD")
    assert (head.status, head.body) == (200, b"")


def test_healthz_answers_head_and_plain_http():
    assert request("/healthz", method="HEAD").status == 200
    assert request("/healthz", x_forwarded_proto="http").json() == {"status": "ok"}


def test_places_json_is_cached_longer():
    reply = request("/mock_data/places.json", method="HEAD")
    assert reply.headers["cache-control"] == "public, max-age=3600"


def test_plain_http_is_upgraded_only_behind_the_proxy():
    reply = request("/explore?city=durham", x_forwarded_proto="http")
    assert reply.status == 308
    assert reply.headers["location"] == "https://grime.test/explore?city=durham"
    assert request("/explore", x_forwarded_proto="https").status == 200
    assert request("/explore").status == 200


def test_https_upgrade_keeps_cors_headers():
    reply = request("/api/regions", x_forwarded_proto="http", origin="https://other.test")
    assert reply.status == 308
    assert reply.headers["access-control-allow-origin"] == "*"


@pytest.mark.parametrize("path", [
    "/", "/api/regions", "/mock_data/regions/index.json", "/api/regions/nope/candidates"])
def test_security_headers(path):
    headers = request(path).headers
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["x-frame-options"] == "SAMEORIGIN"
    # no-referrer would break the URL-restricted Mapbox token
    assert headers["referrer-policy"] == "strict-origin-when-cross-origin"
    assert "strict-transport-security" not in headers


# ── WebSocket ────────────────────────────────────────────────────────

@pytest.mark.parametrize("frame", [
    b"\x00\x01", "{", "[" * 200_000, "9" * 5000],
    ids=["binary", "malformed", "nested", "huge-int"])
def test_ws_survives_bad_frames(dataset, frame):
    snapshot, error, pong = websocket(frame, '{"type": "ping"}')
    assert snapshot["type"] == "candidates"
    assert error["type"] == "error"
    assert pong == {"type": "pong"}
    assert not api.connected_clients


def test_ws_refresh_is_rate_limited_per_socket(dataset):
    refresh = '{"type": "refresh"}'
    for _ in range(2):  # a new socket starts with a fresh allowance
        types = [m["type"] for m in websocket(refresh, refresh, '{"type": "ping"}')]
        assert types == ["candidates", "candidates", "error", "pong"]


def test_ws_refresh_rereads_only_a_changed_file(dataset, monkeypatch):
    monkeypatch.setattr(api, "REFRESH_MIN_INTERVAL_S", 0)
    api.load_candidates()
    loaded = api._candidates_cache
    websocket('{"type": "refresh"}')
    assert api._candidates_cache is loaded
    dataset([55], 2 * 10**18)
    before, after = websocket('{"type": "refresh"}')
    assert len(before["data"]["features"]) == 3
    assert [f["properties"]["composite_score"] for f in after["data"]["features"]] == [55]


def test_ws_refresh_keeps_the_data_while_the_file_is_unreadable(dataset, monkeypatch):
    monkeypatch.setattr(api, "REFRESH_MIN_INTERVAL_S", 0)
    refresh = '{"type": "refresh"}'
    path = api.MOCK_DIR / "candidates.geojson"
    api.load_candidates()
    path.write_text(path.read_text()[:100])
    before, after = websocket(refresh)
    assert after == before
    assert _ranks(request("/api/candidates")) == [1, 2, 3]
    path.unlink()
    assert websocket(refresh)[-1] == before
    dataset([55], 2 * 10**18)
    assert len(websocket(refresh)[-1]["data"]["features"]) == 1


# ── scripts/healthcheck.py ───────────────────────────────────────────

def test_healthcheck_reads_dotenv(tmp_path, monkeypatch):
    pytest.importorskip("dotenv")
    script = tmp_path / "scripts" / "healthcheck.py"
    script.parent.mkdir()
    script.write_text((ROOT / "scripts" / "healthcheck.py").read_text())
    (tmp_path / ".env").write_text("CENSUS_API_KEY=from-dotenv\n")
    # setenv first so monkeypatch restores whatever load_dotenv leaves behind
    monkeypatch.setenv("CENSUS_API_KEY", "exported")

    def key():
        spec = importlib.util.spec_from_file_location("healthcheck_copy", script)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.KEY

    assert key() == "exported"
    monkeypatch.delenv("CENSUS_API_KEY")
    assert key() == "from-dotenv"
