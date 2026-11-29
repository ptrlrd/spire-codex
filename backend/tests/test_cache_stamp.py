"""Cached entries live until their source data changes, not until a short
TTL: stamped entries, the leaderboard epoch, chart and vector generations,
and the capped browse count."""

import json
from datetime import datetime, timezone

import pytest

from app.routers import charts, runs
from app.services import (
    cache,
    cache_stamp,
    charts_blob_lake,
    lake_stats,
    run_entity_stats,
    run_vectors,
    runs_db_mongo,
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

    def mget(self, keys):
        return [self.store.get(k) for k in keys]

    def delete(self, key):
        self.store.pop(key, None)


@pytest.fixture
def redis(monkeypatch):
    client = FakeRedis()
    monkeypatch.setattr(cache, "_get_client", lambda: client)
    return client


class Resp:
    def __init__(self):
        self.headers = {}


def _call(route, **kwargs):
    return getattr(route, "__wrapped__", route)(**kwargs)


def test_stamped_entry_hits_only_while_the_stamp_matches(redis):
    cache_stamp.put("ns:k", {"a": 1}, "s1", 60)
    assert cache_stamp.get("ns:k", "s1") == {"a": 1}
    assert cache_stamp.get("ns:k", "s2") is None
    assert cache_stamp.get("ns:k", None) is None
    assert redis.ttls[cache_stamp.stamped_key("ns:k")] == 60
    assert "ns:k" not in redis.store


def test_plain_entry_is_a_hit_whatever_the_stamp(redis):
    cache.set_json("ns:k", {"chart": "x"}, 60)
    assert cache_stamp.get("ns:k", "s1") == {"chart": "x"}
    assert cache_stamp.get("ns:k", None) == {"chart": "x"}


def test_put_without_a_stamp_stores_nothing(redis):
    cache_stamp.put("ns:k", {"a": 1}, None, 60)
    assert redis.store == {}


def test_epoch_is_minted_once_and_replaced_by_bump(redis):
    first = cache_stamp.epoch("boards")
    assert first and cache_stamp.epoch("boards") == first
    cache_stamp.bump("boards")
    second = cache_stamp.epoch("boards")
    assert second and second != first
    cache_stamp.bump("boards", "fixed")
    assert cache_stamp.epoch("boards") == "fixed"


def test_everything_is_a_noop_without_redis(monkeypatch):
    monkeypatch.setattr(cache, "_get_client", lambda: None)
    assert cache_stamp.epoch("boards") is None
    cache_stamp.bump("boards")
    cache_stamp.put("ns:k", 1, "s", 60)
    assert cache_stamp.get("ns:k", "s") is None


def test_release_stamp_carries_the_build(monkeypatch):
    monkeypatch.setenv("GIT_SHA", "abc")
    assert cache_stamp.release_stamp(12.5) == "abc:12.5"
    assert cache_stamp.release_stamp(None) is None


def _board_setup(monkeypatch, table_at):
    monkeypatch.setenv("MONGO_URL", "mongodb://test")
    monkeypatch.setattr(lake_stats, "leaderboard_table_time", lambda: table_at[0])
    calls = []

    def fake_board(**kwargs):
        calls.append(kwargs)
        return {"runs": [{"run_hash": f"h{len(calls)}"}], "total": 1}

    monkeypatch.setattr(runs_db_mongo, "leaderboard", fake_board)
    return calls


def _board(**kwargs):
    return _call(runs.get_leaderboard, request=None, response=Resp(), **kwargs)


def test_board_page_is_served_from_cache_until_the_boards_change(redis, monkeypatch):
    table_at = [datetime(2026, 11, 1, tzinfo=timezone.utc)]
    calls = _board_setup(monkeypatch, table_at)
    first = _board(players="single", game_mode="standard", limit=20)
    assert _board(players="single", game_mode="standard", limit=20) == first
    assert len(calls) == 1
    key = cache.leaderboard_key(players="single", game_mode="standard", limit=20)
    assert (
        redis.ttls[cache_stamp.stamped_key(key)]
        == runs_db_mongo.LEADERBOARD_CACHE_TTL_SECONDS
    )

    runs_db_mongo.evict_run_pages(["h1"])
    assert _board(players="single", game_mode="standard", limit=20) != first
    assert len(calls) == 2

    table_at[0] = datetime(2026, 11, 2, tzinfo=timezone.utc)
    _board(players="single", game_mode="standard", limit=20)
    assert len(calls) == 3


def test_players_one_and_single_share_a_board_entry(redis, monkeypatch):
    calls = _board_setup(monkeypatch, [datetime(2026, 11, 1, tzinfo=timezone.utc)])
    assert _board(players="1") == _board(players="single")
    assert len(calls) == 1


def test_todays_board_keeps_the_short_plain_ttl(redis, monkeypatch):
    calls = _board_setup(monkeypatch, [datetime(2026, 11, 1, tzinfo=timezone.utc)])
    _board(game_mode="daily", today=True)
    key = cache.leaderboard_key(game_mode="daily", today=True)
    assert redis.ttls[key] == 60
    assert cache_stamp.stamped_key(key) not in redis.store
    runs_db_mongo.evict_run_pages(["h1"])
    _board(game_mode="daily", today=True)
    assert len(calls) == 1


def test_board_without_a_lake_table_keeps_the_short_plain_ttl(redis, monkeypatch):
    _board_setup(monkeypatch, [None])
    _board()
    assert redis.ttls[cache.leaderboard_key()] == 60


def test_capped_count_is_kept_longer_than_an_exact_one(redis):
    class Coll:
        name = "runs"

        def __init__(self, n):
            self.n = n

        def count_documents(self, query, limit=None, maxTimeMS=None, hint=None):
            if limit is None:
                from pymongo.errors import ExecutionTimeout

                raise ExecutionTimeout("slow", 50)
            return min(self.n, limit)

    assert runs_db_mongo.count_with_budget(Coll(50), {"a": 1}, cap=10) == (10, True)
    assert runs_db_mongo.count_with_budget(Coll(4), {"b": 1}, cap=10) == (4, True)
    ttls = sorted(v for k, v in redis.ttls.items() if k.startswith("count_budget:"))
    assert ttls == [120, runs_db_mongo.CAPPED_COUNT_TTL_SECONDS]


def _chart(**kwargs):
    params = dict(
        players=None,
        ascension=None,
        game_mode=None,
        username=None,
        split=None,
        stat=None,
        x=None,
        y=None,
        encounter=None,
        event=None,
        etype=None,
        entity=None,
        bracket=None,
        build_id=None,
        dominion=None,
    )
    params.update(kwargs)
    return _call(charts.get_chart, request=None, response=Resp(), **params)


def test_blob_chart_is_cached_until_a_new_blob_lands(redis, monkeypatch):
    mtime = [100.0]
    computed = []

    def fake_compute(chart_key, *args, **kwargs):
        computed.append(mtime[0])
        return {"chart": chart_key, "series": [mtime[0]], "building": False}

    monkeypatch.setattr(charts, "_compute_chart", fake_compute)
    monkeypatch.setattr(charts_blob_lake, "disk_mtime", lambda: mtime[0])
    monkeypatch.setattr(
        charts_blob_lake, "charts_blob_with_mtime", lambda: (mtime[0], {})
    )
    first = _chart(chart_key="entity-over-time", etype="cards", entity="BASH")
    assert _chart(chart_key="entity-over-time", etype="cards", entity="BASH") == first
    assert computed == [100.0]
    assert set(redis.ttls.values()) == {charts._WARM_TTL}

    mtime[0] = 200.0
    second = _chart(chart_key="entity-over-time", etype="cards", entity="BASH")
    assert second["series"] == [200.0]
    assert computed == [100.0, 200.0]


def test_chart_built_by_a_lagging_worker_is_not_served_as_current(redis, monkeypatch):
    monkeypatch.setattr(
        charts,
        "_compute_chart",
        lambda chart_key, *a, **k: {"chart": chart_key, "building": False},
    )
    monkeypatch.setattr(charts_blob_lake, "disk_mtime", lambda: 200.0)
    monkeypatch.setattr(charts_blob_lake, "charts_blob_with_mtime", lambda: (100.0, {}))
    _chart(chart_key="entity-over-time", etype="cards", entity="BASH")
    key = next(iter(redis.store)).removesuffix(":@")
    assert cache_stamp.get(key, cache_stamp.release_stamp(200.0)) is None
    assert cache_stamp.get(key, cache_stamp.release_stamp(100.0)) is not None


def test_prewarmed_chart_is_still_a_hit(redis, monkeypatch):
    monkeypatch.setattr(charts_blob_lake, "disk_mtime", lambda: 200.0)
    monkeypatch.setattr(
        charts, "_compute_chart", lambda *a, **k: pytest.fail("computed")
    )
    key = charts._chart_cache_key(
        "hp-trajectory",
        None,
        None,
        None,
        None,
        "character",
        None,
        None,
        None,
        None,
        None,
        None,
        None,
    )
    cache.set_json(key, {"chart": "hp-trajectory", "building": False}, 60)
    assert _chart(chart_key="hp-trajectory")["chart"] == "hp-trajectory"


def test_frame_and_user_charts_keep_the_plain_ttl(redis, monkeypatch):
    monkeypatch.setattr(
        charts,
        "_compute_chart",
        lambda chart_key, *a, **k: {"chart": chart_key, "building": False},
    )
    monkeypatch.setattr(charts_blob_lake, "disk_mtime", lambda: 200.0)
    monkeypatch.setattr(charts_blob_lake, "charts_blob_with_mtime", lambda: (200.0, {}))
    _chart(chart_key="winrate-by-floor")
    _chart(chart_key="hp-trajectory", username="peter")
    assert set(redis.ttls.values()) == {charts._CACHE_TTL}
    assert not any(k.endswith(":@") for k in redis.store)


def test_encounter_builds_are_cached_until_the_vectors_are_rebuilt(redis, monkeypatch):
    generation = [10.0]
    calls = []

    def fake_builds(enc):
        calls.append(enc)
        return [
            {
                "deaths": 3,
                "death_rate": 0.5,
                "character": "IRONCLAD",
                "defining_cards": [],
                "defining_relics": [],
            }
        ]

    monkeypatch.setattr(run_vectors, "encounter_builds", fake_builds)
    monkeypatch.setattr(run_vectors, "full_catalog", lambda *a, **k: [])
    monkeypatch.setattr(run_vectors, "disk_generation", lambda: generation[0])
    monkeypatch.setattr(run_vectors, "loaded_generation", lambda: generation[0])

    def builds():
        return _call(
            runs.get_encounter_builds,
            request=None,
            response=Resp(),
            encounter="aeonglass_boss",
        )

    assert builds() == builds()
    assert calls == ["AEONGLASS_BOSS"]
    assert (
        redis.ttls[cache_stamp.stamped_key("encbuilds:AEONGLASS_BOSS:eng")]
        == runs._VECTOR_CACHE_TTL_SECONDS
    )
    generation[0] = 11.0
    builds()
    assert len(calls) == 2


def test_vector_payloads_keep_the_short_ttl_without_a_generation(redis, monkeypatch):
    monkeypatch.setattr(
        run_vectors,
        "encounter_builds",
        lambda enc: [
            {
                "deaths": 1,
                "death_rate": 0.1,
                "character": "SILENT",
                "defining_cards": [],
                "defining_relics": [],
            }
        ],
    )
    monkeypatch.setattr(run_vectors, "full_catalog", lambda *a, **k: [])
    monkeypatch.setattr(run_vectors, "disk_generation", lambda: None)
    monkeypatch.setattr(run_vectors, "loaded_generation", lambda: None)
    _call(
        runs.get_encounter_builds,
        request=None,
        response=Resp(),
        encounter="X",
    )
    assert redis.ttls["encbuilds:X:eng"] == 1800


def test_loaded_generation_drops_shards_from_an_older_build(tmp_path, monkeypatch):
    monkeypatch.setenv("VECTORS_DIR", str(tmp_path))
    (tmp_path / "vocab.json").write_text(json.dumps({"terms": ["A"]}))
    monkeypatch.setattr(run_vectors, "_vocab", {"OLD": 0})
    monkeypatch.setattr(run_vectors, "_vocab_mtime", 1.0)
    monkeypatch.setattr(run_vectors, "_shards", {"IRONCLAD": ("old", {})})
    assert run_vectors.loaded_generation() == run_vectors.disk_generation()
    assert run_vectors._shards == {}


def test_stamped_entries_never_sit_under_the_plain_key(redis, monkeypatch):
    _board_setup(monkeypatch, [datetime(2026, 11, 1, tzinfo=timezone.utc)])
    _board(limit=20)
    assert cache.get_json(cache.leaderboard_key(limit=20)) is None


def test_stats_players_single_reads_the_key_the_lake_warms(redis, monkeypatch):
    monkeypatch.setenv("MONGO_URL", "mongodb://test")
    cache.set_json(cache.stats_key(players="1"), {"total_runs": 9}, 60)
    out = _call(
        runs.get_community_stats, request=None, response=Resp(), players="single"
    )
    assert out == {"total_runs": 9}


def test_rewriting_the_stored_boards_expires_cached_pages(redis, monkeypatch):
    class Summary:
        def replace_one(self, *args, **kwargs):
            pass

        def find(self, *args, **kwargs):
            return []

    monkeypatch.setattr(runs_db_mongo, "_leaderboard_summary_coll", lambda: Summary())
    monkeypatch.setattr(lake_stats, "leaderboard_boards", lambda build=True: {})
    monkeypatch.setattr(
        runs_db_mongo,
        "_leaderboard_live",
        lambda **kwargs: {"runs": [], "total": 0},
    )
    before = cache_stamp.epoch(cache_stamp.LEADERBOARD)
    assert runs_db_mongo.refresh_leaderboard_summary() > 0
    assert cache_stamp.epoch(cache_stamp.LEADERBOARD) != before


def _stats(monkeypatch, **kwargs):
    monkeypatch.setenv("MONGO_URL", "mongodb://test")
    monkeypatch.setattr(
        runs_db_mongo, "read_stats_summary", lambda **filters: {"total_runs": 5}
    )
    return _call(runs.get_community_stats, request=None, response=Resp(), **kwargs)


def test_lake_owned_stats_doc_is_cached_for_the_warm_ttl(redis, monkeypatch):
    _stats(monkeypatch, character="ironclad", players="single")
    key = cache.stats_key(character="IRONCLAD", players="1")
    assert redis.ttls[key] == cache.WARM_TTL_SECONDS


def test_write_through_stats_doc_keeps_the_short_ttl(redis, monkeypatch):
    _stats(monkeypatch, game_mode="standard")
    assert redis.ttls[cache.stats_key(game_mode="standard")] == 60
    _stats(monkeypatch, username="peter")
    assert redis.ttls[cache.stats_key(username="peter")] == 60


def _scores_setup(monkeypatch, store, cube):
    calls = []

    def fake_scores(entity_type, **kwargs):
        calls.append(kwargs)
        return {"BASH": {"score": len(calls)}}

    monkeypatch.setattr(runs, "get_all_entity_scores", fake_scores)
    monkeypatch.setattr(runs, "snapshot_loaded", lambda: True)
    monkeypatch.setattr(lake_stats, "entity_store_disk_mtime", lambda: store["disk"])
    monkeypatch.setattr(
        run_entity_stats, "lake_overlay_generation", lambda: store["loaded"]
    )
    monkeypatch.setattr(lake_stats, "entity_cube_disk_sig", lambda: cube["disk"])
    monkeypatch.setattr(lake_stats, "entity_cube_loaded_sig", lambda: cube["loaded"])
    return calls


def _scores(**kwargs):
    params = dict(
        character=None,
        act=None,
        bracket=None,
        stat_filter=None,
        cohort=None,
        include_skip=False,
    )
    params.update(kwargs)
    return _call(runs.get_entity_scores, request=None, entity_type="cards", **params)


def test_scores_are_cached_until_the_entity_store_changes(redis, monkeypatch):
    store = {"disk": 5.0, "loaded": 5.0}
    calls = _scores_setup(monkeypatch, store, {"disk": None, "loaded": None})
    assert _scores(character="silent") == _scores(character="silent")
    assert len(calls) == 1
    key = cache.entity_scores_key("cards", character="SILENT")
    assert redis.ttls[cache_stamp.stamped_key(key)] == runs._ENTITY_SCORES_TTL_SECONDS
    store["disk"] = 6.0
    _scores(character="silent")
    assert len(calls) == 2
    assert cache_stamp.get(key, cache_stamp.release_stamp("6.0|()")) is None
    store["loaded"] = 6.0
    _scores(character="silent")
    _scores(character="silent")
    assert len(calls) == 3


def test_bracket_scores_also_follow_the_cube(redis, monkeypatch):
    cube = {"disk": (1, 2, 3, 4), "loaded": (1, 2, 3, 4)}
    calls = _scores_setup(monkeypatch, {"disk": 5.0, "loaded": 5.0}, cube)
    monkeypatch.setattr(runs, "ensure_known_bracket", lambda b: b)
    _scores(bracket="solo")
    _scores(bracket="solo")
    assert len(calls) == 1
    cube["disk"] = cube["loaded"] = (9, 2, 3, 4)
    _scores(bracket="solo")
    assert len(calls) == 2


def test_scores_keep_the_short_ttl_before_the_cube_or_overlay_loads(redis, monkeypatch):
    store = {"disk": 5.0, "loaded": None}
    _scores_setup(monkeypatch, store, {"disk": (1, 2, 3, 4), "loaded": None})
    monkeypatch.setattr(runs, "ensure_known_bracket", lambda b: b)
    _scores()
    assert redis.ttls[cache.entity_scores_key("cards")] == 300
    store["loaded"] = 5.0
    _scores(bracket="solo")
    assert redis.ttls[cache.entity_scores_key("cards", bracket="solo")] == 300


def test_prewarmed_scores_are_still_a_hit(redis, monkeypatch):
    calls = _scores_setup(
        monkeypatch, {"disk": 5.0, "loaded": 5.0}, {"disk": None, "loaded": None}
    )
    cache.set_json(cache.entity_scores_key("cards"), {"BASH": {"score": 99}}, 60)
    assert _scores() == {"BASH": {"score": 99}}
    assert calls == []


def test_lake_overlay_generation_is_none_until_an_overlay_lands(monkeypatch):
    monkeypatch.setattr(run_entity_stats, "_USING_MONGO", True)
    monkeypatch.setattr(run_entity_stats, "_lake_overlay_mtime", 0.0)
    assert run_entity_stats.lake_overlay_generation() is None
    monkeypatch.setattr(run_entity_stats, "_lake_overlay_mtime", 7.5)
    assert run_entity_stats.lake_overlay_generation() == 7.5
    monkeypatch.setattr(run_entity_stats, "_USING_MONGO", False)
    assert run_entity_stats.lake_overlay_generation() is None
