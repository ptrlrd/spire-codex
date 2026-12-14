"""The stats grid tables are stored once per lake generation as response
text, served from Redis without rebuilding, and prewarmed by one worker."""

import json

import pytest
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from app.routers import runs
from app.services import (
    cache,
    cache_stamp,
    data_service,
    lake_stats,
    metrics_cache,
    official_content,
    run_entity_stats,
)


class FakeRedis:
    def __init__(self):
        self.store = {}
        self.ttls = {}

    def get(self, key):
        return self.store.get(key)

    def set(self, key, value, ex=None, nx=False):
        if nx and key in self.store:
            return None
        self.store[key] = value
        self.ttls[key] = ex
        return True

    def getrange(self, key, start, end):
        return (self.store.get(key) or "")[start : end + 1]

    def ttl(self, key):
        return self.ttls.get(key) or -2

    def expire(self, key, seconds):
        if key in self.store:
            self.ttls[key] = seconds

    def delete(self, key):
        self.store.pop(key, None)
        self.ttls.pop(key, None)


class BrokenRedis:
    def __getattr__(self, name):
        def fail(*args, **kwargs):
            raise ConnectionError("redis is down")

        return fail


TABLE = {
    "entity_type": "cards",
    "bracket": "solo",
    "character": None,
    "baseline_win_rate": 41.5,
    "rows": [
        {"id": "BASH", "win_rate_ci": (40.1, 43.2), "lift": None, "name": "Schlag é"}
    ],
}


@pytest.fixture
def redis(monkeypatch):
    client = FakeRedis()
    monkeypatch.setattr(cache, "_get_client", lambda: client)
    monkeypatch.setattr(cache, "background_client", lambda *a, **k: client)
    monkeypatch.setattr(cache, "enabled", lambda: True)
    return client


@pytest.fixture
def lake(monkeypatch):
    """A worker whose loaded files match the ones on disk; tests move
    either side to model new data or a lagging worker."""
    state = {"disk": "g1", "loaded": "g1", "builds": []}

    def stamp(kind, bracket, character, loaded):
        return f"{state['loaded' if loaded else 'disk']}:{kind}"

    def table(kind, bracket, character=None, lang=None):
        state["builds"].append((kind, bracket, character, lang))
        return {**TABLE, "entity_type": kind, "bracket": bracket}

    monkeypatch.setattr(metrics_cache, "stamp", stamp)
    monkeypatch.setattr(metrics_cache, "table", table)
    monkeypatch.setattr(metrics_cache, "_generation", lambda: state["loaded"])
    monkeypatch.setattr(run_entity_stats, "snapshot_loaded", lambda: True)
    monkeypatch.setattr(runs, "snapshot_loaded", lambda: True)
    monkeypatch.setattr(lake_stats, "cube_versions", lambda: ["v0.3.0", "v0.2.0"])
    monkeypatch.setattr(metrics_cache, "_main_version", lambda: "v0.2.0")
    monkeypatch.setattr(data_service, "get_beta_version", lambda: "v0.3.0")
    monkeypatch.setattr(
        official_content, "official_characters_ordered", lambda: ("IRONCLAD", "SILENT")
    )
    return state


def _call(route, **kwargs):
    return getattr(route, "__wrapped__", route)(**kwargs)


def test_text_entry_hits_only_while_the_stamp_matches(redis):
    cache_stamp.put_text("ns:k", '{"a":1}', "s1", 60)
    assert cache_stamp.get_text("ns:k", "s1") == '{"a":1}'
    assert cache_stamp.get_text("ns:k", "s2") is None
    assert cache_stamp.get_text("ns:k", "s") is None
    assert cache_stamp.get_text("ns:k", None) is None
    assert cache_stamp.text_ttl("ns:k", "s1") == 60
    assert cache_stamp.text_ttl("ns:k", "s2") == 0
    assert cache_stamp.text_ttl("ns:other", "s1") == 0
    assert list(redis.store) == [cache_stamp.text_key("ns:k")]


def test_text_entry_without_a_stamp_stores_nothing(redis):
    cache_stamp.put_text("ns:k", "{}", None, 60)
    assert redis.store == {}


def test_table_is_built_once_then_served_from_redis(redis, lake):
    first = metrics_cache.body("cards", "solo")
    second = metrics_cache.body("cards", "solo")
    assert first == second
    assert lake["builds"] == [("cards", "solo", None, None)]
    name = cache_stamp.text_key(metrics_cache.key("cards", "solo"))
    assert redis.ttls[name] == metrics_cache.TTL_SECONDS


def test_new_lake_data_is_a_miss_and_replaces_the_entry(redis, lake):
    metrics_cache.body("cards", "solo")
    lake["disk"] = lake["loaded"] = "g2"
    assert metrics_cache.cached("cards", "solo") is None
    metrics_cache.body("cards", "solo")
    assert len(lake["builds"]) == 2
    assert metrics_cache.cached("cards", "solo") is not None
    assert len(redis.store) == 1


def test_views_do_not_share_an_entry(redis, lake):
    metrics_cache.body("cards", "solo")
    metrics_cache.body("cards", "solo", "ironclad")
    metrics_cache.body("cards", "solo", "IRONCLAD")
    metrics_cache.body("relics", "solo")
    metrics_cache.body("campfires", "solo", lang="eng")
    metrics_cache.body("campfires", "solo", lang="deu")
    assert len(lake["builds"]) == 5
    assert len(redis.store) == 5


def test_a_worker_on_the_previous_generation_stores_nothing(redis, lake):
    lake["disk"] = "g2"
    assert json.loads(metrics_cache.body("cards", "solo"))["bracket"] == "solo"
    assert redis.store == {}


def test_nothing_is_stored_while_the_snapshot_is_rebuilding(redis, lake, monkeypatch):
    monkeypatch.setattr(run_entity_stats, "snapshot_loaded", lambda: False)
    metrics_cache.body("cards", "solo")
    assert redis.store == {}


def test_a_failing_redis_still_answers(lake, monkeypatch):
    monkeypatch.setattr(cache, "_get_client", lambda: BrokenRedis())
    assert json.loads(metrics_cache.body("shops", "solo"))["bracket"] == "solo"
    assert json.loads(metrics_cache.body("shops", "solo"))["bracket"] == "solo"
    assert len(lake["builds"]) == 2


def test_stored_text_is_the_json_the_route_sent_before(redis, lake):
    expected = JSONResponse(jsonable_encoder(TABLE)).body
    assert metrics_cache.encode(TABLE).encode("utf-8") == expected
    built = _call(
        runs.get_entity_metrics,
        request=None,
        response=None,
        entity_type="cards",
        bracket="solo",
    )
    hit = _call(
        runs.get_entity_metrics,
        request=None,
        response=None,
        entity_type="cards",
        bracket="solo",
    )
    assert len(lake["builds"]) == 1
    assert built.body == hit.body
    assert json.loads(hit.body) == jsonable_encoder({**TABLE, "bracket": "solo"})
    for response in (built, hit):
        assert response.media_type == "application/json"
        assert response.headers["content-type"] == "application/json"
        assert (
            response.headers["cache-control"]
            == "public, max-age=300, stale-while-revalidate=600"
        )


def test_routes_keep_no_store_while_the_snapshot_is_rebuilding(
    redis, lake, monkeypatch
):
    monkeypatch.setattr(runs, "snapshot_loaded", lambda: False)
    for route, kwargs in (
        (runs.get_entity_metrics, {"entity_type": "relics"}),
        (runs.get_shop_metrics, {}),
        (runs.get_event_metrics, {}),
        (runs.get_campfire_metrics, {"lang": "eng"}),
    ):
        out = _call(route, request=None, response=None, bracket="solo", **kwargs)
        assert out.headers["cache-control"] == "no-store"


def test_section_routes_cache_per_kind_and_language(redis, lake):
    _call(runs.get_shop_metrics, request=None, response=None, bracket="solo")
    _call(runs.get_event_metrics, request=None, response=None, bracket="solo")
    _call(
        runs.get_campfire_metrics,
        request=None,
        response=None,
        bracket="solo",
        lang="deu",
    )
    _call(
        runs.get_campfire_metrics,
        request=None,
        response=None,
        bracket="solo",
        lang="deu",
    )
    assert lake["builds"] == [
        ("shops", "solo", None, None),
        ("events", "solo", None, None),
        ("campfires", "solo", None, "deu"),
    ]


def test_entity_route_normalises_the_character_into_one_entry(redis, lake):
    _call(
        runs.get_entity_metrics,
        request=None,
        response=None,
        entity_type="cards",
        bracket="solo:ironclad",
    )
    _call(
        runs.get_entity_metrics,
        request=None,
        response=None,
        entity_type="cards",
        bracket="solo",
        character="IRONCLAD",
    )
    assert lake["builds"] == [("cards", "solo", "IRONCLAD", None)]


def test_prewarm_brackets_cover_the_picker_for_all_main_and_beta(lake):
    brackets = metrics_cache.prewarm_brackets()
    assert brackets[0] == "solo:standard"
    assert len(brackets) == len(set(brackets)) == 5 * 5 * 2 * 3
    for expected in (
        "all",
        "standard",
        "solo",
        "a10",
        "4p:wr75:standard",
        "v0.2.0",
        "v0.3.0",
        "a10:v0.3.0",
        "solo:wr30:standard:v0.2.0",
    ):
        assert expected in brackets
    assert not any("daily" in b or "v0.1.0" in b for b in brackets)


def test_prewarm_targets_are_six_tables_plus_a_card_table_per_character(lake):
    targets = list(metrics_cache.prewarm_targets())
    assert len(targets) == len(set(targets)) == 150 * (6 + 2)
    assert targets[:8] == [
        ("cards", "solo:standard", None, None),
        ("relics", "solo:standard", None, None),
        ("potions", "solo:standard", None, None),
        ("shops", "solo:standard", None, None),
        ("events", "solo:standard", None, None),
        ("campfires", "solo:standard", None, "eng"),
        ("cards", "solo:standard", "IRONCLAD", None),
        ("cards", "solo:standard", "SILENT", None),
    ]


def test_prewarm_versions_fall_back_to_the_newest_in_the_cube(lake, monkeypatch):
    assert metrics_cache.prewarm_versions() == ["v0.2.0", "v0.3.0"]
    monkeypatch.setattr(data_service, "get_beta_version", lambda: "v0.2.0")
    assert metrics_cache.prewarm_versions() == ["v0.2.0"]
    monkeypatch.setattr(metrics_cache, "_main_version", lambda: "v9.9.9")
    monkeypatch.setattr(data_service, "get_beta_version", lambda: None)
    assert metrics_cache.prewarm_versions() == ["v0.3.0"]
    monkeypatch.setattr(lake_stats, "cube_versions", lambda: [])
    assert metrics_cache.prewarm_versions() == []


def test_main_version_is_the_newest_changelog_with_a_game_patch(tmp_path, monkeypatch):
    logs = tmp_path / "changelogs"
    logs.mkdir()
    (logs / "1.3.0.json").write_text(
        json.dumps({"date": "2026-09-10", "game_patch": "0.110.0"})
    )
    (logs / "1.4.0.json").write_text(
        json.dumps({"date": "2026-11-16", "game_patch": "0.111.1"})
    )
    (logs / "1.4.1.json").write_text(json.dumps({"date": "2026-11-20"}))
    (logs / "broken.json").write_text("{")
    monkeypatch.setattr(data_service, "_resolve_base", lambda version=None: tmp_path)
    assert metrics_cache._main_version() == "v0.111.1"
    monkeypatch.setattr(
        data_service, "_resolve_base", lambda version=None: tmp_path / "x"
    )
    assert metrics_cache._main_version() is None


def _join():
    thread = metrics_cache._thread
    if thread is not None:
        thread.join(timeout=30)
        assert not thread.is_alive()


def test_only_one_worker_prewarms_a_generation(redis, lake, monkeypatch):
    monkeypatch.setattr(metrics_cache.time, "sleep", lambda s: None)
    monkeypatch.setattr(metrics_cache, "_thread", None)
    name = "metrics:prewarm:g1"
    redis.set(name, "another-worker", nx=True, ex=180)
    assert metrics_cache.maybe_prewarm() is False
    assert lake["builds"] == []
    redis.delete(name)
    assert metrics_cache.maybe_prewarm() is True
    _join()
    assert len(lake["builds"]) == 150 * 8
    assert redis.store[name] == "done"
    assert redis.ttls[name] < metrics_cache.TTL_SECONDS
    assert metrics_cache.maybe_prewarm() is False
    _join()
    assert len(lake["builds"]) == 150 * 8
    assert metrics_cache.cached("cards", "a10:v0.3.0", "SILENT") is not None


def test_new_generation_prewarms_again(redis, lake, monkeypatch):
    monkeypatch.setattr(metrics_cache.time, "sleep", lambda s: None)
    monkeypatch.setattr(metrics_cache, "_thread", None)
    assert metrics_cache.maybe_prewarm() is True
    _join()
    lake["disk"] = lake["loaded"] = "g2"
    assert metrics_cache.maybe_prewarm() is True
    _join()
    assert len(lake["builds"]) == 2 * 150 * 8
    assert redis.store["metrics:prewarm:g2"] == "done"


def test_prewarm_keeps_entries_already_stored_for_this_generation(redis, lake):
    metrics_cache.body("cards", "solo:standard")
    metrics_cache.body("relics", "solo:standard")
    redis.set("lock", "me", nx=True, ex=180)
    counts = metrics_cache.prewarm(redis, "lock", "me", "g1", pause=False)
    assert counts == {"built": 150 * 8 - 2, "kept": 2, "skipped": 0, "failed": 0}


def test_prewarm_rebuilds_entries_close_to_expiry(redis, lake):
    metrics_cache.body("cards", "solo:standard")
    redis.ttls[cache_stamp.text_key(metrics_cache.key("cards", "solo:standard"))] = 600
    redis.set("lock", "me", nx=True, ex=180)
    counts = metrics_cache.prewarm(redis, "lock", "me", "g1", pause=False)
    assert counts["kept"] == 0 and counts["built"] == 150 * 8


def test_prewarm_stops_when_it_loses_the_lock_or_the_data_moves(redis, lake):
    redis.set("lock", "someone-else", nx=True, ex=180)
    assert metrics_cache.prewarm(redis, "lock", "me", "g1", pause=False) is None
    redis.set("lock", "me")
    assert metrics_cache.prewarm(redis, "lock", "me", "g0", pause=False) is None
    lake["disk"] = "g2"
    assert metrics_cache.prewarm(redis, "lock", "me", "g1", pause=False) is None
    assert lake["builds"] == [("cards", "solo:standard", None, None)]
    assert not any(k.startswith("metrics:cards") for k in redis.store)


def test_a_stopped_prewarm_frees_the_lock_for_the_next_tick(redis, lake, monkeypatch):
    monkeypatch.setattr(metrics_cache, "_thread", None)
    lake["disk"] = "g2"
    assert metrics_cache.maybe_prewarm() is True
    _join()
    assert "metrics:prewarm:g1" not in redis.store


def test_one_failing_table_does_not_stop_the_prewarm(redis, lake, monkeypatch):
    def table(kind, bracket, character=None, lang=None):
        if kind == "shops":
            raise RuntimeError("fold failed")
        return TABLE

    monkeypatch.setattr(metrics_cache, "table", table)
    redis.set("lock", "me", nx=True, ex=180)
    counts = metrics_cache.prewarm(redis, "lock", "me", "g1", pause=False)
    assert counts == {"built": 150 * 7, "kept": 0, "skipped": 0, "failed": 150}


def test_prewarm_failures_never_reach_the_caller(redis, lake, monkeypatch):
    monkeypatch.setattr(metrics_cache, "_thread", None)
    monkeypatch.setattr(cache, "background_client", lambda *a, **k: BrokenRedis())
    assert metrics_cache.maybe_prewarm() is False

    def boom():
        raise RuntimeError("no cube")

    monkeypatch.setattr(cache, "background_client", lambda *a, **k: redis)
    monkeypatch.setattr(metrics_cache, "_generation", boom)
    assert metrics_cache.maybe_prewarm() is False
    monkeypatch.setattr(metrics_cache, "_generation", lambda: None)
    assert metrics_cache.maybe_prewarm() is False
    monkeypatch.setattr(metrics_cache, "_generation", lambda: "g1")
    monkeypatch.setattr(metrics_cache, "prewarm_targets", boom)
    assert metrics_cache.maybe_prewarm() is True
    _join()
    assert redis.store.get("metrics:prewarm:g1") != "done"
    assert json.loads(metrics_cache.body("cards", "solo"))["bracket"] == "solo"


def test_prewarm_is_off_without_redis_or_by_env(redis, lake, monkeypatch):
    monkeypatch.setattr(metrics_cache, "_thread", None)
    monkeypatch.setenv("METRICS_PREWARM", "off")
    assert metrics_cache.maybe_prewarm() is False
    monkeypatch.delenv("METRICS_PREWARM")
    monkeypatch.setattr(cache, "enabled", lambda: False)
    assert metrics_cache.maybe_prewarm() is False
    assert redis.store == {}


def test_stamp_names_the_files_each_table_reads(monkeypatch):
    disk = {"cube": (1, 2), "store": 10.0, "community": 20.0, "beta": "v0.3.0"}
    monkeypatch.setattr(lake_stats, "entity_cube_disk_sig", lambda: disk["cube"])
    monkeypatch.setattr(lake_stats, "entity_store_disk_mtime", lambda: disk["store"])
    monkeypatch.setattr(
        lake_stats, "community_source_mtime", lambda b, loaded: disk["community"]
    )
    monkeypatch.setattr(official_content, "_current_beta", lambda: disk["beta"])

    def stamps():
        return (
            metrics_cache.stamp("shops", "solo", None, loaded=False),
            metrics_cache.stamp("cards", "solo", None, loaded=False),
            metrics_cache.stamp("cards", "solo", "IRONCLAD", loaded=False),
        )

    base = stamps()
    assert len(set(base)) == 3 and None not in base
    disk["community"] = 21.0
    moved = stamps()
    assert moved[:2] == base[:2] and moved[2] != base[2]
    disk["store"] = 11.0
    moved = stamps()
    assert moved[0] == base[0] and moved[1] != base[1]
    disk["beta"] = "v0.4.0"
    assert all(a != b for a, b in zip(stamps(), moved))
    disk["cube"] = None
    assert stamps() == (None, None, None)
    disk["cube"], disk["community"] = (3, 4), None
    moved = stamps()
    assert moved[0] and moved[1] and moved[2] is None


def test_loaded_stamp_matches_the_disk_stamp_once_the_worker_caught_up(monkeypatch):
    monkeypatch.setattr(lake_stats, "entity_cube_disk_sig", lambda: (1, 2))
    monkeypatch.setattr(lake_stats, "_cube_sig", lambda: (1, 2))
    monkeypatch.setattr(lake_stats, "entity_store_disk_mtime", lambda: 10.0)
    monkeypatch.setattr(run_entity_stats, "kick_snapshot_load", lambda: None)
    loaded = {"store": 9.0}
    monkeypatch.setattr(
        run_entity_stats, "lake_overlay_generation", lambda: loaded["store"]
    )
    monkeypatch.setattr(lake_stats, "community_source_mtime", lambda b, loaded: 20.0)
    monkeypatch.setattr(official_content, "_current_beta", lambda: None)
    on_disk = metrics_cache.stamp("cards", "solo", "SILENT", loaded=False)
    assert metrics_cache.stamp("cards", "solo", "SILENT", loaded=True) != on_disk
    loaded["store"] = 10.0
    assert metrics_cache.stamp("cards", "solo", "SILENT", loaded=True) == on_disk
    loaded["store"] = None
    assert metrics_cache.stamp("cards", "solo", "SILENT", loaded=True) is None
    assert metrics_cache.stamp("events", "solo", None, loaded=True) is not None


def test_uncached_folds_read_the_fold_cache_without_adding_to_it(monkeypatch):
    monkeypatch.setattr(lake_stats, "_cube_sig", lambda: (1, 2))
    monkeypatch.setattr(lake_stats, "_fold_cache", {})
    calls = []

    def compute(value):
        def run():
            calls.append(value)
            return {"v": value}

        return run

    with lake_stats.uncached_folds():
        assert lake_stats._cached_fold(("t", "a"), compute(1)) == {"v": 1}
    assert lake_stats._fold_cache == {}
    assert lake_stats._cached_fold(("t", "a"), compute(2)) == {"v": 2}
    with lake_stats.uncached_folds():
        assert lake_stats._cached_fold(("t", "a"), compute(3)) == {"v": 2}
    assert lake_stats._cached_fold(("t", "b"), compute(4)) == {"v": 4}
    assert calls == [1, 2, 4]
    assert set(lake_stats._fold_cache) == {("t", "a"), ("t", "b")}


def test_upgrade_route_caches_per_character_and_rejects_versions(redis, lake):
    for _ in range(2):
        _call(
            runs.get_upgrade_metrics,
            request=None,
            response=None,
            bracket="solo",
            character="ironclad",
        )
    _call(runs.get_upgrade_metrics, request=None, response=None, bracket="a10:silent")
    assert lake["builds"] == [
        ("upgrades", "solo", "IRONCLAD", None),
        ("upgrades", "a10", "SILENT", None),
    ]
    with pytest.raises(runs.HTTPException) as err:
        _call(runs.get_upgrade_metrics, request=None, response=None, bracket="nope")
    assert err.value.status_code == 400
