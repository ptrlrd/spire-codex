"""One player's stats reads come from Redis until that player's runs change:
a hit skips Mongo, every write point drops the player's hash, a read that was
computing while a write landed never stores its stale answer, and the TTL is
set once so it stays a hard backstop."""

from datetime import datetime, timedelta, timezone
from fnmatch import fnmatch

import pytest

from app.services import cache as app_cache
from app.services import cheat_review, draft_recs, player_stats_cache, runs_db_mongo
from app.services import user_insights, users_db

UID = "0123456789abcdef01234567"
SID = "76561198000000001"


@pytest.fixture(autouse=True)
def no_profile_walks(monkeypatch):
    monkeypatch.setattr(user_insights, "note_profile_activity", lambda *a, **k: None)
    monkeypatch.setattr(user_insights, "invalidate_user_insights", lambda uid: None)


class MiniRedis:
    """The hash commands the cache uses, with a pipeline that queues until
    execute and runs commands straight away while a watch is open."""

    def __init__(self):
        self.hashes: dict = {}
        self.expiry: dict = {}

    def hget(self, key, field):
        return self.hashes.get(key, {}).get(field)

    def hset(self, key, field, value):
        self.hashes.setdefault(key, {})[field] = value
        return 1

    def hsetnx(self, key, field, value):
        if field in self.hashes.get(key, {}):
            return 0
        return self.hset(key, field, value)

    def ttl(self, key):
        if key not in self.hashes:
            return -2
        return self.expiry.get(key, -1)

    def expire(self, key, seconds):
        if key in self.hashes:
            self.expiry[key] = seconds

    def delete(self, *keys):
        for key in keys:
            self.hashes.pop(key, None)
            self.expiry.pop(key, None)

    def keys(self, pattern):
        return [k for k in self.hashes if fnmatch(k, pattern)]

    def pipeline(self, transaction=True):
        return _Pipeline(self)


class _Pipeline:
    def __init__(self, client):
        self.client = client
        self.queued: list = []
        self.watching = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def watch(self, key):
        self.watching = True

    def multi(self):
        self.watching = False

    def execute(self):
        queued, self.queued = self.queued, []
        return [getattr(self.client, name)(*args) for name, args in queued]

    def __getattr__(self, name):
        def call(*args):
            if self.watching:
                return getattr(self.client, name)(*args)
            self.queued.append((name, args))
            return self

        return call


@pytest.fixture(params=["mini", "fakeredis"])
def redis(request, monkeypatch):
    if request.param == "mini":
        client = MiniRedis()
    else:
        fakeredis = pytest.importorskip("fakeredis")
        client = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(app_cache, "raw_client", lambda: client)
    return client


def _counter(value):
    calls = []

    def compute():
        calls.append(1)
        return value() if callable(value) else value

    return compute, calls


def test_a_hit_skips_the_compute(redis):
    compute, calls = _counter({"cards": {"BASH": {"picked": 1, "offered": 2}}})
    key = player_stats_cache.steam_key(SID)
    first = player_stats_cache.cached(key, "picks", compute)
    second = player_stats_cache.cached(key, "picks", compute)
    assert first == second == {"cards": {"BASH": {"picked": 1, "offered": 2}}}
    assert len(calls) == 1


def test_a_cached_none_is_still_a_hit(redis):
    compute, calls = _counter(None)
    key = player_stats_cache.steam_key(SID)
    assert player_stats_cache.cached(key, "best_win", compute) is None
    assert player_stats_cache.cached(key, "best_win", compute) is None
    assert len(calls) == 1


def test_forget_drops_only_that_player(redis):
    mine, mine_calls = _counter(1)
    theirs, their_calls = _counter(2)
    player_stats_cache.cached(player_stats_cache.steam_key(SID), "f", mine)
    player_stats_cache.cached(player_stats_cache.steam_key("999"), "f", theirs)
    player_stats_cache.forget(steam_id=SID)
    player_stats_cache.cached(player_stats_cache.steam_key(SID), "f", mine)
    player_stats_cache.cached(player_stats_cache.steam_key("999"), "f", theirs)
    assert len(mine_calls) == 2
    assert len(their_calls) == 1


def test_a_write_during_the_compute_wins(redis):
    key = player_stats_cache.user_key(UID)
    state = {"runs": 1}

    def stale_read():
        seen = state["runs"]
        state["runs"] = 2
        player_stats_cache.forget(user_id=UID)
        return seen

    assert player_stats_cache.cached(key, "f", stale_read) == 1
    assert redis.hget(key, "f") is None
    assert player_stats_cache.cached(key, "f", lambda: state["runs"]) == 2
    assert player_stats_cache.cached(key, "f", lambda: 99) == 2


def test_a_newer_reader_keeps_the_stale_one_out(redis):
    key = player_stats_cache.user_key(UID)

    def stale_read():
        player_stats_cache.forget(user_id=UID)
        player_stats_cache.cached(key, "other", lambda: "fresh")
        return "stale"

    player_stats_cache.cached(key, "f", stale_read)
    assert redis.hget(key, "f") is None
    assert redis.hget(key, "other") == '"fresh"'


def test_the_ttl_is_set_once_and_not_extended(redis):
    key = player_stats_cache.user_key(UID)
    player_stats_cache.cached(key, "a", lambda: 1)
    assert 0 < redis.ttl(key) <= player_stats_cache.TTL_SECONDS
    redis.expire(key, 100)
    player_stats_cache.cached(key, "b", lambda: 2)
    assert redis.ttl(key) <= 100


def test_a_value_that_cannot_be_stored_is_still_returned(redis):
    key = player_stats_cache.user_key(UID)
    value = {"when": datetime(2026, 11, 1)}
    assert player_stats_cache.cached(key, "f", lambda: value) == value
    assert redis.hget(key, "f") is None

    def broken_encode(v):
        raise ValueError("no")

    assert player_stats_cache.cached(key, "g", lambda: 3, encode=broken_encode) == 3
    assert redis.hget(key, "g") is None


def test_without_redis_every_call_computes(monkeypatch):
    monkeypatch.setattr(app_cache, "raw_client", lambda: None)
    compute, calls = _counter(5)
    key = player_stats_cache.user_key(UID)
    assert player_stats_cache.cached(key, "f", compute) == 5
    assert player_stats_cache.cached(key, "f", compute) == 5
    assert len(calls) == 2
    player_stats_cache.forget(user_id=UID, steam_id=SID)


def test_a_broken_redis_reads_as_a_miss(monkeypatch):
    class Broken:
        def __getattr__(self, name):
            def fail(*a, **k):
                raise ConnectionError("down")

            return fail

    monkeypatch.setattr(app_cache, "raw_client", lambda: Broken())
    key = player_stats_cache.user_key(UID)
    assert player_stats_cache.cached(key, "f", lambda: 7) == 7
    player_stats_cache.forget(user_id=UID)
    player_stats_cache.forget_owners([{"user_id": UID, "steam_id": SID}])


def _path(doc, expr):
    value = doc
    for part in expr[1:].split("."):
        value = value.get(part) if isinstance(value, dict) else None
    return value


def _aggregate(docs, pipeline):
    """Just enough of $unwind and $group to run the per-player pipelines."""
    rows = [dict(d) for d in docs]
    for stage in pipeline:
        if "$match" in stage:
            continue
        if "$unwind" in stage:
            field = stage["$unwind"][1:]
            rows = [{**r, field: item} for r in rows for item in r.get(field) or []]
            continue
        spec = stage["$group"]
        groups: dict = {}
        for r in rows:
            gid = {
                k: _path(r, v)
                for k, v in spec["_id"].items()
                if _path(r, v) is not None
            }
            acc = groups.setdefault(repr(sorted(gid.items(), key=str)), {"_id": gid})
            for name, op in spec.items():
                if name == "_id":
                    continue
                inc = op["$sum"]
                if isinstance(inc, dict):
                    cond, yes, no = inc["$cond"]
                    inc = yes if _path(r, cond) else no
                acc[name] = acc.get(name, 0) + inc
        rows = list(groups.values())
    return rows


class RunsColl:
    def __init__(self, docs):
        self.docs = docs
        self.aggregates = 0
        self.finds = 0
        self.find_ones = 0
        self.updates = []

    def aggregate(self, pipeline, **kwargs):
        self.aggregates += 1
        return _aggregate(self.docs, pipeline)

    def find(self, query, projection=None, **kwargs):
        self.finds += 1
        return _Cursor([dict(d) for d in self.docs])

    def find_one(self, query, projection=None, **kwargs):
        self.find_ones += 1
        wins = [
            d
            for d in self.docs
            if d.get("win") and query.get("seed") in (None, d["seed"])
        ]
        return min(wins, key=lambda d: d["run_time"]) if wins else None

    def update_many(self, query, update):
        self.updates.append((query, update))
        return type("R", (), {"matched_count": 1, "modified_count": 1})()

    def update_one(self, query, update):
        self.updates.append((query, update))

    def count_documents(self, query, **kwargs):
        return 0


class _Cursor(list):
    def sort(self, *a, **k):
        return self

    def limit(self, n):
        return self


def _run(i, character, ascension, build, players, cards, relics, **extra):
    return {
        "_id": f"h{i}",
        "user_id": UID,
        "steam_id": SID,
        "seed": f"S{i}",
        "win": i % 2 == 0,
        "run_time": 1000 + i,
        "character": character,
        "ascension": ascension,
        "build_id": build,
        "player_count": players,
        "card_choices": [{"card_id": c, "was_picked": p} for c, p in cards],
        "relics": [{"id": r} for r in relics],
        **extra,
    }


RUNS = [
    _run(0, "IRONCLAD", 10, "v1", 1, [("BASH", True), ("ANGER", False)], ["ANCHOR"]),
    _run(1, "CHARACTER.IRONCLAD", 10, "v2", 1, [("BASH", False)], ["ANCHOR", "ANCHOR"]),
    _run(2, "ironclad", 0, "v1", 2, [("BASH", True), ("BASH", True)], ["AKABEKO"]),
    _run(3, "SILENT", 10, "v1", 1, [("SLICE", True), (None, True)], ["ANCHOR", None]),
    _run(4, "SILENT", None, None, None, [("SLICE", False)], []),
]

FILTERS = [
    {},
    {"character": "IRONCLAD"},
    {"character": "SILENT"},
    {"ascension": 10},
    {"ascension": 0},
    {"players": 1},
    {"version": "v1"},
    {"character": "IRONCLAD", "ascension": 10, "version": "v2", "players": 1},
    {"character": "DEFECT"},
]


def _in_slice(doc, character=None, ascension=None, version=None, players=None):
    if character and doc["character"] not in (
        character,
        f"CHARACTER.{character}",
        character.lower(),
        f"character.{character.lower()}",
    ):
        return False
    if ascension is not None and doc["ascension"] != ascension:
        return False
    if version and doc["build_id"] != version:
        return False
    return players is None or doc["player_count"] == players


@pytest.fixture
def coll(monkeypatch):
    coll = RunsColl(RUNS)
    monkeypatch.setattr(runs_db_mongo, "_get_collection", lambda: coll)
    return coll


@pytest.mark.parametrize("filters", FILTERS)
def test_card_tallies_match_a_per_slice_count(redis, coll, filters):
    want: dict = {}
    for doc in RUNS:
        if not _in_slice(doc, **filters):
            continue
        for choice in doc["card_choices"]:
            if not choice["card_id"]:
                continue
            rec = want.setdefault(choice["card_id"], {"picked": 0, "offered": 0})
            rec["offered"] += 1
            rec["picked"] += 1 if choice["was_picked"] else 0
    assert runs_db_mongo.get_user_card_pick_tallies(UID, **filters) == want


@pytest.mark.parametrize("filters", FILTERS)
def test_relic_counts_match_a_per_slice_count(redis, coll, filters):
    want: dict = {}
    for doc in RUNS:
        if not _in_slice(doc, **filters):
            continue
        for relic in {r["id"] for r in doc["relics"] if r["id"]}:
            want[relic] = want.get(relic, 0) + 1
    assert runs_db_mongo.get_user_relic_run_counts(UID, **filters) == want


def test_every_slice_shares_one_aggregation(redis, coll):
    for filters in FILTERS:
        runs_db_mongo.get_user_card_pick_tallies(UID, **filters)
    assert coll.aggregates == 1
    for filters in FILTERS:
        runs_db_mongo.get_user_relic_run_counts(UID, **filters)
    assert coll.aggregates == 2
    player_stats_cache.forget(user_id=UID)
    runs_db_mongo.get_user_card_pick_tallies(UID)
    assert coll.aggregates == 3


def test_run_rows_keep_their_datetimes_through_the_cache(redis, monkeypatch):
    naive = datetime(2026, 11, 1, 12, 30, 15, 123000)
    aware = naive.replace(tzinfo=timezone.utc) - timedelta(days=1)
    docs = [
        {"_id": "h1", "win": True, "ascension": 10, "submitted_at": naive},
        {"_id": "h2", "win": False, "submitted_at": naive, "played_at": aware},
    ]
    coll = RunsColl(docs)
    monkeypatch.setattr(runs_db_mongo, "_get_collection", lambda: coll)
    first = runs_db_mongo.get_user_run_rows(UID)
    second = runs_db_mongo.get_user_run_rows(UID)
    assert coll.finds == 1
    assert first == second
    assert second[0] == {
        "run_hash": "h1",
        "win": True,
        "ascension": 10,
        "submitted_at": naive,
    }
    assert second[1]["played_at"] == aware
    assert second[1]["played_at"].tzinfo is not None
    assert second[0]["submitted_at"].tzinfo is None
    runs_db_mongo.get_user_run_rows(UID, limit=5)
    assert coll.finds == 2


def test_seed_rank_reads_the_players_wins_once(redis, coll):
    first = runs_db_mongo.seed_rank_for(SID, "S0")
    assert coll.find_ones == 2
    second = runs_db_mongo.seed_rank_for(SID, "S0")
    assert coll.find_ones == 2
    assert first == second
    assert first["seed_rank"] == 1
    runs_db_mongo.seed_rank_for(SID, "S2")
    assert coll.find_ones == 3
    assert redis.hget(player_stats_cache.steam_key(SID), "best_win") == "1000"


def test_a_player_with_no_win_stays_unranked_from_the_cache(redis, monkeypatch):
    coll = RunsColl([])
    monkeypatch.setattr(runs_db_mongo, "_get_collection", lambda: coll)
    for _ in range(2):
        out = runs_db_mongo.seed_rank_for(SID, "S0")
        assert out["seed_rank"] is None and out["global_rank"] is None
    assert coll.find_ones == 2


def _warm(redis):
    for key in (player_stats_cache.user_key(UID), player_stats_cache.steam_key(SID)):
        player_stats_cache.cached(key, "f", lambda: 1)
    assert _warmed(redis) == 2


def _warmed(redis):
    return len(redis.keys(f"{player_stats_cache.NAMESPACE}:*"))


def test_hiding_a_run_forgets_its_owner(redis, coll, monkeypatch):
    monkeypatch.setattr(runs_db_mongo, "bump_stats_counters", lambda *a, **k: None)
    _warm(redis)
    runs_db_mongo.set_run_hidden("h0", True)
    assert _warmed(redis) == 0


def test_moderator_hide_forgets_the_owner(redis, coll, monkeypatch):
    monkeypatch.setattr(runs_db_mongo, "bump_stats_counters", lambda *a, **k: None)
    monkeypatch.setattr(runs_db_mongo, "drop_moderation_tombstones", lambda h: 0)
    _warm(redis)
    cheat_review._apply_hidden(coll, [dict(RUNS[0])], True, "mod: cheated")
    assert _warmed(redis) == 0
    _warm(redis)
    cheat_review._apply_hidden(coll, [{**RUNS[0], "hidden": True}], False, None)
    assert _warmed(redis) == 0


def test_deleting_a_run_forgets_its_owner(redis, monkeypatch, tmp_path):
    class Gone:
        deleted_count = 1

    class Coll:
        database = None

        def delete_one(self, query):
            return Gone()

        def update_one(self, *a, **k):
            return None

    monkeypatch.setattr(runs_db_mongo, "_get_collection", lambda: Coll())
    monkeypatch.setattr(runs_db_mongo, "_blob_collection", lambda: Coll())
    monkeypatch.setattr(runs_db_mongo, "bump_stats_counters", lambda *a, **k: None)
    monkeypatch.setattr(runs_db_mongo, "_data_dir", tmp_path)
    _warm(redis)
    assert runs_db_mongo._remove_run(
        {"_id": "h0", "user_id": UID, "steam_id": SID, "deleted_at": 1}
    )
    assert _warmed(redis) == 0


def test_sign_in_backfill_forgets_the_account(redis, coll):
    _warm(redis)
    assert runs_db_mongo.backfill_user_runs(UID, steam_id=SID) == 1
    assert _warmed(redis) == 0


def test_claiming_by_hash_forgets_the_account(redis, monkeypatch):
    docs = [{"_id": "h0", "username": None, "user_id": None, "steam_id": None}]
    coll = RunsColl(docs)
    monkeypatch.setattr(runs_db_mongo, "_get_collection", lambda: coll)
    monkeypatch.setattr(
        users_db,
        "get_user_by_username",
        lambda name: {"_id": UID, "steam_id": SID, "username": name},
    )
    _warm(redis)
    assert runs_db_mongo.claim_runs("peter", ["h0"])["claimed"] == 1
    assert _warmed(redis) == 0


def test_replay_attribution_forgets_the_new_owner(redis, monkeypatch):
    from bson import ObjectId

    class Coll:
        def update_one(self, *a, **k):
            return None

        def find_one(self, *a, **k):
            return {"user_id": ObjectId(UID)}

    _warm(redis)
    user = {"_id": UID, "steam_id": SID, "username": "peter"}
    assert runs_db_mongo.attribute_run_to("h0", user, Coll())
    assert _warmed(redis) == 0


def test_uploading_a_run_forgets_the_uploader(redis, monkeypatch, tmp_path):
    monkeypatch.setattr(
        users_db, "get_user_by_steam_id", lambda sid: {"_id": UID, "username": "p"}
    )
    monkeypatch.setattr(
        runs_db_mongo,
        "_submit_player_run",
        lambda *a, **k: {"duplicate": True, "error": "dup", "run_hash": "h0"},
    )
    monkeypatch.setattr(runs_db_mongo, "save_run_blob", lambda *a, **k: None)
    monkeypatch.setattr(runs_db_mongo, "_data_dir", tmp_path)
    _warm(redis)
    data = {
        "players": [{"id": int(SID), "character": "CHARACTER.IRONCLAD"}],
        "map_point_history": [[{}]],
        "acts": ["ACT.ONE"],
    }
    out = runs_db_mongo.submit_run(data, steam_id=SID)
    assert out["duplicate"] is True
    assert _warmed(redis) == 0


def test_admin_merge_and_delete_forget_both_accounts(redis):
    other = "f" * 24
    for uid in (UID, other):
        player_stats_cache.cached(player_stats_cache.user_key(uid), "f", lambda: 1)
    users_db._forget_player_stats(UID, other)
    assert _warmed(redis) == 0


def test_my_picks_reads_redis_until_the_player_uploads(redis, monkeypatch):
    from fastapi.testclient import TestClient

    from app.dependencies import shared_limiter
    from app.main import app
    from app.services import auth_jwt

    monkeypatch.setattr(shared_limiter, "enabled", False)
    monkeypatch.setattr(auth_jwt, "decode_token", lambda t: {"steam_id": SID})
    reads = []

    def picks(steam_id):
        reads.append(steam_id)
        return {"cards": {"BASH": {"picked": len(reads), "offered": 9}}, "ancients": {}}

    monkeypatch.setattr(runs_db_mongo, "get_user_picks", picks)
    client = TestClient(app, raise_server_exceptions=False)
    auth = {"Authorization": "Bearer t"}
    first = client.get("/api/runs/me/picks", headers=auth)
    second = client.get("/api/runs/me/picks", headers=auth)
    assert first.status_code == 200
    assert first.json() == second.json()
    assert first.json()["cards"]["BASH"]["picked"] == 1
    assert reads == [SID]
    player_stats_cache.forget(steam_id=SID)
    third = client.get("/api/runs/me/picks", headers=auth)
    assert third.json()["cards"]["BASH"]["picked"] == 2


def test_offer_scoring_reads_the_shared_base_from_the_cache(monkeypatch):
    store: dict = {}
    monkeypatch.setattr(app_cache, "get_json", lambda k: store.get(k))
    monkeypatch.setattr(
        app_cache, "set_json", lambda k, v, ttl_seconds: store.__setitem__(k, v)
    )
    monkeypatch.setattr(app_cache, "delete", lambda k: store.pop(k, None))
    base_reads = []
    monkeypatch.setattr(draft_recs, "_context_local", None)

    class Coll:
        def find_one(self, query):
            base_reads.append(query["_id"])
            return {"_id": "__base__", "pref_base": {"BASH": 0.4}}

        def find(self, query):
            return []

        def delete_many(self, query):
            return None

        def replace_one(self, *a, **k):
            return None

    coll = Coll()
    coll.database = {draft_recs.DRAFT_RECS_COLLECTION_NAME: coll}
    monkeypatch.setenv("MONGO_URL", "mongodb://unused")
    monkeypatch.setattr(runs_db_mongo, "_get_collection", lambda: coll)
    monkeypatch.setattr(draft_recs, "_card_meta", lambda lang: {})
    first = draft_recs.score_offer(["cards:ANGER"], ["BASH"])
    second = draft_recs.score_offer(["cards:FLEX"], ["BASH"])
    assert first["ranked"][0]["base"] == second["ranked"][0]["base"] == 0.4
    assert base_reads == ["__base__", "__context__"]
    draft_recs.store_recs(
        {
            "docs": [],
            "base": {"_id": "__base__"},
            "context": {"_id": "__context__"},
            "n_runs": 0,
            "built_at": None,
        }
    )
    draft_recs.score_offer(["cards:ANGER"], ["BASH"])
    assert base_reads == ["__base__", "__context__"] * 2
