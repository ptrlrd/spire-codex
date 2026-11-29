"""User-facing auth endpoints: profile, runs, settings."""

from __future__ import annotations

import json
import logging
import os

from fastapi import APIRouter, HTTPException, Request, Response, UploadFile, File
from pydantic import BaseModel, Field
from fastapi.responses import JSONResponse

from ..dependencies import shared_limiter
from ..services.game_modes import SEPARATE_MODES
from ..services import supporters, rate_limit_config
from ..services.auth_jwt import (
    get_current_user,
    is_admin,
    require_user,
    clear_auth_cookie,
)

logger = logging.getLogger("spire-codex.auth")

router = APIRouter(prefix="/api/auth", tags=["Auth"])
_OWN_BEST_MODES = tuple(m for m in SEPARATE_MODES if m not in ("daily", "custom"))
limiter = shared_limiter

_MAX_UPLOAD_SIZE = 512 * 1024  # 512 KB per file
_MAX_UPLOAD_FILES = 100


# These handlers are plain `def` on purpose: they call blocking pymongo, and
# as `async def` they ran ON the event loop, stalling every other request for
# the duration of their queries. Plain `def` routes run in the threadpool.
@router.get("/me")
def me(request: Request):
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return _me_payload(user)


@router.get("/session")
def session(request: Request):
    """The signed-in user, or null for anonymous visitors (where /me 401s)."""
    user = get_current_user(request)
    return {"user": _me_payload(user) if user else None}


def _me_payload(user: dict) -> dict:
    if os.environ.get("MONGO_URL", "").strip():
        try:
            from ..services.user_insights import prewarm_user_insights

            prewarm_user_insights(str(user["_id"]), username=user.get("username"))
        except Exception:
            pass  # prewarm is an optimization; /me must never fail on it
    return {
        "user_id": user["_id"],
        "username": user.get("username"),
        "email": user.get("email"),
        "steam_id": user.get("steam_id"),
        "discord_id": user.get("discord_id"),
        "twitch_id": user.get("twitch_id"),
        "twitch_login": user.get("twitch_login"),
        "is_partner": bool(user.get("is_partner")),
        "patreon_id": user.get("patreon_id"),
        "is_paid": bool(user.get("is_paid")),
        "created_at": user.get("created_at"),
        "needs_email": not user.get("email"),
        "is_admin": is_admin(user),
        "profile_private": bool(user.get("profile_private")),
        "supporter": supporters.status(user),
        "overwolf_id": user.get("overwolf_id"),
        "overwolf_nickname": user.get("overwolf_nickname"),
        "overwolf_tier": supporters.linked_overwolf_tier(user),
    }


@router.post("/steam/disconnect")
@limiter.limit(rate_limit_config.endpoint_limit("auth.disconnect_steam", "10/minute"))
def disconnect_steam(request: Request):
    user = require_user(request)
    from ..services.users_db import unlink_steam

    result = unlink_steam(user["_id"])
    if result.get("error"):
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@router.post("/discord/disconnect")
@limiter.limit(rate_limit_config.endpoint_limit("auth.disconnect_discord", "10/minute"))
def disconnect_discord(request: Request):
    user = require_user(request)
    from ..services.users_db import unlink_discord

    result = unlink_discord(user["_id"])
    if result.get("error"):
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@router.post("/twitch/disconnect")
@limiter.limit(rate_limit_config.endpoint_limit("auth.disconnect_twitch", "10/minute"))
def disconnect_twitch(request: Request):
    user = require_user(request)
    from ..services.users_db import unlink_twitch

    result = unlink_twitch(user["_id"])
    if result.get("error"):
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@router.post("/logout")
def logout(request: Request):
    response = JSONResponse({"success": True})
    clear_auth_cookie(response)
    return response


def _trusted_browser_origin(request: Request) -> bool:
    """The Origin header names this site (same host as the request, or one
    of CORS_ORIGINS). A missing Origin fails: browsers always send it on a
    cross-site POST, and a same-site fetch sends it too."""
    from urllib.parse import urlparse

    origin = (request.headers.get("origin") or "").strip().rstrip("/")
    if not origin or origin.lower() == "null":
        return False
    allowed = {
        o.strip().rstrip("/")
        for o in os.environ.get("CORS_ORIGINS", "").split(",")
        if o.strip()
    }
    if origin in allowed:
        return True
    origin_host = (urlparse(origin).hostname or "").lower()
    own = request.headers.get("host") or request.url.hostname or ""
    own_host = own.split(":")[0].strip().lower()
    return bool(origin_host) and origin_host == own_host


@router.post("/set-cookie")
@limiter.limit(rate_limit_config.endpoint_limit("auth.set_cookie", "20/minute"))
async def set_cookie(request: Request):
    """Accept a JWT token and set it as an httpOnly cookie.

    Used by the frontend after OAuth redirects when backend and frontend
    are on different origins (local dev with separate ports).
    """
    if not _trusted_browser_origin(request):
        raise HTTPException(status_code=403, detail="Origin not allowed")
    content_type = (request.headers.get("content-type") or "").split(";")[0]
    if content_type.strip().lower() != "application/json":
        raise HTTPException(status_code=415, detail="JSON body required")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    token = body.get("token", "") if isinstance(body, dict) else ""
    if not token:
        raise HTTPException(status_code=400, detail="Token is required")

    from ..services.auth_jwt import decode_token, set_auth_cookie

    payload = decode_token(token)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid or expired token")

    response = JSONResponse({"success": True})
    set_auth_cookie(response, token)
    return response


@router.patch("/username")
@limiter.limit(rate_limit_config.endpoint_limit("auth.update_username", "10/minute"))
async def update_username(request: Request):
    user = require_user(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    new_name = body.get("username", "")
    if not isinstance(new_name, str) or not new_name.strip():
        raise HTTPException(status_code=400, detail="Username is required")

    from ..services.users_db import update_username as _update

    result = _update(user["_id"], new_name)
    if result.get("error"):
        status = 429 if "3 times" in result["error"] else 400
        raise HTTPException(status_code=status, detail=result["error"])

    # Propagate to existing runs
    _propagate_username(user["_id"], result["username"])

    return result


@router.get("/username/check")
def check_username(username: str):
    if not username or not username.strip():
        return {"available": False}
    from ..services.users_db import check_username_available

    return {
        "available": check_username_available(username),
        "username": username.strip(),
    }


@router.patch("/email")
@limiter.limit(rate_limit_config.endpoint_limit("auth.update_email", "10/minute"))
async def update_email(request: Request):
    user = require_user(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    email = body.get("email", "")
    if not isinstance(email, str) or not email.strip():
        raise HTTPException(status_code=400, detail="Email is required")

    from ..services.users_db import update_email as _update

    result = _update(user["_id"], email)
    if result.get("error"):
        raise HTTPException(status_code=400, detail=result["error"])

    return result


@router.get("/runs")
@limiter.limit(rate_limit_config.endpoint_limit("auth.get_my_runs", "60/minute"))
def get_my_runs(
    request: Request,
    page: int = 1,
    limit: int = 50,
    character: str | None = None,
    win: str | None = None,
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
):
    user = require_user(request)
    limit = max(1, min(limit, 100))
    if page < 1:
        page = 1

    if not os.environ.get("MONGO_URL", "").strip():
        return {"runs": [], "total": 0, "page": page, "limit": limit}

    from ..services.runs_db_mongo import get_user_runs

    filters = {
        k: v
        for k, v in {
            "character": character,
            "win": win,
            "seed": seed,
            "build_id": build_id,
            "build_ids": build_ids,
            "players": players,
            "game_mode": game_mode,
            "ascension": ascension,
            "ascension_min": ascension_min,
            "ascension_max": ascension_max,
            "card": card,
            "relic": relic,
            "shop": shop,
        }.items()
        if v not in (None, "")
    }
    return get_user_runs(user["_id"], page=page, limit=limit, **filters)


@router.delete("/runs/{run_hash}")
@limiter.limit(rate_limit_config.endpoint_limit("auth.delete_run", "30/minute"))
def delete_run(run_hash: str, request: Request):
    user = require_user(request)

    if not os.environ.get("MONGO_URL", "").strip():
        raise HTTPException(status_code=404, detail="Run not found")

    from ..services.runs_db_mongo import delete_run_permanently

    result = delete_run_permanently(run_hash, user)
    if result.get("error"):
        status_map = {
            "Run not found": 404,
            "You do not own this run": 403,
        }
        status = status_map.get(result["error"], 400)
        raise HTTPException(status_code=status, detail=result["error"])

    return {"success": True}


MAX_BULK_DELETE = 50


class BulkDeleteRequest(BaseModel):
    run_hashes: list[str] = Field(..., min_length=1, max_length=MAX_BULK_DELETE)


@router.post("/runs/bulk-delete")
@limiter.limit(rate_limit_config.endpoint_limit("auth.bulk_delete_runs", "10/minute"))
def bulk_delete_runs(payload: BulkDeleteRequest, request: Request):
    """Permanently delete several of the caller's own runs in one request.

    Each hash goes through the same ownership check as the single delete, so a
    hash the caller does not own is reported back rather than failing the whole
    call. Sync on purpose: delete_run_permanently talks to Mongo synchronously,
    and an async route would run the whole batch on the event loop.
    """
    user = require_user(request)

    if not os.environ.get("MONGO_URL", "").strip():
        raise HTTPException(status_code=404, detail="Run not found")

    hashes: list[str] = []
    seen: set[str] = set()
    for value in payload.run_hashes:
        cleaned = value.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            hashes.append(cleaned)
    if not hashes:
        raise HTTPException(status_code=400, detail="run_hashes must not be empty")

    from ..services.runs_db_mongo import delete_run_permanently

    deleted: list[str] = []
    failed: dict[str, str] = {}
    for run_hash in hashes:
        result = delete_run_permanently(run_hash, user)
        if result.get("error"):
            failed[run_hash] = result["error"]
        else:
            deleted.append(run_hash)

    return {"deleted": deleted, "failed": failed, "requested": len(hashes)}


class BulkHideRequest(BaseModel):
    run_hashes: list[str] = Field(..., min_length=1, max_length=MAX_BULK_DELETE)
    hidden: bool = True


@router.post("/runs/bulk-hide")
@limiter.limit(rate_limit_config.endpoint_limit("auth.bulk_hide_runs", "10/minute"))
def bulk_hide_runs(payload: BulkHideRequest, request: Request):
    """Hide or unhide several of the caller's own runs in one request.

    Same shape and ownership rules as bulk-delete. A run a moderator hid is
    reported back as failed rather than unhidden.
    """
    user = require_user(request)

    if not os.environ.get("MONGO_URL", "").strip():
        raise HTTPException(status_code=404, detail="Run not found")

    hashes: list[str] = []
    seen: set[str] = set()
    for value in payload.run_hashes:
        cleaned = value.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            hashes.append(cleaned)
    if not hashes:
        raise HTTPException(status_code=400, detail="run_hashes must not be empty")

    from ..services.runs_db_mongo import set_run_hidden_by_owner
    from .runs import _load_run_blob_cached

    updated: list[str] = []
    failed: dict[str, str] = {}
    for run_hash in hashes:
        result = set_run_hidden_by_owner(run_hash, user, payload.hidden)
        if result.get("error"):
            failed[run_hash] = result["error"]
        else:
            updated.append(run_hash)
    if updated:
        _load_run_blob_cached.cache_clear()

    return {
        "updated": updated,
        "failed": failed,
        "requested": len(hashes),
        "hidden": payload.hidden,
    }


@router.get("/stats")
@limiter.limit(rate_limit_config.endpoint_limit("auth.user_stats", "10/minute"))
def user_stats(request: Request):
    user = require_user(request)
    username = user.get("username")
    if not username:
        return {"total_runs": 0}

    if not os.environ.get("MONGO_URL", "").strip():
        return {"total_runs": 0}

    from ..services.runs_db_mongo import get_stats

    return get_stats(username=username)


@router.get("/player-stats")
@limiter.limit(rate_limit_config.endpoint_limit("auth.player_stats", "60/minute"))
def own_player_stats(
    request: Request,
    response: Response,
    character: str | None = None,
    ascension: int | None = None,
    version: str | None = None,
    players: int | None = None,
):
    """The signed-in player's own stats tables, private profiles included."""
    user = require_user(request)
    response.headers["Cache-Control"] = "private, no-store"
    from .players import stats_filters, stats_for_user

    character = stats_filters(character, ascension, version, players)
    if not os.environ.get("MONGO_URL", "").strip():
        return {"username": user.get("username"), "available": False}
    return stats_for_user(user, character, ascension, version, players)


# Per-user cache for personal bests: both /personal-bests and /competitive need
# them, so without this a single profile load computed the same five sorted
# queries twice. 60s is plenty; a just-submitted run shows up on the next load.
_BESTS_TTL_SECONDS = 60.0
_bests_cache: dict[str, tuple[float, dict]] = {}


def _personal_bests_cached(username: str) -> dict:
    import time

    now = time.monotonic()
    hit = _bests_cache.get(username.lower())
    if hit and hit[0] > now:
        return hit[1]
    bests = _compute_personal_bests(username)
    # Bounded: drop expired entries past a size cap so it can't grow forever.
    if len(_bests_cache) > 2000:
        for k in [k for k, (exp, _) in _bests_cache.items() if exp <= now]:
            _bests_cache.pop(k, None)
    _bests_cache[username.lower()] = (now + _BESTS_TTL_SECONDS, bests)
    return bests


def _compute_personal_bests(username: str) -> dict:
    from ..services.runs_db_mongo import _get_collection
    from datetime import datetime, timezone

    coll = _get_collection()
    base_match = {
        "username_lower": username.lower() if username else None,
        "win": {"$in": [True, 1]},
        "hidden": {"$ne": True},
        "deleted_at": None,
    }
    proj = {
        "_id": 1,
        "character": 1,
        "run_time": 1,
        "ascension": 1,
        "floors_reached": 1,
    }
    results = {}

    def _best(key, extra_match, sort):
        doc = coll.find_one({**base_match, **extra_match}, proj, sort=sort)
        if doc:
            results[key] = {
                "run_hash": doc["_id"],
                "character": doc["character"],
                "run_time": doc["run_time"],
                "ascension": doc.get("ascension", 0),
                "floors_reached": doc.get("floors_reached", 0),
            }

    _best(
        "fastest_solo", {"player_count": 1, "game_mode": "standard"}, [("run_time", 1)]
    )
    _best(
        "fastest_multi",
        {"player_count": {"$gt": 1}, "game_mode": "standard"},
        [("run_time", 1)],
    )
    _best(
        "highest_ascension",
        {"game_mode": "standard"},
        [("ascension", -1), ("run_time", 1)],
    )

    today_start = datetime.now(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    _best(
        "todays_daily",
        {"game_mode": "daily", "submitted_at": {"$gte": today_start}},
        [("run_time", 1)],
    )
    _best("fastest_daily", {"game_mode": "daily"}, [("run_time", 1)])
    for mode in _OWN_BEST_MODES:
        _best(f"fastest_{mode}", {"game_mode": mode}, [("run_time", 1)])

    return results


@router.get("/insights")
@limiter.limit(rate_limit_config.endpoint_limit("auth.user_insights", "10/minute"))
def user_insights(
    request: Request,
    response: Response,
    character: str | None = None,
    ascension: int | None = None,
    version: str | None = None,
    players: int | None = None,
):
    """The signed-in player's personal community-stats: their runs walked
    through the same accumulator as /api/runs/community-stats (deaths,
    campfires, event decisions, boon take rates, records) with the
    community's numbers attached for comparison, plus card-pick divergence.
    Self-only.
    `character` (e.g. IRONCLAD) scopes the whole view to that character."""
    user = require_user(request)
    if not os.environ.get("MONGO_URL", "").strip():
        return {"total_runs": 0, "runs_walked": 0}

    from ..services.run_entity_stats import _official_character_ids
    from ..services.user_insights import get_user_insights

    from .players import _validate_insight_filters

    character = (character or "").strip().upper() or None
    _validate_insight_filters(ascension, version, players)
    if character:
        official = _official_character_ids()
        if official and character not in official:
            raise HTTPException(status_code=400, detail="Unknown character")

    data = get_user_insights(
        str(user["_id"]),
        username=user.get("username"),
        character=character,
        ascension=ascension,
        version=version,
        players=players,
    )
    # A building placeholder cached for 2 minutes would freeze the poll loop.
    response.headers["Cache-Control"] = (
        "no-store" if data.get("building") else "private, max-age=120"
    )
    return data


@router.post("/overwolf/link")
@limiter.limit(rate_limit_config.endpoint_limit("auth.overwolf_link", "20/minute"))
async def overwolf_link(request: Request):
    """Link the signed-in account to an Overwolf user and refresh its
    subscription state. Body: {"token": <overwolf.profile.generateUserSessionToken()>}.
    The token is verified against Overwolf's keys; nothing in the body is
    trusted on its own."""
    user = require_user(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    token = body.get("token")
    if not isinstance(token, str) or not token.strip():
        raise HTTPException(status_code=400, detail="token is required")
    try:
        result = supporters.link_overwolf(user["_id"], token)
    except supporters.OverwolfConflict as exc:
        logger.warning("overwolf link refused for %s: %s", user["_id"], exc)
        raise HTTPException(status_code=409, detail=str(exc))
    except supporters.OverwolfError as exc:
        logger.warning("overwolf link rejected for %s: %s", user["_id"], exc)
        raise HTTPException(status_code=401, detail=str(exc))
    fresh = get_current_user(request) or user
    return {**result, "supporter": supporters.status(fresh)}


@router.delete("/overwolf")
@limiter.limit(rate_limit_config.endpoint_limit("auth.overwolf_unlink", "10/minute"))
def overwolf_unlink(request: Request):
    user = require_user(request)
    result = supporters.unlink_overwolf(user["_id"])
    if result.get("error"):
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@router.patch("/thanks-listing")
@limiter.limit(rate_limit_config.endpoint_limit("auth.thanks_listing", "10/minute"))
async def thanks_listing(request: Request):
    """Opt in or out of being named on the Thank You page as a supporter."""
    user = require_user(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    listed = body.get("listed")
    if not isinstance(listed, bool):
        raise HTTPException(status_code=400, detail="listed must be a boolean")
    return supporters.set_thanks_listing(user["_id"], listed)


@router.patch("/theme")
@limiter.limit(rate_limit_config.endpoint_limit("auth.theme", "20/minute"))
async def theme_setting(request: Request):
    """Save the supporter theme (a character preset or a hex color) and
    whether other people see it on the profile, run and replay pages."""
    user = require_user(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    if not isinstance(body, dict) or not ({"theme", "public"} & set(body)):
        raise HTTPException(status_code=400, detail="theme or public required")
    out: dict = {}
    if "theme" in body:
        theme = body.get("theme")
        if theme is not None:
            theme = supporters.normalize_theme(theme)
            if not theme:
                raise HTTPException(status_code=400, detail="Unknown theme")
            if not supporters.status(user)["active"]:
                raise HTTPException(status_code=403, detail="Supporters only")
        out.update(supporters.set_theme(user["_id"], theme))
    if "public" in body:
        public = body.get("public")
        if not isinstance(public, bool):
            raise HTTPException(status_code=400, detail="public must be a boolean")
        out.update(supporters.set_theme_public(user["_id"], public))
    supporters.invalidate_flair(user.get("username"))
    return out


@router.post("/refresh")
@limiter.limit(rate_limit_config.endpoint_limit("auth.refresh", "30/minute"))
def refresh_token(request: Request):
    """Swap a valid, unexpired token for a fresh one so long-running clients
    (the overlay stays open for days) never fall off the 7 day expiry. The
    old token keeps working until it expires; nothing is revoked here."""
    from fastapi.responses import JSONResponse

    from ..services.auth_jwt import _JWT_EXPIRY_DAYS, create_token, set_auth_cookie

    user = require_user(request)
    token = create_token(
        user_id=str(user["_id"]),
        steam_id=user.get("steam_id"),
        discord_id=user.get("discord_id"),
    )
    response = JSONResponse(
        {
            "token": token,
            "user_id": str(user["_id"]),
            "expires_in_days": _JWT_EXPIRY_DAYS,
        }
    )
    set_auth_cookie(response, token)
    return response


@router.patch("/profile-privacy")
@limiter.limit(rate_limit_config.endpoint_limit("auth.profile_privacy", "10/minute"))
async def profile_privacy(request: Request):
    """Toggle the public /players page for this account. Runs stay on the
    leaderboards either way; this only controls the profile page."""
    user = require_user(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    private = body.get("private")
    if not isinstance(private, bool):
        raise HTTPException(status_code=400, detail="private must be a boolean")

    from ..services.users_db import set_profile_private

    return set_profile_private(user["_id"], private)


@router.get("/personal-bests")
@limiter.limit(rate_limit_config.endpoint_limit("auth.personal_bests", "10/minute"))
def personal_bests(request: Request):
    user = require_user(request)
    username = user.get("username")
    if not username or not os.environ.get("MONGO_URL", "").strip():
        return {}
    return _personal_bests_cached(username)


@router.get("/competitive")
@limiter.limit(rate_limit_config.endpoint_limit("auth.competitive_stats", "10/minute"))
def competitive_stats(request: Request):
    user = require_user(request)
    username = user.get("username")
    if not username or not os.environ.get("MONGO_URL", "").strip():
        return {
            "daily_leaderboard": {"runs": [], "user_rank": None, "total_today": 0},
            "personal_ranks": {},
            "win_rate_comparison": [],
        }

    from ..services.runs_db_mongo import (
        get_daily_leaderboard,
        get_run_rank_scoped,
        get_win_rate_comparison,
    )

    bests = _personal_bests_cached(username)

    rank_configs = {
        "fastest_solo": {
            "category": "fastest",
            "game_mode": "standard",
            "players": "single",
        },
        "fastest_multi": {
            "category": "fastest",
            "game_mode": "standard",
            "players": "multi",
        },
        "highest_ascension": {"category": "highest_ascension", "game_mode": "standard"},
        "todays_daily": {
            "category": "fastest",
            "game_mode": "daily",
            "today_only": True,
        },
        "fastest_daily": {"category": "fastest", "game_mode": "daily"},
        **{
            f"fastest_{mode}": {"category": "fastest", "game_mode": mode}
            for mode in _OWN_BEST_MODES
        },
    }

    # Up to 7 rank counts + the leaderboard + the comparison are independent
    # Mongo queries; serially they were the profile page's long pole. Fan them
    # out on a small pool so the endpoint costs one slow query, not the sum.
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="competitive") as pool:
        rank_futures = {
            key: pool.submit(get_run_rank_scoped, bests[key]["run_hash"], **cfg)
            for key, cfg in rank_configs.items()
            if bests.get(key)
        }
        daily_future = pool.submit(get_daily_leaderboard, username)
        wr_future = pool.submit(get_win_rate_comparison, username)
        personal_ranks = {key: f.result() for key, f in rank_futures.items()}
        return {
            "daily_leaderboard": daily_future.result(),
            "personal_ranks": personal_ranks,
            "win_rate_comparison": wr_future.result(),
        }


@router.post("/runs/upload")
@limiter.limit(rate_limit_config.endpoint_limit("auth.upload_runs", "10/minute"))
async def upload_runs(request: Request, files: list[UploadFile] = File(...)):
    user = require_user(request)

    if len(files) > _MAX_UPLOAD_FILES:
        raise HTTPException(
            status_code=413,
            detail=f"Too many files. Max {_MAX_UPLOAD_FILES} per upload.",
        )

    results = []
    for upload in files:
        filename = upload.filename or "unknown"

        if not filename.endswith((".run", ".json")):
            results.append(
                {
                    "filename": filename,
                    "status": "error",
                    "detail": "Only .run and .json files are accepted",
                }
            )
            continue

        try:
            content = await upload.read()
        except Exception:
            results.append(
                {
                    "filename": filename,
                    "status": "error",
                    "detail": "Failed to read file",
                }
            )
            continue

        if len(content) > _MAX_UPLOAD_SIZE:
            results.append(
                {
                    "filename": filename,
                    "status": "error",
                    "detail": f"File too large (max {_MAX_UPLOAD_SIZE // 1024} KB)",
                }
            )
            continue

        try:
            data = json.loads(content)
        except (json.JSONDecodeError, UnicodeDecodeError):
            results.append(
                {
                    "filename": filename,
                    "status": "error",
                    "detail": "Invalid JSON",
                }
            )
            continue

        if not isinstance(data, dict) or not data.get("players"):
            results.append(
                {
                    "filename": filename,
                    "status": "error",
                    "detail": "Invalid run data: missing players",
                }
            )
            continue

        # Submit the run
        from ..services.runs_db import submit_run

        submit_result = submit_run(
            data,
            username=user.get("username"),
            steam_id=user.get("steam_id"),
            discord_id=user.get("discord_id"),
        )
        if submit_result.get("error"):
            if submit_result.get("duplicate"):
                run_hash = submit_result.get("run_hash", "")
                _try_claim_run(run_hash, user)
                results.append(
                    {
                        "filename": filename,
                        "status": "duplicate",
                        "run_hash": run_hash,
                    }
                )
            else:
                results.append(
                    {
                        "filename": filename,
                        "status": "error",
                        "detail": submit_result["error"],
                    }
                )
        else:
            run_hash = submit_result.get("run_hash", "")
            _try_claim_run(run_hash, user)
            results.append(
                {
                    "filename": filename,
                    "status": "claimed",
                    "run_hash": run_hash,
                }
            )

    claimed = sum(1 for r in results if r["status"] == "claimed")
    duplicates = sum(1 for r in results if r["status"] == "duplicate")
    errors = sum(1 for r in results if r["status"] == "error")

    return {
        "results": results,
        "summary": {
            "total": len(results),
            "claimed": claimed,
            "duplicates": duplicates,
            "errors": errors,
        },
    }


@router.get("/runs/stats")
@limiter.limit(rate_limit_config.endpoint_limit("auth.get_my_stats", "60/minute"))
def get_my_stats(request: Request):
    user = require_user(request)
    username = user.get("username")
    if not username:
        return {
            "total_runs": 0,
            "total_wins": 0,
            "win_rate": 0,
            "characters": [],
        }

    from ..services.runs_db import get_stats

    return get_stats(username=username)


def _propagate_username(user_id: str, new_username: str) -> None:
    if not os.environ.get("MONGO_URL", "").strip():
        return
    try:
        from ..services.runs_db_mongo import _get_collection

        coll = _get_collection()
        from bson import ObjectId

        coll.update_many(
            {"user_id": ObjectId(user_id)},
            {
                "$set": {
                    "username": new_username,
                    "username_lower": (new_username or "").lower() or None,
                }
            },
        )
    except Exception:
        pass


def _try_claim_run(run_hash: str, user: dict) -> None:
    """Claim a run for the user, but ONLY when it isn't already owned.

    The `user_id: None` guard is load-bearing security, not an optimization:
    run hashes are content-derived (sha256 of public run fields) and every
    run's full JSON is served by the unauthenticated GET /api/runs/shared/
    {hash}, so any signed-in user could otherwise fetch another user's run,
    re-POST it to /api/auth/runs/upload, and have this claim silently
    reassign ownership to themselves (the duplicate-insert path in
    submit_run already refuses to reassign for exactly this reason). Scoping
    the update to unowned runs preserves the legitimate "attach my name to a
    run I uploaded anonymously" flow while making cross-user theft impossible.
    The steam_id guard covers co-op: a teammate's slot is tagged with their
    SteamID64 at submit, so it only ever links to that account.
    """
    if not os.environ.get("MONGO_URL", "").strip() or not run_hash:
        return
    try:
        from ..services.runs_db_mongo import _get_collection
        from bson import ObjectId

        coll = _get_collection()
        user_sid = str(user.get("steam_id") or "") or None
        owner_set = {
            "user_id": ObjectId(user["_id"]),
            "username": user.get("username", ""),
            "username_lower": (user.get("username") or "").lower() or None,
        }
        if user_sid:
            owner_set["steam_id"] = user_sid
        from ..services.runs_db_mongo import (
            _HINT_UNSET,
            claimable_by,
            forget_shared_run,
        )

        coll.update_one(
            {"_id": run_hash, **claimable_by(user_sid)},
            {"$set": owner_set, "$unset": _HINT_UNSET},
        )

        forget_shared_run(run_hash)
        from ..services import player_stats_cache

        player_stats_cache.forget(user_id=user["_id"], steam_id=user_sid)
    except Exception:
        pass
