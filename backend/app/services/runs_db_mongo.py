"""MongoDB implementation of the runs database.

Exports the same public interface as services.runs_db so the swap is
a feature flag, not a forklift. runs_db.py dispatches here when
MONGO_URL is set in the environment.

Document shape (one doc per player-run):

    {
        "_id": <run_hash>,
        "username": ..., "character": ..., "win": ..., "ascension": ...,
        "killed_by": ..., "player_count": ..., "build_id": ...,
        "seed": ..., "run_time": ..., "floors_reached": ...,
        "submitted_at": ISODate(...),
        "deck": [{ "id": ..., "upgraded": ..., "enchantment": ..., "floor_added": ... }],
        "relics": [{ "id": ..., "floor_added": ... }],
        "potions": [{ "id": ..., "was_picked": ..., "was_used": ... }],
        "card_choices": [{ "card_id": ..., "was_picked": ..., "floor": ... }],
        "bought": [<clean ids of everything bought at a shop, run-level>],
        "raw": <the full submitted JSON, for share pages>,
    }

Indexes (created on import — idempotent):
    {character: 1}
    {username: 1, submitted_at: -1}
    {submitted_at: -1}
    {submitted_at: 1, _id: 1}   (keyset-paginated run export)
    {character: 1, win: 1, ascension: 1}
    {build_id: 1}
    {"deck.id": 1}            (multikey)
    {relics.id: 1}            (multikey)
    {killed_by: 1}

Schema validation (applied on import — idempotent, level "moderate"):
    submitted_at must be a BSON date — see _ensure_run_validator.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from pymongo import ASCENDING, DESCENDING, MongoClient
from pymongo import ReturnDocument
from pymongo.errors import (
    DuplicateKeyError,
    ExecutionTimeout,
    OperationFailure,
    PyMongoError,
)

from ..metrics import count_budget_timeouts, db_operations, db_operation_duration
from . import cache as app_cache
from . import player_stats_cache
from .game_modes import is_custom_run
from .official_content import LIVE_CAST

logger = logging.getLogger(__name__)

OFFICIAL_CHARACTERS = LIVE_CAST
_CAST = tuple(sorted(OFFICIAL_CHARACTERS))
HIDDEN_WINS_INDEX = "hidden_wins"
_hidden_wins_hint_warned = False
_HIDDEN_WINS_FIELDS = {
    "win",
    "character",
    "game_mode",
    "player_count",
    "ascension",
    "run_time",
}
HIDDEN_BROWSE_INDEX = "hidden_browse"
BACKGROUND_INDEX_THREAD = "runs-background-indexes"
_HIDDEN_BROWSE_KEYS = (
    "win",
    "character",
    "game_mode",
    "player_count",
    "ascension",
    "build_id",
    "username_lower",
    "seed",
    "has_replay",
    "was_abandoned",
)
_HIDDEN_BROWSE_FIELDS = frozenset(_HIDDEN_BROWSE_KEYS)
REPLAY_BUILD_INDEX = "replay_build_submitted"
STEAM_BEST_WIN_INDEX = "steam_win_runtime"
USER_PLAYED_INDEX = "user_played_submitted"
BUILD_EXPORT_INDEX = "build_submitted_id"
LAKE_SCALARS_INDEX = "lake_scalars"
LAKE_SCALARS_KEYS = (
    "_id",
    "game_mode",
    "character",
    "hidden",
    "build_id",
    "acts_completed",
    "floors_reached",
    "relic_count",
    "deck_size",
    "user_id",
    "username",
)
SOFT_DELETED_INDEX = "soft_deleted"
SOFT_DELETED = {"deleted_at": {"$gt": datetime(2000, 1, 1)}}
LIST_MAX_TIME_MS = 4000
COUNT_FALLBACK_MAX_TIME_MS = 3000
_GLOBAL_WINS_KEY = "seed_rank:global_wins"
_GLOBAL_WINS_TTL_SECONDS = 300
_RUN_RANK_TTL_SECONDS = 600
_RUN_RANK_TODAY_TTL_SECONDS = 60


def _today_daily_seed_match() -> dict:
    """Mongo match for runs of *today's* daily seed.

    Daily seeds are prefixed with the UTC date as ``DD_MM_YYYY`` (e.g.
    ``"09_06_2026_2P"``), so "today's daily" is a seed-prefix match on the
    current UTC date. This is the correct key, NOT ``submitted_at``: that's
    upload time, which is often null on freshly-tracked runs and gets stamped
    in bulk when old runs are backfilled, so a March daily uploaded today
    would otherwise rank as "today's daily"."""
    date = datetime.now(timezone.utc).strftime("%d_%m_%Y")
    return {"$regex": f"^{date}"}


@contextmanager
def _timed_op(operation: str, collection: str = "runs"):
    """Increment db_operations + observe latency for a Mongo op.

    `spire_codex_db_operations_total` and `spire_codex_db_operation_seconds`
    were originally wired to SQLite calls. The Mongo migration deleted
    those call sites but left the metric defs in place; this restores
    them under Mongo semantics. The `table` label is repurposed for the
    collection name. Use only at public-function entry points — wrapping
    every pymongo call would explode label cardinality without giving
    more signal than coarse op-level p95s.
    """
    start = time.perf_counter()
    try:
        yield
    finally:
        elapsed = time.perf_counter() - start
        db_operations.labels(operation=operation, table=collection).inc()
        db_operation_duration.labels(operation=operation).observe(elapsed)


def _instrument(operation: str, collection: str = "runs"):
    """Decorator: wrap a function body in `_timed_op` for one-line
    instrumentation of public service entry points. Lets us tag each
    function with its op name + collection without indenting bodies."""

    def deco(fn):
        def wrapped(*a, **kw):
            with _timed_op(operation, collection):
                return fn(*a, **kw)

        wrapped.__name__ = fn.__name__
        wrapped.__doc__ = fn.__doc__
        return wrapped

    return deco


# Name of the materialized-stats collection. Read by API handlers,
# written by one worker (whoever holds the refresh lease).
SUMMARY_COLLECTION_NAME = "stats_summary"
LEADERBOARD_SUMMARY_COLLECTION_NAME = "leaderboard_summary"
LEASE_COLLECTION_NAME = "stats_refresher_lease"
LEASE_DURATION_SECONDS = 90

# ── module state ──────────────────────────────────────────────────────────
_data_dir = Path(os.environ.get("DATA_DIR", "/data"))

_client: MongoClient | None = None
_coll = None  # lazy — set by _get_collection
_coll_lock = threading.Lock()


def _get_collection():
    """Lazily build the MongoClient + return the runs collection.

    Per-process (per-worker) — pymongo manages its own connection pool
    internally so we don't need to share across workers.
    """
    global _client, _coll
    if _coll is not None:
        return _coll

    with _coll_lock:
        if _coll is not None:
            return _coll
        url = os.environ.get("MONGO_URL", "").strip()
        if not url:
            raise RuntimeError("MONGO_URL not set: runs_db_mongo imported in error")

        client = MongoClient(
            url,
            w="majority",
            wtimeoutms=5000,
            retryWrites=True,
            connectTimeoutMS=5000,
            serverSelectionTimeoutMS=5000,
        )
        coll = client.get_default_database().runs
        _client = client
        _coll = coll
        _ensure_indexes(coll)
        _ensure_run_validator(coll)
    return coll


def _ensure_indexes(coll) -> None:
    """Create indexes if absent. Idempotent — pymongo's create_index is a
    no-op when an equivalent index already exists."""
    # Compound filter+sort indexes for the run browser: without them a
    # filtered list (character=DEFECT, newest first) either in-memory sorts
    # hundreds of thousands of index keys or walks the date index — measured
    # at 12.8s per cache miss on 1.4M docs (2026-08-27). With them a miss is
    # an index seek. Pre-build on the box before deploying (create_index
    # blocks the caller): see the PR body for the pre-build command.
    coll.create_index([("character", ASCENDING), ("submitted_at", DESCENDING)])
    coll.create_index([("ascension", ASCENDING), ("submitted_at", DESCENDING)])
    coll.create_index([("game_mode", ASCENDING), ("submitted_at", DESCENDING)])
    coll.create_index([("username", ASCENDING), ("submitted_at", DESCENDING)])
    # Case-insensitive username matching (stats/list/leaderboard filter on
    # username_lower). The compound prefix serves the stats equality match; the
    # full compound serves list filter + submitted_at sort without an in-memory
    # sort. The plain `username` index above stays for the display-name reads
    # that don't normalize (claim, username-for-hash).
    coll.create_index([("username_lower", ASCENDING), ("submitted_at", DESCENDING)])
    coll.create_index([("submitted_at", DESCENDING)])
    # Ascending (submitted_at, _id) backs the keyset-paginated run export
    # (GET /api/exports/runs ordered by (submitted_at, _id)). The {submitted_at: -1}
    # index above is descending and lacks the _id tiebreaker, so it can't serve
    # the ordered scan the cursor walks.
    coll.create_index([("submitted_at", ASCENDING), ("_id", ASCENDING)])
    coll.create_index(
        [("has_replay", ASCENDING), ("submitted_at", DESCENDING)],
        partialFilterExpression={"has_replay": True},
    )
    coll.create_index(
        [("character", ASCENDING), ("win", ASCENDING), ("ascension", ASCENDING)]
    )
    coll.create_index([("deck.id", ASCENDING), ("submitted_at", DESCENDING)])
    coll.create_index([("relics.id", ASCENDING), ("submitted_at", DESCENDING)])
    coll.create_index([("bought", ASCENDING), ("submitted_at", DESCENDING)])
    coll.create_index([("killed_by", ASCENDING)])
    # Admin hide/delete/search look runs up by hash. _id IS the hash for
    # single-player runs; multiplayer runs carry a shared run_hash field. Index
    # it (sparse — only MP docs have the field) so the admin lookup
    # $or: [{_id}, {run_hash}] is an index union instead of a full scan of the
    # ~740k-doc collection.
    coll.create_index([("run_hash", ASCENDING)], sparse=True)
    coll.create_index([("run_time", ASCENDING)])
    # Tiny partial index over just the hidden (cheated/moderated) docs so
    # _count_visible can subtract them index-only. A bare hidden: {$ne: True}
    # clause on the big win counts disqualifies the covering index and fetches
    # every candidate doc — the 60s counts that 504'd submit enrichment.
    coll.create_index(
        [("win", ASCENDING), ("run_time", ASCENDING)],
        name="hidden_win_runtime",
        partialFilterExpression={"hidden": True},
    )
    # The planner trials hidden_win_runtime against char_win_runtime and
    # picks the latter: cheated runs have absurd run_times, so they sit at
    # the front of every run_time index and win the 101-result race, then
    # the real count fetches ~300k docs to test hidden (33 s per rank lookup).
    # hidden_wins carries every field the rank and ladder counts filter on,
    # so a hinted count is index-only over the ~17k hidden docs. Its build
    # still scans the whole collection, so it runs off the startup path;
    # _count_visible counts unhinted until it exists.
    threading.Thread(
        target=_ensure_background_indexes,
        args=(coll,),
        daemon=True,
        name=BACKGROUND_INDEX_THREAD,
    ).start()
    coll.create_index([("ascension", DESCENDING), ("run_time", ASCENDING)])
    coll.create_index([("character", ASCENDING), ("run_time", ASCENDING)])
    # /api/runs/leaderboard real traffic: the frontend always sends
    # players=single and game_mode=standard, so the ladders need compounds
    # with those equality fields ahead of the sort key.
    coll.create_index(
        [
            ("win", ASCENDING),
            ("game_mode", ASCENDING),
            ("player_count", ASCENDING),
            ("run_time", ASCENDING),
        ]
    )
    coll.create_index(
        [
            ("win", ASCENDING),
            ("game_mode", ASCENDING),
            ("player_count", ASCENDING),
            ("ascension", DESCENDING),
            ("run_time", ASCENDING),
        ]
    )
    coll.create_index(
        [
            ("win", ASCENDING),
            ("game_mode", ASCENDING),
            ("character", ASCENDING),
            ("player_count", ASCENDING),
            ("run_time", ASCENDING),
        ]
    )
    coll.create_index(
        [
            ("win", ASCENDING),
            ("game_mode", ASCENDING),
            ("character", ASCENDING),
            ("player_count", ASCENDING),
            ("ascension", DESCENDING),
            ("run_time", ASCENDING),
        ]
    )
    coll.create_index([("user_id", ASCENDING), ("submitted_at", DESCENDING)])
    # Backfill query on sign-in matches runs by submitter steam_id / discord_id.
    coll.create_index([("discord_id", ASCENDING)])
    # Seed leaderboards (the mod's in-game seed rank + post-run card).
    coll.create_index(
        [("seed", ASCENDING), ("win", ASCENDING), ("run_time", ASCENDING)]
    )
    coll.create_index(
        [
            ("game_mode", ASCENDING),
            ("win", ASCENDING),
            ("submitted_at", DESCENDING),
            ("run_time", ASCENDING),
        ]
    )
    # Leaderboard sort indexes. The existing (character, win, ascension) helps
    # filter + sort for the highest_ascension category, but the *fastest*
    # category sorts by run_time, so without these the query materialized
    # every win for a character and sorted in memory -- 10+ seconds in prod.
    coll.create_index(
        [("character", ASCENDING), ("win", ASCENDING), ("run_time", ASCENDING)],
        name="char_win_runtime",
    )
    coll.create_index(
        [
            ("character", ASCENDING),
            ("win", ASCENDING),
            ("ascension", DESCENDING),
            ("run_time", ASCENDING),
        ],
        name="char_win_asc_runtime",
    )
    coll.create_index(
        [("win", ASCENDING), ("run_time", ASCENDING)],
        name="win_runtime",
    )
    coll.create_index(
        [("game_mode", ASCENDING), ("win", ASCENDING), ("run_time", ASCENDING)],
        name="mode_win_runtime",
    )
    # Stats ?players= filters match on player_count (equality or range)
    # without character/win, and nothing above leads with it — those
    # combos were collection scans. Ascension rides along for the
    # always-present official A0-A10 range in _build_match.
    coll.create_index([("player_count", ASCENDING), ("ascension", ASCENDING)])


def _ensure_run_validator(coll) -> None:
    """Require every run doc to carry a BSON-date ``submitted_at``. Idempotent;
    applied on first collection access alongside the indexes, so a deploy turns
    it on with no manual step.

    Why: the keyset run export (GET /api/exports/runs) orders by
    ``(submitted_at, _id)``, and a forward pager only reliably sees new runs
    because every new run sorts at the *end* — i.e. is stamped with a real
    ``submitted_at`` (submit_run always sets ``now()``). A run inserted *without*
    one would sort into the leading null block and be silently dropped from the
    export for any pager that had already advanced past it. This makes that
    invariant enforced rather than assumed: a future code path that tried to
    insert a run with a missing / null / non-date ``submitted_at`` fails loudly
    here instead of quietly corrupting the export.

    ``validationLevel="moderate"`` so the rule gates all new inserts but spares
    *updates* to any pre-existing legacy doc whose ``submitted_at`` is null /
    missing (the duplicate-key linking ``$set``, backfill_user_runs, claim_runs
    keep working). Best-effort: if collMod can't run (permissions, or a
    deliberate bulk-import window) it logs and continues — the export stays
    correct as long as the submit path keeps stamping ``submitted_at``, which it
    does; this is defense in depth, not a load-bearing dependency.

    NB for a bulk re-import of untimestamped legacy runs: ``moderate`` still
    validates *inserts*, so such an import would now be rejected. Stamp
    ``submitted_at`` in the import, or temporarily set ``validationAction``
    to ``"warn"`` for that window.
    """
    validator = {
        "$jsonSchema": {
            "required": ["submitted_at"],
            "properties": {
                "submitted_at": {
                    "bsonType": "date",
                    "description": (
                        "must be a BSON date; keyset export ordering depends on it"
                    ),
                }
            },
        }
    }
    message = (
        "could not apply the runs submitted_at validator; inserts are NOT "
        "being schema-checked. New-run ordering relies on the submit path "
        "alone until collMod succeeds on a later startup"
    )
    try:
        options = coll.options()
    except Exception:
        options = {}
    if (
        options.get("validator") == validator
        and options.get("validationLevel") == "moderate"
        and options.get("validationAction", "error") == "error"
    ):
        return
    try:
        coll.database.command(
            "collMod",
            coll.name,
            validator=validator,
            validationLevel="moderate",
            validationAction="error",
        )
    except PyMongoError:
        logger.warning(message, exc_info=True)
    except Exception:
        logger.exception(message)


# ── helpers (mirrors of the sqlite module) ──────────────────────────────
def clean_id(raw_id: str) -> str:
    """Strip CARD./RELIC./MONSTER./etc. prefixes (matches runs_db.clean_id)."""
    for prefix in (
        "CARD.",
        "RELIC.",
        "ENCHANTMENT.",
        "MONSTER.",
        "ENCOUNTER.",
        "CHARACTER.",
        "ACT.",
        "POTION.",
    ):
        if raw_id.startswith(prefix):
            return raw_id[len(prefix) :]
    return raw_id


# DPS / damage tracking from the mod's live uploads (`_spirecodex_damage`).
_DMG_INT_FIELDS = ("damage_dealt", "damage_taken", "biggest_hit", "combats", "turns")
_DMG_MAX = 100_000_000  # clamp: anything past this is bogus, not a real run
_DMG_BY_CARD_CAP = 100


def clean_damage(raw) -> dict | None:
    """Validate the optional `_spirecodex_damage` blob a live mod upload injects.
    Returns a normalized sub-doc, or None on any problem — damage is bonus data,
    so a bad payload must never reject the run (see the backend DPS handoff doc).

    Numbers are unblocked HP damage. by_card is capped to the top 100 by amount,
    ids run through clean_id, and "other" (non-card sources) is kept as-is."""
    if not isinstance(raw, dict):
        return None
    try:
        out: dict = {}
        for f in _DMG_INT_FIELDS:
            v = raw.get(f)
            n = (
                0
                if (isinstance(v, bool) or not isinstance(v, (int, float)))
                else int(v)
            )
            out[f] = max(0, min(n, _DMG_MAX))

        by_card: dict[str, int] = {}
        raw_by_card = raw.get("by_card")
        if isinstance(raw_by_card, dict):
            cleaned: list[tuple[str, int]] = []
            for k, v in raw_by_card.items():
                if not isinstance(k, str) or not k:
                    continue
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    continue
                amt = max(0, min(int(v), _DMG_MAX))
                if amt > 0:
                    cleaned.append((clean_id(k), amt))
            cleaned.sort(key=lambda x: x[1], reverse=True)
            for k, amt in cleaned[:_DMG_BY_CARD_CAP]:
                by_card[k] = by_card.get(k, 0) + amt
        out["by_card"] = by_card
        return out
    except Exception:
        return None


def init_db():
    """No-op for Mongo (indexes created lazily on first access). Kept for
    import-parity with runs_db.init_db()."""
    _get_collection()


# ── public surface ──────────────────────────────────────────────────────
_STEAMID64_LEN = 17


def _steamid64(value) -> str | None:
    sid = str(value or "")
    return sid if len(sid) == _STEAMID64_LEN and sid.isdigit() else None


def uploader_player_index(players: list, steam_id: str | None) -> int | None:
    """Which slot of a submitted run is the uploader's: the player whose
    SteamID64 (players[i].id in the run file) matches. Slot 0 for solo runs
    and files without player ids. None when a multiplayer file carries ids
    and the uploader is unknown or matches none of them: crediting the
    host's slot to whoever holds the file is the bug."""
    if steam_id:
        for idx, player in enumerate(players):
            if str((player or {}).get("id") or "") == steam_id:
                return idx
    has_ids = any(_steamid64((p or {}).get("id")) for p in players)
    if len(players) > 1 and has_ids:
        return None
    return 0


_HINT_UNSET = {
    "steam_id_hint": "",
    "attribution_unverified": "",
    "username_hint": "",
}


def forget_shared_run(*hashes: str) -> None:
    """Drop the cached /api/runs/shared payload for runs whose owner just
    changed; the blob is immutable but the merged username is not."""
    from . import cache as app_cache

    for h in hashes:
        if h:
            try:
                app_cache.delete(f"run:{h}")
            except Exception:
                pass


def _hint_ok(steam_id: str) -> dict:
    return {"steam_id_hint": {"$in": [None, steam_id]}}


def claimable_by(steam_id: str | None) -> dict:
    """Filter for rows an account may take over: unowned, tagged or hinted
    to nobody or to this SteamID64, and never an unverified row unless the
    hint names this account (a planted row must be re-uploaded signed in,
    which replaces its content, not claimed by hash)."""
    sid = steam_id or None
    return {
        "user_id": None,
        "steam_id": {"$in": [None, sid]},
        "steam_id_hint": {"$in": [None, sid]},
        "$or": [
            {"attribution_unverified": {"$ne": True}},
            *([{"steam_id_hint": sid}] if sid else []),
        ],
    }


def is_claimable(doc: dict, steam_id: str | None) -> bool:
    sid = steam_id or None
    if doc.get("user_id") or doc.get("steam_id") not in (None, sid):
        return False
    hint = doc.get("steam_id_hint")
    if hint not in (None, sid):
        return False
    if doc.get("attribution_unverified") and not (sid and hint == sid):
        return False
    return True


def attribute_run_to(run_hash: str, user: dict, coll=None) -> bool:
    """Give an unowned run to the signed-in account whose SteamID64 matches
    the hint a bare upload left on it. Returns True when the row changed."""
    sid = str(user.get("steam_id") or "")
    if not run_hash or not sid or not user.get("_id"):
        return False
    from bson import ObjectId

    owner_set: dict = {"user_id": ObjectId(user["_id"]), "steam_id": sid}
    username = user.get("username")
    if username:
        owner_set["username"] = username
        owner_set["username_lower"] = str(username).lower()
    coll = coll if coll is not None else _get_collection()
    coll.update_one(
        {"_id": run_hash, "user_id": None, "steam_id": None, "steam_id_hint": sid},
        {"$set": owner_set, "$unset": _HINT_UNSET},
    )
    after = coll.find_one({"_id": run_hash}, {"user_id": 1}) or {}
    owned = str(after.get("user_id") or "") == str(owner_set["user_id"])
    if owned:
        forget_shared_run(run_hash)
        player_stats_cache.forget(user_id=user["_id"], steam_id=sid)
    return owned


def _teammate_identity(player: dict) -> tuple[str | None, str | None, str | None]:
    """(username, steam_id, user_id) for a co-op slot the uploader doesn't
    own. Tagged with that player's own SteamID64 and linked to their account
    when one exists, so the run lands on their profile instead of the
    uploader's; unlinked slots get claimed by backfill_user_runs on sign-in."""
    own_sid = _steamid64(player.get("id"))
    if not own_sid:
        return (None, None, None)
    try:
        from .users_db import get_user_by_steam_id

        owner = get_user_by_steam_id(own_sid)
    except Exception:
        owner = None
    if owner:
        return (owner.get("username"), own_sid, owner["_id"])
    return (None, own_sid, None)


@_instrument("submit_run")
def submit_run(
    data: dict,
    username: str | None = None,
    steam_id: str | None = None,
    discord_id: str | None = None,
    steam_id_hint: str | None = None,
    verified: bool = True,
) -> dict:
    """Parse a run and store one document per player. Returns the uploader's
    slot's status dict (plus ``player_idx``), matching the SQLite
    implementation. In co-op only the uploader's slot carries their
    identity; teammates' slots are tagged with their own SteamID64s.

    When ``steam_id`` / ``discord_id`` is provided (the overlay / Compendium
    pass the signed-in player's SteamID64), the run is tagged with it and,
    if an account already exists for that identity, linked to it immediately
    by setting ``user_id`` + ``username`` so it shows up on the owner's
    profile without a manual claim. Runs submitted before the account
    existed are linked retroactively by ``backfill_user_runs`` on sign-in."""
    # Resolve the owning account once (not per player) so a backlog upload
    # of N runs does a single user lookup rather than N. Steam is checked
    # first since that's what the game clients send; discord_id is here for
    # parity so any client that knows it links the same way.
    from .runs_db import INT_OVERFLOW_ERROR, has_oversized_int

    if has_oversized_int(data):
        return {"error": INT_OVERFLOW_ERROR, "int_overflow": True}
    linked_user_id = None
    linked_username = None
    owner = None
    if not verified:
        steam_id_hint = steam_id_hint or steam_id
        steam_id = None
        discord_id = None
    if steam_id or discord_id:
        try:
            from .users_db import get_user_by_steam_id, get_user_by_discord_id

            owner = None
            if steam_id:
                owner = get_user_by_steam_id(steam_id)
            if owner is None and discord_id:
                owner = get_user_by_discord_id(discord_id)
            if owner:
                linked_user_id = owner["_id"]
                linked_username = owner.get("username")
        except Exception:
            # Linking is best-effort; a lookup failure must not drop the run.
            pass
    if verified and linked_user_id is None and username:
        # Username-only uploads (Compendium ?username=, mismatched Steam ids)
        # used to stay invisible on the profile until the next sign-in
        # backfill hoovered them (Dobo, 2026-08-30: 304 runs, 0 linked).
        # The sign-in backfill already links by username, so linking the
        # same way at submit changes when, not whether.
        try:
            from .users_db import get_user_by_username

            owner = get_user_by_username(username)
            if owner:
                linked_user_id = owner["_id"]
                linked_username = owner.get("username")
        except Exception:
            pass

    if not steam_id and linked_user_id is not None:
        steam_id = _steamid64((owner or {}).get("steam_id"))

    missing: list[str] = []
    if not data.get("players"):
        missing.append("players")
    if not data.get("map_point_history"):
        missing.append("map_point_history")
    if not isinstance(data.get("acts"), list):
        missing.append("acts")
    if missing:
        return {
            "error": f"Invalid run data — missing or empty fields: {', '.join(missing)}"
        }

    was_abandoned = bool(data.get("was_abandoned", False))
    total_floors = sum(len(act) for act in data.get("map_point_history", []))
    killed_by_raw = data.get("killed_by_encounter", "")
    killed_by = (
        clean_id(killed_by_raw)
        if killed_by_raw and killed_by_raw != "NONE.NONE"
        else None
    )
    players = data["players"]
    player_count = len(players)
    uploader_idx = uploader_player_index(players, steam_id or steam_id_hint)

    results = []
    owners: list[tuple[str | None, str | None]] = []
    for player_idx, player in enumerate(players):
        p_hint = None
        if player_idx == uploader_idx:
            p_username = linked_username or username
            p_steam_id, p_discord_id, p_user_id = steam_id, discord_id, linked_user_id
            p_hint = steam_id_hint if not steam_id else None
        else:
            p_username, p_steam_id, p_user_id, p_discord_id = None, None, None, None
            p_hint = _steamid64(player.get("id"))
        owners.append((p_user_id, p_username))
        result = _submit_player_run(
            data,
            player,
            player_idx,
            was_abandoned,
            total_floors,
            killed_by,
            player_count,
            p_username,
            p_steam_id,
            p_discord_id,
            p_user_id,
            is_uploader=player_idx == uploader_idx,
            steam_id_hint=p_hint,
            verified=verified,
        )
        results.append(result)

    # Save the full submitted JSON for the share-run page (matches the
    # SQLite implementation — frontend `/runs/<hash>` reads these files).
    runs_dir = _data_dir / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    for result in results:
        if result.get("success") or result.get("duplicate"):
            run_hash = result.get("run_hash", "")
            if run_hash:
                run_file = runs_dir / f"{run_hash}.json"
                fresh = bool(result.get("success") or result.get("reconciled"))
                if fresh and (result.get("reconciled") or not run_file.exists()):
                    try:
                        from .runs_db import write_run_file_atomic

                        write_run_file_atomic(run_file, data)
                    except Exception as e:
                        print(f"Warning: failed to save run {run_hash}: {e}")
                # Outside the exists-gate on purpose: blob write failures are
                # swallowed, so gating on the file would make one transient
                # Mongo hiccup permanent (resubmission would skip the repair).
                save_run_blob(
                    run_hash,
                    data,
                    replace=fresh,
                    seed_path=None if fresh else run_file,
                )

    player_stats_cache.forget(user_id=linked_user_id, steam_id=steam_id)

    for result, (owner_id, owner_name) in zip(results, owners):
        if owner_id is not None and result.get("success"):
            try:
                from .user_insights import (
                    invalidate_user_insights,
                    note_profile_activity,
                )

                invalidate_user_insights(str(owner_id))
                note_profile_activity(str(owner_id), owner_name)
            except Exception:
                pass

    primary = uploader_idx if uploader_idx is not None else 0
    out = dict(results[primary])
    out["player_idx"] = primary
    return out


def _owner_kept_replay(run_hash: str, steam_id, user_id) -> bool:
    if not (steam_id or user_id):
        return False
    try:
        from .replays_db import kept_replay_for

        return kept_replay_for(run_hash, steam_id, user_id)
    except Exception:
        return False


def _kept_competitive(run_hash: str) -> dict:
    try:
        from .replays_db import competitive_fields_for

        return competitive_fields_for(run_hash)
    except Exception:
        return {}


def _blob_collection():
    return _get_collection().database["run_blobs"]


def save_run_blob(
    run_hash: str, data: dict, replace: bool = True, seed_path=None
) -> None:
    """Store the submitted JSON. A duplicate submission (replace=False) never
    overwrites: an existing blob wins, then the run file already on disk,
    then the submitted JSON, which is stored flagged untrusted. The blob is
    the ownership evidence for each co-op slot and player ids aren't part
    of the hash, so an edited re-upload must not become evidence."""
    now = datetime.now(timezone.utc)
    try:
        coll = _blob_collection()
        if replace:
            coll.replace_one(
                {"_id": run_hash},
                {"_id": run_hash, "blob": data, "updated_at": now},
                upsert=True,
            )
            return
        if coll.count_documents({"_id": run_hash}, limit=1):
            return
        fields: dict = {"blob": data, "updated_at": now, "untrusted": True}
        if seed_path is not None and seed_path.exists():
            try:
                fields = {
                    "blob": json.loads(seed_path.read_text(encoding="utf-8")),
                    "updated_at": now,
                }
            except Exception:
                pass
        coll.update_one({"_id": run_hash}, {"$setOnInsert": fields}, upsert=True)
    except Exception as e:
        logger.warning("failed to save run blob %s: %s", run_hash, e)


def get_run_blob(run_hash: str) -> dict | None:
    try:
        doc = _blob_collection().find_one({"_id": run_hash})
    except Exception:
        return None
    return (doc or {}).get("blob")


def get_run_blobs(
    hashes: list[str], errors: list[Exception] | None = None
) -> dict[str, dict]:
    """Blobs by run hash. A failed batch read is logged and, when `errors`
    is given, appended there so callers can tell an outage from an empty
    result."""
    out: dict[str, dict] = {}
    for i in range(0, len(hashes), 300):
        batch = hashes[i : i + 300]
        try:
            for doc in _blob_collection().find({"_id": {"$in": batch}}):
                if doc.get("blob") is not None:
                    out[doc["_id"]] = doc["blob"]
        except Exception as e:
            # Callers fall back to per-file reads for whatever we don't
            # return, so this degrades quietly — log how much was left.
            logger.warning(
                "run blob batch fetch failed, %d of %d ids left to file fallback: %s",
                len(hashes) - i,
                len(hashes),
                e,
            )
            if errors is not None:
                errors.append(e)
            break
    return out


def run_histories(hashes: list[str]) -> dict[str, list]:
    """Each run's per-room history from its stored blob, or its run file when
    the blob is missing. Runs with neither are left out."""
    out: dict[str, list] = {}
    for i in range(0, len(hashes), 300):
        batch = hashes[i : i + 300]
        for doc in _blob_collection().find(
            {"_id": {"$in": batch}}, {"blob.map_point_history": 1}
        ):
            out[doc["_id"]] = (doc.get("blob") or {}).get("map_point_history") or []
    for run_hash in hashes:
        if run_hash in out:
            continue
        try:
            path = _data_dir / "runs" / f"{run_hash}.json"
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        out[run_hash] = data.get("map_point_history") or []
    return out


def backfill_run_blobs(batch: int = 500) -> dict:
    """Copy data/runs/*.json into run_blobs for every hash missing a blob.

    Idempotent and resumable: each batch is existence-checked with one $in
    query, and present blobs are skipped without reading their files. Also
    invoked automatically by the stats refresher (rebuilder) on its first
    leader cycle, so gaps — pre-collection history, blob writes that failed
    at submit time — heal without a manual run.
    """
    runs_dir = _data_dir / "runs"
    # Stems as plain strings, not Path objects: at ~850k files the Path list
    # alone costs 100MB+.
    try:
        stems = sorted(n[:-5] for n in os.listdir(runs_dir) if n.endswith(".json"))
    except OSError:
        stems = []
    coll = _blob_collection()
    # Cheap gap check before walking 850k stems: orphaned blobs from deleted
    # runs can push the blob count above the file count; that's fine, it
    # still means no gap.
    blob_count = coll.estimated_document_count()
    if blob_count >= len(stems):
        logger.info(
            "run blob backfill: skipped, %d blobs >= %d files",
            blob_count,
            len(stems),
        )
        return {"files": len(stems), "inserted": 0, "skipped": len(stems), "failed": 0}
    logger.info(
        "run blob backfill: starting, %d files vs %d blobs", len(stems), blob_count
    )
    inserted = skipped = failed = 0
    started = time.time()
    for i in range(0, len(stems), batch):
        ids = stems[i : i + batch]
        existing = {d["_id"] for d in coll.find({"_id": {"$in": ids}}, {"_id": 1})}
        docs = []
        for stem in ids:
            if stem in existing:
                skipped += 1
                continue
            try:
                docs.append(
                    {
                        "_id": stem,
                        "blob": json.loads(
                            (runs_dir / f"{stem}.json").read_text(encoding="utf-8")
                        ),
                    }
                )
            except Exception as e:
                logger.warning("run blob backfill: unreadable %s.json: %s", stem, e)
                failed += 1
        if docs:
            try:
                coll.insert_many(docs, ordered=False)
                inserted += len(docs)
            except Exception:
                for d in docs:
                    try:
                        coll.replace_one({"_id": d["_id"]}, d, upsert=True)
                        inserted += 1
                    except Exception as e:
                        logger.warning("run blob backfill: failed %s: %s", d["_id"], e)
                        failed += 1
    logger.info(
        "run blob backfill: done, %d inserted, %d skipped, %d failed in %.0fs",
        inserted,
        skipped,
        failed,
        time.time() - started,
    )
    return {
        "files": len(stems),
        "inserted": inserted,
        "skipped": skipped,
        "failed": failed,
    }


def _shop_purchases(data: dict) -> list[str]:
    """Clean ids of everything bought at a shop in this run, all players.

    A shop floor's player_stats record every shelf item with was_picked
    (card_choices / potion_choices / relic_choices) plus the colorless
    shelf as a plain id list (bought_colorless). Collected run-level, not
    per player: the run browser filters runs, and per-player attribution
    isn't recoverable for the backfill's pre-existing docs anyway."""
    bought: set[str] = set()
    for act_floors in data.get("map_point_history", []) or []:
        for floor in act_floors or []:
            rooms = floor.get("rooms") or []
            if not any((r or {}).get("room_type") == "shop" for r in rooms):
                continue
            for ps in floor.get("player_stats", []) or []:
                for choice in ps.get("card_choices", []) or []:
                    if choice.get("was_picked"):
                        cid = clean_id((choice.get("card") or {}).get("id") or "")
                        if cid:
                            bought.add(cid)
                for pc in ps.get("potion_choices", []) or []:
                    if pc.get("was_picked"):
                        pid = clean_id(pc.get("choice") or "")
                        if pid:
                            bought.add(pid)
                for rc in ps.get("relic_choices", []) or []:
                    if rc.get("was_picked"):
                        rid = clean_id(rc.get("choice") or "")
                        if rid:
                            bought.add(rid)
                for cc in ps.get("bought_colorless", []) or []:
                    if isinstance(cc, str) and cc:
                        bought.add(clean_id(cc))
    return sorted(bought)


def _as_list(value) -> list:
    if isinstance(value, list):
        return value
    return [] if value is None else [value]


def history_digest(history) -> dict:
    """The three things the site reads out of a run's per-room history, so
    the run document can carry these instead of the history itself: boss
    model ids per act, every ancient relic offer, and every shop potion
    offer. Counts every seat's offers, like the aggregations it replaces."""
    boss_rooms: list[list] = []
    ancient_choices: list[dict] = []
    shop_potions: list[dict] = []
    for act in history if isinstance(history, list) else []:
        bosses: list = []
        for floor in act if isinstance(act, list) else []:
            if not isinstance(floor, dict):
                continue
            rooms = [r for r in _as_list(floor.get("rooms")) if isinstance(r, dict)]
            bosses.extend(
                r.get("model_id")
                for r in rooms
                if str(r.get("room_type") or "").lower() == "boss"
            )
            is_shop = any(r.get("room_type") == "shop" for r in rooms)
            for ps in _as_list(floor.get("player_stats")):
                if not isinstance(ps, dict):
                    continue
                for choice in _as_list(ps.get("ancient_choice")):
                    if isinstance(choice, dict):
                        ancient_choices.append(
                            {
                                "id": choice.get("TextKey"),
                                "picked": bool(choice.get("was_chosen")),
                            }
                        )
                if not is_shop:
                    continue
                for choice in _as_list(ps.get("potion_choices")):
                    if isinstance(choice, dict):
                        shop_potions.append(
                            {
                                "id": choice.get("choice"),
                                "picked": bool(choice.get("was_picked")),
                            }
                        )
        boss_rooms.append(bosses)
    return {
        "boss_rooms": boss_rooms,
        "ancient_choices": ancient_choices,
        "shop_potions": shop_potions,
    }


def _merge_offer_rows(*groups) -> list[dict]:
    merged: dict = {}
    for rows in groups:
        for r in rows:
            row = merged.setdefault(
                r["_id"], {"_id": r["_id"], "picked": 0, "offered": 0}
            )
            row["picked"] += r.get("picked", 0)
            row["offered"] += r.get("offered", 0)
    return list(merged.values())


def _digest_offer_pipeline(match: dict, field: str) -> list[dict]:
    return [
        {"$match": {**match, field: {"$exists": True}}},
        {"$unwind": f"${field}"},
        {
            "$group": {
                "_id": f"${field}.id",
                "picked": {"$sum": {"$cond": [f"${field}.picked", 1, 0]}},
                "offered": {"$sum": 1},
            }
        },
    ]


def _played_at_from_blob(data: dict) -> datetime:
    """When the run was actually played: the blob's epoch start_time. Bounded
    to [2020, now+1d] so a client with a broken clock can't pin itself to the
    top of a profile forever; out-of-range or missing falls back to upload
    time (the pre-played_at sort behavior)."""
    try:
        ts = int(data.get("start_time") or 0)
    except (TypeError, ValueError):
        ts = 0
    now = datetime.now(timezone.utc)
    if ts > 0:
        played = datetime.fromtimestamp(ts, timezone.utc)
        if (
            datetime(2020, 1, 1, tzinfo=timezone.utc)
            <= played
            <= now + timedelta(days=1)
        ):
            return played
    return now


def _submit_player_run(
    data: dict,
    player: dict,
    player_idx: int,
    was_abandoned: bool,
    total_floors: int,
    killed_by: str | None,
    player_count: int,
    username: str | None,
    steam_id: str | None = None,
    discord_id: str | None = None,
    linked_user_id: str | None = None,
    is_uploader: bool = True,
    steam_id_hint: str | None = None,
    verified: bool = True,
) -> dict:
    """One Mongo insert per player. The full nested structure goes into
    a single document — no joins required at query time. The mod's damage
    summary is the uploader's own, so only their slot carries it.

    A duplicate fills identity fields that are still null, and only on a
    slot whose steam_id and user_id are null or the caller's own: every
    run's JSON is public and player ids aren't in the hash, so re-posting
    an edited blob must not reassign or touch another player's slot."""
    from bson import ObjectId

    seed = data.get("seed", "")
    char_raw = player["character"]
    start = data.get("start_time", "")
    run_time = data.get("run_time", 0)
    deck_size = len(player.get("deck", []))
    key = f"{seed}:{char_raw}:{start}:{run_time}:{deck_size}:{player_idx}"
    run_hash = hashlib.sha256(key.encode()).hexdigest()[:16]

    character = clean_id(char_raw)

    # Build embedded arrays.
    deck = [
        {
            "id": clean_id(card["id"]),
            "upgraded": card.get("current_upgrade_level", 0),
            "enchantment": (
                clean_id(card["enchantment"]["id"]) if card.get("enchantment") else None
            ),
            "floor_added": card.get("floor_added_to_deck"),
        }
        for card in player.get("deck", [])
    ]
    relics = [
        {
            "id": clean_id(relic["id"]),
            "floor_added": relic.get("floor_added_to_deck"),
        }
        for relic in player.get("relics", [])
    ]

    # Walk map_point_history once to collect card-choice + potion events
    # for THIS player.
    card_choices: list[dict] = []
    potion_used_set: set[str] = set()
    potion_seen: dict[str, bool] = {}
    player_id = player.get("id", player_idx + 1)
    for act_floors in data.get("map_point_history", []):
        for floor_idx, floor in enumerate(act_floors):
            floor_num = floor_idx + 1
            for ps in floor.get("player_stats", []):
                if ps.get("player_id") and ps["player_id"] != player_id:
                    continue
                for choice in ps.get("card_choices", []):
                    card_choices.append(
                        {
                            "card_id": clean_id(choice["card"]["id"]),
                            "was_picked": bool(choice.get("was_picked", False)),
                            "floor": floor_num,
                        }
                    )
                for pc in ps.get("potion_choices", []):
                    pid = clean_id(pc.get("choice", ""))
                    if pid:
                        picked = bool(pc.get("was_picked", False))
                        potion_seen[pid] = potion_seen.get(pid, False) or picked
                for pu in ps.get("potion_used", []):
                    pid = clean_id(pu)
                    if pid:
                        potion_used_set.add(pid)

    potions = [
        {
            "id": pid,
            "was_picked": bool(was_picked),
            "was_used": pid in potion_used_set,
        }
        for pid, was_picked in potion_seen.items()
    ]

    doc = {
        "_id": run_hash,
        "seed": seed,
        "character": character,
        "win": bool(data.get("win", False)),
        "was_abandoned": was_abandoned,
        "ascension": data.get("ascension", 0),
        "game_mode": data.get("game_mode", "standard"),
        "is_custom": is_custom_run(data),
        "player_count": player_count,
        "run_time": data.get("run_time", 0),
        "floors_reached": total_floors,
        "acts_completed": len(data.get("acts", [])),
        "killed_by": killed_by,
        "deck_size": len(deck),
        "relic_count": len(relics),
        "username": username if verified else None,
        # Normalized for case-insensitive matching (stats/list/leaderboard all
        # filter on this; display `username` keeps its original case). Mirrors
        # the users collection's username_lower convention.
        "username_lower": username.lower() if (username and verified) else None,
        **({"username_hint": username} if (username and not verified) else {}),
        # Submitter identity (when the client sends it). Lets a run be linked
        # to its owner's account on sign-in even if it was submitted
        # anonymously. user_id is set here when an account already exists for
        # that identity; otherwise backfill_user_runs fills it in.
        "steam_id": steam_id,
        "discord_id": discord_id,
        "user_id": ObjectId(linked_user_id) if linked_user_id else None,
        **({"steam_id_hint": steam_id_hint} if steam_id_hint else {}),
        **({"attribution_unverified": True} if not verified else {}),
        "build_id": data.get("build_id"),
        "submitted_at": datetime.now(timezone.utc),
        "played_at": _played_at_from_blob(data),
        "deck": deck,
        "relics": relics,
        "potions": potions,
        "card_choices": card_choices,
        # Small indexed list backing the run browser's shop: filter (see
        # _shop_purchases for why it's run-level).
        "bought": _shop_purchases(data),
        **history_digest(data.get("map_point_history")),
    }

    if is_uploader:
        dmg = clean_damage(data.get("_spirecodex_damage"))
        if dmg:
            doc["damage"] = dmg

    from .cheat_detect import detect_cheats

    cheat_reasons = detect_cheats({**data, "floors_reached": total_floors})
    if cheat_reasons:
        doc["hidden"] = True
        doc["hidden_reason"] = "auto:" + ",".join(cheat_reasons[:4])
        logger.info("auto-hid cheated run %s: %s", run_hash, doc["hidden_reason"])

    coll = _get_collection()
    tombstone_reason = moderation_tombstone(run_hash)
    if tombstone_reason:
        doc["hidden"] = True
        doc["hidden_reason"] = tombstone_reason
        logger.info("re-upload of moderated run %s stays hidden", run_hash)
    if verified and _owner_kept_replay(run_hash, steam_id, linked_user_id):
        doc["has_replay"] = True
        doc.update(_kept_competitive(run_hash))
    try:
        coll.insert_one(doc)
        if not doc.get("hidden"):
            bump_stats_counters(doc)
    except DuplicateKeyError:
        steam_ok: dict = (
            {
                "$or": [{"steam_id": None}, {"steam_id": steam_id}],
                "steam_id_hint": {"$in": [None, steam_id]},
            }
            if steam_id
            else {"steam_id": None}
        )
        user_ok: dict = {
            "user_id": (
                {"$in": [None, ObjectId(linked_user_id)]} if linked_user_id else None
            )
        }
        own_slot = {**steam_ok, **user_ok}
        if not verified:
            return {
                "error": "This run has already been submitted",
                "duplicate": True,
                "run_hash": run_hash,
            }
        if is_uploader and linked_user_id and steam_id:
            planted = coll.find_one(
                {"_id": run_hash},
                {
                    "attribution_unverified": 1,
                    "steam_id_hint": 1,
                    "user_id": 1,
                    "steam_id": 1,
                },
            )
            if (
                planted
                and planted.get("attribution_unverified")
                and is_claimable(planted, steam_id)
            ):
                coll.replace_one(
                    {"_id": run_hash, "attribution_unverified": True, "user_id": None},
                    doc,
                )
                forget_shared_run(run_hash)
                return {
                    "error": "This run has already been submitted",
                    "duplicate": True,
                    "reconciled": True,
                    "run_hash": run_hash,
                }
        if is_uploader:
            _undelete_on_reupload(coll, run_hash, own_slot)
        if steam_id:
            coll.update_one(
                {"_id": run_hash, "steam_id": None, **user_ok, **_hint_ok(steam_id)},
                {"$set": {"steam_id": steam_id}, "$unset": _HINT_UNSET},
            )
        if discord_id:
            coll.update_one(
                {"_id": run_hash, "discord_id": None, **own_slot},
                {"$set": {"discord_id": discord_id}},
            )
        if linked_user_id:
            owner_set: dict = {"user_id": ObjectId(linked_user_id)}
            if username:
                owner_set["username"] = username
                owner_set["username_lower"] = username.lower()
            coll.update_one(
                {"_id": run_hash, "user_id": None, **steam_ok},
                {"$set": owner_set, "$unset": _HINT_UNSET},
            )
            forget_shared_run(run_hash)
        if is_uploader and doc.get("damage"):
            coll.update_one(
                {"_id": run_hash, "damage": {"$exists": False}, **own_slot},
                {"$set": {"damage": doc["damage"]}},
            )
        return {
            "error": "This run has already been submitted",
            "duplicate": True,
            "run_hash": run_hash,
        }

    return {"success": True, "run_id": run_hash, "run_hash": run_hash}


@_instrument("backfill_user_runs")
def backfill_user_runs(
    user_id: str,
    steam_id: str | None = None,
    discord_id: str | None = None,
    username: str | None = None,
) -> int:
    """Link previously-anonymous runs to an account on sign-in.

    Sets ``user_id`` (and ``username`` when the account has one) on every
    run tagged with this account's ``steam_id`` or ``discord_id`` that isn't
    already owned. Passing both matters because an account can link Steam +
    Discord — signing in either way links runs tagged with the other ID.
    Also claims runs tagged with only this account's ``username``: the
    Compendium watcher uploads with ``?username=`` and no other identity, so
    those runs used to be permanently invisible on the profile (the profile
    matches user_id, the public browse matches username). ``username_lower``
    is unique across accounts and the ``user_id: None`` guard keeps runs
    another account already owns untouched.
    Returns the number of runs linked. Idempotent — only touches runs whose
    ``user_id`` is still null, so re-running on every sign-in is cheap."""
    if not user_id:
        return 0

    identity_conds: list[dict] = []
    if steam_id:
        identity_conds.append({"steam_id": steam_id})
    if discord_id:
        identity_conds.append({"discord_id": discord_id})
    if username:
        identity_conds.append({"username_lower": username.lower()})
    if not identity_conds:
        return 0

    from bson import ObjectId

    coll = _get_collection()
    update: dict = {"user_id": ObjectId(user_id)}
    if username:
        update["username"] = username
        update["username_lower"] = username.lower()

    result = coll.update_many(
        {
            "user_id": None,
            "attribution_unverified": {"$ne": True},
            "$or": identity_conds,
        },
        {"$set": update},
    )
    if result.modified_count:
        player_stats_cache.forget(user_id=user_id, steam_id=steam_id)
        try:
            from .user_insights import invalidate_user_insights, note_profile_activity

            invalidate_user_insights(user_id)
            note_profile_activity(user_id, username)
        except Exception:
            pass
    return result.modified_count


def backfill_played_at() -> int:
    """Backfill: stamp played_at on existing docs from the stored blob's
    start_time (raw.start_time, epoch seconds). Same bounds as ingest —
    [2020, now+1d] — with submitted_at as the fallback, so every doc ends up
    sortable. Server-side pipeline update, idempotent (only touches docs
    without the field). Returns the number of docs stamped."""
    coll = _get_collection()
    now_epoch = int(datetime.now(timezone.utc).timestamp()) + 86400
    result = coll.update_many(
        {"played_at": {"$exists": False}},
        [
            {
                "$set": {
                    "played_at": {
                        "$switch": {
                            "branches": [
                                {
                                    "case": {
                                        "$and": [
                                            {"$isNumber": "$raw.start_time"},
                                            {"$gte": ["$raw.start_time", 1577836800]},
                                            {"$lte": ["$raw.start_time", now_epoch]},
                                        ]
                                    },
                                    "then": {
                                        "$toDate": {
                                            "$multiply": ["$raw.start_time", 1000]
                                        }
                                    },
                                }
                            ],
                            "default": "$submitted_at",
                        }
                    }
                }
            }
        ],
    )
    return result.modified_count


def backfill_is_custom(batch: int = 500) -> int:
    """Backfill: stamp is_custom on stored custom runs, the way ingest now
    does. The v0.113.0+ saves keep their real game_mode and say
    is_custom_game; run docs don't carry the save, so the flag is read from
    run_blobs (keyed by the same hash as the run doc) in _id order, a batch
    at a time. The older runs stored as game_mode "custom" are stamped with
    one indexed update. Only custom runs are touched; a missing is_custom
    reads as not custom. Idempotent. Returns the number of docs stamped."""
    coll = _get_collection()
    stamped = coll.update_many(
        {"game_mode": "custom", "is_custom": {"$ne": True}},
        {"$set": {"is_custom": True}},
    ).modified_count

    blobs = _blob_collection()
    last = None
    scanned = 0
    started = time.time()
    while True:
        flt = {"_id": {"$gt": last}} if last is not None else {}
        docs = list(
            blobs.find(flt, {"_id": 1, "blob.is_custom_game": 1})
            .sort("_id", ASCENDING)
            .limit(batch)
        )
        if not docs:
            break
        last = docs[-1]["_id"]
        scanned += len(docs)
        hashes = [
            d["_id"]
            for d in docs
            if (d.get("blob") or {}).get("is_custom_game") is True
        ]
        if hashes:
            stamped += coll.update_many(
                {"_id": {"$in": hashes}, "is_custom": {"$ne": True}},
                {"$set": {"is_custom": True}},
            ).modified_count
        if scanned % (batch * 100) == 0:
            logger.info(
                "is_custom backfill: %d blobs scanned, %d stamped, %.0fs",
                scanned,
                stamped,
                time.time() - started,
            )
    logger.info(
        "is_custom backfill: done, %d blobs scanned, %d stamped", scanned, stamped
    )
    return stamped


def backfill_username_lower() -> int:
    """One-time backfill: set username_lower = lower(username) on existing docs
    that predate the field. Idempotent via the username_lower $exists guard, so
    re-runs are bounded no-ops. Returns the number of docs updated. Best effort
    (failures swallowed): the write sites keep new docs current regardless."""
    try:
        coll = _get_collection()
        result = coll.update_many(
            {"username": {"$nin": [None, ""]}, "username_lower": {"$exists": False}},
            [{"$set": {"username_lower": {"$toLower": "$username"}}}],
        )
        return result.modified_count
    except Exception:
        return 0


def backfill_bought() -> int:
    """One-time backfill: materialize `bought` (clean ids of shop purchases,
    run-level — see _shop_purchases) on docs that predate the field, so the
    run browser's shop: filter matches old runs too. Runs server-side as one
    aggregation-pipeline update walking each doc's map_point_history — no
    round-trips. Idempotent via the $exists guard; best effort like
    backfill_username_lower."""

    # Picked shelf ids from one player_stats entry ($$this in the reduce
    # below): the choice rows with was_picked, mapped to their id field.
    def _picked(choices_path: str, id_expr: str) -> dict:
        return {
            "$map": {
                "input": {
                    "$filter": {
                        "input": {"$ifNull": [choices_path, []]},
                        "as": "ch",
                        "cond": {"$eq": ["$$ch.was_picked", True]},
                    }
                },
                "as": "ch",
                "in": id_expr,
            }
        }

    # One floor's purchases: nothing unless the floor has a shop room, else
    # every picked shelf id (card/potion/relic) plus the colorless buys,
    # across all players. Bound to $$floor via $let since $reduce can't name
    # its variable.
    per_floor = {
        "$cond": [
            {
                "$gt": [
                    {
                        "$size": {
                            "$filter": {
                                "input": {"$ifNull": ["$$floor.rooms", []]},
                                "as": "r",
                                "cond": {"$eq": ["$$r.room_type", "shop"]},
                            }
                        }
                    },
                    0,
                ]
            },
            {
                "$reduce": {
                    "input": {"$ifNull": ["$$floor.player_stats", []]},
                    "initialValue": [],
                    "in": {
                        "$concatArrays": [
                            "$$value",
                            _picked("$$this.card_choices", "$$ch.card.id"),
                            _picked("$$this.potion_choices", "$$ch.choice"),
                            _picked("$$this.relic_choices", "$$ch.choice"),
                            {"$ifNull": ["$$this.bought_colorless", []]},
                        ]
                    },
                }
            },
            [],
        ]
    }

    # acts -> floors -> per-floor purchases, concatenated.
    raw_ids = {
        "$reduce": {
            "input": {"$ifNull": ["$map_point_history", []]},
            "initialValue": [],
            "in": {
                "$concatArrays": [
                    "$$value",
                    {
                        "$reduce": {
                            "input": {"$ifNull": ["$$this", []]},
                            "initialValue": [],
                            "in": {
                                "$concatArrays": [
                                    "$$value",
                                    {
                                        "$let": {
                                            "vars": {"floor": "$$this"},
                                            "in": per_floor,
                                        }
                                    },
                                ]
                            },
                        }
                    },
                ]
            },
        }
    }

    # Strip the CARD./POTION./RELIC. namespace (mirrors clean_id) and drop
    # anything that wasn't a string (a malformed entry must not abort the
    # whole update); $setUnion dedupes.
    cleaned = {
        "$map": {
            "input": raw_ids,
            "as": "id",
            "in": {
                "$cond": [
                    {"$eq": [{"$type": "$$id"}, "string"]},
                    {"$arrayElemAt": [{"$split": ["$$id", "."]}, -1]},
                    None,
                ]
            },
        }
    }
    bought_expr = {"$setDifference": [{"$setUnion": [cleaned]}, [None]]}

    try:
        coll = _get_collection()
        result = coll.update_many(
            {"bought": {"$exists": False}},
            [{"$set": {"bought": bought_expr}}],
        )
        return result.modified_count
    except Exception:
        return 0


@_instrument("claim_runs")
def claim_runs(username: str, hashes: list[str]) -> dict:
    """Attach `username` to runs whose _id matches and that nobody owns yet:
    username and user_id null, steam_id null or the claimant account's own.
    A co-op teammate's slot carries their SteamID64, so another player can't
    claim it by hash."""
    if not hashes:
        return {"claimed": 0, "already_claimed": 0, "unknown": 0}

    owner = None
    try:
        from .users_db import get_user_by_username

        owner = get_user_by_username(username)
    except Exception:
        owner = None
    owner_sid = str((owner or {}).get("steam_id") or "") or None

    coll = _get_collection()
    existing = list(
        coll.find(
            {"_id": {"$in": hashes}},
            {
                "_id": 1,
                "username": 1,
                "user_id": 1,
                "steam_id": 1,
                "steam_id_hint": 1,
                "attribution_unverified": 1,
            },
        )
    )
    unclaimed = [
        d["_id"]
        for d in existing
        if not d.get("username") and is_claimable(d, owner_sid)
    ]
    already_claimed = len(existing) - len(unclaimed)
    unknown = len(hashes) - len(existing)

    if unclaimed:
        update: dict = {"username": username, "username_lower": username.lower()}
        if owner:
            from bson import ObjectId

            update["user_id"] = ObjectId(str(owner["_id"]))
        if owner_sid:
            update["steam_id"] = owner_sid
        coll.update_many(
            {
                "_id": {"$in": unclaimed},
                "$and": [
                    claimable_by(owner_sid),
                    {"$or": [{"username": None}, {"username": ""}]},
                ],
            },
            {"$set": update, "$unset": _HINT_UNSET},
        )
        forget_shared_run(*unclaimed)
        player_stats_cache.forget(user_id=(owner or {}).get("_id"), steam_id=owner_sid)
        if owner:
            try:
                from .user_insights import (
                    invalidate_user_insights,
                    note_profile_activity,
                )

                invalidate_user_insights(str(owner["_id"]))
                note_profile_activity(str(owner["_id"]), username)
            except Exception:
                pass

    return {
        "claimed": len(unclaimed),
        "already_claimed": already_claimed,
        "unknown": unknown,
    }


# ── stats ────────────────────────────────────────────────────────────────
def _build_match(
    character: str | None,
    win: str | None,
    ascension: str | None,
    game_mode: str | None,
    players: str | None,
    username: str | None,
    include_character: bool = True,
) -> dict:
    """Build the Mongo $match clause from the filter args. Centralized so
    each pipeline below stays consistent."""
    m: dict[str, Any] = {}
    if include_character and character:
        m["character"] = character.upper()
    # ETL'd docs store win/was_abandoned as 0/1 integers (from the
    # legacy SQLite schema), while submit_run on the new code path
    # stores them as true/false booleans. Strict-equal filters miss
    # half the data — match both forms with $in.
    if win == "true":
        m["win"] = {"$in": [True, 1]}
    elif win == "false":
        m["win"] = {"$in": [False, 0]}
        m["was_abandoned"] = {"$in": [False, 0]}
    elif win == "abandoned":
        m["was_abandoned"] = {"$in": [True, 1]}
    # Official runs only: the game's ascensions are A0-A10. Anything outside
    # that (A11+ from mods, or a negative/placeholder like A-1 from bad data)
    # must never show in the stats. Constrain every breakdown to the official
    # range, and ignore a stray ?ascension= that asks for a non-official level
    # rather than surfacing it.
    official = {"$gte": 0, "$lte": 10}
    if ascension is not None and ascension != "":
        asc = int(ascension)
        m["ascension"] = asc if 0 <= asc <= 10 else official
    else:
        m["ascension"] = official
    if game_mode:
        m["game_mode"] = game_mode
    if players in ("single", "1"):
        m["player_count"] = 1
    elif players in ("2", "3"):
        m["player_count"] = int(players)
    elif players == "4":
        # Co-op caps at 4, so "4" is the top bucket; match >=4 to line up with
        # the snapshot's 4p bracket (pc >= 4).
        m["player_count"] = {"$gte": 4}
    elif players == "multi":
        m["player_count"] = {"$gt": 1}
    if username:
        # Case-insensitive, exact (anchored) match on the normalized field.
        m["username_lower"] = username.lower()
        # A user's own stats honor their soft deletes (None matches missing
        # or null). Username-scoped only: the lookup is index-narrowed to one
        # player, so the non-indexable null-match stays cheap, and community
        # aggregates keep counting the runs (delete means "off my profile",
        # not "out of the community data").
        m["deleted_at"] = None
    # Drop admin-flagged cheated runs from every stat (absent field = eligible).
    m["hidden"] = {"$ne": True}
    return m


_STATS_ID_FIELDS = (
    ("top_cards", "card_id", "cards"),
    ("pick_rates", "card_id", "cards"),
    ("top_relics", "relic_id", "relics"),
    ("top_potions", "potion_id", "potions"),
)


def scrub_modded_stats(stats: dict) -> dict:
    """Drop rows for ids outside the official catalogs from a /api/runs/stats
    payload. An empty catalog set (unreadable) leaves that list alone."""
    from .run_entity_stats import _official_entity_ids

    out = dict(stats)
    for field, key, etype in _STATS_ID_FIELDS:
        rows = out.get(field)
        official = _official_entity_ids(etype)
        if not rows or not official:
            continue
        out[field] = [r for r in rows if str(r.get(key, "")).upper() in official]
    return out


def _item_stats_pipeline(field: str) -> list[dict]:
    """Per-item stats pipeline: card copies (overall, in wins, in
    losses), distinct runs, distinct winning runs — all in one pass,
    no $addToSet.

    Pattern: dedupe (run, item) via $group, project the item id out
    of the composite key, then $group by item with summed counts.

    The intermediate $project is necessary — referencing $_id.item
    directly in a subsequent $group._id was producing un-deduped
    results (Mongo seemed to be treating the composite object key as
    opaque). $project re-shapes the doc with `item` as a flat field
    so the second $group keys cleanly.
    """
    return [
        {"$unwind": f"${field}"},
        # First pass: each (run, item-id) becomes one doc carrying the
        # run's win state + how many copies of the item that run has.
        {
            "$group": {
                "_id": {"run": "$_id", "item": f"${field}.id"},
                "win": {"$first": "$win"},
                "copies": {"$sum": 1},
            }
        },
        # Flatten the composite _id so the next $group keys cleanly.
        {
            "$project": {
                "_id": 0,
                "item": "$_id.item",
                "win": 1,
                "copies": 1,
            }
        },
        # Second pass: per item, sum across runs.
        {
            "$group": {
                "_id": "$item",
                "count": {"$sum": "$copies"},  # total copies across all runs
                "in_wins": {
                    "$sum": {"$cond": ["$win", "$copies", 0]}
                },  # copies in winning decks
                "in_losses": {
                    "$sum": {"$cond": [{"$not": "$win"}, "$copies", 0]}
                },  # copies in losing decks
                "total_runs_with": {"$sum": 1},  # distinct runs (one row per run)
                "win_runs": {"$sum": {"$cond": ["$win", 1, 0]}},
            }
        },
    ]


@_instrument("get_stats")
def get_stats(
    character: str | None = None,
    win: str | None = None,
    ascension: str | None = None,
    game_mode: str | None = None,
    players: str | None = None,
    username: str | None = None,
    max_time_ms: int | None = None,
) -> dict:
    """Aggregated community stats. Mirrors the SQLite implementation's
    response shape — frontend doesn't care which backend produced it.

    All branches run in ONE $facet pipeline so Mongo can read the
    matched docs once and fan out internally. Each branch uses the
    2-stage $group dedup pattern (no $addToSet) so it stays
    memory-bounded.
    """
    coll = _get_collection()
    match = _build_match(character, win, ascension, game_mode, players, username)
    match_no_char = _build_match(
        character, win, ascension, game_mode, players, username, include_character=False
    )

    # `username` is arbitrary user input; probe the username_lower index
    # before counting against the composite match so a nonexistent user
    # costs one index seek instead of a planner-dependent count.
    if username and (
        coll.find_one({"username_lower": username.lower()}, {"_id": 1}) is None
    ):
        total = 0
    elif max_time_ms:
        total = coll.count_documents(match, maxTimeMS=max_time_ms)
    else:
        total = coll.count_documents(match)
    if total == 0:
        return {
            "total_runs": 0,
            "filters": {
                "character": character,
                "win": win,
                "ascension": ascension,
                "game_mode": game_mode,
                "players": players,
                "username": username,
            },
        }

    # Separate aggregations. $facet would be tidier but its hard 100MB
    # cap on combined intermediate state blew up on our scale
    # (allowDiskUse doesn't help $facet). Each independent aggregate
    # gets its own 100MB budget + can spill to disk via allowDiskUse.
    def agg(pipeline: list[dict]) -> list[dict]:
        kwargs: dict = {"allowDiskUse": True}
        if max_time_ms:
            kwargs["maxTimeMS"] = max_time_ms
        return list(coll.aggregate(pipeline, **kwargs))

    totals_rows = agg(
        [
            {"$match": match},
            {
                "$group": {
                    "_id": None,
                    "wins": {"$sum": {"$cond": ["$win", 1, 0]}},
                    "abandoned": {"$sum": {"$cond": ["$was_abandoned", 1, 0]}},
                }
            },
        ]
    )
    totals_row = totals_rows[0] if totals_rows else {}
    wins = totals_row.get("wins", 0)
    abandoned = totals_row.get("abandoned", 0)

    asc_stats = agg(
        [
            {"$match": match},
            {
                "$group": {
                    "_id": "$ascension",
                    "total": {"$sum": 1},
                    "wins": {"$sum": {"$cond": ["$win", 1, 0]}},
                }
            },
            {"$sort": {"_id": 1}},
        ]
    )

    deaths = agg(
        [
            {
                "$match": {
                    **match,
                    "win": {"$in": [False, 0]},
                    "killed_by": {"$ne": None},
                }
            },
            {"$group": {"_id": "$killed_by", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}},
            {"$limit": 10},
        ]
    )

    pick_rates = agg(
        [
            {"$match": match},
            {"$unwind": "$card_choices"},
            {
                "$group": {
                    "_id": "$card_choices.card_id",
                    "offered": {"$sum": 1},
                    "picked": {"$sum": {"$cond": ["$card_choices.was_picked", 1, 0]}},
                }
            },
            {"$sort": {"offered": -1}},
        ]
    )

    # No per-entity cap. The result is bounded by the live catalog (576 cards /
    # 293 relics / 63 potions) plus the rare modded id the frontend filters out,
    # so the full list is small. Redis (PR #388) + the stats_summary
    # materialization serialize it once per refresh and serve from cache, so the
    # per-request cost doesn't scale with the count. An uncapped list means the
    # frontend's rarity / skill filters slice the full set instead of an
    # already-truncated top-N (the "only 20 ancient relics" / "100 relics when
    # filtered" reports were the filter biting into a capped list).
    cards = agg(
        [
            {"$match": match},
            *_item_stats_pipeline("deck"),
            {"$sort": {"count": -1}},
        ]
    )
    relics = agg(
        [
            {"$match": match},
            *_item_stats_pipeline("relics"),
            {"$sort": {"count": -1}},
        ]
    )
    potions_owned_list = agg(
        [
            {"$match": match},
            *_item_stats_pipeline("potions"),
            {"$sort": {"count": -1}},
        ]
    )
    potion_owned = {r["_id"]: r for r in potions_owned_list}

    # Potion offered/picked is computed SHOP-ONLY, on purpose. A combat-drop
    # potion with an open slot gets taken ~91% of the time because it's free
    # and has no downside, so a drop "pick rate" measures slot availability,
    # not potion quality. A SHOP purchase is a real decision (you spend gold),
    # and the buy rate sits around ~9% — that's the signal worth ranking on.
    # So we count offers/buys only from potions seen on a shop shelf: walk
    # map_point_history -> shop locations -> potion_choices. `used` stays a
    # run-level usage metric (independent of where the potion came from).
    potion_shop_legacy = agg(
        [
            {"$match": {**match, "shop_potions": {"$exists": False}}},
            {"$unwind": "$map_point_history"},  # acts -> one act (list of locations)
            {"$unwind": "$map_point_history"},  # locations -> one location dict
            {"$match": {"map_point_history.rooms.room_type": "shop"}},
            {"$unwind": "$map_point_history.player_stats"},
            {"$unwind": "$map_point_history.player_stats.potion_choices"},
            {
                "$group": {
                    "_id": "$map_point_history.player_stats.potion_choices.choice",
                    "picked": {
                        "$sum": {
                            "$cond": [
                                "$map_point_history.player_stats."
                                "potion_choices.was_picked",
                                1,
                                0,
                            ]
                        }
                    },
                    "offered": {"$sum": 1},
                }
            },
        ]
    )
    potion_shop = _merge_offer_rows(
        agg(_digest_offer_pipeline(match, "shop_potions")), potion_shop_legacy
    )
    potion_used_rows = agg(
        [
            {"$match": match},
            {"$unwind": "$potions"},
            {
                "$group": {
                    "_id": "$potions.id",
                    "used": {"$sum": {"$cond": ["$potions.was_used", 1, 0]}},
                }
            },
        ]
    )
    used_by_id = {r["_id"]: r["used"] for r in potion_used_rows}
    # Strip the "POTION." namespace so shop ids line up with the clean ids
    # used everywhere else (potion_owned, used_by_id, the entity routes).
    potion_pu = [
        {
            "_id": (cid.split(".", 1)[1] if "." in cid else cid),
            "offered": r["offered"],
            "picked": r["picked"],
            "used": used_by_id.get((cid.split(".", 1)[1] if "." in cid else cid), 0),
        }
        for r in potion_shop
        if (cid := r["_id"])
    ]

    # Per-character breakdown runs against match_no_char (drops the
    # character filter so the breakdown has one row per character).
    char_stats = list(
        coll.aggregate(
            [
                {"$match": match_no_char},
                {
                    "$group": {
                        "_id": "$character",
                        "total": {"$sum": 1},
                        "wins": {"$sum": {"$cond": ["$win", 1, 0]}},
                    }
                },
                {"$sort": {"total": -1}},
            ]
        )
    )

    return scrub_modded_stats(
        {
            "total_runs": total,
            "total_wins": wins,
            "total_abandoned": abandoned,
            "win_rate": round(wins / total * 100, 1) if total > 0 else 0,
            "filters": {
                "character": character,
                "win": win,
                "ascension": ascension,
                "game_mode": game_mode,
                "players": players,
                "username": username,
            },
            "characters": [
                {
                    "character": r["_id"],
                    "total": r["total"],
                    "wins": r["wins"],
                    "win_rate": round(r["wins"] / r["total"] * 100, 1)
                    if r["total"] > 0
                    else 0,
                }
                for r in char_stats
                if r["_id"] in OFFICIAL_CHARACTERS
            ],
            "ascensions": [
                {
                    "level": r["_id"],
                    "total": r["total"],
                    "wins": r["wins"],
                    "win_rate": round(r["wins"] / r["total"] * 100, 1)
                    if r["total"] > 0
                    else 0,
                }
                for r in asc_stats
            ],
            "top_cards": [
                {
                    "card_id": r["_id"],
                    "count": r["count"],
                    "in_wins": r.get("in_wins", 0),
                    "in_losses": r.get("in_losses", 0),
                    "win_runs": r.get("win_runs", 0),
                    "total_runs_with": r.get("total_runs_with", 0),
                }
                for r in cards
            ],
            "pick_rates": [
                {
                    "card_id": r["_id"],
                    "offered": r["offered"],
                    "picked": r["picked"],
                    "pick_rate": round(r["picked"] / r["offered"] * 100, 1)
                    if r["offered"] > 0
                    else 0,
                }
                for r in pick_rates
            ],
            "top_relics": [
                {
                    "relic_id": r["_id"],
                    "count": r["count"],
                    "total_runs_with": r.get("total_runs_with", 0),
                    "win_runs": r.get("win_runs", 0),
                }
                for r in relics
            ],
            # Frontend (StatsClient.tsx) and the SQLite path use the keys
            # `deadliest` (entries shaped as {encounter, count}) and
            # `top_potions` (entries with a precomputed pick_rate). The
            # initial Mongo port introduced `deaths` + `killed_by` and
            # `potion_stats` without pick_rate; the field-name mismatch
            # silently rendered "0 potions" and a blank deadliest panel.
            "deadliest": [{"encounter": r["_id"], "count": r["count"]} for r in deaths],
            "top_potions": [
                # Merge per-potion picked/used telemetry with the
                # owned-in-deck stats so the response includes both views.
                {
                    "potion_id": r["_id"],
                    "offered": r["offered"],
                    "picked": r["picked"],
                    "used": r["used"],
                    "total_runs_with": potion_owned.get(r["_id"], {}).get(
                        "total_runs_with", 0
                    ),
                    "win_runs": potion_owned.get(r["_id"], {}).get("win_runs", 0),
                    "pick_rate": round(r["picked"] / r["offered"] * 100, 1)
                    if r["offered"] > 0
                    else 0,
                }
                for r in potion_pu
            ],
        }
    )


# ── Materialized stats summary ────────────────────────────────────────────
# get_stats() does ~8 aggregations totaling 5–15s against 9.9K docs.
# That can't be made fast for a user-facing read at this scale. Instead,
# a background refresher (one process across the worker pool, via a
# Mongo lease) computes the heavy result once per minute and writes it
# to `stats_summary`. API handlers read that single document — O(1).


def get_database():
    """Public handle to the default database, reusing the pooled client.

    Lets other services (e.g. the Steam auth session store) share a
    Mongo-backed collection without opening a second client.
    """
    return _get_collection().database


def _summary_coll():
    return _get_collection().database[SUMMARY_COLLECTION_NAME]


def _leaderboard_summary_coll():
    return _get_collection().database[LEADERBOARD_SUMMARY_COLLECTION_NAME]


def _players_key(players: str | None) -> str | None:
    """One spelling per party size for keys: the page sends "1", the boards
    were built as "single", and both mean player_count == 1."""
    if players in ("1", "single"):
        return "single"
    return players or None


def _leaderboard_key(
    category: str = "fastest",
    character: str | None = None,
    players: str | None = None,
    game_mode: str | None = None,
) -> str:
    """Composite cache key for leaderboard_summary docs. Mirrors the
    HOT_LEADERBOARD_COMBOS shape: (category, character, players,
    game_mode), covering both the bare API default and the combo the
    frontend actually sends (players=1, game_mode=standard)."""
    return f"{category}|{character or '_'}|{_players_key(players) or '_'}|{game_mode or '_'}"


LEADERBOARD_CACHE_TTL_SECONDS = 600


def leaderboard_cache_stamp() -> str | None:
    """Stamp for cached board pages: the board epoch (replaced when the
    stored boards are rewritten or a run is hidden, unhidden or deleted)
    plus the local leaderboard table's write time. None without a table or
    without Redis, when pages keep the plain short TTL."""
    from . import cache_stamp, lake_stats

    table_at = lake_stats.leaderboard_table_time()
    if table_at is None:
        return None
    token = cache_stamp.epoch(cache_stamp.LEADERBOARD)
    if token is None:
        return None
    return f"{token}:{table_at.timestamp()!r}"


def _lease_coll():
    return _get_collection().database[LEASE_COLLECTION_NAME]


def _filter_key(
    character: str | None = None,
    win: str | None = None,
    ascension: str | None = None,
    game_mode: str | None = None,
    players: str | None = None,
    username: str | None = None,
) -> str:
    """Stable string key for a filter combo (used as _id in
    stats_summary). 'global' means no filters."""
    parts: list[str] = []
    if character:
        parts.append(f"character:{character.upper()}")
    if win:
        parts.append(f"win:{win}")
    if ascension is not None and ascension != "":
        parts.append(f"ascension:{ascension}")
    if game_mode:
        parts.append(f"game_mode:{game_mode}")
    if players:
        parts.append(f"players:{'1' if players == 'single' else players}")
    if username:
        # Lowercased so PeTeR and peter share one summary doc (the match is
        # case-insensitive, so the cache key must be too).
        parts.append(f"username:{username.lower()}")
    return "|".join(parts) if parts else "global"


# Non-hot summary docs (anything beyond the no-filter / per-character combos the
# refresher warms) are only written lazily on a cache miss. Without a TTL the
# first doc written for such a combo is served forever: it freezes a user's run
# count (the overlay's Metrics tab firing on sign-in before uploads finish pins
# them at ~0), and it pins a filtered list (e.g. an A10 relic stats list) to
# whatever it was when first written, including an old result cap. Past this TTL
# we ignore a non-hot doc so the read falls through to a live recompute that
# rewrites a fresh one. Hot combos stay always-served (the refresher keeps them
# warm). Existing frozen docs have a stale updated_at, so they go stale
# immediately — no manual purge needed.
_FILTERED_SUMMARY_TTL = timedelta(minutes=10)


@_instrument("read_stats_summary", collection="stats_summary")
def read_stats_summary(
    character: str | None = None,
    win: str | None = None,
    ascension: str | None = None,
    game_mode: str | None = None,
    players: str | None = None,
    username: str | None = None,
) -> dict | None:
    """Read a pre-computed stats doc by filter key. Returns None if no doc
    exists (refresher hasn't populated it yet), or if a non-hot (filtered) doc is
    older than _FILTERED_SUMMARY_TTL (so a stale filtered list or personal count
    recomputes instead of serving frozen). O(1) read."""
    try:
        key = _filter_key(character, win, ascension, game_mode, players, username)
        doc = _summary_coll().find_one({"_id": key})
        if not doc:
            return None
        # Combos the refresher owns (hot + the ascension rotation) are always
        # served whatever their age — minutes-stale beats an inline
        # multi-aggregation that can no longer finish inside the gateway
        # timeout (issue #868). Every other combo is write-through only, so
        # honor its age and fall through to a recompute past the TTL.
        non_hot = (
            bool(win or ascension or game_mode or players or username)
            and key not in MATERIALIZED_STATS_KEYS
        )
        if non_hot:
            updated = doc.get("updated_at")
            if not isinstance(updated, datetime):
                return None
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) - updated >= _FILTERED_SUMMARY_TTL:
                return None
        # Strip the wrapper fields before returning to the API caller.
        doc.pop("_id", None)
        doc.pop("updated_at", None)
        return scrub_modded_stats(doc)
    except Exception:
        return None


# Hot filter combos to materialize. (character, win, ascension,
# game_mode, players, username). Refresher iterates this list and
# writes a doc per combo. Add to it when a new common filter combo
# emerges in production traffic.
HOT_FILTER_COMBOS: list[dict] = [{}, *({"character": c} for c in _CAST)]

# Second tier: every ascension slice (A0-A10, alone and per character). Their
# live aggregation outgrew the gateway timeout at ~1.2M runs (issue #868), so
# they must never compute on the request path — but 66 combos are too many to
# recompute every cycle, so the refresher rotates through the stalest K per
# cycle. Full coverage lands within ~11 cycles (~11 minutes).
ASCENSION_FILTER_COMBOS: list[dict] = [
    {**({"character": c} if c else {}), "ascension": str(a)}
    for a in range(0, 11)
    for c in (None, *_CAST)
]
# Throttled after the 2026-08-20 load incident: 6 per cycle kept Mongo in a
# continuous disk-spilling aggregation storm. 2 per cycle = full coverage in
# ~33 min, still minutes-fresh for readers who serve any age. Set
# STATS_ASCENSION_TIER=off to disable the tier entirely under duress.
_ASCENSION_COMBOS_PER_CYCLE = 2

# Every combo the refresher owns. Reads serve these regardless of age — a
# minutes-stale doc beats recomputing a multi-aggregation inline.
# Third tier: the player-count axis the stats page offers (Solo, 2P, 3P, 4P+),
# alone, per character, and per ascension. Any of these on the live path scans
# the whole collection and dies at the 20 s cap, so they are lake-built like
# the ascension slices.
PLAYERS_FILTER_COMBOS: list[dict] = [
    {**({"character": c} if c else {}), "players": p}
    for p in ("1", "2", "3", "4")
    for c in (None, *_CAST)
] + [
    {"players": p, "ascension": str(a)}
    for p in ("1", "2", "3", "4")
    for a in range(0, 11)
]

MATERIALIZED_STATS_KEYS = frozenset(
    _filter_key(**f)
    for f in (*HOT_FILTER_COMBOS, *ASCENSION_FILTER_COMBOS, *PLAYERS_FILTER_COMBOS)
)


def stats_summary_is_materialized(
    character: str | None = None,
    win: str | None = None,
    ascension: str | None = None,
    game_mode: str | None = None,
    players: str | None = None,
    username: str | None = None,
) -> bool:
    """True for the combos the lake stage rewrites, doc and Redis key
    together, so a cached copy is replaced the moment the doc changes."""
    key = _filter_key(character, win, ascension, game_mode, players, username)
    return key in MATERIALIZED_STATS_KEYS


# Hot leaderboard combos to materialize into leaderboard_summary.
# (category, character). Page 1, limit 50, today=False, no players/game_mode
# filter -- the default ladder view. Other combos fall through to the live
# query, which the new sort indexes already keep at ~500ms.
_LEADERBOARD_CATEGORIES = ("fastest", "highest_ascension")
_LEADERBOARD_CHARACTERS = _CAST
# Two variants per (category, character): the bare API default, and the
# players=single + game_mode=standard combo the frontend always sends.
# Every party size the page can pick, on the standard ladder, plus the bare
# API default. Anything outside this list computes live against Mongo, which
# at 1.6M runs takes tens of seconds, so the list must cover what the page
# sends by default.
HOT_LEADERBOARD_COMBOS: list[dict] = [
    {"category": cat, "character": ch, "players": pl, "game_mode": gm}
    for cat in _LEADERBOARD_CATEGORIES
    for ch in (None, *_LEADERBOARD_CHARACTERS)
    for (pl, gm) in (
        (None, None),
        ("single", "standard"),
        ("2", "standard"),
        ("3", "standard"),
        ("4", "standard"),
        ("multi", "standard"),
    )
]

# Rows stored per materialized board. The page shows 20 a time, so this
# serves the first 50 pages without touching the live query.
LEADERBOARD_BOARD_ROWS = 1000


def try_acquire_refresh_lease() -> bool:
    """Atomic compare-and-set on the leader-lease doc. Returns True if
    the calling process now holds the lease. Other workers see False
    and skip the refresh cycle.

    Lease is held for LEASE_DURATION_SECONDS (90). The refresher runs
    every 60s, so the holder keeps re-acquiring; if it dies, another
    worker picks it up after 90s.
    """
    try:
        coll = _lease_coll()
        now = datetime.now(timezone.utc)
        expires = now + timedelta(seconds=LEASE_DURATION_SECONDS)
        holder = f"{os.uname().nodename}/{os.getpid()}"
        # find_one_and_update with upsert + the filter clause is atomic:
        # we either insert (no doc existed) or update (lease expired or
        # already held by us). If another worker holds an unexpired
        # lease, the filter fails and nothing happens.
        result = coll.find_one_and_update(
            {
                "_id": "stats-refresher",
                "$or": [
                    {"expires_at": {"$lt": now}},
                    {"expires_at": {"$exists": False}},
                    {"holder": holder},  # extend our own lease
                ],
            },
            {"$set": {"holder": holder, "expires_at": expires}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return result is not None and result.get("holder") == holder
    except DuplicateKeyError:
        # Another worker won the upsert race — they're the leader.
        return False
    except Exception:
        return False


def _pick_stalest_keys(ages: dict[str, datetime | None], k: int) -> list[str]:
    """The k keys most in need of a refresh: never-materialized first, then
    oldest updated_at (naive values treated as UTC)."""
    floor = datetime(1970, 1, 1, tzinfo=timezone.utc)

    def _age(key: str) -> datetime:
        u = ages.get(key)
        if not isinstance(u, datetime):
            return floor
        return u if u.tzinfo else u.replace(tzinfo=timezone.utc)

    return sorted(ages, key=_age)[:k]


def _stats_counters_coll():
    return _get_collection().database["stats_counters"]


def bump_stats_counters(row: dict, delta: int = 1) -> None:
    """Atomically adjust the running global-stats counters for one run doc.

    Mirrors _build_match's no-filter semantics: only official ascensions
    (0-10) count. Callers handle hidden-state eligibility."""
    try:
        asc = row.get("ascension")
        if not isinstance(asc, int) or asc < 0 or asc > 10:
            return
        inc = {"total": delta}
        if row.get("win"):
            inc["wins"] = delta
        if row.get("was_abandoned"):
            inc["abandoned"] = delta
        ch = str(row.get("character") or "").upper()
        if ch and ch.isidentifier():
            inc[f"char.{ch}.total"] = delta
            if row.get("win"):
                inc[f"char.{ch}.wins"] = delta
        _stats_counters_coll().update_one({"_id": "global"}, {"$inc": inc}, upsert=True)
    except Exception:
        logger.warning("stats counter bump failed", exc_info=True)


def seed_stats_counters(doc: dict) -> None:
    """(Re)initialize the counters from a full global stats doc."""
    counters = {
        "_id": "global",
        "seeded": True,
        "total": int(doc.get("total_runs") or 0),
        "wins": int(doc.get("total_wins") or 0),
        "abandoned": int(doc.get("total_abandoned") or 0),
        "char": {
            r["character"]: {
                "total": int(r.get("total") or 0),
                "wins": int(r.get("wins") or 0),
            }
            for r in doc.get("characters") or []
            if r.get("character")
        },
    }
    _stats_counters_coll().replace_one({"_id": "global"}, counters, upsert=True)


@_instrument("refresh_home_stats", collection="stats_summary")
def refresh_home_stats() -> int:
    """Fold the submit-time counters into the global stats doc — no scans."""
    t0 = time.time()
    key = _filter_key()
    summary = _summary_coll()
    doc = summary.find_one({"_id": key})
    if not doc:
        return 0
    counters = _stats_counters_coll().find_one({"_id": "global"})
    if not counters or not counters.get("seeded"):
        seed_stats_counters(doc)
        counters = _stats_counters_coll().find_one({"_id": "global"})
        if not counters:
            return 0
    total = int(counters.get("total") or 0)
    wins = int(counters.get("wins") or 0)
    chars = sorted(
        (
            (c, v)
            for c, v in (counters.get("char") or {}).items()
            if c in OFFICIAL_CHARACTERS
        ),
        key=lambda cv: cv[1].get("total", 0),
        reverse=True,
    )
    doc.update(
        {
            "total_runs": total,
            "total_wins": wins,
            "total_abandoned": int(counters.get("abandoned") or 0),
            "win_rate": round(wins / total * 100, 1) if total else 0,
            "characters": [
                {
                    "character": c,
                    "total": v.get("total", 0),
                    "wins": v.get("wins", 0),
                    "win_rate": round(v.get("wins", 0) / v["total"] * 100, 1)
                    if v.get("total")
                    else 0,
                }
                for c, v in chars
            ],
            "updated_at": datetime.now(timezone.utc),
        }
    )
    summary.replace_one({"_id": key}, doc, upsert=True)
    payload = {k: v for k, v in doc.items() if k not in ("_id", "updated_at")}
    app_cache.set_json(
        app_cache.stats_key(),
        payload,
        ttl_seconds=app_cache.WARM_TTL_SECONDS,
    )
    logger.info("home stats refreshed: %d runs in %.1fs", total, time.time() - t0)
    return 1


def _boards_newer_than(summary, table_at: datetime | None) -> set[str]:
    """Keys of the stored boards written after the local leaderboard table."""
    if table_at is None:
        return set()
    out: set[str] = set()
    for doc in summary.find({}, {"updated_at": 1}):
        stamp = doc.get("updated_at")
        if stamp is None:
            continue
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        if stamp > table_at:
            out.add(doc["_id"])
    return out


@_instrument("refresh_leaderboard_summary", collection="leaderboard_summary")
def refresh_leaderboard_summary(build: bool = False) -> int:
    """Write the hot (category, character) leaderboard combos to
    leaderboard_summary. Returns count of docs written. The ingest stage
    passes build=True to rebuild the lake leaderboard table first, and a
    failure there raises so the stored boards stay on the previous
    generation. The serving refresher re-cuts the boards from the stored
    table, and falls back to the live query per combo only when there is no
    table. A stored board newer than the serving box's table came from an
    ingest whose table has not been pulled yet, so it is left alone."""
    from . import cache_stamp

    summary = _leaderboard_summary_coll()
    written = 0
    boards: dict[str, dict] | None = None
    newer: set[str] = set()
    try:
        from . import lake_stats

        boards = lake_stats.leaderboard_boards(build=build)
        if boards and not build:
            newer = _boards_newer_than(summary, lake_stats.leaderboard_table_time())
    except Exception:
        if build:
            raise
        logger.warning("lake leaderboard boards failed", exc_info=True)
    for combo in HOT_LEADERBOARD_COMBOS:
        try:
            category = combo.get("category", "fastest")
            character = combo.get("character")
            players = combo.get("players")
            game_mode = combo.get("game_mode")
            board_key = _leaderboard_key(
                category=category,
                character=character,
                players=players,
                game_mode=game_mode,
            )
            if board_key in newer:
                continue
            result = (boards or {}).get(board_key) or _leaderboard_live(
                category=category,
                character=character,
                players=players,
                game_mode=game_mode,
                today=False,
                page=1,
                limit=LEADERBOARD_BOARD_ROWS,
                max_time_ms=5000,
            )
            key = _leaderboard_key(
                category=category,
                character=character,
                players=players,
                game_mode=game_mode,
            )
            doc = {**result, "_id": key, "updated_at": datetime.now(timezone.utc)}
            summary.replace_one({"_id": key}, doc, upsert=True)
            written += 1
        except Exception:
            pass
    cache_stamp.bump(cache_stamp.LEADERBOARD)
    return written


def write_stats_summary(
    result: dict,
    *,
    character: str | None = None,
    win: str | None = None,
    ascension: str | None = None,
    game_mode: str | None = None,
    players: str | None = None,
    username: str | None = None,
) -> None:
    """Lazy-cache a live get_stats() result in stats_summary so other
    workers and future requests can read it without re-aggregating.

    Called from the API handler after a live aggregation hit (i.e. when
    the requested filter combo isn't in HOT_FILTER_COMBOS and therefore
    isn't kept warm by the refresher). The next request for the same
    combo, on any worker, gets it from the summary in a single find_one.

    Best-effort: any failure is swallowed -- this is a write-through
    cache, not a critical path.
    """
    try:
        key = _filter_key(
            character=character,
            win=win,
            ascension=ascension,
            game_mode=game_mode,
            players=players,
            username=username,
        )
        doc = {**result, "_id": key, "updated_at": datetime.now(timezone.utc)}
        _summary_coll().replace_one({"_id": key}, doc, upsert=True)
    except Exception:
        pass


# ── Run listing / leaderboard / rank / versions / shared ─────────────────
# These mirror the inline get_conn() callers in routers/runs.py that
# previously ran raw SQL. Router dispatches here when MONGO_URL is set.


def _projection_row() -> dict:
    """Fields to return for /list and /leaderboard rows. Excludes the
    big nested arrays (deck/relics/etc.) to keep responses small."""
    return {
        "_id": 1,
        "character": 1,
        "win": 1,
        "was_abandoned": 1,
        "ascension": 1,
        "game_mode": 1,
        "run_time": 1,
        "floors_reached": 1,
        "deck_size": 1,
        "relic_count": 1,
        "killed_by": 1,
        "username": 1,
        "submitted_at": 1,
        "build_id": 1,
        "hidden": 1,
        "has_replay": 1,
        "competitive": 1,
        "competitive_bracket": 1,
        "user_id": 1,
        "steam_id": 1,
        **_KEY_PICK_FIELDS,
    }


_LEGACY_BOSS_ROOMS = {
    "$map": {
        "input": {
            "$cond": [
                {"$isArray": "$map_point_history"},
                "$map_point_history",
                [],
            ]
        },
        "as": "act",
        "in": {
            "$map": {
                "input": {
                    "$filter": {
                        "input": {
                            "$reduce": {
                                "input": {
                                    "$cond": [{"$isArray": "$$act"}, "$$act", []]
                                },
                                "initialValue": [],
                                "in": {
                                    "$concatArrays": [
                                        "$$value",
                                        {
                                            "$cond": [
                                                {"$isArray": "$$this.rooms"},
                                                "$$this.rooms",
                                                [],
                                            ]
                                        },
                                    ]
                                },
                            }
                        },
                        "as": "r",
                        "cond": {
                            "$eq": [
                                {"$toLower": {"$ifNull": ["$$r.room_type", ""]}},
                                "boss",
                            ]
                        },
                    }
                },
                "as": "r",
                "in": "$$r.model_id",
            }
        },
    }
}
_KEY_PICK_FIELDS = {
    "deck.id": 1,
    "deck.upgraded": 1,
    "deck.floor_added": 1,
    "relics.id": 1,
    "relics.floor_added": 1,
    "boss_rooms": {"$ifNull": ["$boss_rooms", _LEGACY_BOSS_ROOMS]},
}


def _with_key_picks(out: dict) -> dict:
    from .key_picks import key_picks

    from .key_picks import last_bosses

    deck, relics = out.pop("deck", None), out.pop("relics", None)
    out["key_cards"], out["key_relics"] = key_picks(deck, relics)
    out["last_bosses"] = last_bosses(out.pop("boss_rooms", None))
    return out


def _row_to_dict(doc: dict) -> dict:
    """Strip Mongo's _id wrapper into the run_hash field the API expects.
    The account ids never leave: they become the pseudonymous player_token."""
    if not doc:
        return doc
    from .player_token import player_token

    out = _with_key_picks({**doc})
    out["run_hash"] = out.pop("_id")
    out["player_token"] = player_token(doc)
    out.pop("user_id", None)
    out.pop("steam_id", None)
    # Coerce booleans to int (0/1) for backward compat with the SQLite
    # response shape that the frontend consumed historically.
    for k in ("win", "was_abandoned"):
        if k in out and isinstance(out[k], bool):
            out[k] = int(out[k])
    # submitted_at: stringify datetimes to ISO for JSON
    if "submitted_at" in out and out["submitted_at"] is not None:
        sa = out["submitted_at"]
        if hasattr(sa, "isoformat"):
            out["submitted_at"] = sa.isoformat()
    return out


# Submitters need at least this many runs before a winrate filter counts
# them: without a floor, every one-run winner floods "winrate:100".
WINRATE_MIN_RUNS = 5


USER_WINRATES_NAME = "user_winrates.json"
USER_WINRATES_PREV_NAME = "user_winrates.prev.json"
_USER_WINRATES_RECHECK_SECONDS = 15
_user_winrates_memo: dict[str, list[int]] = {}
_user_winrates_stamp: tuple | None = None
_user_winrates_checked_at = float("-inf")
_user_winrates_state = threading.Lock()


def get_user_winrates() -> dict[str, list[int]]:
    """Per-username [total runs, wins], read from the file the lake stage
    lab/user_winrates.py writes each ingest cycle. Nothing here queries the
    database. The file is checked at most every 15 s per process; when the
    current one is missing or unreadable the previous generation's is
    used, and with neither the map is empty.

    Keyed by lowercased username so the keys compose with the
    case-insensitive username_lower filters that consume this map.
    Anonymous runs are left out and abandoned runs count as losses,
    matching the profile-page win rate.
    """
    global _user_winrates_memo, _user_winrates_stamp, _user_winrates_checked_at
    now = time.monotonic()
    with _user_winrates_state:
        if now - _user_winrates_checked_at < _USER_WINRATES_RECHECK_SECONDS:
            return _user_winrates_memo
        _user_winrates_checked_at = now
    lake = Path(os.environ.get("LAKE_DIR", "/lake"))
    for name in (USER_WINRATES_NAME, USER_WINRATES_PREV_NAME):
        path = lake / name
        try:
            st = path.stat()
        except OSError:
            continue
        stamp = (name, st.st_mtime_ns, st.st_size)
        if stamp == _user_winrates_stamp:
            return _user_winrates_memo
        try:
            rates = json.loads(path.read_text(encoding="utf-8"))["rates"]
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if not isinstance(rates, dict):
            continue
        with _user_winrates_state:
            _user_winrates_memo = rates
            _user_winrates_stamp = stamp
        return rates
    return _user_winrates_memo


def _is_time_limit(exc: Exception) -> bool:
    return isinstance(exc, ExecutionTimeout) or getattr(exc, "code", None) == 50


def _count_within(coll, query: dict, max_time_ms: int) -> int:
    """Exact count under a time limit. A public filter carries
    hidden: {$ne: True}, which no index holds, so counting it directly
    fetches every candidate doc. When the hidden_browse partial index holds
    every other field of the filter, count the filter without the clause and
    subtract the hidden subset, which that index answers on its own."""
    if query.get("hidden") != {"$ne": True}:
        return coll.count_documents(query, maxTimeMS=max_time_ms)
    base = {k: v for k, v in query.items() if k != "hidden"}
    if not set(base) <= _HIDDEN_BROWSE_FIELDS:
        return coll.count_documents(query, maxTimeMS=max_time_ms)
    if base:
        total = coll.count_documents(base, maxTimeMS=max_time_ms)
    else:
        total = coll.estimated_document_count()
    if not total:
        return 0
    hidden_query = {**base, "hidden": True}
    try:
        hidden = coll.count_documents(
            hidden_query, maxTimeMS=max_time_ms, hint=HIDDEN_BROWSE_INDEX
        )
    except OperationFailure as exc:
        if _is_time_limit(exc):
            raise
        hidden = coll.count_documents(hidden_query, maxTimeMS=max_time_ms)
    return max(total - hidden, 0)


CAPPED_COUNT_TTL_SECONDS = 1800


@_instrument("count_with_budget")
def count_with_budget(
    coll,
    query: dict,
    *,
    max_time_ms: int = 1500,
    cap: int = 10_000,
) -> tuple[int, bool]:
    """Exact count for a browse query, without the multi-second scan an
    unfiltered count over millions of heavyweight docs costs.

    The count runs with maxTimeMS; a server timeout (code 50) means the
    exact count is too expensive right now, so the capped count comes back
    instead: (cap-capped total, True), a lower bound, enough to keep
    pagination working. Exact answers are (n, False). The capped count is
    time-limited too, and its timeout propagates to the caller.

    Results are cached in Redis for 120s under a stable hash of the
    collection name and the normalized query, so repeated pages of the
    same browse never re-count. A lower bound that reached the cap is kept
    for CAPPED_COUNT_TTL_SECONDS: the query already proved too expensive to
    count exactly, and "more than the cap" stays true as runs arrive.
    """
    coll_name = getattr(coll, "name", "") or ""
    key = (
        "count_budget:"
        + hashlib.sha256(
            json.dumps(
                {"c": coll_name, "q": query}, sort_keys=True, default=str
            ).encode()
        ).hexdigest()
    )
    cached = app_cache.get_json(key)
    if cached is not None:
        if int(cached[0]) < 0:
            raise ExecutionTimeout("count over budget", 50)
        return int(cached[0]), bool(cached[1])
    try:
        out = (_count_within(coll, query, max_time_ms), False)
    except OperationFailure as exc:
        if not _is_time_limit(exc):
            raise
        count_budget_timeouts.labels(stage="exact").inc()
        try:
            capped = coll.count_documents(
                query, limit=cap, maxTimeMS=COUNT_FALLBACK_MAX_TIME_MS
            )
        except OperationFailure as capped_exc:
            if _is_time_limit(capped_exc):
                count_budget_timeouts.labels(stage="capped").inc()
                app_cache.set_json(key, [-1, True], ttl_seconds=300)
            raise
        out = (capped, True)
    pinned_at_cap = out[1] and out[0] >= cap
    app_cache.set_json(
        key,
        list(out),
        ttl_seconds=CAPPED_COUNT_TTL_SECONDS if pinned_at_cap else 120,
    )
    return out


def _run_filter(
    character: str | None = None,
    win: str | None = None,
    username: str | None = None,
    winrate_min: float | None = None,
    winrate_max: float | None = None,
    seed: str | None = None,
    build_id: str | None = None,
    build_ids: str | None = None,
    players: str | None = None,
    game_mode: str | None = None,
    ascension: int | None = None,
    ascension_min: int | None = None,
    ascension_max: int | None = None,
    card: str | None = None,
    relic: str | None = None,
    shop: str | None = None,
    today: bool = False,
    include_hidden: bool = False,
    has_replay: bool | None = None,
    competitive: str | None = None,
    competitive_bracket: str | None = None,
) -> dict | None:
    """The Mongo match for the run browser's filters, or None when the
    winrate filter rules out every run."""
    q: dict[str, Any] = {}
    if not include_hidden:
        q["hidden"] = {"$ne": True}
    if has_replay is True:
        q["has_replay"] = True
    elif has_replay is False:
        q["has_replay"] = {"$ne": True}
    if competitive in ("cleared", "flagged"):
        q["competitive"] = competitive
    if competitive_bracket in ("a10_solo", "dread_solo"):
        q["competitive_bracket"] = competitive_bracket
    if character:
        q["character"] = character.upper()
    if win == "true":
        q["win"] = {"$in": [True, 1]}
    elif win == "false":
        q["win"] = {"$in": [False, 0]}
        q["was_abandoned"] = {"$in": [False, 0]}
    if username:
        # Case-insensitive exact match on the normalized field (replaces the old
        # unanchored, unescaped $regex substring match that bled peter->peter123).
        q["username_lower"] = username.lower()
        if not include_hidden:
            q["deleted_at"] = None
    if winrate_min is not None or winrate_max is not None:
        # Filter runs by their submitter's overall win rate. The per-user map is
        # one cached aggregation keyed by username_lower; restrict the query to
        # the qualifying users.
        lo = winrate_min if winrate_min is not None else 0.0
        hi = winrate_max if winrate_max is not None else 100.0
        rates = get_user_winrates()
        names = [
            name
            for name, (total, wins) in rates.items()
            if total >= WINRATE_MIN_RUNS and lo <= (wins / total * 100) <= hi
        ]
        # With a username filter the equality above already pins one user, so it
        # only needs to qualify; without one, restrict to the qualifying users.
        disqualified = (username.lower() not in set(names)) if username else (not names)
        if disqualified:
            return None
        if not username:
            q["username_lower"] = {"$in": names}
    if seed:
        # Anchored prefix, case-sensitive: uses the seed index instead of
        # scanning every document. Daily seeds are date-prefixed so the
        # common "find today's daily" search stays a prefix match.
        import re as _re

        q["seed"] = {"$regex": "^" + _re.escape(seed)}
    if build_ids:
        q["build_id"] = {"$in": [b for b in build_ids.split(",") if b]}
    elif build_id:
        q["build_id"] = build_id
    if players in ("single", "1"):
        q["player_count"] = 1
    elif players in ("2", "3"):
        q["player_count"] = int(players)
    elif players == "4":
        q["player_count"] = {"$gte": 4}
    elif players == "multi":
        q["player_count"] = {"$gt": 1}
    if game_mode:
        q["game_mode"] = game_mode
    if ascension is not None:
        q["ascension"] = ascension
    elif ascension_min is not None or ascension_max is not None:
        asc_range: dict[str, int] = {}
        if ascension_min is not None:
            asc_range["$gte"] = ascension_min
        if ascension_max is not None:
            asc_range["$lte"] = ascension_max
        q["ascension"] = asc_range
    if card:
        cards = [
            c.strip().upper().replace(" ", "_") for c in card.split(",") if c.strip()
        ]
        if len(cards) == 1:
            q["deck.id"] = cards[0]
        elif cards:
            q["deck.id"] = {"$all": cards}
    if relic:
        relics_f = [
            r.strip().upper().replace(" ", "_") for r in relic.split(",") if r.strip()
        ]
        if len(relics_f) == 1:
            q["relics.id"] = relics_f[0]
        elif relics_f:
            q["relics.id"] = {"$all": relics_f}
    if shop:
        # Items bought at a shop (any type — the `bought` list holds clean
        # card/potion/relic ids together). Comma-separated values AND like
        # the card/relic filters.
        bought_f = [
            s.strip().upper().replace(" ", "_") for s in shop.split(",") if s.strip()
        ]
        if len(bought_f) == 1:
            q["bought"] = bought_f[0]
        elif bought_f:
            q["bought"] = {"$all": bought_f}
    if today:
        q["seed"] = _today_daily_seed_match()

    return q


@_instrument("list_runs")
def list_runs(
    character: str | None = None,
    win: str | None = None,
    username: str | None = None,
    winrate_min: float | None = None,
    winrate_max: float | None = None,
    seed: str | None = None,
    sort: str | None = None,
    build_id: str | None = None,
    build_ids: str | None = None,
    players: str | None = None,
    game_mode: str | None = None,
    ascension: int | None = None,
    ascension_min: int | None = None,
    ascension_max: int | None = None,
    card: str | None = None,
    relic: str | None = None,
    shop: str | None = None,
    today: bool = False,
    page: int = 1,
    limit: int = 50,
    include_hidden: bool = False,
    has_replay: bool | None = None,
    competitive: str | None = None,
    competitive_bracket: str | None = None,
) -> dict:
    """Paginated, filterable run list. Mirrors the /api/runs/list SQLite path.

    include_hidden is for the admin console only; public callers leave it False
    so admin-flagged cheated runs stay out of the run browser."""
    coll = _get_collection()
    q = _run_filter(
        character=character,
        win=win,
        username=username,
        winrate_min=winrate_min,
        winrate_max=winrate_max,
        seed=seed,
        build_id=build_id,
        build_ids=build_ids,
        players=players,
        game_mode=game_mode,
        ascension=ascension,
        ascension_min=ascension_min,
        ascension_max=ascension_max,
        card=card,
        relic=relic,
        shop=shop,
        today=today,
        include_hidden=include_hidden,
        has_replay=has_replay,
        competitive=competitive,
        competitive_bracket=competitive_bracket,
    )
    if q is None:
        return {
            "runs": [],
            "total": 0,
            "page": max(page, 1),
            "per_page": max(1, min(limit, 100)),
            "total_pages": 0,
            "total_is_lower_bound": False,
        }

    sort_map = {
        "time_asc": [("run_time", 1)],
        "time_desc": [("run_time", -1)],
        "ascension_desc": [("ascension", -1), ("run_time", 1)],
        "date": [("submitted_at", -1)],
    }
    sort_clause = sort_map.get(sort or "date", [("submitted_at", -1)])

    # Counting was the hidden cost: count_documents({}) walks all 216k+
    # heavyweight docs (~8s). Unfiltered uses the instant metadata count;
    # filtered counts get a time budget and fall back to a capped lower
    # bound the frontend labels "more than 10,000".
    count_unavailable = False
    if q:
        try:
            total, total_is_lower_bound = count_with_budget(coll, q)
        except OperationFailure as exc:
            if not _is_time_limit(exc):
                raise
            total, total_is_lower_bound, count_unavailable = 0, True, True
    else:
        total = coll.estimated_document_count()
        total_is_lower_bound = False
    per_page = max(1, min(limit, 100))
    offset = (max(page, 1) - 1) * per_page
    cursor = (
        coll.find(q, _projection_row(), max_time_ms=LIST_MAX_TIME_MS)
        .sort(sort_clause)
        .skip(offset)
        .limit(per_page)
    )
    runs = [_row_to_dict(r) for r in cursor]
    if count_unavailable:
        total = offset + len(runs) + (1 if len(runs) == per_page else 0)

    return {
        "runs": runs,
        "total": total,
        "page": max(page, 1),
        "per_page": per_page,
        "total_pages": (total + per_page - 1) // per_page,
        "total_is_lower_bound": total_is_lower_bound,
    }


@_instrument("set_run_hidden")
def set_run_hidden(run_hash: str, hidden: bool, reason: str | None = None) -> dict:
    """Flag or unflag every doc sharing this run_hash as ineligible. Hidden runs
    stay in the collection but drop out of leaderboards, /charts, the stats, and
    the run list on the next read. The materialized leaderboard/stats summaries
    clear the run on their next ~60s rebuild. Returns how many docs changed.
    Unhiding also clears any auto-hide reason — an accepted appeal leaves no
    cheat marker behind."""
    coll = _get_collection()
    query = {"$or": [{"_id": run_hash}, {"run_hash": run_hash}]}
    # Single-player runs key on _id (= run hash) with no run_hash field;
    # multiplayer runs share a run_hash field across per-player docs. Match either.
    rows = list(
        coll.find(
            query,
            {
                "hidden": 1,
                "character": 1,
                "win": 1,
                "was_abandoned": 1,
                "ascension": 1,
                "user_id": 1,
                "steam_id": 1,
            },
        )
    )
    if hidden:
        update: dict = {"$set": {"hidden": True}}
        if reason:
            update["$set"]["hidden_reason"] = reason
    else:
        update = {"$unset": {"hidden": "", "hidden_reason": "", "hidden_before": ""}}
    result = coll.update_many(query, update)
    for row in rows:
        if bool(row.get("hidden")) != hidden:
            bump_stats_counters(row, -1 if hidden else 1)
    hashes = sorted({run_hash, *(str(r["_id"]) for r in rows if r.get("_id"))})
    evict_run_pages(hashes)
    player_stats_cache.forget_owners(rows)
    return {
        "matched": result.matched_count,
        "modified": result.modified_count,
        "hashes": hashes,
    }


def evict_run_pages(hashes: list[str]) -> None:
    """Drop the cached share-page payloads for these hashes so a hide or
    unhide is visible on the next request instead of after the 15 minute
    Redis TTL, and expire the cached leaderboard pages they may sit on."""
    from . import cache, cache_stamp

    for h in hashes:
        try:
            cache.delete(f"run:{h}")
        except Exception:
            logger.warning("run cache evict failed for %s", h, exc_info=True)
    cache_stamp.bump(cache_stamp.LEADERBOARD)


def rehide_one_turn_boss_runs(dry_run: bool = False) -> dict:
    """Backfill for the one-turn-boss cheat signal: sweep already-stored runs
    (submit-time detection only covers new uploads) and hide every run that
    cleared a boss in a single turn. The Mongo prefilter is loose (any boss
    room with turns_taken 1, hidden runs excluded); the shared detector then
    applies the real rule per doc — a turn-1 death at the run's final boss is
    legitimate and stays visible. Returns counts; dry_run only reports."""
    from .cheat_detect import one_turn_bosses

    coll = _get_collection()
    histories = {
        doc["_id"]: (doc.get("blob") or {}).get("map_point_history")
        for doc in _blob_collection().find(
            {
                "blob.map_point_history": {
                    "$elemMatch": {
                        "$elemMatch": {
                            "rooms": {
                                "$elemMatch": {
                                    "room_type": {"$regex": "^boss$", "$options": "i"},
                                    "turns_taken": 1,
                                }
                            }
                        }
                    }
                }
            },
            {"blob.map_point_history": 1},
        )
    }
    ids = list(histories)
    docs: list[dict] = []
    for i in range(0, len(ids), 300):
        docs.extend(
            coll.find(
                {"_id": {"$in": ids[i : i + 300]}, "hidden": {"$ne": True}},
                {"win": 1, "run_hash": 1},
            )
        )
    checked = 0
    hidden_runs: list[str] = []
    done: set[str] = set()
    for doc in docs:
        checked += 1
        run_hash = doc.get("run_hash") or doc["_id"]
        if run_hash in done:
            continue
        reasons = one_turn_bosses(
            {"map_point_history": histories.get(doc["_id"]), "win": doc.get("win")}
        )
        if not reasons:
            continue
        done.add(run_hash)
        hidden_runs.append(run_hash)
        if not dry_run:
            set_run_hidden(run_hash, True, reason="auto:" + ",".join(reasons[:4]))
            logger.info("auto-hid one-turn-boss run %s: %s", run_hash, reasons[:4])
    return {"candidates": checked, "hidden": len(hidden_runs), "hashes": hidden_runs}


def rehide_impossible_time_runs(dry_run: bool = False) -> dict:
    """Backfill for the win-time signals: sweep stored wins that finished
    under the minimum or faster than the per-floor floor (submit-time
    detection only covers new uploads) and hide them with the reasons the
    detector gives. Returns counts; dry_run only reports."""
    from .cheat_detect import MIN_SECONDS_PER_FLOOR, MIN_WIN_SECONDS, detect_cheats

    ceiling = max(MIN_WIN_SECONDS, 60 * MIN_SECONDS_PER_FLOOR)
    coll = _get_collection()
    cursor = coll.find(
        {
            "hidden": {"$ne": True},
            "win": {"$in": [1, True]},
            "run_time": {"$gt": 0, "$lt": ceiling},
        },
        {"run_hash": 1, "run_time": 1, "floors_reached": 1},
    )
    checked = 0
    hidden_runs: list[str] = []
    for doc in cursor:
        checked += 1
        reasons = [
            r
            for r in detect_cheats(
                {
                    "win": True,
                    "run_time": doc.get("run_time"),
                    "floors_reached": doc.get("floors_reached"),
                }
            )
            if r.startswith("impossible_")
        ]
        if not reasons:
            continue
        run_hash = doc.get("run_hash") or doc["_id"]
        hidden_runs.append(run_hash)
        if not dry_run:
            set_run_hidden(run_hash, True, reason="auto:" + ",".join(reasons[:4]))
            logger.info("auto-hid impossible-time run %s: %s", run_hash, reasons[:4])
    return {"candidates": checked, "hidden": len(hidden_runs), "hashes": hidden_runs}


def unhide_relaxed_time_runs(apply: bool = False) -> dict:
    """Give back the wins the old 15 minute cutoff auto-hid that the current
    rules allow. Only touches runs whose stored reason is nothing but the
    time signals, and only when the detector passes the stored run today;
    moderator hides, owner hides and every other auto reason stay hidden."""
    from .cheat_detect import detect_cheats

    coll = _get_collection()
    cursor = coll.find(
        {
            "hidden": True,
            "win": {"$in": [1, True]},
            "run_time": {"$gte": 300, "$lt": 900},
        },
        {
            "run_time": 1,
            "floors_reached": 1,
            "game_mode": 1,
            "hidden_reason": 1,
            "relics.id": 1,
            "deck.id": 1,
            "player_count": 1,
        },
    )
    counts = {"candidates": 0, "other_reason": 0, "still_flagged": 0}
    hashes: list[str] = []
    time_only: list[dict] = []
    for doc in cursor:
        counts["candidates"] += 1
        reason = str(doc.get("hidden_reason") or "")
        parts = reason.removeprefix("auto:").split(",")
        if not reason.startswith("auto:impossible_time") or not all(
            part.startswith(("impossible_time:", "impossible_pace:")) for part in parts
        ):
            counts["other_reason"] += 1
            continue
        time_only.append(doc)
    histories = run_histories([doc["_id"] for doc in time_only])
    for doc in time_only:
        reason = str(doc.get("hidden_reason") or "")
        seat = {"relics": doc.get("relics"), "deck": doc.get("deck")}
        stored = {
            "win": True,
            "run_time": doc.get("run_time"),
            "floors_reached": doc.get("floors_reached"),
            "game_mode": doc.get("game_mode"),
            "map_point_history": histories.get(doc["_id"]) or [],
            "players": [seat] * max(1, int(doc.get("player_count") or 1)),
        }
        if detect_cheats(stored):
            counts["still_flagged"] += 1
            continue
        hashes.append(doc["_id"])
        if apply:
            set_run_hidden(doc["_id"], False)
            logger.info("unhid run %s (was %s)", doc["_id"], reason)
    return {**counts, "unhidden": len(hashes), "hashes": hashes}


def rehide_coop_card_solo_runs(dry_run: bool = False) -> dict:
    """Backfill for the co-op-card-in-solo cheat signal: sweep stored solo
    runs whose decks contain a co-op-only card (submit-time detection only
    covers new uploads). The Mongo prefilter matches deck ids against the
    catalog's co-op set case-insensitively; the shared detector then
    re-checks per doc off the blob's own player list. Returns counts;
    dry_run only reports."""
    from .cheat_detect import coop_cards_in_solo
    from .run_entity_stats import _multiplayer_card_ids

    coop_ids = _multiplayer_card_ids()
    if not coop_ids:
        return {"candidates": 0, "hidden": 0, "hashes": []}
    coll = _get_collection()
    cursor = coll.find(
        {
            "hidden": {"$ne": True},
            "player_count": 1,
            "deck.id": {"$in": sorted(coop_ids)},
        },
        {"deck.id": 1, "run_hash": 1},
    )
    checked = 0
    hidden_runs: list[str] = []
    for doc in cursor:
        checked += 1
        run_hash = doc.get("run_hash") or doc["_id"]
        reasons = coop_cards_in_solo({"players": [{"deck": doc.get("deck")}]}, coop_ids)
        if not reasons:
            continue
        hidden_runs.append(run_hash)
        if not dry_run:
            set_run_hidden(run_hash, True, reason="auto:" + ",".join(reasons[:4]))
            logger.info("auto-hid coop-card-solo run %s: %s", run_hash, reasons[:4])
    return {"candidates": checked, "hidden": len(hidden_runs), "hashes": hidden_runs}


def leaderboard(
    category: str = "fastest",
    character: str | None = None,
    players: str | None = None,
    game_mode: str | None = None,
    today: bool = False,
    page: int = 1,
    limit: int = 50,
    ascension_min: int | None = None,
    winrate_min: float | None = None,
    build_id: str | None = None,
) -> dict:
    """Wins-only leaderboard. Mirrors the /api/runs/leaderboard SQLite path.

    Read path:
      1. A stored board from leaderboard_summary when the request is one of
         the hot combos and the page fits in its rows: one find_one.
      2. Any other filter combination or page as a slice of the lake
         leaderboard table (lake_stats.leaderboard_slice).
      3. The live query, for today's daily board (it changes by the minute)
         and for a box that has no table yet.
    Runs hidden or deleted since the boards were built are dropped on read.
    """
    plain = ascension_min is None and winrate_min is None and build_id is None
    if not today:
        if plain:
            try:
                key = _leaderboard_key(
                    category=category,
                    character=character,
                    players=players,
                    game_mode=game_mode,
                )
                doc = _leaderboard_summary_coll().find_one({"_id": key})
                sliced = _slice_board(doc, page, limit) if doc else None
                if sliced is not None and not _gone_board_hashes(sliced["runs"]):
                    return sliced
            except Exception:
                pass
        try:
            sliced = _lake_board(
                category=category,
                character=character,
                players=players,
                game_mode=game_mode,
                page=page,
                limit=limit,
                ascension_min=ascension_min,
                winrate_min=winrate_min,
                build_id=build_id,
            )
            if sliced is not None:
                return sliced
        except Exception:
            logger.warning("lake leaderboard slice failed", exc_info=True)

    return _leaderboard_live(
        category=category,
        character=character,
        players=players,
        game_mode=game_mode,
        today=today,
        page=page,
        limit=limit,
        ascension_min=ascension_min,
        winrate_min=winrate_min,
        build_id=build_id,
    )


def _gone_board_hashes(runs: list[dict]) -> list[str]:
    """Run hashes on a stored board page (party seats included) that were
    hidden or deleted since the board was built, so a hidden run leaves
    every board on the next read instead of the next ingest."""
    hashes = {r.get("run_hash") for r in runs}
    for r in runs:
        hashes.update(m.get("run_hash") for m in r.get("party") or [])
    hashes.discard(None)
    if not hashes:
        return []
    visible = {
        d["_id"]
        for d in _get_collection().find(
            {
                "_id": {"$in": sorted(hashes)},
                "hidden": {"$ne": True},
                "deleted_at": None,
            },
            {"_id": 1},
        )
    }
    return sorted(hashes - visible)


def _lake_board(**filters) -> dict | None:
    from . import lake_stats

    exclude: list[str] = []
    sliced = None
    for _ in range(4):
        sliced = lake_stats.leaderboard_slice(**filters, exclude=exclude)
        if sliced is None:
            return None
        gone = _gone_board_hashes(sliced["runs"])
        if not gone:
            return sliced
        exclude.extend(gone)
    gone_set = set(exclude)
    sliced["runs"] = [
        r
        for r in sliced["runs"]
        if not gone_set
        & {r["run_hash"], *(m["run_hash"] for m in r.get("party") or [])}
    ]
    return sliced


def _slice_board(doc: dict, page: int, limit: int) -> dict | None:
    """One page out of a stored board, or None when the page runs past the
    rows the board holds (the live query answers that one)."""
    rows = doc.get("runs") or []
    total = int(doc.get("total") or 0)
    per_page = max(1, min(limit, 100))
    offset = (max(page, 1) - 1) * per_page
    if len(rows) < total and offset + per_page > len(rows):
        return None
    out = {k: v for k, v in doc.items() if k not in ("_id", "updated_at")}
    out["runs"] = rows[offset : offset + per_page]
    out["page"] = max(page, 1)
    out["per_page"] = per_page
    out["total_pages"] = (total + per_page - 1) // per_page
    return out


@_instrument("leaderboard_live")
def _leaderboard_live(
    category: str = "fastest",
    character: str | None = None,
    players: str | None = None,
    game_mode: str | None = None,
    today: bool = False,
    page: int = 1,
    limit: int = 50,
    ascension_min: int | None = None,
    winrate_min: float | None = None,
    build_id: str | None = None,
    max_time_ms: int = 1500,
) -> dict:
    """Live leaderboard query -- the original implementation, used directly
    by refresh_leaderboard_summary and as the fallback when the summary
    doesn't cover the requested combo (rare players/game_mode/today/page>1).

    `players` segregates single-player (player_count == 1) from
    multiplayer (player_count > 1) so a fast 5-room MP run doesn't
    sit alongside a fast solo speedrun in the same ladder.
    `game_mode` further filters to standard/daily/custom — custom seeds
    in particular invalidate speedrun comparisons, so the frontend
    surfaces this explicitly and defaults to standard.
    """
    coll = _get_collection()
    # ETL'd docs store win as 0/1 int; submit_run stores bool. Match both.
    # Exclude admin-flagged cheated runs (absent field = eligible).
    q: dict[str, Any] = {"win": {"$in": [True, 1]}, "hidden": {"$ne": True}}
    if character:
        q["character"] = character.upper()
    else:
        # Default (all-character) board: official characters only, so modded
        # characters can't appear on the public leaderboard.
        q["character"] = {"$in": list(OFFICIAL_CHARACTERS)}
    if players in ("single", "1"):
        q["player_count"] = 1
    elif players in ("2", "3"):
        q["player_count"] = int(players)
    elif players == "4":
        q["player_count"] = {"$gte": 4}
    elif players == "multi":
        q["player_count"] = {"$gt": 1}
    if game_mode:
        q["game_mode"] = game_mode
    if build_id:
        q["build_id"] = build_id
    # Clamp to the official ascension range (A10 is the game's cap); A11+ runs are
    # modded and must never top the ladder. Merge an explicit ascension_min in.
    if ascension_min is not None:
        q["ascension"] = {"$gte": max(int(ascension_min), 0), "$lte": 10}
    else:
        q["ascension"] = {"$gte": 0, "$lte": 10}
    if winrate_min is not None:
        # Skill bracket: restrict to runs whose submitter's overall win rate
        # clears the threshold (same per-user map + floor as the browse filter).
        rates = get_user_winrates()
        names = [
            name
            for name, (total, wins) in rates.items()
            if total >= WINRATE_MIN_RUNS and (wins / total * 100) >= winrate_min
        ]
        # names are username_lower keys, so match the normalized field.
        q["username_lower"] = {"$in": names}  # empty -> no matches, correct
    if today:
        q["seed"] = _today_daily_seed_match()

    if category == "highest_ascension":
        sort_clause = [("ascension", -1), ("run_time", 1)]
    else:
        sort_clause = [("run_time", 1)]

    # Counting was the hidden cost: count_documents({}) walks all 216k+
    # heavyweight docs (~8s). Unfiltered uses the instant metadata count;
    # filtered counts get a time budget and fall back to a capped lower
    # bound the frontend labels "more than 10,000". The hidden exclusion is
    # subtracted per _count_visible rather than kept in the count query:
    # hidden: {$ne: True} disqualifies the covering index and fetches every
    # candidate doc, a cost refresh_leaderboard_summary pays for all 24
    # combos every cycle.
    per_page = max(1, min(limit, 100))
    offset = (max(page, 1) - 1) * per_page
    list_max_time_ms = max(max_time_ms, LIST_MAX_TIME_MS)
    if players in ("single", "1"):
        total, total_is_lower_bound = count_with_budget(
            coll, q, max_time_ms=max_time_ms
        )
        cursor = (
            coll.find(q, _projection_row(), max_time_ms=list_max_time_ms)
            .sort(sort_clause)
            .skip(offset)
            .limit(per_page)
        )
        runs = [_row_to_dict(r) for r in cursor]
    else:
        total, total_is_lower_bound = 0, False
        coop_q = q
        if "player_count" not in q:
            total, total_is_lower_bound = count_with_budget(
                coll, {**q, "player_count": 1}, max_time_ms=max_time_ms
            )
            coop_q = {**q, "player_count": {"$gt": 1}}
        coop_total, coop_lb = _count_coop_runs(coll, coop_q, max_time_ms)
        total += coop_total
        total_is_lower_bound = total_is_lower_bound or coop_lb
        runs = _collapsed_live_page(
            coll, q, sort_clause, offset, per_page, list_max_time_ms
        )

    return {
        "runs": runs,
        "total": total,
        "page": max(page, 1),
        "per_page": per_page,
        "total_pages": (total + per_page - 1) // per_page,
        "total_is_lower_bound": total_is_lower_bound,
        "category": category,
    }


_COOP_KEY_FIELDS = ("seed", "played_at", "run_time", "player_count")


def _coop_run_key(doc: dict):
    """One key per run: a co-op run is stored as one document per seat, and
    the seats share seed, start time, run time and party size."""
    if (doc.get("player_count") or 1) <= 1:
        return doc.get("_id")
    return tuple(doc.get(f) for f in _COOP_KEY_FIELDS)


def _count_coop_runs(coll, query: dict, max_time_ms: int) -> tuple[int, bool]:
    """Distinct co-op runs matching the query. When the grouping runs out of
    time, seat documents over the party size come back flagged as a lower
    bound (a run never has more matching seats than players)."""
    pipeline = [
        {"$match": query},
        {"$group": {"_id": {f: f"${f}" for f in _COOP_KEY_FIELDS}}},
        {"$count": "n"},
    ]
    try:
        rows = list(coll.aggregate(pipeline, maxTimeMS=max_time_ms, allowDiskUse=True))
        return (int(rows[0]["n"]) if rows else 0, False)
    except ExecutionTimeout:
        pass
    except OperationFailure as exc:
        if getattr(exc, "code", None) != 50:
            raise
    docs, _ = count_with_budget(coll, query, max_time_ms=max_time_ms)
    size = query.get("player_count")
    return docs // (size if isinstance(size, int) and size > 1 else 4), True


def _collapsed_live_page(
    coll,
    q: dict,
    sort_clause: list,
    offset: int,
    per_page: int,
    max_time_ms: int = LIST_MAX_TIME_MS,
) -> list[dict]:
    """A page of the live ladder with each co-op run listed once (its first
    seat in ladder order, a named seat when one ties) and its party."""
    keys_only = {"username": 1, "ascension": 1, **{f: 1 for f in _COOP_KEY_FIELDS}}
    need = offset + per_page
    order: list = []
    chosen: dict = {}
    last = None
    scan = (
        coll.find(q, keys_only, max_time_ms=max_time_ms)
        .sort(sort_clause)
        .limit(need * 8 + 64)
    )
    for doc in scan:
        key = _coop_run_key(doc)
        place = (doc.get("ascension"), doc.get("run_time"))
        if key in chosen:
            if not chosen[key].get("username") and doc.get("username"):
                chosen[key] = doc
            continue
        if len(order) >= need and place != last:
            break
        if len(order) < need:
            order.append(key)
            chosen[key] = doc
            last = place
    ids = [chosen[k]["_id"] for k in order[offset:]]
    projection = {**_projection_row(), "seed": 1, "played_at": 1, "player_count": 1}
    full = {d["_id"]: d for d in coll.find({"_id": {"$in": ids}}, projection)}
    picked = [full[i] for i in ids if i in full]
    parties = _live_parties(
        coll, [d for d in picked if (d.get("player_count") or 1) > 1]
    )
    runs = []
    for doc in picked:
        key = _coop_run_key(doc)
        row = _row_to_dict(doc)
        row.pop("seed", None)
        row.pop("played_at", None)
        if key in parties:
            row["party"] = parties[key]
        runs.append(row)
    return runs


def _live_parties(coll, docs: list[dict]) -> dict:
    if not docs:
        return {}
    clauses = [
        {"win": {"$in": [True, 1]}, **{f: d.get(f) for f in _COOP_KEY_FIELDS}}
        for d in docs
    ]
    parties: dict = {}
    for seat in coll.find(
        {"$or": clauses, "hidden": {"$ne": True}},
        {"_id": 1, "character": 1, "username": 1, **{f: 1 for f in _COOP_KEY_FIELDS}},
    ):
        parties.setdefault(_coop_run_key(seat), []).append(
            {
                "run_hash": seat["_id"],
                "character": seat.get("character"),
                "username": seat.get("username"),
            }
        )
    for party in parties.values():
        party.sort(key=lambda m: m["run_hash"])
    return parties


def _ensure_hidden_wins_index(coll) -> None:
    try:
        coll.create_index(
            [
                ("win", ASCENDING),
                ("character", ASCENDING),
                ("game_mode", ASCENDING),
                ("player_count", ASCENDING),
                ("ascension", DESCENDING),
                ("run_time", ASCENDING),
            ],
            name=HIDDEN_WINS_INDEX,
            partialFilterExpression={"hidden": True},
        )
    except Exception:
        logger.warning("hidden_wins index build failed", exc_info=True)


def _background_index_specs() -> list[tuple[list, dict]]:
    return [
        (
            [("hidden", ASCENDING)]
            + [(field, ASCENDING) for field in _HIDDEN_BROWSE_KEYS],
            {"name": HIDDEN_BROWSE_INDEX, "partialFilterExpression": {"hidden": True}},
        ),
        (
            [("steam_id", ASCENDING), ("win", ASCENDING), ("run_time", ASCENDING)],
            {"name": STEAM_BEST_WIN_INDEX},
        ),
        (
            [
                ("user_id", ASCENDING),
                ("played_at", DESCENDING),
                ("submitted_at", DESCENDING),
            ],
            {"name": USER_PLAYED_INDEX},
        ),
        (
            [
                ("competitive", ASCENDING),
                ("competitive_bracket", ASCENDING),
                ("submitted_at", DESCENDING),
            ],
            {
                "name": "competitive_bracket",
                "partialFilterExpression": {"competitive": {"$exists": True}},
            },
        ),
        (
            [("build_id", ASCENDING), ("submitted_at", ASCENDING), ("_id", ASCENDING)],
            {"name": BUILD_EXPORT_INDEX},
        ),
        (
            [("deleted_at", ASCENDING)],
            {"name": SOFT_DELETED_INDEX, "partialFilterExpression": SOFT_DELETED},
        ),
        (
            [(field, ASCENDING) for field in LAKE_SCALARS_KEYS],
            {"name": LAKE_SCALARS_INDEX},
        ),
        # The replay list filtered by build (/api/replays?build_id=). Without
        # it Mongo reads every replay run, or every run of the build, to test
        # the other field, and the count and page time out. has_replay leads
        # the keys so the count is answered from the index alone.
        (
            [
                ("has_replay", ASCENDING),
                ("build_id", ASCENDING),
                ("submitted_at", DESCENDING),
            ],
            {
                "name": REPLAY_BUILD_INDEX,
                "partialFilterExpression": {"has_replay": True},
            },
        ),
    ]


def _ensure_background_indexes(coll) -> None:
    _ensure_hidden_wins_index(coll)
    for keys, options in _background_index_specs():
        try:
            coll.create_index(keys, **options)
        except Exception:
            logger.warning("%s index build failed", options["name"], exc_info=True)


def _covered_by_hidden_wins(query: dict) -> bool:
    if "win" not in query:
        return False
    for key, value in query.items():
        if key == "$or":
            if not all(
                isinstance(branch, dict) and set(branch) <= _HIDDEN_WINS_FIELDS
                for branch in value
            ):
                return False
        elif key not in _HIDDEN_WINS_FIELDS:
            return False
    return True


def _count_visible(coll, query: dict) -> int:
    """count_documents excluding hidden runs, index-only: count the full set,
    then subtract the hidden subset. Never put hidden: {$ne: True} straight
    into a large count — it disqualifies the covering index and fetches
    every candidate doc, which is what stalled submit enrichment into
    gateway 504s. The hidden count is pinned to the hidden_wins partial
    index whenever it covers the filter, because left to itself the planner
    picks a full-collection index for it and fetches every candidate."""
    global _hidden_wins_hint_warned
    total = coll.count_documents(query)
    hidden_query = {**query, "hidden": True}
    if _covered_by_hidden_wins(query):
        try:
            return total - coll.count_documents(hidden_query, hint=HIDDEN_WINS_INDEX)
        except OperationFailure:
            if not _hidden_wins_hint_warned:
                _hidden_wins_hint_warned = True
                logger.warning(
                    "hidden_wins hint rejected (index missing or still building); "
                    "counting unhinted"
                )
    return total - coll.count_documents(hidden_query)


def _own_bucket(row: dict) -> dict | None:
    """The leaderboard pool a run competes in: its character, party size
    (four or more is one pool), game mode and the official ascensions.
    None when the run is on no board."""
    asc = row.get("ascension") or 0
    if not 0 <= asc <= 10:
        return None
    size = row.get("player_count") or 1
    mode = row.get("game_mode")
    return {
        "character": row.get("character"),
        "player_count": {"$gte": 4} if size >= 4 else size,
        "game_mode": mode if mode else {"$in": [None, "standard"]},
        "ascension": {"$gte": 0, "$lte": 10},
    }


@_instrument("get_run_rank")
def get_run_rank(run_hash: str, category: str = "fastest") -> dict:
    """Rank of a single winning run on the board it appears on: its
    character, party size and game mode, ascensions 0 to 10. Hidden runs
    neither rank nor count as ahead, matching /leaderboard. Reads the lake
    leaderboard table when the run is in it (co-op runs count once there),
    else counts live."""
    coll = _get_collection()
    row = coll.find_one(
        {"_id": run_hash},
        {
            "win": 1,
            "character": 1,
            "run_time": 1,
            "ascension": 1,
            "hidden": 1,
            "player_count": 1,
            "game_mode": 1,
        },
    )
    if not row or not row.get("win") or row.get("hidden"):
        return {"rank": None}
    bucket = _own_bucket(row)
    if bucket is None:
        return {"rank": None}
    try:
        from . import lake_stats

        rank = lake_stats.leaderboard_rank(run_hash, category)
        if rank is not None:
            return {"rank": rank, "category": category}
    except Exception:
        logger.warning("lake rank failed", exc_info=True)

    board = "highest_ascension" if category == "highest_ascension" else "fastest"
    cache_key = f"run_rank:{board}:{run_hash}"
    cached = app_cache.get_json(cache_key)
    if isinstance(cached, int) and not isinstance(cached, bool):
        return {"rank": cached, "category": category}
    scope = {"win": {"$in": [True, 1]}, **bucket}
    asc = row.get("ascension") or 0
    if category == "highest_ascension":
        ahead = _count_visible(
            coll,
            {
                **{k: v for k, v in scope.items() if k != "ascension"},
                "$or": [
                    {"ascension": {"$gt": asc, "$lte": 10}},
                    {"ascension": asc, "run_time": {"$lt": row.get("run_time", 0)}},
                ],
            },
        )
    else:
        ahead = _count_visible(
            coll, {**scope, "run_time": {"$lt": row.get("run_time", 0)}}
        )
    app_cache.set_json(cache_key, ahead + 1, ttl_seconds=_RUN_RANK_TTL_SECONDS)
    return {"rank": ahead + 1, "category": category}


def _global_win_total(coll) -> int:
    cached = app_cache.get_json(_GLOBAL_WINS_KEY)
    if isinstance(cached, int) and not isinstance(cached, bool):
        return cached
    total = _count_visible(coll, {"win": {"$in": [True, 1]}})
    app_cache.set_json(_GLOBAL_WINS_KEY, total, ttl_seconds=_GLOBAL_WINS_TTL_SECONDS)
    return total


def _global_wins_ahead(coll, run_time: int) -> int:
    key = f"seed_rank:ahead:{run_time}"
    cached = app_cache.get_json(key)
    if isinstance(cached, int) and not isinstance(cached, bool):
        return cached
    ahead = _count_visible(
        coll, {"win": {"$in": [True, 1]}, "run_time": {"$lt": run_time}}
    )
    app_cache.set_json(key, ahead, ttl_seconds=_GLOBAL_WINS_TTL_SECONDS)
    return ahead


def _fastest_win_time(coll, steam_id: str, seed: str | None = None) -> int | None:
    """Run time of a player's fastest visible win, on one seed or overall.
    None when they have no such win."""
    query: dict = {
        "win": {"$in": [True, 1]},
        "hidden": {"$ne": True},
        "steam_id": steam_id,
    }
    if seed is not None:
        query["seed"] = seed

    def find() -> int | None:
        doc = coll.find_one(query, {"run_time": 1}, sort=[("run_time", 1)])
        return doc.get("run_time", 0) if doc else None

    return player_stats_cache.cached(
        player_stats_cache.steam_key(steam_id),
        "best_win" if seed is None else f"seed_win:{seed}",
        find,
    )


@_instrument("seed_rank_for")
def seed_rank_for(steam_id: str | None, seed: str, run_hash: str | None = None) -> dict:
    """The mod's seed + global standing (F9 panel and post-run card).

    Seed pool = completed (non-abandoned) runs sharing the seed; ranking is
    winning runs by run_time ASC, cross-character (a seed ladder is "who did
    best on this exact seed"). Global = the caller's best winning run on the
    all-runs fastest ladder. Rank fields are null when the caller has no
    winning run in that pool. With `run_hash`, `seed_rank` is that run's own
    place on the seed instead of the caller's best.
    """
    coll = _get_collection()
    base = {"seed": seed, "was_abandoned": {"$ne": True}}
    seed_total = _count_visible(coll, base)
    seed_wins = _count_visible(coll, {**base, "win": {"$in": [True, 1]}})

    seed_rank = None
    global_rank = None
    percentile = None
    if steam_id:
        mine = _fastest_win_time(coll, steam_id, seed)
        if mine is not None:
            seed_rank = (
                _count_visible(
                    coll,
                    {
                        "seed": seed,
                        "win": {"$in": [True, 1]},
                        "run_time": {"$lt": mine},
                    },
                )
                + 1
            )

        best = _fastest_win_time(coll, steam_id)
        global_total = _global_win_total(coll)
        if best is not None and global_total:
            global_rank = _global_wins_ahead(coll, best) + 1
            global_total = max(global_total, global_rank)
            percentile = round(global_rank * 100.0 / global_total, 1)
    else:
        global_total = _global_win_total(coll)

    if run_hash:
        seed_rank = None
        run = coll.find_one(
            {
                "_id": run_hash,
                "seed": seed,
                "win": {"$in": [True, 1]},
                "hidden": {"$ne": True},
            },
            {"run_time": 1},
        )
        if run:
            seed_rank = (
                _count_visible(
                    coll,
                    {
                        "seed": seed,
                        "win": {"$in": [True, 1]},
                        "run_time": {"$lt": run.get("run_time", 0)},
                    },
                )
                + 1
            )

    return {
        "seed": seed,
        "seed_total": seed_total,
        "seed_wins": seed_wins,
        "seed_rank": seed_rank,
        "global_rank": global_rank,
        "global_total": global_total,
        "percentile": percentile,
    }


def distinct_build_ids() -> list[str]:
    """Distinct build_id values from submitted runs, newest first."""
    coll = _get_collection()
    return sorted([v for v in coll.distinct("build_id") if v], reverse=True)


@_instrument("count_user_runs")
def count_user_runs(user_id: str) -> int:
    """How many visible runs an account has claimed; the profile's building
    placeholder shows it so a fresh bulk upload isn't a dead spinner."""
    from bson import ObjectId

    try:
        return _get_collection().count_documents(
            {
                "user_id": ObjectId(user_id),
                "deleted_at": None,
                "hidden": {"$ne": True},
            }
        )
    except Exception:
        return 0


def _encode_run_rows(rows: list[dict]) -> list[dict]:
    return [
        {
            k: {"$date": v.isoformat()} if isinstance(v, datetime) else v
            for k, v in row.items()
        }
        for row in rows
    ]


def _is_date(value) -> bool:
    return isinstance(value, dict) and set(value) == {"$date"}


def _decode_run_rows(rows: list[dict]) -> list[dict]:
    return [
        {
            k: datetime.fromisoformat(v["$date"]) if _is_date(v) else v
            for k, v in row.items()
        }
        for row in rows
    ]


def get_user_run_rows(user_id: str, limit: int = 2000) -> list[dict]:
    """One account's claimed run rows (newest first) for the profile insights
    walk: just the fields the community-stats accumulator needs per run.
    Hidden and deleted runs stay out so a moderated or removed run can't feed
    someone's personal stats."""
    return player_stats_cache.cached(
        player_stats_cache.user_key(user_id),
        f"run_rows:{max(1, limit)}",
        lambda: _find_user_run_rows(user_id, limit),
        encode=_encode_run_rows,
        decode=_decode_run_rows,
    )


@_instrument("get_user_run_rows")
def _find_user_run_rows(user_id: str, limit: int) -> list[dict]:
    from bson import ObjectId

    coll = _get_collection()
    cursor = (
        coll.find(
            {
                "user_id": ObjectId(user_id),
                "deleted_at": None,
                "hidden": {"$ne": True},
            },
            {
                "win": 1,
                "character": 1,
                "ascension": 1,
                "submitted_at": 1,
                "game_mode": 1,
                "player_count": 1,
                "build_id": 1,
                "played_at": 1,
            },
        )
        .sort("submitted_at", DESCENDING)
        .limit(max(1, limit))
    )
    # The run hash is the document _id (same as get_user_runs); there is no
    # run_hash field, so projecting one returns rows with no hash and the
    # insights walk sees zero runs.
    rows = []
    for r in cursor:
        r["run_hash"] = r.pop("_id")
        rows.append(r)
    return rows


_SLICE_AXES = {
    "character": "$character",
    "ascension": "$ascension",
    "build_id": "$build_id",
    "player_count": "$player_count",
}


def _slice_matches(
    axes: list,
    character: str | None,
    ascension: int | None,
    version: str | None,
    players: int | None,
) -> bool:
    """Whether a slice's (character, ascension, build_id, player_count)
    belongs to the requested filters; the same exact-match rules the Mongo
    $match used when it ran per slice."""
    stored_character, stored_ascension, stored_build, stored_players = axes
    if character and stored_character not in (
        character,
        f"CHARACTER.{character}",
        character.lower(),
        f"character.{character.lower()}",
    ):
        return False
    if ascension is not None and stored_ascension != ascension:
        return False
    if version and stored_build != version:
        return False
    if players is not None and stored_players != players:
        return False
    return True


def _own_runs_match(user_id: str) -> dict:
    from bson import ObjectId

    return {
        "user_id": ObjectId(user_id),
        "deleted_at": None,
        "hidden": {"$ne": True},
    }


def _slices(rows, entity: str, counters: tuple[str, ...]) -> list[list]:
    """Group rows as [character, ascension, build_id, player_count,
    {entity id: [counter, ...]}], one entry per slice."""
    grouped: dict[tuple, dict[str, list[int]]] = {}
    for r in rows:
        key = r.get("_id") or {}
        if not key.get(entity):
            continue
        tallies = grouped.setdefault(tuple(key.get(axis) for axis in _SLICE_AXES), {})
        counts = tallies.setdefault(key[entity], [0] * len(counters))
        for i, counter in enumerate(counters):
            counts[i] += r[counter]
    return [[*axes, tallies] for axes, tallies in grouped.items()]


@_instrument("get_user_card_pick_tallies")
def _user_card_pick_slices(user_id: str) -> list[list]:
    rows = _get_collection().aggregate(
        [
            {"$match": _own_runs_match(user_id)},
            {"$unwind": "$card_choices"},
            {
                "$group": {
                    "_id": {"card": "$card_choices.card_id", **_SLICE_AXES},
                    "offered": {"$sum": 1},
                    "picked": {"$sum": {"$cond": ["$card_choices.was_picked", 1, 0]}},
                }
            },
        ],
        allowDiskUse=True,
    )
    return _slices(rows, "card", ("offered", "picked"))


def get_user_card_pick_tallies(
    user_id: str,
    character: str | None = None,
    ascension: int | None = None,
    version: str | None = None,
    players: int | None = None,
) -> dict[str, dict]:
    """One account's card-reward offered/picked tallies across its claimed
    runs (the user_id linkage, unlike get_user_picks' submit-time steam_id).
    Keyed by card id as stored in card_choices. `character` narrows to that
    character's runs (both bare and CHARACTER.-prefixed storage forms).

    Every filter slice is summed from one per-player read, so the profile
    walk's slices share a single aggregation."""
    slices = player_stats_cache.cached(
        player_stats_cache.user_key(user_id),
        "card_picks",
        lambda: _user_card_pick_slices(user_id),
    )
    out: dict[str, dict] = {}
    for *axes, tallies in slices:
        if not _slice_matches(axes, character, ascension, version, players):
            continue
        for card_id, (offered, picked) in tallies.items():
            rec = out.setdefault(card_id, {"picked": 0, "offered": 0})
            rec["picked"] += picked
            rec["offered"] += offered
    return out


@_instrument("get_user_relic_run_counts")
def _user_relic_run_slices(user_id: str) -> list[list]:
    rows = _get_collection().aggregate(
        [
            {"$match": _own_runs_match(user_id)},
            {"$unwind": "$relics"},
            {"$group": {"_id": {"run": "$_id", "relic": "$relics.id", **_SLICE_AXES}}},
            {
                "$group": {
                    "_id": {
                        "relic": "$_id.relic",
                        **{axis: f"$_id.{axis}" for axis in _SLICE_AXES},
                    },
                    "runs": {"$sum": 1},
                }
            },
        ],
        allowDiskUse=True,
    )
    return _slices(rows, "relic", ("runs",))


def get_user_relic_run_counts(
    user_id: str,
    character: str | None = None,
    ascension: int | None = None,
    version: str | None = None,
    players: int | None = None,
) -> dict[str, int]:
    """Distinct claimed runs containing each relic, for the profile's
    relic carry-rate comparison. `character` narrows to that character's
    runs (both storage forms, like the card tallies)."""
    slices = player_stats_cache.cached(
        player_stats_cache.user_key(user_id),
        "relic_runs",
        lambda: _user_relic_run_slices(user_id),
    )
    out: dict[str, int] = {}
    for *axes, tallies in slices:
        if not _slice_matches(axes, character, ascension, version, players):
            continue
        for relic_id, (runs,) in tallies.items():
            out[relic_id] = out.get(relic_id, 0) + runs
    return out


@_instrument("get_user_picks")
def get_user_picks(steam_id: str) -> dict[str, dict]:
    """One player's own pick rates (by steam_id), no min-sample gate:
      - cards:    card-reward keep rate, from the flat card_choices array
                  (already scoped to the submitter at write time).
      - ancients: relic take rate at the 3-relic ancient offers, from
                  ancient_choice nested in map_point_history.
    Keyed by entity id (uppercase bare, as stored)."""
    coll = _get_collection()
    mine = {"steam_id": steam_id, "hidden": {"$ne": True}, "deleted_at": None}

    def tally(rows) -> dict[str, dict]:
        return {
            r["_id"]: {"picked": r["picked"], "offered": r["offered"]}
            for r in rows
            if r.get("_id")
        }

    cards = coll.aggregate(
        [
            {"$match": mine},
            {"$unwind": "$card_choices"},
            {
                "$group": {
                    "_id": "$card_choices.card_id",
                    "offered": {"$sum": 1},
                    "picked": {"$sum": {"$cond": ["$card_choices.was_picked", 1, 0]}},
                }
            },
        ],
        allowDiskUse=True,
    )

    # ancient_choice isn't a flat field - it's nested in map_point_history
    # (acts -> floors -> player_stats -> ancient_choice), so unwind down to it.
    # Bounded to one user's runs, so the nested unwind stays cheap. Mirrors the
    # community accumulation in community_stats.py: +1 offered per relic, +1
    # picked when was_chosen. Single-player accurate; in multiplayer this counts
    # every seat's offers in the run (map_point_history holds all players).
    A = "$map_point_history"
    legacy_ancients = coll.aggregate(
        [
            {"$match": {**mine, "ancient_choices": {"$exists": False}}},
            {"$unwind": A},  # acts -> one act (a list of floors)
            {"$unwind": A},  # floors -> one floor (a dict)
            {"$unwind": f"{A}.player_stats"},
            {"$unwind": f"{A}.player_stats.ancient_choice"},
            {
                "$group": {
                    "_id": f"{A}.player_stats.ancient_choice.TextKey",
                    "offered": {"$sum": 1},
                    "picked": {
                        "$sum": {
                            "$cond": [
                                f"{A}.player_stats.ancient_choice.was_chosen",
                                1,
                                0,
                            ]
                        }
                    },
                }
            },
        ],
        allowDiskUse=True,
    )

    ancients = _merge_offer_rows(
        coll.aggregate(
            _digest_offer_pipeline(mine, "ancient_choices"), allowDiskUse=True
        ),
        legacy_ancients,
    )
    return {"cards": tally(cards), "ancients": tally(ancients)}


def player_index_for_hash(data: dict, run_hash: str) -> int | None:
    """Which players[] entry a per-player share hash belongs to. Co-op runs
    store one doc per player and every sibling serves the same blob, so the
    page needs this to show the viewed player's character instead of the
    host's. Same key recipe as _submit_player_run; None when nothing matches
    (malformed blob, or a legacy hash scheme)."""
    try:
        for idx, p in enumerate(data.get("players") or []):
            key = (
                f"{data.get('seed', '')}:{p['character']}:{data.get('start_time', '')}:"
                f"{data.get('run_time', 0)}:{len(p.get('deck', []))}:{idx}"
            )
            if hashlib.sha256(key.encode()).hexdigest()[:16] == run_hash:
                return idx
    except Exception:
        pass
    return None


def primary_share_hash(data: dict) -> str | None:
    """The player-0 share hash recomputed from a submitted run blob.

    Multiplayer runs get one share hash per player (the hash key ends in
    player_idx), and every sibling page serves the same file, so crawlers
    see N identical pages. The player-0 hash is the canonical one; it is
    derivable from the blob alone with the same key _submit_player_run
    uses. None for single-player blobs (the requested hash IS primary)
    or anything malformed."""
    try:
        players = data.get("players") or []
        if len(players) < 2:
            return None
        p0 = players[0]
        key = (
            f"{data.get('seed', '')}:{p0['character']}:{data.get('start_time', '')}:"
            f"{data.get('run_time', 0)}:{len(p0.get('deck', []))}:0"
        )
        return hashlib.sha256(key.encode()).hexdigest()[:16]
    except Exception:
        return None


def get_username_for_hash(run_hash: str) -> str | None:
    """Look up the username associated with a single run hash."""
    doc = _get_collection().find_one({"_id": run_hash}, {"username": 1})
    return (doc or {}).get("username")


def get_share_meta_for_hash(run_hash: str) -> dict:
    """Username + hidden flag for the share page in one lookup, so the page
    can banner runs excluded from leaderboards and aggregates."""
    doc = _get_collection().find_one(
        {"_id": run_hash},
        {
            "username": 1,
            "hidden": 1,
            "hidden_reason": 1,
            "has_replay": 1,
            "competitive": 1,
            "competitive_bracket": 1,
            "competitive_reasons": 1,
        },
    )
    return {
        "exists": doc is not None,
        "username": (doc or {}).get("username"),
        "hidden": bool((doc or {}).get("hidden")),
        "hidden_reason": (doc or {}).get("hidden_reason"),
        "has_replay": bool((doc or {}).get("has_replay")),
        "competitive": (doc or {}).get("competitive"),
        "competitive_bracket": (doc or {}).get("competitive_bracket"),
        "competitive_reasons": (doc or {}).get("competitive_reasons") or [],
    }


@_instrument("find_sibling_hashes")
def find_sibling_hashes(run_hash: str) -> list[str]:
    """For a multiplayer run, find sibling player runs (same seed and party
    size). Solo and daily runs return nothing: on a shared daily seed "same
    seed" is every other player's run, and the caller copies a sibling's
    file in as this run's blob."""
    coll = _get_collection()
    row = coll.find_one(
        {"_id": run_hash}, {"seed": 1, "player_count": 1, "game_mode": 1}
    )
    if not row or not row.get("seed"):
        return []
    if (row.get("player_count") or 1) <= 1:
        return []
    if (row.get("game_mode") or "standard").lower() == "daily":
        return []
    siblings = coll.find(
        {
            "seed": row["seed"],
            "player_count": row.get("player_count"),
            "_id": {"$ne": run_hash},
        },
        {"_id": 1},
    ).limit(20)
    return [s["_id"] for s in siblings]


# ── Competitive / comparison queries ────────────────────────────────────


@_instrument("get_daily_leaderboard")
def get_daily_leaderboard(username: str | None = None) -> dict:
    """Today's top daily climb wins, plus the requesting user's rank."""
    coll = _get_collection()
    base = {
        "win": {"$in": [True, 1]},
        "game_mode": "daily",
        "seed": _today_daily_seed_match(),
        # Official content only, like the other ladders (A10 cap, real characters).
        "ascension": {"$gte": 0, "$lte": 10},
        "character": {"$in": list(OFFICIAL_CHARACTERS)},
        # Soft-deleted runs never board (equality keeps counts index-friendly).
        "deleted_at": None,
    }
    # Cheated/moderated runs leaked onto profiles until 2026-08-17: finds
    # exclude hidden directly, counts stay subtractive (_count_visible).
    visible = {**base, "hidden": {"$ne": True}}

    top_10 = list(coll.find(visible, _projection_row()).sort("run_time", 1).limit(10))
    total = _count_visible(coll, base)

    runs = []
    for r in top_10:
        row = _row_to_dict(r)
        row["is_current_user"] = bool(
            username and (row.get("username") or "").lower() == username.lower()
        )
        runs.append(row)

    user_rank = None
    if username:
        user_run = coll.find_one(
            {**visible, "username_lower": username.lower()},
            {"run_time": 1},
            sort=[("run_time", 1)],
        )
        if user_run:
            user_rank = (
                _count_visible(
                    coll, {**base, "run_time": {"$lt": user_run["run_time"]}}
                )
                + 1
            )

    return {"runs": runs, "user_rank": user_rank, "total_today": total}


@_instrument("get_run_rank_scoped")
def get_run_rank_scoped(
    run_hash: str,
    category: str = "fastest",
    game_mode: str | None = None,
    players: str | None = None,
    today_only: bool = False,
) -> dict:
    """Rank of a run within a scoped leaderboard. Extends get_run_rank
    with optional game_mode, players, and today-only filters."""
    cache_key = (
        f"run_rank_scoped:{run_hash}:{category}:{game_mode or ''}:"
        f"{players or ''}:{int(today_only)}"
    )
    cached = app_cache.get_json(cache_key)
    if isinstance(cached, dict) and "rank" in cached:
        return cached
    coll = _get_collection()
    row = coll.find_one(
        {"_id": run_hash},
        {"win": 1, "character": 1, "run_time": 1, "ascension": 1, "hidden": 1},
    )
    if not row or not row.get("win") or row.get("hidden"):
        return {"rank": None, "total": 0}

    scope: dict[str, Any] = {"win": {"$in": [True, 1]}}
    if not today_only:
        scope["character"] = row["character"]
    if game_mode:
        scope["game_mode"] = game_mode
    if players == "single":
        scope["player_count"] = 1
    elif players == "multi":
        scope["player_count"] = {"$gt": 1}
    if today_only:
        scope["seed"] = _today_daily_seed_match()

    if category == "highest_ascension":
        ahead_q = {
            **scope,
            "$or": [
                {"ascension": {"$gt": row.get("ascension", 0)}},
                {
                    "ascension": row.get("ascension", 0),
                    "run_time": {"$lt": row.get("run_time", 0)},
                },
            ],
        }
    else:
        ahead_q = {**scope, "run_time": {"$lt": row.get("run_time", 0)}}

    ahead = _count_visible(coll, ahead_q)
    total = _count_visible(coll, scope)
    out = {"rank": ahead + 1, "total": total}
    ttl = _RUN_RANK_TODAY_TTL_SECONDS if today_only else _RUN_RANK_TTL_SECONDS
    app_cache.set_json(cache_key, out, ttl_seconds=ttl)
    return out


@_instrument("get_win_rate_comparison")
def get_win_rate_comparison(username: str) -> list[dict]:
    """Per-character win rate for the user vs community average."""
    coll = _get_collection()

    user_chars = list(
        coll.aggregate(
            [
                {
                    "$match": {
                        "username_lower": username.lower(),
                        "hidden": {"$ne": True},
                        "deleted_at": None,
                    }
                },
                {
                    "$group": {
                        "_id": "$character",
                        "total": {"$sum": 1},
                        "wins": {"$sum": {"$cond": ["$win", 1, 0]}},
                    }
                },
            ],
            allowDiskUse=True,
        )
    )

    summary = _summary_coll().find_one({"_id": "global"})
    community_chars = {}
    if summary and "characters" in summary:
        for c in summary["characters"]:
            community_chars[c["character"]] = c.get("win_rate", 0)

    result = []
    for uc in user_chars:
        char = uc["_id"]
        if char not in OFFICIAL_CHARACTERS or uc["total"] < 5:
            continue
        user_wr = round(uc["wins"] / uc["total"] * 100, 1) if uc["total"] > 0 else 0
        result.append(
            {
                "character": char,
                "user_win_rate": user_wr,
                "community_win_rate": community_chars.get(char, 0),
                "user_wins": uc["wins"],
                "user_total": uc["total"],
            }
        )

    result.sort(key=lambda x: x["user_total"], reverse=True)
    return result


# ── User run ownership ──────────────────────────────────────────────────


def get_user_runs(
    user_id: str,
    page: int = 1,
    limit: int = 50,
    **filters,
) -> dict:
    coll = _get_collection()
    from bson import ObjectId

    q = _run_filter(include_hidden=True, **filters) if filters else {}
    if q is None:
        return {"runs": [], "total": 0, "page": page, "limit": limit}
    match = {**q, "user_id": ObjectId(user_id), "deleted_at": None}
    total = coll.count_documents(match)
    page = max(1, page)
    limit = max(1, limit)
    skip = (page - 1) * limit

    # Include-projection of exactly the fields emitted below — the old
    # {"raw": 0} exclude hauled full docs (deck, card_choices,
    # map_point_history) to serve ~11 scalars per row.
    proj = {
        "character": 1,
        "win": 1,
        "was_abandoned": 1,
        "ascension": 1,
        "game_mode": 1,
        "player_count": 1,
        "floors_reached": 1,
        "killed_by": 1,
        "username": 1,
        "submitted_at": 1,
        "played_at": 1,
        "hidden": 1,
        "hidden_reason": 1,
        **_KEY_PICK_FIELDS,
    }
    # Played order, not upload order — a backlog upload lands hundreds of old
    # runs with fresh submitted_at and used to bury the actual latest run.
    # Legacy docs without played_at (pre-backfill) sort after, by upload time.
    rows = list(
        coll.find(match, proj)
        .sort([("played_at", DESCENDING), ("submitted_at", DESCENDING)])
        .skip(skip)
        .limit(limit)
    )

    runs = []
    for r in rows:
        runs.append(
            {
                "run_hash": r["_id"],
                "character": r.get("character"),
                "win": r.get("win"),
                "was_abandoned": r.get("was_abandoned"),
                "ascension": r.get("ascension"),
                "game_mode": r.get("game_mode"),
                "player_count": r.get("player_count"),
                "floors_reached": r.get("floors_reached"),
                "killed_by": r.get("killed_by"),
                "username": r.get("username"),
                "submitted_at": r.get("submitted_at"),
                "played_at": r.get("played_at") or r.get("submitted_at"),
                "hidden": bool(r.get("hidden")),
                "hidden_reason": r.get("hidden_reason"),
                **_with_key_picks(
                    {
                        "deck": r.get("deck"),
                        "relics": r.get("relics"),
                        "boss_rooms": r.get("boss_rooms"),
                    }
                ),
            }
        )

    return {"runs": runs, "total": total, "page": page, "limit": limit}


def _undelete_on_reupload(coll, run_hash: str, extra: dict | None = None) -> None:
    """Clear a soft delete when the owner re-uploads the same run file.
    Guarded on deleted_at being set so the common duplicate (never-deleted)
    is a no-op matching zero docs."""
    coll.update_one(
        {"_id": run_hash, "deleted_at": {"$ne": None}, **(extra or {})},
        {"$unset": {"deleted_at": ""}},
    )


OWNER_HIDDEN = "owner"
MODERATOR_HIDDEN = "moderator"


def _tombstones():
    return _get_collection().database["run_tombstones"]


RUN_DELETIONS = "run_deletions"


def record_run_deletion(run_hash: str, source: str, db=None) -> None:
    """Note a run deleted for good, so a restore from the R2 run archive
    leaves it out. Best effort: a failed note never blocks the delete."""
    try:
        if db is None:
            db = _get_collection().database
        db[RUN_DELETIONS].update_one(
            {"_id": run_hash},
            {"$set": {"deleted_at": datetime.now(timezone.utc), "source": source}},
            upsert=True,
        )
    except Exception:
        logger.warning("run deletion note failed for %s", run_hash, exc_info=True)


def moderation_tombstone(run_hash: str) -> str | None:
    """The reason a moderator hid this run before its owner deleted it, or
    None. A failed lookup reads as no tombstone so it never blocks an upload."""
    try:
        doc = _tombstones().find_one({"_id": run_hash}, {"reason": 1})
    except Exception:
        logger.warning("tombstone lookup failed for %s", run_hash, exc_info=True)
        return None
    if not doc:
        return None
    return str(doc.get("reason") or MODERATOR_HIDDEN)


def drop_moderation_tombstones(run_hashes: list[str]) -> int:
    """Forget the tombstones for runs a moderator has let back in, so a later
    delete and upload of the same file is treated as a new run."""
    hashes = [h for h in run_hashes if h]
    if not hashes:
        return 0
    try:
        return _tombstones().delete_many({"_id": {"$in": hashes}}).deleted_count
    except Exception:
        logger.warning("tombstone cleanup failed for %s", hashes, exc_info=True)
        return 0


def _is_moderator_hidden(run: dict) -> bool:
    reason = str(run.get("hidden_reason") or "")
    return (
        bool(run.get("hidden"))
        and reason != OWNER_HIDDEN
        and not reason.startswith("auto:")
    )


def set_run_hidden_by_owner(run_hash: str, user: dict, hidden: bool) -> dict:
    """Hide or unhide one of the caller's own runs. A run a moderator hid stays
    out of the owner's reach, so an appeal still goes through an admin."""
    coll = _get_collection()
    run = coll.find_one(
        {"_id": run_hash},
        {"user_id": 1, "steam_id": 1, "hidden": 1, "hidden_reason": 1},
    )
    if not run:
        return {"error": "Run not found"}

    from .replays_db import owns_run

    if not owns_run(run, user):
        return {"error": "You do not own this run"}
    if run.get("hidden") and run.get("hidden_reason") != OWNER_HIDDEN:
        return {"error": "This run was hidden by a moderator"}
    if bool(run.get("hidden")) == hidden:
        return {"success": True, "hidden": hidden}
    set_run_hidden(run_hash, hidden, OWNER_HIDDEN if hidden else None)
    return {"success": True, "hidden": hidden}


def delete_run_permanently(run_hash: str, user: dict) -> dict:
    """Remove one of the caller's own runs for good: the run doc, its blob, the
    file on disk and its replay. The live stats counters give the run back and
    the lake drops it on the next ingest. A later upload of the same file
    comes in as a new run, except that a run a moderator hid leaves a
    tombstone so the new copy comes in hidden for the same reason."""
    coll = _get_collection()
    run = coll.find_one(
        {"_id": run_hash},
        {
            "user_id": 1,
            "steam_id": 1,
            "hidden": 1,
            "hidden_reason": 1,
            "deleted_at": 1,
            "character": 1,
            "win": 1,
            "was_abandoned": 1,
            "ascension": 1,
            "competitive": 1,
            "competitive_bracket": 1,
            "seed": 1,
            "played_at": 1,
        },
    )
    if not run:
        return {"error": "Run not found"}

    from .replays_db import owns_run

    if not owns_run(run, user):
        return {"error": "You do not own this run"}

    if not _remove_run(run):
        return {"error": "Run not found"}
    return {"success": True}


def _remove_run(run: dict, guard: dict | None = None) -> bool:
    """Drop a run doc and everything stored beside it. The guard narrows the
    delete so a doc that changed since it was read is left alone."""
    run_hash = run["_id"]
    if _is_moderator_hidden(run):
        _tombstones().update_one(
            {"_id": run_hash},
            {
                "$set": {
                    "reason": run.get("hidden_reason") or MODERATOR_HIDDEN,
                    "deleted_at": datetime.now(timezone.utc),
                }
            },
            upsert=True,
        )
    removed = _get_collection().delete_one({"_id": run_hash, **(guard or {})})
    if not removed.deleted_count:
        return False
    if run.get("competitive"):
        try:
            from . import competitive_starts

            competitive_starts.run_removed(run)
        except Exception:
            logger.warning("competitive forfeit failed for %s", run_hash, exc_info=True)
    if not run.get("hidden") and not run.get("deleted_at"):
        bump_stats_counters(run, -1)
    record_run_deletion(run_hash, "owner")
    _blob_collection().delete_one({"_id": run_hash})
    try:
        from .replays_db import _coll as _replays

        _replays().delete_one({"_id": run_hash})
    except Exception:
        logger.warning("replay delete failed for %s", run_hash, exc_info=True)
    try:
        (_data_dir / "runs" / f"{run_hash}.json").unlink(missing_ok=True)
    except OSError:
        logger.warning("run file delete failed for %s", run_hash, exc_info=True)
    evict_run_pages([run_hash])
    player_stats_cache.forget_owners([run])
    return True


# ── saved charts (chart builder) ─────────────────────────────────────────

_saved_charts_coll = None


def _get_saved_charts_collection():
    """Lazy saved_charts collection; indexes on owner and public+created_at."""
    global _client, _saved_charts_coll
    if _saved_charts_coll is not None:
        return _saved_charts_coll
    _get_collection()
    _saved_charts_coll = _client.get_default_database().saved_charts
    _saved_charts_coll.create_index([("owner_steam_id", ASCENDING)])
    _saved_charts_coll.create_index([("public", ASCENDING), ("created_at", DESCENDING)])
    return _saved_charts_coll


def create_saved_chart(owner_steam_id: str, title: str, spec: dict) -> dict:
    """Insert one saved chart. Retries the 10-char url-safe id on the rare
    duplicate-key collision."""
    coll = _get_saved_charts_collection()
    now = datetime.now(timezone.utc)
    for _ in range(5):
        doc = {
            "_id": _chart_id(),
            "owner_steam_id": owner_steam_id,
            "title": title,
            "spec": spec,
            "public": False,
            "created_at": now,
            "updated_at": now,
            "views": 0,
        }
        try:
            coll.insert_one(dict(doc))
            return doc
        except DuplicateKeyError:
            continue
    raise RuntimeError("could not allocate a saved-chart id")


def _chart_id() -> str:
    return secrets.token_urlsafe(7)


def get_saved_chart(chart_id: str) -> dict | None:
    return _get_saved_charts_collection().find_one({"_id": chart_id})


def count_saved_charts(owner_steam_id: str) -> int:
    return _get_saved_charts_collection().count_documents(
        {"owner_steam_id": owner_steam_id}
    )


def list_saved_charts_for_owner(owner_steam_id: str) -> list[dict]:
    return list(
        _get_saved_charts_collection()
        .find({"owner_steam_id": owner_steam_id})
        .sort([("created_at", DESCENDING)])
    )


def list_public_saved_charts(limit: int) -> list[dict]:
    return list(
        _get_saved_charts_collection()
        .find({"public": True})
        .sort([("created_at", DESCENDING)])
        .limit(limit)
    )


def update_saved_chart(chart_id: str, owner_steam_id: str, fields: dict) -> dict | None:
    """Owner-scoped partial update; None when the chart doesn't exist or
    isn't the caller's."""
    updates: dict = {"$set": {"updated_at": datetime.now(timezone.utc)}}
    for key in ("title", "public", "spec"):
        if key in fields:
            updates["$set"][key] = fields[key]
    out = _get_saved_charts_collection().find_one_and_update(
        {"_id": chart_id, "owner_steam_id": owner_steam_id},
        updates,
        return_document=ReturnDocument.AFTER,
    )
    return out


def delete_saved_chart(chart_id: str, owner_steam_id: str) -> bool:
    out = _get_saved_charts_collection().delete_one(
        {"_id": chart_id, "owner_steam_id": owner_steam_id}
    )
    return out.deleted_count > 0


def increment_saved_chart_views(chart_id: str) -> None:
    _get_saved_charts_collection().update_one(
        {"_id": chart_id, "public": True}, {"$inc": {"views": 1}}
    )
