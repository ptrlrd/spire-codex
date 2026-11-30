"""Live presence lives in Redis, with Mongo as the fallback and as the source
for players who were live before the switch."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.services import presence_db


class FakePipe:
    def __init__(self, redis):
        self.redis = redis
        self.calls = []

    def __getattr__(self, name):
        def queue(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            return self

        return queue

    def execute(self):
        if self.redis.broken:
            raise ConnectionError("redis is down")
        return [getattr(self.redis, n)(*a, **k) for n, a, k in self.calls]


class FakeRedis:
    def __init__(self):
        self.hashes = {}
        self.lists = {}
        self.zsets = {}
        self.ttls = {}
        self.broken = False

    def pipeline(self, transaction=False):
        return FakePipe(self)

    def hsetnx(self, key, field, value):
        h = self.hashes.setdefault(key, {})
        if field in h:
            return 0
        h[field] = value
        return 1

    def hset(self, key, field=None, value=None, mapping=None):
        h = self.hashes.setdefault(key, {})
        if field is not None:
            h[field] = value
        h.update(mapping or {})
        return 1

    def hdel(self, key, *fields):
        for f in fields:
            self.hashes.get(key, {}).pop(f, None)

    def hgetall(self, key):
        return dict(self.hashes.get(key, {}))

    def hmget(self, key, fields):
        return [self.hashes.get(key, {}).get(f) for f in fields]

    def expire(self, key, seconds):
        if key in self.hashes or key in self.lists or key in self.zsets:
            self.ttls[key] = seconds

    def rpush(self, key, *values):
        self.lists.setdefault(key, []).extend(values)

    def lpush(self, key, *values):
        for v in values:
            self.lists.setdefault(key, []).insert(0, v)

    def ltrim(self, key, start, stop):
        assert stop == -1 and start < 0
        self.lists[key] = self.lists.get(key, [])[start:]

    def lrange(self, key, start, stop):
        assert (start, stop) == (0, -1)
        return list(self.lists.get(key, []))

    def zadd(self, key, mapping):
        self.zsets.setdefault(key, {}).update(mapping)

    def zrem(self, key, member):
        self.zsets.get(key, {}).pop(member, None)

    def zrangebyscore(self, key, low, high):
        assert high == "+inf"
        if self.broken:
            raise ConnectionError("redis is down")
        return [m for m, s in self.zsets.get(key, {}).items() if s >= low]

    def zremrangebyscore(self, key, low, high):
        assert low == "-inf" and high.startswith("(")
        z = self.zsets.get(key, {})
        for m in [m for m, s in z.items() if s < float(high[1:])]:
            del z[m]

    def delete(self, *keys):
        for k in keys:
            self.hashes.pop(k, None)
            self.lists.pop(k, None)
            self.ttls.pop(k, None)


class FakeCursor:
    def __init__(self, docs):
        self.docs = docs

    def sort(self, order):
        for key, _ in reversed(order):
            self.docs.sort(key=lambda d: d.get(key) or 0, reverse=True)
        return self

    def limit(self, n):
        return self.docs[:n]

    def __iter__(self):
        return iter(self.docs)


class FakeMongo:
    def __init__(self):
        self.docs = {}
        self.calls = 0

    def _match(self, flt):
        self.calls += 1
        out = []
        for d in self.docs.values():
            if "_id" in flt and d["_id"] != flt["_id"]:
                continue
            if "updated_at" in flt and d["updated_at"] < flt["updated_at"]["$gte"]:
                continue
            want = flt.get("competitive")
            if want and "$in" in want and d.get("competitive") not in want["$in"]:
                continue
            if want and "$nin" in want and d.get("competitive") in want["$nin"]:
                continue
            out.append(dict(d))
        return out

    def find(self, flt, fields=None):
        return FakeCursor(self._match(flt))

    def find_one(self, flt):
        found = self._match(flt)
        return found[0] if found else None

    def count_documents(self, flt):
        return len(self._match(flt))

    def delete_one(self, flt):
        self.calls += 1
        self.docs.pop(flt["_id"], None)

    def update_one(self, flt, update, upsert=False):
        self.calls += 1
        new = flt["_id"] not in self.docs
        doc = self.docs.setdefault(flt["_id"], {"_id": flt["_id"]})
        if new:
            doc.update(update.get("$setOnInsert", {}))
        doc.update(update["$set"])
        for k in update.get("$unset", {}):
            doc.pop(k, None)
        push = update.get("$push", {}).get("events")
        if push:
            doc["events"] = (doc.get("events", []) + push["$each"])[push["$slice"] :]
        return SimpleNamespace(upserted_id=flt["_id"] if new else None)


@pytest.fixture
def stores(monkeypatch):
    redis, mongo, keeps, peaks = FakeRedis(), FakeMongo(), FakeMongo(), []
    monkeypatch.setattr(presence_db.app_cache, "raw_client", lambda: redis)
    monkeypatch.setattr(presence_db, "_presence_coll", lambda: mongo)
    monkeypatch.setattr(presence_db, "_keepsake_coll", lambda: keeps)
    monkeypatch.setattr(presence_db, "_credit_live_time", lambda *a: None)
    monkeypatch.setattr(presence_db, "note_peak", lambda now=None: peaks.append(now))
    monkeypatch.setattr(presence_db, "_mongo_live_until", 0.0)
    return SimpleNamespace(redis=redis, mongo=mongo, keeps=keeps, peaks=peaks)


def _handoff(monkeypatch):
    monkeypatch.setattr(presence_db, "_mongo_live_until", float("inf"))


def _age(redis, steam_id, seconds):
    then = datetime.now(timezone.utc) - timedelta(seconds=seconds)
    redis.hashes[f"presence:doc:{steam_id}"]["updated_at"] = json.dumps(
        then.isoformat()
    )
    redis.zsets["presence:index"][steam_id] = then.timestamp()


def _mongo_doc(steam_id, floor, age=0, **extra):
    then = datetime.now(timezone.utc) - timedelta(seconds=age)
    return {"_id": steam_id, "total_floor": floor, "updated_at": then, **extra}


def test_heartbeat_and_read_never_touch_mongo(stores):
    presence_db.heartbeat(
        "7", {"username": "Ana", "total_floor": 3, "turn": 2, "map": {"act": 1}}
    )
    first = presence_db.get("7")
    presence_db.heartbeat(
        "7", {"total_floor": 4}, [{"k": "play", "v": "BASH"}], ["turn"]
    )
    doc = presence_db.get("7")
    assert doc["steam_id"] == "7" and "_id" not in doc
    assert doc["username"] == "Ana" and doc["total_floor"] == 4
    assert doc["map"] == {"act": 1} and "turn" not in doc
    assert doc["events"] == [{"k": "play", "v": "BASH"}]
    assert doc["started_at"] == first["started_at"]
    assert doc["updated_at"] >= first["updated_at"]
    assert datetime.fromisoformat(doc["updated_at"]).tzinfo is not None
    assert presence_db.active_count() == 1
    assert [p["steam_id"] for p in presence_db.active()] == ["7"]
    assert stores.mongo.calls == 0
    assert len(stores.peaks) == 1


def test_every_key_expires(stores):
    presence_db.heartbeat("7", {"total_floor": 1}, [{"k": "play"}])
    assert stores.redis.ttls == {
        "presence:doc:7": presence_db.PRESENCE_TTL_SECONDS,
        "presence:events:7": presence_db.PRESENCE_TTL_SECONDS,
        "presence:index": presence_db.PRESENCE_HANDOFF_SECONDS,
    }


def test_event_window_keeps_the_newest(stores):
    for start in (0, 40):
        presence_db.heartbeat("7", {}, [{"t": start + i} for i in range(40)])
    events = presence_db.get("7")["events"]
    assert len(events) == presence_db.EVENT_WINDOW
    assert events[0] == {"t": 30} and events[-1] == {"t": 79}


def test_roster_order_limit_and_hidden_fields(stores):
    presence_db.heartbeat("deep", {"total_floor": 40, "deck": list("abcdefg")})
    presence_db.heartbeat("deeper", {"total_floor": 45, "relics": ["R"], "hp": 9})
    presence_db.heartbeat("cleared", {"total_floor": 2, "competitive": "cleared"})
    presence_db.heartbeat("flagged", {"total_floor": 10, "competitive": "flagged"})
    presence_db.heartbeat("off", {"total_floor": 50, "competitive": "off"})
    order = [p["steam_id"] for p in presence_db.active()]
    assert order == ["flagged", "cleared", "off", "deeper", "deep"]
    assert [p["steam_id"] for p in presence_db.active(limit=3)] == order[:3]
    plain = {p["steam_id"]: p for p in presence_db.active()}
    assert "deck" not in plain["deep"] and "relics" not in plain["deeper"]
    assert plain["deeper"]["hp"] == 9
    preview = {p["steam_id"]: p for p in presence_db.active(preview=True)}
    assert preview["deep"]["deck"] == list("cdefg")
    assert preview["deeper"]["relics"] == ["R"]


def test_stale_players_drop_out_and_the_index_is_pruned(stores):
    presence_db.heartbeat("old", {"total_floor": 9})
    presence_db.heartbeat("new", {"total_floor": 1})
    _age(stores.redis, "old", presence_db.PRESENCE_TTL_SECONDS + 5)
    assert presence_db.active_count() == 1
    assert [p["steam_id"] for p in presence_db.active()] == ["new"]
    assert presence_db.get("old") is None
    assert [r["steam_id"] for r in presence_db.current_summary()] == ["new"]
    presence_db.heartbeat("new", {"total_floor": 2})
    assert list(stores.redis.zsets["presence:index"]) == ["new"]


def test_index_entry_without_a_doc_is_skipped(stores):
    presence_db.heartbeat("gone", {"total_floor": 9})
    presence_db.heartbeat("here", {"total_floor": 1})
    del stores.redis.hashes["presence:doc:gone"]
    assert [p["steam_id"] for p in presence_db.active()] == ["here"]
    assert [r["steam_id"] for r in presence_db.current_summary()] == ["here"]


def test_end_clears_the_player(stores):
    presence_db.heartbeat("7", {"total_floor": 1}, [{"k": "play"}])
    presence_db.end("7")
    assert presence_db.get("7") is None and presence_db.active_count() == 0
    assert not stores.redis.hashes and not stores.redis.lists
    assert stores.redis.zsets["presence:index"] == {}
    assert stores.mongo.calls == 0


def test_summary_is_deepest_first_with_session_length(stores):
    presence_db.heartbeat("a", {"total_floor": 3, "username": "A", "act": 1})
    presence_db.heartbeat("b", {"total_floor": 8, "username": "B", "character": "X"})
    rows = presence_db.current_summary()
    assert [r["steam_id"] for r in rows] == ["b", "a"]
    assert rows[0] == {
        "steam_id": "b",
        "username": "B",
        "character": "X",
        "ascension": None,
        "total_floor": 8,
        "act": None,
        "session_seconds": 0,
    }
    assert [r["steam_id"] for r in presence_db.current_summary(limit=1)] == ["b"]


def test_redis_outage_falls_back_to_mongo(stores):
    presence_db.heartbeat("7", {"total_floor": 1})
    stores.redis.broken = True
    presence_db.heartbeat("8", {"total_floor": 5}, [{"k": "play"}], ["turn"])
    assert stores.mongo.docs["8"]["total_floor"] == 5
    assert presence_db.get("8")["events"] == [{"k": "play"}]
    assert presence_db.active_count() == 1
    assert [p["steam_id"] for p in presence_db.active()] == ["8"]
    assert [r["steam_id"] for r in presence_db.current_summary()] == ["8"]
    presence_db.end("8")
    assert "8" not in stores.mongo.docs
    assert presence_db._mongo_may_hold_live()


def test_no_redis_configured_uses_mongo(stores, monkeypatch):
    monkeypatch.setattr(presence_db.app_cache, "raw_client", lambda: None)
    presence_db.heartbeat("7", {"total_floor": 1})
    presence_db.heartbeat("7", {"total_floor": 2})
    assert presence_db.get("7")["total_floor"] == 2
    assert presence_db.active_count() == 1
    assert not stores.redis.hashes
    assert len(stores.peaks) == 1


def test_handoff_reads_players_still_only_in_mongo(stores, monkeypatch):
    _handoff(monkeypatch)
    stores.mongo.docs["m"] = _mongo_doc("m", 30, age=10, deck=["A"])
    stores.mongo.docs["stale"] = _mongo_doc("stale", 99, age=500)
    presence_db.heartbeat("r", {"total_floor": 5, "competitive": "cleared"})
    assert [p["steam_id"] for p in presence_db.active()] == ["r", "m"]
    assert [p["steam_id"] for p in presence_db.active(limit=1)] == ["r"]
    assert presence_db.active_count() == 2
    assert presence_db.get("m")["deck"] == ["A"]
    assert presence_db.get("stale") is None
    assert [r["steam_id"] for r in presence_db.current_summary()] == ["m", "r"]


def test_handoff_prefers_the_newer_copy(stores, monkeypatch):
    _handoff(monkeypatch)
    stores.mongo.docs["7"] = _mongo_doc("7", 3, age=20)
    presence_db.heartbeat("7", {"total_floor": 4})
    assert presence_db.get("7")["total_floor"] == 4
    assert [p["total_floor"] for p in presence_db.active()] == [4]
    assert presence_db.active_count() == 1
    _age(stores.redis, "7", 60)
    assert presence_db.get("7")["total_floor"] == 3
    assert [p["total_floor"] for p in presence_db.active()] == [3]


def test_first_redis_beat_adopts_the_mongo_entry(stores, monkeypatch):
    _handoff(monkeypatch)
    started = datetime.now(timezone.utc) - timedelta(minutes=20)
    stores.mongo.docs["7"] = _mongo_doc(
        "7",
        3,
        age=20,
        started_at=started.replace(tzinfo=None),
        map={"act": 2},
        turn=5,
        hp=10,
        events=[{"t": 1}, {"t": 2}],
    )
    presence_db.heartbeat("7", {"total_floor": 4, "hp": 8}, [{"t": 3}], ["turn"])
    monkeypatch.setattr(presence_db, "_mongo_live_until", 0.0)
    doc = presence_db.get("7")
    assert doc["map"] == {"act": 2} and doc["hp"] == 8 and doc["total_floor"] == 4
    assert "turn" not in doc
    assert doc["events"] == [{"t": 1}, {"t": 2}, {"t": 3}]
    assert datetime.fromisoformat(doc["started_at"]) == started
    assert stores.peaks == []


def test_ending_during_handoff_also_clears_mongo(stores, monkeypatch):
    _handoff(monkeypatch)
    stores.mongo.docs["7"] = _mongo_doc("7", 3, age=5)
    presence_db.end("7")
    assert presence_db.get("7") is None and presence_db.active_count() == 0


def test_handoff_survives_mongo_errors(stores, monkeypatch):
    _handoff(monkeypatch)

    def boom():
        raise RuntimeError("mongo is down")

    presence_db.heartbeat("7", {"total_floor": 4})
    monkeypatch.setattr(presence_db, "_presence_coll", boom)
    presence_db.heartbeat("8", {"total_floor": 1})
    assert presence_db.get("7")["total_floor"] == 4
    assert presence_db.active_count() == 2
    assert [p["steam_id"] for p in presence_db.active()] == ["7", "8"]
    assert [r["steam_id"] for r in presence_db.current_summary()] == ["7", "8"]


def test_peak_counts_live_players_from_redis(stores, monkeypatch):
    monkeypatch.undo()
    meta = {}

    class Meta:
        def find_one(self, flt):
            return meta.get(flt["_id"])

        def update_one(self, flt, update, upsert=False):
            meta[flt["_id"]] = update["$set"]

    monkeypatch.setattr(presence_db.app_cache, "raw_client", lambda: stores.redis)
    monkeypatch.setattr(presence_db, "_mongo_live_until", 0.0)
    monkeypatch.setattr(presence_db, "_credit_live_time", lambda *a: None)
    monkeypatch.setattr(presence_db, "_live_meta_coll", lambda: Meta())
    presence_db.heartbeat("1", {"total_floor": 1})
    presence_db.heartbeat("2", {"total_floor": 1})
    presence_db.heartbeat("2", {"total_floor": 2})
    assert presence_db.peak_concurrent()["value"] == 2


def _wipe(redis):
    for store in (redis.hashes, redis.lists, redis.zsets):
        store.clear()


def test_map_and_session_start_survive_losing_redis(stores):
    presence_db.heartbeat("7", {"total_floor": 3, "map": {"act": 1}})
    started = presence_db.get("7")["started_at"]
    presence_db.heartbeat("7", {"total_floor": 4})
    assert stores.keeps.calls == 1
    _wipe(stores.redis)
    assert presence_db.get("7") is None
    presence_db.heartbeat("7", {"total_floor": 5})
    doc = presence_db.get("7")
    assert doc["map"] == {"act": 1} and doc["total_floor"] == 5
    assert doc["started_at"] == started
    assert stores.mongo.calls == 0


def test_a_new_run_replaces_the_kept_map_and_start(stores):
    presence_db.heartbeat("7", {"map": {"act": 1}})
    old = stores.keeps.docs["7"]["started_at"]
    stores.keeps.docs["7"]["started_at"] = old - timedelta(hours=2)
    presence_db.heartbeat("7", {"map": {"act": 2}})
    assert stores.keeps.docs["7"]["map"] == {"act": 2}
    assert stores.keeps.docs["7"]["started_at"] == old - timedelta(hours=2)
    _wipe(stores.redis)
    presence_db.heartbeat("7", {"map": {"act": 1, "fresh": True}})
    assert stores.keeps.docs["7"]["map"] == {"act": 1, "fresh": True}
    assert stores.keeps.docs["7"]["started_at"] > old - timedelta(hours=2)


def test_ending_a_run_drops_the_kept_map(stores):
    presence_db.heartbeat("7", {"map": {"act": 1}})
    presence_db.end("7")
    assert "7" not in stores.keeps.docs
    presence_db.heartbeat("7", {"total_floor": 1})
    assert "map" not in presence_db.get("7")


def test_a_broken_keepsake_store_never_breaks_a_heartbeat(stores, monkeypatch):
    def boom():
        raise RuntimeError("mongo down")

    monkeypatch.setattr(presence_db, "_keepsake_coll", boom)
    presence_db.heartbeat("7", {"total_floor": 3, "map": {"act": 1}})
    _wipe(stores.redis)
    presence_db.heartbeat("7", {"total_floor": 4})
    presence_db.end("7")
    assert presence_db.get("7") is None
