"""Live presence ("who is in a run right now") storage.

One entry per actively-playing player, written by the in-game mod's ~30s heartbeat
and expired ~90s after the last beat, so crashes and quits fall off the list on
their own.

Live entries are kept in Redis: a hash per player (one JSON value per field), a
list for the rolling event window, and a sorted set of live steam ids scored by
last beat. All three expire on their own. Without Redis, or when a Redis call
fails, the same calls use the Mongo "presence" collection, which is what held
live entries before. For PRESENCE_HANDOFF_SECONDS after a process starts or
after it last wrote to Mongo, reads also look at Mongo and keep whichever copy
of a player is newer, and a player's first Redis beat picks up their Mongo
entry, so a deploy or a Redis blip does not drop anyone from the roster or
lose their map.

The act map is the one thing the mod sends only when it changes, so it and
the session start are also saved to a small Mongo "presence_keepsakes"
collection whenever a map arrives. A player whose Redis entry is gone (Redis
restarted, or they paused past the TTL) gets both back on their next beat.

Entry shape (one per live player, "_id" is the steam id):

    {
        "_id": <steam_id>,
        "username": ..., "character": ..., "ascension": ...,
        "act": ..., "act_floor": ..., "total_floor": ...,
        "hp": ..., "max_hp": ..., "gold": ..., "screen": ..., "seed": ...,
        "player_count": ..., "sts2_version": ...,
        "deck": ["STRIKE+", ...], "relics": [...], "potions": [...],
        "turn": ..., "fighting": [...],        # combat context (absent between fights)
        "events": [{k, v, turn, t}, ...],      # rolling play-by-play window
        "map": {act, nodes, edges}, "path": [[col,row], ...], "pos": [col,row],
        "event": {id, title, prompt, options}, # live event (only in an event room)
        "shop": {cards, relics, potions, removal},  # shop inventory (only in a merchant)
        "started_at": ISODate(...),   # first heartbeat of this session
        "updated_at": ISODate(...),   # last heartbeat (TTL anchor)
    }
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from ..metrics import cache_errors
from . import cache as app_cache

PRESENCE_TTL_SECONDS = 90
PRESENCE_HANDOFF_SECONDS = PRESENCE_TTL_SECONDS * 2
KEEPSAKE_TTL_SECONDS = 12 * 3600

_INDEX_KEY = "presence:index"
_UNAVAILABLE = object()
_STAMPS = ("updated_at", "started_at")

_mongo_live_until = time.monotonic() + PRESENCE_HANDOFF_SECONDS

# Cap on the gap credited to a player's all-time live total per heartbeat. The
# mod beats ~every 30s; anything longer (a missed beat streak, or a crash/quit
# and a later return) is treated as a break and not counted, so the total
# tracks real continuous play rather than wall-clock between sessions.
CREDIT_CAP_SECONDS = 150

_coll = None  # lazy — set by _presence_coll
_totals_coll = None  # lazy — set by _live_totals_coll
_meta_coll = None  # lazy — set by _live_meta_coll
_keep_coll = None


def _presence_coll():
    global _coll
    if _coll is None:
        from .runs_db_mongo import get_database

        coll = get_database().presence
        # Mongo's TTL sweep only runs ~every 60s, so reads also filter by freshness.
        coll.create_index("updated_at", expireAfterSeconds=PRESENCE_TTL_SECONDS)
        _coll = coll
    return _coll


def _keepsake_coll():
    global _keep_coll
    if _keep_coll is None:
        from .runs_db_mongo import get_database

        coll = get_database().presence_keepsakes
        coll.create_index("updated_at", expireAfterSeconds=KEEPSAKE_TTL_SECONDS)
        _keep_coll = coll
    return _keep_coll


def _live_totals_coll():
    """Permanent per-player accumulator of live seconds (no TTL), keyed by
    steam_id like the presence doc. Fed by _credit_live_time on each heartbeat."""
    global _totals_coll
    if _totals_coll is None:
        from .runs_db_mongo import get_database

        coll = get_database().live_totals
        coll.create_index("total_seconds")
        _totals_coll = coll
    return _totals_coll


def _live_meta_coll():
    """Small key/value collection for live-stats singletons (currently just the
    all-time peak of concurrent players). No TTL."""
    global _meta_coll
    if _meta_coll is None:
        from .runs_db_mongo import get_database

        _meta_coll = get_database().live_meta
    return _meta_coll


# Rolling per-player window of ticker events ("played X", "fighting Y"); old entries
# fall off as new beats arrive, and the whole doc still dies with the 90s TTL.
EVENT_WINDOW = 50


def _doc_key(steam_id: str) -> str:
    return f"presence:doc:{steam_id}"


def _events_key(steam_id: str) -> str:
    return f"presence:events:{steam_id}"


def _mongo_may_hold_live() -> bool:
    return time.monotonic() < _mongo_live_until


def _note_mongo_write() -> None:
    global _mongo_live_until
    _mongo_live_until = time.monotonic() + PRESENCE_HANDOFF_SECONDS


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _cutoff(now: datetime | None = None) -> datetime:
    return (now or datetime.now(timezone.utc)) - timedelta(seconds=PRESENCE_TTL_SECONDS)


def _on_redis(operation: str, fn, *args):
    """Run fn(client, *args) against Redis. _UNAVAILABLE when Redis is not
    configured or the call fails, which sends the caller to Mongo."""
    client = app_cache.raw_client()
    if client is None:
        return _UNAVAILABLE
    try:
        return fn(client, *args)
    except Exception:
        cache_errors.labels(namespace="presence", operation=operation).inc()
        return _UNAVAILABLE


def _decode(steam_id: str, raw: dict[str, str]) -> dict:
    doc: dict[str, Any] = {"_id": steam_id}
    for key, value in raw.items():
        if value is None:
            continue
        try:
            doc[key] = json.loads(value)
        except ValueError:
            continue
    for key in _STAMPS:
        if isinstance(doc.get(key), str):
            try:
                doc[key] = datetime.fromisoformat(doc[key])
            except ValueError:
                doc.pop(key)
    return doc


def _fresh(doc: dict, cutoff: datetime) -> bool:
    stamp = doc.get("updated_at")
    return isinstance(stamp, datetime) and _utc(stamp) >= cutoff


def _redis_live_ids(client, cutoff: datetime) -> list[str]:
    return list(client.zrangebyscore(_INDEX_KEY, cutoff.timestamp(), "+inf"))


def _redis_rows(client, cutoff: datetime, fields: list[str]) -> list[dict]:
    ids = _redis_live_ids(client, cutoff)
    if not ids:
        return []
    wanted = list(dict.fromkeys([*fields, "updated_at"]))
    pipe = client.pipeline(transaction=False)
    for steam_id in ids:
        pipe.hmget(_doc_key(steam_id), wanted)
    rows = [
        _decode(steam_id, dict(zip(wanted, values)))
        for steam_id, values in zip(ids, pipe.execute())
    ]
    return [row for row in rows if _fresh(row, cutoff)]


def _newest(*groups: list[dict]) -> list[dict]:
    best: dict[str, dict] = {}
    for docs in groups:
        for doc in docs:
            key = str(doc.get("_id"))
            kept = best.get(key)
            if kept is None or _stamp(doc) > _stamp(kept):
                best[key] = doc
    return list(best.values())


def _stamp(doc: dict) -> float:
    stamp = doc.get("updated_at")
    return _utc(stamp).timestamp() if isinstance(stamp, datetime) else 0.0


def _depth_order(doc: dict) -> tuple:
    floor = doc.get("total_floor")
    depth = floor if isinstance(floor, (int, float)) else float("-inf")
    return (-depth, -_stamp(doc))


def _roster_order(doc: dict) -> tuple:
    return (
        0 if doc.get("competitive") in COMPETITIVE_STATES else 1,
        *_depth_order(doc),
    )


def _redis_heartbeat(
    client,
    steam_id: str,
    fields: dict[str, Any],
    events: list[dict] | None,
    unset: list[str] | None,
    now: datetime,
) -> bool:
    doc_key = _doc_key(steam_id)
    events_key = _events_key(steam_id)
    stamp = json.dumps(now.isoformat())
    mapping = {k: json.dumps(v, default=str) for k, v in fields.items()}
    mapping["updated_at"] = stamp
    pipe = client.pipeline(transaction=True)
    pipe.hsetnx(doc_key, "started_at", stamp)
    pipe.hset(doc_key, mapping=mapping)
    if unset:
        pipe.hdel(doc_key, *unset)
    pipe.expire(doc_key, PRESENCE_TTL_SECONDS)
    if events:
        pipe.rpush(events_key, *[json.dumps(e, default=str) for e in events])
        pipe.ltrim(events_key, -EVENT_WINDOW, -1)
    pipe.expire(events_key, PRESENCE_TTL_SECONDS)
    pipe.zadd(_INDEX_KEY, {steam_id: now.timestamp()})
    pipe.zremrangebyscore(_INDEX_KEY, "-inf", f"({_cutoff(now).timestamp()}")
    pipe.expire(_INDEX_KEY, PRESENCE_HANDOFF_SECONDS)
    created = bool(pipe.execute()[0])
    if "map" in fields:
        _save_keepsake(steam_id, fields["map"], created, now)
    elif created:
        _restore_keepsake(client, steam_id)
    if created and _mongo_may_hold_live():
        try:
            created = not _adopt_mongo_doc(client, steam_id, unset or [], now)
        except Exception:
            pass
    return created


def _save_keepsake(steam_id: str, game_map, new_session: bool, now: datetime) -> None:
    update: dict[str, Any] = {"$set": {"map": game_map, "updated_at": now}}
    if new_session:
        update["$set"]["started_at"] = now
    else:
        update["$setOnInsert"] = {"started_at": now}
    try:
        _keepsake_coll().update_one({"_id": steam_id}, update, upsert=True)
    except Exception:
        pass


def _restore_keepsake(client, steam_id: str) -> None:
    try:
        kept = _keepsake_coll().find_one({"_id": steam_id})
        if not kept:
            return
        pipe = client.pipeline(transaction=True)
        if kept.get("map") is not None:
            pipe.hsetnx(_doc_key(steam_id), "map", json.dumps(kept["map"], default=str))
        started = kept.get("started_at")
        if isinstance(started, datetime):
            pipe.hset(
                _doc_key(steam_id), "started_at", json.dumps(_utc(started).isoformat())
            )
        pipe.execute()
    except Exception:
        cache_errors.labels(namespace="presence", operation="keepsake").inc()


def _adopt_mongo_doc(client, steam_id: str, unset: list[str], now: datetime) -> bool:
    """Carry a player's still-fresh Mongo entry into their new Redis entry:
    fields this beat did not send (the map, the route, the session start) and
    the earlier events. True when there was one."""
    doc = _presence_coll().find_one(
        {"_id": steam_id, "updated_at": {"$gte": _cutoff(now)}}
    )
    if not doc:
        return False
    doc_key = _doc_key(steam_id)
    events_key = _events_key(steam_id)
    pipe = client.pipeline(transaction=True)
    for key, value in doc.items():
        if key in ("_id", "updated_at", "events") or key in unset:
            continue
        if key == "started_at":
            if isinstance(value, datetime):
                pipe.hset(doc_key, key, json.dumps(_utc(value).isoformat()))
            continue
        pipe.hsetnx(doc_key, key, json.dumps(value, default=str))
    earlier = doc.get("events")
    if isinstance(earlier, list) and earlier:
        pipe.lpush(events_key, *[json.dumps(e, default=str) for e in reversed(earlier)])
        pipe.ltrim(events_key, -EVENT_WINDOW, -1)
        pipe.expire(events_key, PRESENCE_TTL_SECONDS)
    pipe.execute()
    return True


def heartbeat(
    steam_id: str,
    fields: dict[str, Any],
    events: list[dict] | None = None,
    unset: list[str] | None = None,
) -> None:
    now = datetime.now(timezone.utc)
    now = now.replace(microsecond=now.microsecond // 1000 * 1000)
    created = _on_redis(
        "heartbeat", _redis_heartbeat, steam_id, fields, events, unset, now
    )
    if created is _UNAVAILABLE:
        created = _mongo_heartbeat(steam_id, fields, events, unset, now)
    _credit_live_time(steam_id, fields.get("username"), now)
    if created:
        note_peak(now)


def _mongo_heartbeat(
    steam_id: str,
    fields: dict[str, Any],
    events: list[dict] | None,
    unset: list[str] | None,
    now: datetime,
) -> bool:
    _note_mongo_write()
    update: dict[str, Any] = {
        "$set": {**fields, "updated_at": now},
        "$setOnInsert": {"started_at": now},
    }
    # Clear transient fields the mod explicitly nulled (combat just ended), so the
    # roster never shows a stale "Turn 7 vs Gremlin Nob" for someone now in a shop.
    # unset keys never overlap $set (the router only unsets keys it left out of fields).
    if unset:
        update["$unset"] = {k: "" for k in unset}
    if events:
        update["$push"] = {"events": {"$each": events, "$slice": -EVENT_WINDOW}}
    res = _presence_coll().update_one({"_id": steam_id}, update, upsert=True)
    return res.upserted_id is not None


def _credit_live_time(steam_id: str, username: str | None, now: datetime) -> None:
    """Add the time since this player's previous heartbeat to their all-time live
    total. Best-effort: accounting never breaks a heartbeat. Gaps longer than
    CREDIT_CAP_SECONDS (a crash/quit and a later return) aren't counted, so the
    total reflects real continuous play. Because credit accrues per beat, it
    captures sessions that end by crash/TTL, not just clean stops.

    One aggregation-pipeline update: the gap is computed server-side from the
    stored last_seen, so the old read-back (find_one_and_update) + $inc pair —
    two cross-host round trips per heartbeat — collapses into one."""
    try:
        set_stage: dict[str, Any] = {
            "last_seen": now,
            "first_seen": {"$ifNull": ["$first_seen", now]},
            "total_seconds": {
                "$let": {
                    # Seconds since the previous beat; on a fresh upsert
                    # last_seen is absent, so the gap is zero (no credit),
                    # matching the old insert path's total_seconds: 0.
                    "vars": {
                        "delta": {
                            "$divide": [
                                {
                                    "$subtract": [
                                        now,
                                        {"$ifNull": ["$last_seen", now]},
                                    ]
                                },
                                1000,
                            ]
                        }
                    },
                    "in": {
                        "$add": [
                            {"$ifNull": ["$total_seconds", 0]},
                            {
                                "$cond": [
                                    {
                                        "$and": [
                                            {"$gt": ["$$delta", 0]},
                                            {"$lte": ["$$delta", CREDIT_CAP_SECONDS]},
                                        ]
                                    },
                                    # int(delta) equivalent (delta is positive).
                                    {"$toInt": {"$trunc": "$$delta"}},
                                    0,
                                ]
                            },
                        ]
                    },
                }
            },
        }
        if username:
            # $literal: the username is client-derived text; a leading "$"
            # must not be read as a field path by the pipeline.
            set_stage["username"] = {"$literal": username}
        _live_totals_coll().update_one(
            {"_id": steam_id}, [{"$set": set_stage}], upsert=True
        )
    except Exception:
        pass


def _redis_end(client, steam_id: str) -> None:
    pipe = client.pipeline(transaction=True)
    pipe.delete(_doc_key(steam_id), _events_key(steam_id))
    pipe.zrem(_INDEX_KEY, steam_id)
    pipe.execute()


def end(steam_id: str) -> None:
    done = _on_redis("end", _redis_end, steam_id)
    try:
        _keepsake_coll().delete_one({"_id": steam_id})
    except Exception:
        pass
    if done is _UNAVAILABLE or _mongo_may_hold_live():
        _presence_coll().delete_one({"_id": steam_id})


PREVIEW_CARDS = 5
COMPETITIVE_STATES = ("cleared", "flagged")


def active(limit: int = 50, preview: bool = False) -> list[dict]:
    """Fresh live players, competitive runs first, then deepest run first.
    Excludes the heavy per-run detail (deck/relics/potions, the event window, the map node/edge graph, the combat
    hand, the act route, loot, floor history, co-op seats, and the local player's
    powers): the
    per-player endpoint serves those for the live run view. Keeps path/pos so the
    roster can show a player's position on a mini progress indicator. The light
    scalars (run_time/block/energy/damage/pile counts) stay for a richer card.
    With preview, each player also carries their relics and their last few cards,
    so a roster page needs no request per player."""
    docs = _on_redis("active", _redis_active, limit, preview)
    if docs is _UNAVAILABLE:
        docs = _mongo_active(limit, preview)
    elif _mongo_may_hold_live():
        try:
            docs = sorted(
                _newest(docs, _mongo_active(limit, preview)), key=_roster_order
            )[:limit]
        except Exception:
            pass
    return [_public(d) for d in docs]


_ROSTER_HIDDEN = (
    "deck",
    "relics",
    "potions",
    "events",
    "map",
    "reveals",
    "event",
    "shop",
    "rest",
    "death",
    "enemies",
    "hand",
    "draw_pile",
    "discard_pile",
    "exhaust_pile",
    "route",
    "loot",
    "floor_history",
    "players",
    "player_powers",
    "orbs",
    "pets",
)


def _redis_active(client, limit: int, preview: bool) -> list[dict]:
    cutoff = _cutoff()
    rows = _redis_rows(client, cutoff, ["competitive", "total_floor"])
    top = sorted(rows, key=_roster_order)[:limit]
    if not top:
        return []
    hidden = set(_ROSTER_HIDDEN)
    if preview:
        hidden -= {"relics", "deck"}
    pipe = client.pipeline(transaction=False)
    for row in top:
        pipe.hgetall(_doc_key(row["_id"]))
    docs = []
    for row, raw in zip(top, pipe.execute()):
        doc = _decode(row["_id"], {k: v for k, v in raw.items() if k not in hidden})
        if not _fresh(doc, cutoff):
            continue
        if preview and isinstance(doc.get("deck"), list):
            doc["deck"] = doc["deck"][-PREVIEW_CARDS:]
        docs.append(doc)
    return docs


def _mongo_active(limit: int, preview: bool) -> list[dict]:
    cutoff = _cutoff()
    fields: dict[str, Any] = dict.fromkeys(_ROSTER_HIDDEN, 0)
    if preview:
        fields.pop("relics")
        fields["deck"] = {"$slice": -PREVIEW_CARDS}
    fresh = {"updated_at": {"$gte": cutoff}}
    order = [("total_floor", -1), ("updated_at", -1)]
    marked = {"$in": list(COMPETITIVE_STATES)}
    docs = list(
        _presence_coll()
        .find({**fresh, "competitive": marked}, fields)
        .sort(order)
        .limit(limit)
    )
    if len(docs) < limit:
        docs += list(
            _presence_coll()
            .find({**fresh, "competitive": {"$nin": list(COMPETITIVE_STATES)}}, fields)
            .sort(order)
            .limit(limit - len(docs))
        )
    return docs


def _mongo_live_ids(cutoff: datetime) -> set[str]:
    rows = _presence_coll().find({"updated_at": {"$gte": cutoff}}, {"_id": 1})
    return {str(r["_id"]) for r in rows}


def active_count() -> int:
    """How many players have a fresh heartbeat. Reads ids or an index only,
    never a presence entry."""
    cutoff = _cutoff()
    ids = _on_redis("count", _redis_live_ids, cutoff)
    if ids is _UNAVAILABLE:
        return _presence_coll().count_documents({"updated_at": {"$gte": cutoff}})
    if _mongo_may_hold_live():
        try:
            return len(set(ids) | _mongo_live_ids(cutoff))
        except Exception:
            pass
    return len(ids)


def _redis_get(client, steam_id: str) -> dict | None:
    pipe = client.pipeline(transaction=False)
    pipe.hgetall(_doc_key(steam_id))
    pipe.lrange(_events_key(steam_id), 0, -1)
    raw, events = pipe.execute()
    if not raw:
        return None
    doc = _decode(steam_id, raw)
    if not _fresh(doc, _cutoff()):
        return None
    if events:
        doc["events"] = [json.loads(e) for e in events]
    return doc


def _mongo_get(steam_id: str) -> dict | None:
    return _presence_coll().find_one(
        {"_id": steam_id, "updated_at": {"$gte": _cutoff()}}
    )


def get(steam_id: str) -> dict | None:
    """One player's full live doc (incl. deck/relics/potions), or None when not live."""
    d = _on_redis("get", _redis_get, steam_id)
    if d is _UNAVAILABLE:
        d = _mongo_get(steam_id)
    elif _mongo_may_hold_live():
        try:
            other = _mongo_get(steam_id)
        except Exception:
            other = None
        if other and (d is None or _stamp(other) > _stamp(d)):
            d = other
    return _public(d) if d else None


_SUMMARY_FIELDS = (
    "username",
    "character",
    "ascension",
    "total_floor",
    "act",
    "started_at",
)


def _mongo_summary(cutoff: datetime, limit: int) -> list[dict]:
    return list(
        _presence_coll()
        .find(
            {"updated_at": {"$gte": cutoff}},
            {**dict.fromkeys(_SUMMARY_FIELDS, 1), "updated_at": 1},
        )
        .sort([("total_floor", -1), ("updated_at", -1)])
        .limit(limit)
    )


def current_summary(limit: int = 50) -> list[dict]:
    """Live roster for the admin view: who's playing, their depth, and how long
    the current session has run (seconds). Deepest run first. Empty on error."""
    try:
        now = datetime.now(timezone.utc)
        cutoff = _cutoff(now)
        docs = _on_redis("summary", _redis_rows, cutoff, list(_SUMMARY_FIELDS))
        if docs is _UNAVAILABLE:
            docs = _mongo_summary(cutoff, limit)
        else:
            if _mongo_may_hold_live():
                try:
                    docs = _newest(docs, _mongo_summary(cutoff, limit))
                except Exception:
                    pass
            docs = sorted(docs, key=_depth_order)[:limit]
        out: list[dict] = []
        for d in docs:
            started = d.get("started_at")
            secs = (
                int((now - started.replace(tzinfo=timezone.utc)).total_seconds())
                if isinstance(started, datetime)
                else None
            )
            out.append(
                {
                    "steam_id": str(d.get("_id")),
                    "username": d.get("username"),
                    "character": d.get("character"),
                    "ascension": d.get("ascension"),
                    "total_floor": d.get("total_floor"),
                    "act": d.get("act"),
                    "session_seconds": secs,
                }
            )
        return out
    except Exception:
        return []


def top_live_totals(limit: int = 20) -> list[dict]:
    """All-time cumulative live seconds per player, highest first. Empty on error."""
    try:
        rows = (
            _live_totals_coll()
            .find({}, {"username": 1, "total_seconds": 1, "last_seen": 1})
            .sort("total_seconds", -1)
            .limit(limit)
        )
        out: list[dict] = []
        for r in rows:
            last = r.get("last_seen")
            out.append(
                {
                    "steam_id": str(r.get("_id")),
                    "username": r.get("username"),
                    "total_seconds": int(r.get("total_seconds") or 0),
                    "last_seen": last.replace(tzinfo=timezone.utc).isoformat()
                    if isinstance(last, datetime)
                    else None,
                }
            )
        return out
    except Exception:
        return []


def note_peak(now: datetime | None = None) -> None:
    """Bump the all-time peak of concurrent live players when the current count
    exceeds it. Cheap: an indexed count plus a write only when a new high is set.
    Called on each new session (a heartbeat insert) and when the admin live view
    is polled, so the mark is captured whether or not anyone is watching."""
    try:
        now = now or datetime.now(timezone.utc)
        current = active_count()
        doc = _live_meta_coll().find_one({"_id": "peak_concurrent"})
        if not doc or current > int(doc.get("value") or 0):
            _live_meta_coll().update_one(
                {"_id": "peak_concurrent"},
                {"$set": {"value": current, "at": now}},
                upsert=True,
            )
    except Exception:
        pass


def peak_concurrent() -> dict | None:
    """The all-time high-water mark of simultaneous live players, or None."""
    try:
        d = _live_meta_coll().find_one({"_id": "peak_concurrent"})
        if not d:
            return None
        at = d.get("at")
        return {
            "value": int(d.get("value") or 0),
            "at": at.replace(tzinfo=timezone.utc).isoformat()
            if isinstance(at, datetime)
            else None,
        }
    except Exception:
        return None


def _public(d: dict) -> dict:
    d = dict(d)
    d["steam_id"] = d.pop("_id")
    for k in _STAMPS:
        if isinstance(d.get(k), datetime):
            d[k] = _utc(d[k]).isoformat()
    return d
