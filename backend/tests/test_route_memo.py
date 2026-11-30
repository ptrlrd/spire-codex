import pytest
import slowapi.middleware as limiter_middleware
from prometheus_fastapi_instrumentator import routing as metrics_routing
from starlette.requests import Request

from app import main as m
from app.services import route_memo

SHAPES = [
    ("POST", "/api/presence"),
    ("GET", "/api/presence/count"),
    ("GET", "/api/presence/active"),
    ("GET", "/api/presence/76561198000000000"),
    ("GET", "/api/cards"),
    ("GET", "/api/cards/BASH"),
    ("POST", "/api/cards"),
    ("GET", "/api/runs/list"),
    ("POST", "/api/runs"),
    ("GET", "/api/runs/0000000000000000"),
    ("GET", "/api/auth/session"),
    ("GET", "/api/versions"),
    ("GET", "/api/versions/"),
    ("GET", "/api/nope/not/a/route"),
    ("GET", "/static/nope.png"),
    ("GET", "/health"),
    ("GET", "/"),
]


def _scope(method, path):
    return {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [],
        "app": m.app,
    }


def test_both_lookups_are_installed_once():
    finder = limiter_middleware._find_route_handler
    namer = metrics_routing.get_route_name
    assert hasattr(finder, "direct") and hasattr(namer, "direct")
    route_memo.install()
    assert limiter_middleware._find_route_handler is finder
    assert metrics_routing.get_route_name is namer


@pytest.mark.parametrize("method,path", SHAPES)
def test_remembered_handler_is_the_one_a_full_match_finds(method, path):
    finder = limiter_middleware._find_route_handler
    direct = finder.direct(m.app.routes, _scope(method, path))
    assert finder(m.app.routes, _scope(method, path)) is direct
    assert finder(m.app.routes, _scope(method, path)) is direct


@pytest.mark.parametrize("method,path", SHAPES)
def test_remembered_route_name_matches_the_collector(method, path):
    namer = metrics_routing.get_route_name
    for flag in (False, True):
        direct = namer.direct(Request(_scope(method, path)), flag)
        assert namer(Request(_scope(method, path)), flag) == direct
        assert namer(Request(_scope(method, path)), flag) == direct


def test_method_is_part_of_what_is_remembered():
    finder = route_memo.remember_handler(lambda routes, scope: scope["method"])
    assert finder([1], _scope("GET", "/api/presence/count")) == "GET"
    assert finder([1], _scope("POST", "/api/presence/count")) == "POST"


def test_a_new_route_is_seen():
    calls = []

    def find(routes, scope):
        calls.append(len(routes))
        return len(routes)

    finder = route_memo.remember_handler(find)
    routes = [object()]
    scope = _scope("GET", "/x")
    assert finder(routes, scope) == 1
    assert finder(routes, scope) == 1
    routes.append(object())
    assert finder(routes, scope) == 2
    assert calls == [1, 2]


def test_the_table_is_bounded(monkeypatch):
    monkeypatch.setattr(route_memo, "_MAX_ENTRIES", 5)
    finder = route_memo.remember_handler(lambda routes, scope: scope["path"])
    for i in range(40):
        assert finder([1], _scope("GET", f"/p/{i}")) == f"/p/{i}"
    assert len(finder.table) <= 5


def test_a_missing_route_is_remembered_as_missing():
    seen = []
    finder = route_memo.remember_handler(lambda routes, scope: seen.append(1))
    finder([1], _scope("GET", "/nope"))
    finder([1], _scope("GET", "/nope"))
    assert seen == [1]
