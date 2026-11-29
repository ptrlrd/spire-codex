"""User accounts backed by MongoDB.

Document shape:

    {
        "_id": ObjectId,
        "steam_id": "76561198...",   # unique when set (partial index)
        "discord_id": "123456...",   # unique when set (partial index)
        "twitch_id": "1234567",      # unique when set (partial index)
        "twitch_login": "somechannel",       # lowercase login = twitch.tv/<login>
        "twitch_display_name": "SomeChannel",
        "is_partner": True,          # curated; live partners float to the top of /live
        "username": "SomeName",
        "username_lower": "somename",  # unique when set (partial index)
        "email": "user@example.com",
        "username_changes": [ISODate(...)],  # timestamps, max 3 per 24h
        "created_at": ISODate(...),
        "updated_at": ISODate(...),
    }
"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timedelta, timezone

from bson import ObjectId
from pymongo import ASCENDING, MongoClient
from pymongo.errors import DuplicateKeyError, OperationFailure, PyMongoError

logger = logging.getLogger("spire-codex.users")

_client: MongoClient | None = None
_coll = None

_USERNAME_RE = re.compile(r"[^a-zA-Z0-9_\- ]")
_USERNAME_MAX = 32
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_USERNAME_CHANGES_PER_DAY = 3


def _get_collection():
    global _client, _coll
    if _coll is not None:
        return _coll

    url = os.environ.get("MONGO_URL", "").strip()
    if not url:
        raise RuntimeError("MONGO_URL not set")

    _client = MongoClient(
        url,
        w="majority",
        retryWrites=True,
        connectTimeoutMS=5000,
        serverSelectionTimeoutMS=5000,
    )
    _coll = _client.get_default_database().users
    _ensure_indexes(_coll)
    return _coll


def _ensure_indexes(coll) -> None:
    # These must be unique only when the field is actually set. A sparse
    # unique index is NOT enough: sparse only skips documents where the
    # field is absent, but both create paths write explicit nulls (a
    # Discord-only user has steam_id=None, a Steam-only user has
    # discord_id=None). Those nulls are indexed, so a sparse unique index
    # lets only ONE such document exist and the second collides with
    # E11000 dup key { steam_id: null }. A partial index keyed on
    # $type:"string" indexes only set values, exempting null/missing.
    _ensure_partial_unique(coll, "steam_id")
    _ensure_partial_unique(coll, "discord_id")
    _ensure_partial_unique(coll, "twitch_id")
    _ensure_partial_unique(coll, "username_lower")
    _ensure_lookup_index(coll, "overwolf_id", unique=True)
    _ensure_lookup_index(coll, "patreon_id", unique=False)


def _ensure_partial_unique(coll, field: str) -> None:
    """Create a partial unique index on `field`, migrating off the legacy
    sparse index if present. Idempotent and safe to run from every worker."""
    name = f"{field}_unique"
    existing = {idx["name"] for idx in coll.list_indexes()}
    if name in existing:
        return
    legacy = f"{field}_1"
    if legacy in existing:
        try:
            coll.drop_index(legacy)
        except OperationFailure:
            pass  # another worker won the race and already dropped it
    coll.create_index(
        [(field, ASCENDING)],
        name=name,
        unique=True,
        partialFilterExpression={field: {"$type": "string"}},
    )


def _ensure_lookup_index(coll, field: str, unique: bool) -> None:
    """Index `field` for lookups. The unique form covers set values only,
    skipping null, missing and the empty string an unlink leaves behind.
    A failed build is logged and never blocks the collection: duplicates
    already in the data would fail a unique build, and the check in the
    link code still covers those."""
    name = f"{field}_unique" if unique else f"{field}_lookup"
    options = (
        {"unique": True, "partialFilterExpression": {field: {"$gt": ""}}}
        if unique
        else {}
    )
    try:
        if name in {idx["name"] for idx in coll.list_indexes()}:
            return
        coll.create_index([(field, ASCENDING)], name=name, **options)
    except PyMongoError as exc:
        logger.warning("users index %s was not created: %s", name, exc)


def sanitize_username(raw: str) -> str | None:
    cleaned = _USERNAME_RE.sub("", raw.strip())[:_USERNAME_MAX].strip()
    return cleaned or None


def validate_email(email: str) -> bool:
    return bool(_EMAIL_RE.match(email.strip()))


def get_user_by_steam_id(steam_id: str) -> dict | None:
    """Look up a user by Steam ID without creating one. Used when a run is
    submitted with a steam_id so it can be linked to an existing account at
    submit time. Returns the doc with a stringified _id, or None."""
    if not steam_id:
        return None
    coll = _get_collection()
    existing = coll.find_one({"steam_id": steam_id})
    if existing:
        existing["_id"] = str(existing["_id"])
        return existing
    return None


def get_user_by_discord_id(discord_id: str) -> dict | None:
    """Look up a user by Discord ID without creating one. Mirror of
    get_user_by_steam_id for runs tagged with a discord_id."""
    if not discord_id:
        return None
    coll = _get_collection()
    existing = coll.find_one({"discord_id": discord_id})
    if existing:
        existing["_id"] = str(existing["_id"])
        return existing
    return None


def get_user_by_twitch_id(twitch_id: str) -> dict | None:
    """Look up a user by Twitch ID without creating one."""
    if not twitch_id:
        return None
    coll = _get_collection()
    existing = coll.find_one({"twitch_id": twitch_id})
    if existing:
        existing["_id"] = str(existing["_id"])
        return existing
    return None


def get_user_by_overwolf_id(overwolf_id: str) -> dict | None:
    """Look up a user by Overwolf ID without creating one."""
    if not overwolf_id:
        return None
    coll = _get_collection()
    existing = coll.find_one({"overwolf_id": overwolf_id})
    if existing:
        existing["_id"] = str(existing["_id"])
        return existing
    return None


def find_or_create_by_steam(steam_id: str, persona_name: str | None = None) -> dict:
    coll = _get_collection()
    now = datetime.now(timezone.utc)

    existing = coll.find_one({"steam_id": steam_id})
    if existing:
        existing["_id"] = str(existing["_id"])
        return existing

    username = sanitize_username(persona_name) if persona_name else None
    username_lower = username.lower() if username else None

    # If the persona name collides with an existing username, append digits
    if username_lower:
        username, username_lower = _deduplicate_username(coll, username, username_lower)

    doc = {
        "steam_id": steam_id,
        "discord_id": None,
        "username": username,
        "username_lower": username_lower,
        "email": None,
        "username_changes": [],
        "created_at": now,
        "updated_at": now,
    }

    try:
        result = coll.insert_one(doc)
        doc["_id"] = str(result.inserted_id)
    except DuplicateKeyError:
        # Concurrent creation -- the other request won, fetch their doc
        existing = coll.find_one({"steam_id": steam_id})
        if existing:
            existing["_id"] = str(existing["_id"])
            return existing
        raise

    return doc


def find_or_create_by_discord(
    discord_id: str,
    discord_username: str | None = None,
    email: str | None = None,
) -> dict:
    coll = _get_collection()
    now = datetime.now(timezone.utc)

    existing = coll.find_one({"discord_id": discord_id})
    if existing:
        existing["_id"] = str(existing["_id"])
        return existing

    username = sanitize_username(discord_username) if discord_username else None
    username_lower = username.lower() if username else None

    if username_lower:
        username, username_lower = _deduplicate_username(coll, username, username_lower)

    clean_email = email.strip() if email and validate_email(email) else None

    doc = {
        "steam_id": None,
        "discord_id": discord_id,
        "username": username,
        "username_lower": username_lower,
        "email": clean_email,
        "username_changes": [],
        "created_at": now,
        "updated_at": now,
    }

    try:
        result = coll.insert_one(doc)
        doc["_id"] = str(result.inserted_id)
    except DuplicateKeyError:
        existing = coll.find_one({"discord_id": discord_id})
        if existing:
            existing["_id"] = str(existing["_id"])
            return existing
        raise

    return doc


def find_or_create_by_twitch(
    twitch_id: str,
    twitch_login: str,
    twitch_display_name: str | None = None,
    email: str | None = None,
) -> dict:
    coll = _get_collection()
    now = datetime.now(timezone.utc)

    login = (twitch_login or "").lower()
    display = twitch_display_name or twitch_login

    existing = coll.find_one({"twitch_id": twitch_id})
    if existing:
        # A Twitch login can change; keep the stored one current so the
        # twitch.tv/<login> URL on /live stays correct.
        if existing.get("twitch_login") != login or (
            display and existing.get("twitch_display_name") != display
        ):
            coll.update_one(
                {"_id": existing["_id"]},
                {
                    "$set": {
                        "twitch_login": login,
                        "twitch_display_name": display,
                        "updated_at": now,
                    }
                },
            )
            existing["twitch_login"] = login
            existing["twitch_display_name"] = display
        existing["_id"] = str(existing["_id"])
        return existing

    username = sanitize_username(display) if display else None
    username_lower = username.lower() if username else None

    if username_lower:
        username, username_lower = _deduplicate_username(coll, username, username_lower)

    clean_email = email.strip() if email and validate_email(email) else None

    doc = {
        "steam_id": None,
        "discord_id": None,
        "twitch_id": twitch_id,
        "twitch_login": login,
        "twitch_display_name": display,
        "username": username,
        "username_lower": username_lower,
        "email": clean_email,
        "username_changes": [],
        "created_at": now,
        "updated_at": now,
    }

    try:
        result = coll.insert_one(doc)
        doc["_id"] = str(result.inserted_id)
    except DuplicateKeyError:
        existing = coll.find_one({"twitch_id": twitch_id})
        if existing:
            existing["_id"] = str(existing["_id"])
            return existing
        raise

    return doc


def get_user(user_id: str) -> dict | None:
    coll = _get_collection()
    try:
        doc = coll.find_one({"_id": ObjectId(user_id)})
    except Exception:
        return None
    if doc:
        doc["_id"] = str(doc["_id"])
    return doc


def get_user_by_username(username: str) -> dict | None:
    """Case-insensitive username lookup for the public player pages."""
    if not username or not username.strip():
        return None
    coll = _get_collection()
    doc = coll.find_one({"username_lower": username.strip().lower()})
    if doc:
        doc["_id"] = str(doc["_id"])
    return doc


def public_profile_names(usernames: list[str], limit: int = 100) -> list[str]:
    """Which of these usernames (lowercased) have a public player page."""
    keys = sorted(
        {u.strip().lower() for u in usernames if isinstance(u, str) and u.strip()}
    )[:limit]
    if not keys:
        return []
    cursor = _get_collection().find(
        {"username_lower": {"$in": keys}, "profile_private": {"$ne": True}},
        {"username_lower": 1},
    )
    return sorted(d["username_lower"] for d in cursor if d.get("username_lower"))


def set_profile_private(user_id: str, private: bool) -> dict:
    """Flip the public-profile flag. Runs stay on leaderboards either way
    (they're public by design); this only controls the /players page."""
    coll = _get_collection()
    coll.update_one(
        {"_id": ObjectId(user_id)},
        {"$set": {"profile_private": bool(private)}},
    )
    return {"profile_private": bool(private)}


def update_username(user_id: str, new_name: str) -> dict:
    coll = _get_collection()
    cleaned = sanitize_username(new_name)
    if not cleaned:
        return {"error": "Username is empty after sanitization"}

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=1)

    user = coll.find_one({"_id": ObjectId(user_id)})
    if not user:
        return {"error": "User not found"}

    recent_changes = [t for t in user.get("username_changes", []) if t > cutoff]
    if len(recent_changes) >= _USERNAME_CHANGES_PER_DAY:
        return {"error": "Username can only be changed 3 times per day"}

    lower = cleaned.lower()
    if lower == user.get("username_lower"):
        return {"error": "That is already your username"}

    try:
        result = coll.update_one(
            {"_id": ObjectId(user_id)},
            {
                "$set": {
                    "username": cleaned,
                    "username_lower": lower,
                    "updated_at": now,
                },
                "$push": {"username_changes": now},
            },
        )
    except DuplicateKeyError:
        return {"error": "Username is already taken"}

    if result.modified_count == 0:
        return {"error": "Update failed"}

    return {
        "success": True,
        "username": cleaned,
        "changes_remaining": _USERNAME_CHANGES_PER_DAY - len(recent_changes) - 1,
    }


def update_email(user_id: str, email: str) -> dict:
    coll = _get_collection()
    clean = email.strip()
    if not validate_email(clean):
        return {"error": "Invalid email format"}

    now = datetime.now(timezone.utc)
    result = coll.update_one(
        {"_id": ObjectId(user_id)},
        {"$set": {"email": clean, "updated_at": now}},
    )
    if result.matched_count == 0:
        return {"error": "User not found"}

    return {"success": True, "email": clean}


def get_user_by_patreon_id(patreon_id: str) -> dict | None:
    """Look up a user by Patreon ID without creating one (webhook path)."""
    if not patreon_id:
        return None
    coll = _get_collection()
    existing = coll.find_one({"patreon_id": patreon_id})
    if existing:
        existing["_id"] = str(existing["_id"])
        return existing
    return None


def link_patreon(user_id: str, patreon_id: str) -> dict:
    coll = _get_collection()
    conflict = coll.find_one(
        {"patreon_id": patreon_id, "_id": {"$ne": ObjectId(user_id)}}
    )
    if conflict:
        return {"error": "This Patreon account is already linked to another user"}
    result = coll.update_one(
        {"_id": ObjectId(user_id)},
        {
            "$set": {
                "patreon_id": patreon_id,
                "updated_at": datetime.now(timezone.utc),
            }
        },
    )
    if result.matched_count == 0:
        return {"error": "User not found"}
    return {"success": True}


def unlink_patreon(user_id: str) -> dict:
    """Disconnect Patreon, clearing the paid flag with it (the flag's only
    source of truth is the Patreon membership)."""
    return _unlink_identity(
        user_id,
        present="patreon_id",
        fields=["patreon_id", "is_paid"],
        label="Patreon",
    )


def set_paid(user_id: str, is_paid: bool) -> dict:
    """Supporter flag, driven by the Patreon link/webhook (never set by hand)."""
    coll = _get_collection()
    try:
        oid = ObjectId(user_id)
    except Exception:
        return {"error": "Invalid user id"}
    result = coll.update_one(
        {"_id": oid},
        {"$set": {"is_paid": bool(is_paid), "updated_at": datetime.now(timezone.utc)}},
    )
    if result.matched_count == 0:
        return {"error": "User not found"}
    return {"success": True}


def link_steam(user_id: str, steam_id: str) -> dict:
    coll = _get_collection()
    conflict = coll.find_one({"steam_id": steam_id, "_id": {"$ne": ObjectId(user_id)}})
    if conflict:
        return {"error": "This Steam account is already linked to another user"}

    try:
        result = coll.update_one(
            {"_id": ObjectId(user_id)},
            {
                "$set": {
                    "steam_id": steam_id,
                    "updated_at": datetime.now(timezone.utc),
                }
            },
        )
    except DuplicateKeyError:
        return {"error": "This Steam account is already linked to another user"}

    if result.matched_count == 0:
        return {"error": "User not found"}
    return {"success": True}


def link_discord(user_id: str, discord_id: str) -> dict:
    coll = _get_collection()
    conflict = coll.find_one(
        {"discord_id": discord_id, "_id": {"$ne": ObjectId(user_id)}}
    )
    if conflict:
        return {"error": "This Discord account is already linked to another user"}

    try:
        result = coll.update_one(
            {"_id": ObjectId(user_id)},
            {
                "$set": {
                    "discord_id": discord_id,
                    "updated_at": datetime.now(timezone.utc),
                }
            },
        )
    except DuplicateKeyError:
        return {"error": "This Discord account is already linked to another user"}

    if result.matched_count == 0:
        return {"error": "User not found"}
    return {"success": True}


def link_twitch(
    user_id: str,
    twitch_id: str,
    twitch_login: str,
    twitch_display_name: str | None = None,
) -> dict:
    coll = _get_collection()
    conflict = coll.find_one(
        {"twitch_id": twitch_id, "_id": {"$ne": ObjectId(user_id)}}
    )
    if conflict:
        return {"error": "This Twitch account is already linked to another user"}

    try:
        result = coll.update_one(
            {"_id": ObjectId(user_id)},
            {
                "$set": {
                    "twitch_id": twitch_id,
                    "twitch_login": (twitch_login or "").lower(),
                    "twitch_display_name": twitch_display_name or twitch_login,
                    "updated_at": datetime.now(timezone.utc),
                }
            },
        )
    except DuplicateKeyError:
        return {"error": "This Twitch account is already linked to another user"}

    if result.matched_count == 0:
        return {"error": "User not found"}
    return {"success": True}


_SIGNIN_FIELDS = ("steam_id", "discord_id", "twitch_id", "overwolf_id")


def _signin_count(user: dict) -> int:
    """How many sign-in identities the account has. A disconnect must never drop
    this to zero, or the user could never sign back in."""
    return sum(1 for f in _SIGNIN_FIELDS if user.get(f))


def _unlink_identity(
    user_id: str, *, present: str, fields: list[str], label: str
) -> dict:
    coll = _get_collection()
    try:
        oid = ObjectId(user_id)
    except Exception:
        return {"error": "Invalid user id"}
    user = coll.find_one({"_id": oid})
    if not user:
        return {"error": "User not found"}
    if not user.get(present):
        return {"error": f"No {label} account linked"}
    if _signin_count(user) <= 1:
        return {"error": f"Cannot disconnect your only sign-in method ({label})"}
    coll.update_one(
        {"_id": oid},
        {
            "$unset": {f: "" for f in fields},
            "$set": {"updated_at": datetime.now(timezone.utc)},
        },
    )
    return {"success": True}


def unlink_steam(user_id: str) -> dict:
    return _unlink_identity(
        user_id, present="steam_id", fields=["steam_id"], label="Steam"
    )


def unlink_discord(user_id: str) -> dict:
    return _unlink_identity(
        user_id, present="discord_id", fields=["discord_id"], label="Discord"
    )


def unlink_twitch(user_id: str) -> dict:
    """Disconnect Twitch from an account, clearing the partner flag with it."""
    return _unlink_identity(
        user_id,
        present="twitch_id",
        fields=["twitch_id", "twitch_login", "twitch_display_name", "is_partner"],
        label="Twitch",
    )


def set_partner(user_id: str, is_partner: bool) -> dict:
    """Curated partner flag (admin only). A partner who is both live in the mod
    and streaming on Twitch sorts to the top of the /live roster."""
    coll = _get_collection()
    try:
        oid = ObjectId(user_id)
    except Exception:
        return {"error": "Invalid user id"}

    user = coll.find_one({"_id": oid}, {"twitch_id": 1})
    if not user:
        return {"error": "User not found"}
    if is_partner and not user.get("twitch_id"):
        return {"error": "User has no Twitch account linked"}

    update = (
        {"$set": {"is_partner": True, "updated_at": datetime.now(timezone.utc)}}
        if is_partner
        else {
            "$unset": {"is_partner": ""},
            "$set": {"updated_at": datetime.now(timezone.utc)},
        }
    )
    coll.update_one({"_id": oid}, update)
    return {"success": True, "is_partner": is_partner}


def list_partners() -> list[dict]:
    """All curated partners, for the admin panel."""
    coll = _get_collection()
    docs = coll.find(
        {"is_partner": True},
        {"username": 1, "twitch_login": 1, "steam_id": 1, "discord_id": 1},
    )
    out = []
    for d in docs:
        d["_id"] = str(d["_id"])
        out.append(d)
    return out


def twitch_info_by_steam_ids(steam_ids: list[str]) -> dict[str, dict]:
    """Map steam_id -> {twitch_login, is_partner} for the given ids, used to
    enrich the live roster (which is keyed by steam_id) with each player's
    Twitch channel and partner status in one query."""
    if not steam_ids:
        return {}
    coll = _get_collection()
    docs = coll.find(
        {"steam_id": {"$in": steam_ids}, "twitch_login": {"$type": "string"}},
        {"steam_id": 1, "twitch_login": 1, "is_partner": 1},
    )
    out: dict[str, dict] = {}
    for d in docs:
        out[d["steam_id"]] = {
            "twitch_login": d.get("twitch_login"),
            "is_partner": bool(d.get("is_partner")),
        }
    return out


def get_username_changes_remaining(user_id: str) -> int:
    coll = _get_collection()
    user = coll.find_one({"_id": ObjectId(user_id)}, {"username_changes": 1})
    if not user:
        return 0
    cutoff = datetime.now(timezone.utc) - timedelta(days=1)
    recent = [t for t in user.get("username_changes", []) if t > cutoff]
    return max(0, _USERNAME_CHANGES_PER_DAY - len(recent))


def check_username_available(username: str) -> bool:
    coll = _get_collection()
    lower = username.strip().lower()
    if not lower:
        return False
    return coll.find_one({"username_lower": lower}, {"_id": 1}) is None


def _deduplicate_username(coll, username: str, username_lower: str) -> tuple[str, str]:
    if coll.find_one({"username_lower": username_lower}, {"_id": 1}) is None:
        return username, username_lower

    for i in range(1, 100):
        candidate = f"{username[: _USERNAME_MAX - len(str(i)) - 1]}_{i}"
        candidate_lower = candidate.lower()
        if coll.find_one({"username_lower": candidate_lower}, {"_id": 1}) is None:
            return candidate, candidate_lower

    # Extremely unlikely -- 100 collisions
    import secrets

    suffix = secrets.token_hex(3)
    fallback = f"{username[: _USERNAME_MAX - 7]}_{suffix}"
    return fallback, fallback.lower()


# ── Admin user management ────────────────────────────────────────────────
#
# Backs the /admin/users panel: list/search every account, rename (admin
# override of the 3/day limit), delete (keeps the runs, just unlinks them),
# and merge (fold one account into another, moving runs and lifting any
# identities the target lacks). All Mongo-only; the admin router gates access.

_ADMIN_USER_FIELDS = {
    "username": 1,
    "email": 1,
    "steam_id": 1,
    "discord_id": 1,
    "twitch_id": 1,
    "twitch_login": 1,
    "is_partner": 1,
    "created_at": 1,
}

# Identity fields a merge lifts from the source onto the target when the
# target doesn't already have them. steam_id/discord_id/twitch_id are the
# partial-unique ones, freed automatically when the source doc is deleted.
_IDENTITY_FIELDS = (
    "steam_id",
    "discord_id",
    "twitch_id",
    "twitch_login",
    "twitch_display_name",
    "email",
)


def _public_admin_user(d: dict) -> dict:
    return {
        "_id": str(d["_id"]),
        "username": d.get("username"),
        "email": d.get("email"),
        "steam_id": d.get("steam_id"),
        "discord_id": d.get("discord_id"),
        "twitch_id": d.get("twitch_id"),
        "twitch_login": d.get("twitch_login"),
        "is_partner": bool(d.get("is_partner")),
        "created_at": (
            d["created_at"].isoformat()
            if isinstance(d.get("created_at"), datetime)
            else d.get("created_at")
        ),
        "run_count": d.get("run_count", 0),
    }


def _runs_collection():
    """The runs collection, imported lazily to avoid a circular import
    (runs_db_mongo imports this module)."""
    from .runs_db_mongo import get_database

    return get_database()["runs"]


def _bust_run_cache(hashes) -> None:
    """Drop the given runs from the Redis run-detail cache (15 min TTL) so a
    rename or merge shows the new attribution immediately instead of serving a
    stale username. Fail-safe: a no-op when Redis is unset or unreachable."""
    if not hashes:
        return
    try:
        from . import cache as app_cache

        for h in hashes:
            app_cache.delete(f"run:{h}")
    except Exception:
        pass


def _forget_player_stats(*user_ids) -> None:
    from . import player_stats_cache

    for uid in user_ids:
        player_stats_cache.forget(user_id=uid)


def _attach_run_counts(users: list[dict]) -> None:
    oids = []
    for u in users:
        try:
            oids.append(ObjectId(u["_id"]))
        except Exception:
            pass
    counts: dict[str, int] = {}
    if oids:
        try:
            for row in _runs_collection().aggregate(
                [
                    {"$match": {"user_id": {"$in": oids}}},
                    {"$group": {"_id": "$user_id", "n": {"$sum": 1}}},
                ]
            ):
                counts[str(row["_id"])] = row["n"]
        except Exception:
            pass
    for u in users:
        u["run_count"] = counts.get(u["_id"], 0)


def admin_list_users(q: str | None = None, page: int = 1, limit: int = 50) -> dict:
    coll = _get_collection()
    page = max(1, page)
    limit = max(1, min(limit, 100))

    query: dict = {}
    if q and q.strip():
        term = q.strip()
        ors: list[dict] = [
            {"username_lower": {"$regex": re.escape(term.lower())}},
            {"steam_id": term},
            {"discord_id": term},
            {"twitch_login": term.lower()},
            {"email": term.lower()},
        ]
        try:
            ors.append({"_id": ObjectId(term)})
        except Exception:
            pass
        query = {"$or": ors}

    total = coll.count_documents(query)
    cursor = (
        coll.find(query, _ADMIN_USER_FIELDS)
        .sort([("created_at", -1)])
        .skip((page - 1) * limit)
        .limit(limit)
    )
    users = []
    for d in cursor:
        d["_id"] = str(d["_id"])
        users.append(d)
    _attach_run_counts(users)
    return {
        "users": [_public_admin_user(u) for u in users],
        "total": total,
        "page": page,
        "limit": limit,
    }


def admin_members_by_steam_ids(steam_ids: list[str]) -> dict[str, dict]:
    """Map the given SteamID64s to the site accounts that own them. Only ids that
    belong to a user appear in the returned map; each value carries the account
    id, username, partner flag, and run count. The giveaway lookup uses this to
    flag which pasted entrants are members - one indexed `$in` query plus the
    shared run-count aggregate, not N find_ones."""
    ids = [s for s in dict.fromkeys(steam_ids) if s]
    if not ids:
        return {}
    coll = _get_collection()
    users = []
    for d in coll.find({"steam_id": {"$in": ids}}, _ADMIN_USER_FIELDS):
        d["_id"] = str(d["_id"])
        users.append(d)
    _attach_run_counts(users)
    out: dict[str, dict] = {}
    for u in users:
        sid = u.get("steam_id")
        if sid:
            out[sid] = {
                "user_id": u["_id"],
                "username": u.get("username"),
                "is_partner": bool(u.get("is_partner")),
                "run_count": u.get("run_count", 0),
            }
    return out


def admin_set_username(user_id: str, new_name: str) -> dict:
    """Rename an account as an admin: enforces sanitization and uniqueness but
    skips the per-day self-service cap, and re-stamps the name on the runs."""
    coll = _get_collection()
    try:
        oid = ObjectId(user_id)
    except Exception:
        return {"error": "Invalid user id"}

    cleaned = sanitize_username(new_name)
    if not cleaned:
        return {"error": "Username is empty after sanitization"}
    lower = cleaned.lower()

    conflict = coll.find_one({"username_lower": lower, "_id": {"$ne": oid}}, {"_id": 1})
    if conflict:
        return {"error": "Username is already taken"}

    result = coll.update_one(
        {"_id": oid},
        {
            "$set": {
                "username": cleaned,
                "username_lower": lower,
                "updated_at": datetime.now(timezone.utc),
            }
        },
    )
    if result.matched_count == 0:
        return {"error": "User not found"}

    try:
        runs = _runs_collection()
        hashes = [d["_id"] for d in runs.find({"user_id": oid}, {"_id": 1})]
        runs.update_many(
            {"user_id": oid},
            {"$set": {"username": cleaned, "username_lower": lower}},
        )
        _bust_run_cache(hashes)
    except Exception:
        pass
    return {"success": True, "username": cleaned}


def admin_delete_user(user_id: str) -> dict:
    """Delete an account. Its runs are kept but unlinked (user_id cleared) so
    nothing is lost; use merge when you want to keep the run attribution."""
    coll = _get_collection()
    try:
        oid = ObjectId(user_id)
    except Exception:
        return {"error": "Invalid user id"}

    if not coll.find_one({"_id": oid}, {"_id": 1}):
        return {"error": "User not found"}

    unlinked = 0
    try:
        res = _runs_collection().update_many(
            {"user_id": oid}, {"$set": {"user_id": None}}
        )
        unlinked = res.modified_count
    except Exception:
        pass
    _forget_player_stats(oid)
    coll.delete_one({"_id": oid})
    return {"success": True, "runs_unlinked": unlinked}


def admin_merge_users(source_id: str, target_id: str) -> dict:
    """Fold the source account into the target: move the source's runs onto the
    target, lift any identities the target lacks from the source, then delete
    the source."""
    coll = _get_collection()
    if source_id == target_id:
        return {"error": "Source and target are the same account"}
    try:
        s_oid = ObjectId(source_id)
        t_oid = ObjectId(target_id)
    except Exception:
        return {"error": "Invalid user id"}

    source = coll.find_one({"_id": s_oid})
    target = coll.find_one({"_id": t_oid})
    if not source:
        return {"error": "Source account not found"}
    if not target:
        return {"error": "Target account not found"}

    copy_fields: dict = {}
    for f in _IDENTITY_FIELDS:
        if not target.get(f) and source.get(f):
            copy_fields[f] = source.get(f)
    if source.get("is_partner") and not target.get("is_partner"):
        copy_fields["is_partner"] = True

    # Move runs first (source still exists), then delete the source so its
    # partial-unique identity values are free, then graft them onto the target.
    moved = 0
    moved_hashes: list = []
    try:
        runs = _runs_collection()
        moved_hashes = [d["_id"] for d in runs.find({"user_id": s_oid}, {"_id": 1})]
        res = runs.update_many(
            {"user_id": s_oid},
            {
                "$set": {
                    "user_id": t_oid,
                    "username": target.get("username"),
                    "username_lower": (target.get("username") or "").lower() or None,
                }
            },
        )
        moved = res.modified_count
    except Exception:
        pass

    coll.delete_one({"_id": s_oid})
    _bust_run_cache(moved_hashes)
    _forget_player_stats(s_oid, t_oid)

    if copy_fields:
        copy_fields["updated_at"] = datetime.now(timezone.utc)
        try:
            coll.update_one({"_id": t_oid}, {"$set": copy_fields})
        except DuplicateKeyError:
            return {"error": "Identity conflict while merging onto the target"}

    return {
        "success": True,
        "runs_moved": moved,
        "copied": [k for k in copy_fields if k != "updated_at"],
    }
