import pytest
from fastapi.testclient import TestClient
from starlette.middleware.base import BaseHTTPMiddleware

from app import main as m
from app.metrics import language_usage
from app.services.data_service import current_channel

client = TestClient(m.app, raise_server_exceptions=False)


def test_site_middlewares_are_plain_asgi():
    for cls in (
        m.VersionMiddleware,
        m.RequestLoggingMiddleware,
        m.CORSStaticMiddleware,
        m.MetricsAuthMiddleware,
    ):
        assert not issubclass(cls, BaseHTTPMiddleware)


def test_api_responses_carry_the_security_and_cache_headers():
    r = client.get("/api/versions")
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "*"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-robots-tag"] == "noindex"
    assert r.headers["referrer-policy"] == "strict-origin-when-cross-origin"
    assert r.headers["strict-transport-security"].startswith("max-age=31536000")
    assert r.headers["cache-control"] == "public, max-age=300, s-maxage=3600"


@pytest.mark.parametrize(
    "path,expected",
    [
        ("/health", "no-store"),
        ("/api/auth/session", "private, no-store"),
        ("/api/tierlists", "private, no-store"),
    ],
)
def test_path_classes_get_their_cache_default(path, expected):
    r = client.get(path)
    if r.status_code < 400:
        assert r.headers["cache-control"] == expected
    else:
        assert "cache-control" not in r.headers


def test_errors_and_writes_get_no_cache_default():
    assert "cache-control" not in client.get("/api/cards/NOT_A_CARD").headers
    r = client.post("/api/presence", json={})
    assert "cache-control" not in r.headers
    assert r.headers["x-content-type-options"] == "nosniff"


def test_unknown_version_is_a_404_before_the_route_runs():
    r = client.get("/api/cards?version=bogus")
    assert r.status_code == 404
    assert "Unknown version" in r.json()["detail"]


def test_channel_is_set_for_the_request_and_reset_after():
    seen = {}

    @m.app.get("/__channel_probe")
    def probe():
        seen["channel"] = current_channel.get()
        return {}

    try:
        before = current_channel.get()
        client.get("/__channel_probe?channel=beta")
        assert seen["channel"] == "beta"
        client.get("/__channel_probe", headers={"host": "beta.spire-codex.com"})
        assert seen["channel"] == "beta"
        client.get("/__channel_probe")
        assert seen["channel"] == "stable"
        assert current_channel.get() == before
    finally:
        m.app.router.routes[:] = [
            r
            for r in m.app.router.routes
            if getattr(r, "path", "") != "/__channel_probe"
        ]


def test_request_logging_still_counts_languages():
    before = language_usage.labels(lang="deu")._value.get()
    client.get("/api/versions?lang=deu")
    assert language_usage.labels(lang="deu")._value.get() == before + 1


def test_metrics_token_guards_the_scrape(monkeypatch):
    monkeypatch.setattr(m, "_METRICS_TOKEN", "tok")
    assert client.get("/metrics").status_code == 401
    assert (
        client.get("/metrics", headers={"Authorization": "Bearer no"}).status_code
        == 401
    )
    assert (
        client.get("/metrics", headers={"Authorization": "Bearer tok"}).status_code
        == 200
    )
