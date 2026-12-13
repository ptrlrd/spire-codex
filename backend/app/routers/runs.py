"""Run submission and community stats API endpoints."""

import json
import logging
import os
import re
import time
from functools import lru_cache
from pathlib import Path
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pymongo.errors import ExecutionTimeout
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect
from ..dependencies import get_lang, shared_limiter
from ..models.schemas import ArchetypesResponse
from ..services import rate_limit_config
from ..services.game_modes import is_game_mode_filter
from ..services.official_content import official_characters
from ..services.runs_db import (
    INT_OVERFLOW_ERROR,
    claim_runs,
    get_stats,
    has_oversized_int,
    submit_run,
)
from ..services import cache as app_cache
from ..services import cache_stamp
from ..services import metrics_cache
from ..services.run_entity_stats import (
    split_bracket_character,
    UnknownBracket,
    ensure_known_bracket,
    full_walk_in_progress as entity_stats_full_walk_in_progress,
    get_all_entity_scores,
    get_community_stats as get_community_fun_stats,
    get_entity_metric_history,
    get_entity_stats,
    get_top_entities_for_character,
    snapshot_loaded,
    snapshot_status,
)
from ..metrics import (
    run_submissions,
    run_character,
    run_outcome,
    run_errors,
    run_ascension,
    run_duration,
)

_data_dir = Path(
    os.environ.get("DATA_DIR", Path(__file__).resolve().parents[3] / "data")
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/runs", tags=["Runs"])
# client_ip, not slowapi's get_remote_address: behind Cloudflare -> nginx
# the latter reads the proxy address, so every visitor would share ONE
# bucket and these limits would trip fleet-wide (see dependencies.client_ip).
limiter = shared_limiter

MAX_BODY_SIZE = 512 * 1024  # 512 KB

# Maps the in-game mod's StatBracket query values (?stat_filter=) onto the
# website's bracket keys. "all" is the default (no entry -> no bracket).
_STAT_FILTER_TO_BRACKET = {
    "a10": "a10",
    "a10_wr30": "wr30",
    "a10_wr50": "wr50",
    "a10_wr75": "wr75",
}


@lru_cache(maxsize=256)
def _load_run_blob_cached(run_hash: str) -> str:
    """A run's uploaded JSON as text, kept in memory after the first read.

    The stored blob is read first and the run file is the fallback, the same
    order every other reader uses. Returning text keeps FastAPI from
    serializing again on every request.

    Raises FileNotFoundError on a miss so lru_cache never stores it: a
    cached None used to serve stale 404s for a hash requested moments
    before its run finished submitting, until eviction or an admin action.
    """
    if os.environ.get("MONGO_URL", "").strip():
        from ..services.runs_db_mongo import get_run_blob

        blob = get_run_blob(run_hash)
        if blob is not None:
            return json.dumps(blob, ensure_ascii=False)
    run_file = _data_dir / "runs" / f"{run_hash}.json"
    if run_file.exists():
        with open(run_file, "r", encoding="utf-8") as f:
            text = f.read()
        try:
            json.loads(text)
            return text
        except ValueError:
            logger.warning("run file %s is empty or truncated", run_hash)
    raise FileNotFoundError(run_hash)


def _load_run_blob(run_hash: str) -> str | None:
    try:
        return _load_run_blob_cached(run_hash)
    except FileNotFoundError:
        return None


_load_run_blob.cache_clear = _load_run_blob_cached.cache_clear  # type: ignore[attr-defined]


@router.post("", tags=["Runs"])
@limiter.limit(
    rate_limit_config.endpoint_limit("runs.submit_run_endpoint", "3000/hour")
)
async def submit_run_endpoint(
    request: Request,
    username: str | None = None,
    steam_id: str | None = None,
    discord_id: str | None = None,
):
    """Submit a run for community stats. Paste the .run file JSON content. Optional ?username= param.

    Ownership only comes from a verified identity: send
    `Authorization: Bearer <jwt>` from the Steam sign-in flow (the in-game
    mod and the overlay do) and the run is attached to that account, along
    with ?discord_id= if given. A bare ?steam_id=<SteamID64> without a token
    is stored as a hint only: it feeds the rank line and lets a later signed-in
    re-upload claim the run, but it never makes the run anyone's.

    Rate limit: 3000/hour (~50/min sustained, with room for burst). The
    earlier 600/hour ceiling was sized for "a few hundred backlog runs
    on first install" but silently capped users with larger histories
    — a Discord report of someone with 1000+ saved runs would have
    dropped 400 of them at 600/hour. Each submission is ~10ms backend
    work (Mongo insert + JSON file write + metrics bump) and duplicate
    detection short-circuits at ~3ms via the run_hash UNIQUE
    constraint, so actual write load is bounded by *distinct* runs per
    uploader, not raw submission count. Easy to lower again if scraper
    abuse shows up in
    `spire_codex_api_errors_total{status_code="429"}` against this
    endpoint.
    """
    if os.environ.get("DISABLE_RUN_SUBMISSIONS"):
        run_errors.labels(reason="disabled").inc()
        raise HTTPException(
            status_code=403,
            detail="Run submissions are disabled on the beta site. Submit to spire-codex.com instead.",
        )
    declared = request.headers.get("content-length") or ""
    if declared.isdigit() and int(declared) > MAX_BODY_SIZE:
        run_errors.labels(reason="too_large").inc()
        raise HTTPException(
            status_code=413,
            detail=f"Request too large. Max {MAX_BODY_SIZE // 1024} KB.",
        )
    try:
        body = await request.body()
    except ClientDisconnect:
        run_errors.labels(reason="disconnect").inc()
        raise HTTPException(
            status_code=400, detail="Upload ended before the body arrived"
        )
    if len(body) > MAX_BODY_SIZE:
        run_errors.labels(reason="too_large").inc()
        raise HTTPException(
            status_code=413,
            detail=f"Request too large. Max {MAX_BODY_SIZE // 1024} KB.",
        )
    try:
        data = await request.json()
    except Exception:
        run_errors.labels(reason="invalid_json").inc()
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    if has_oversized_int(data):
        run_errors.labels(reason="int_overflow").inc()
        raise HTTPException(status_code=400, detail=INT_OVERFLOW_ERROR)

    # Sanitize username — alphanumeric, underscores, hyphens, spaces only
    clean_username = None
    if username:
        import re

        sanitized = re.sub(r"[^a-zA-Z0-9_\- ]", "", username.strip())[:32].strip()
        clean_username = sanitized or None

    # Sanitize steam_id / discord_id — both are digits only (SteamID64 and
    # Discord snowflake). Drop anything else so a malformed value can't
    # widen the linkage query.
    clean_steam_id = None
    if steam_id:
        digits = "".join(ch for ch in steam_id if ch.isdigit())
        clean_steam_id = digits or None

    # Only a verified identity attributes a run to an account: the in-game
    # mod and the overlay send `Authorization: Bearer <jwt>` from the Steam
    # sign-in flow. A bare ?steam_id is kept on the row as a hint for the
    # rank line and for a later authenticated re-upload, never as ownership.
    verified_steam_id = None
    auth_header = request.headers.get("authorization") or ""
    if auth_header.lower().startswith("bearer "):
        from ..services.auth_jwt import decode_token

        claims = decode_token(auth_header[7:].strip())
        token_steamid = str((claims or {}).get("steam_id") or "")
        if token_steamid.isdigit():
            verified_steam_id = token_steamid
    verified = verified_steam_id is not None
    if verified:
        clean_steam_id = verified_steam_id

    clean_discord_id = None
    if discord_id:
        digits = "".join(ch for ch in discord_id if ch.isdigit())
        clean_discord_id = digits or None

    # Threadpool: submit_run is sync work (Mongo insert on a separate host +
    # JSON file write); run on the event loop it would stall every concurrent
    # request on this worker for the duration of the round trips.
    result = await run_in_threadpool(
        submit_run,
        data,
        username=clean_username,
        steam_id=verified_steam_id,
        discord_id=clean_discord_id if verified else None,
        steam_id_hint=None if verified else clean_steam_id,
        verified=verified,
    )

    site_base = os.environ.get("PUBLIC_SITE_BASE", "https://spire-codex.com").rstrip(
        "/"
    )

    is_duplicate = False
    if result.get("error"):
        if result.get("duplicate"):
            run_submissions.labels(status="duplicate").inc()
            # Fall through to the enrichment below: a re-upload should still
            # get the archetype + seed-rank insight card, just not the live
            # overlay re-apply.
            is_duplicate = True
            result = {
                "success": True,
                "duplicate": True,
                "run_hash": result.get("run_hash"),
                "player_idx": result.get("player_idx", 0),
            }
        else:
            run_submissions.labels(status="error").inc()
            run_errors.labels(
                reason="int_overflow"
                if result.get("int_overflow")
                else "missing_fields"
            ).inc()
            raise HTTPException(status_code=400, detail=result["error"])

    # Enrich for the in-game post-run card: the shareable page URL, and (when this
    # run is itself a completed upload on a known seed) its seed standing.
    result["verified"] = verified
    run_hash = result.get("run_hash")
    if run_hash:
        result["url"] = f"{site_base}/runs/{run_hash}"
        if not is_duplicate and os.environ.get("MONGO_URL", "").strip():
            try:
                from ..services.live_overlay import apply_run_async

                apply_run_async(run_hash, data)
            except Exception:
                pass
        try:
            players = data.get("players") or []
            if len(players) == 1:
                from ..services import data_service
                from ..services.run_vectors import match_archetype
                from ..services.runs_db_mongo import clean_id

                p = players[0]
                arch = await run_in_threadpool(
                    match_archetype,
                    clean_id(str(p.get("character") or "")).upper(),
                    [{"id": clean_id(c.get("id", ""))} for c in p.get("deck") or []],
                    [{"id": clean_id(r.get("id", ""))} for r in p.get("relics") or []],
                )
                if arch:
                    from ..services.run_vectors import archetype_alias

                    names = {
                        str(c.get("id", "")).upper(): c.get("name")
                        for c in data_service.load_cards("eng")
                    }
                    arch["name"] = archetype_alias(
                        arch["defining_cards"]
                    ) or " + ".join(
                        names.get(i) or i.replace("_", " ").title()
                        for i in arch["defining_cards"][:2]
                    )
                    result["archetype"] = arch
        except Exception:
            pass
    seed = (data.get("seed") or "").strip()
    if (
        seed
        and not data.get("was_abandoned")
        and os.environ.get("MONGO_URL", "").strip()
    ):
        try:
            from ..services.runs_db_mongo import seed_rank_for

            # Several sync Mongo queries — off the event loop, same as above.
            rank = await run_in_threadpool(seed_rank_for, clean_steam_id, seed)
            result["seed_rank"] = rank.get("seed_rank")
            result["seed_total"] = rank.get("seed_total")
        except Exception:
            pass  # enrichment only; the upload itself already succeeded

    # Track successful submission metrics
    run_submissions.labels(status="success").inc()
    players = data.get("players") or [{}]
    player = players[min(result.get("player_idx", 0), len(players) - 1)]
    char = player.get("character", "").replace("CHARACTER.", "")
    if char:
        run_character.labels(character=char).inc()
    if data.get("was_abandoned"):
        run_outcome.labels(outcome="abandoned").inc()
    elif data.get("win"):
        run_outcome.labels(outcome="win").inc()
    else:
        run_outcome.labels(outcome="loss").inc()

    ascension = data.get("ascension", 0)
    run_ascension.labels(ascension=str(ascension)).inc()

    run_time = data.get("run_time", 0)
    if run_time > 0:
        run_duration.observe(run_time)

    return result


MAX_CLAIM_HASHES = 5000


@router.post("/claim", tags=["Runs"])
@limiter.limit(
    rate_limit_config.endpoint_limit("runs.claim_runs_endpoint", "10/minute")
)
async def claim_runs_endpoint(request: Request):
    """Attach the signed-in account to previously-submitted runs by hash.

    Body: `{ "hashes": ["abc123...", ...] }` with the session cookie or a
    bearer token. The account comes from the verified session only; a
    `username` in the body is ignored.

    Only rows with a NULL/empty username are updated — existing
    claims are never overwritten. The overlay calls this after Steam
    sign-in with hashes of every local run so the ones it already uploaded
    anonymously attach to the account.
    """
    from ..services.auth_jwt import get_current_user

    user = get_current_user(request)
    sanitized = str((user or {}).get("username") or "").strip()[:32]
    if not user or not sanitized:
        raise HTTPException(status_code=401, detail="Sign in to claim runs")

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    hashes = payload.get("hashes")
    if not isinstance(hashes, list):
        raise HTTPException(status_code=400, detail="hashes must be a list")
    if len(hashes) > MAX_CLAIM_HASHES:
        raise HTTPException(
            status_code=413,
            detail=f"Too many hashes. Max {MAX_CLAIM_HASHES} per request.",
        )

    clean_hashes = [
        h for h in hashes if isinstance(h, str) and h.isalnum() and 8 <= len(h) <= 64
    ]
    if not clean_hashes:
        return {"claimed": 0, "already_claimed": 0, "unknown": 0}

    # Sync DB write (cross-host round trips) — off the event loop.
    return await run_in_threadpool(claim_runs, sanitized, clean_hashes)


@router.get("/list", tags=["Runs"])
@limiter.limit(rate_limit_config.endpoint_limit("runs.list_runs", "120/minute"))
def list_runs(
    request: Request,
    response: Response,
    character: str | None = None,
    win: str | None = None,
    username: str | None = None,
    winrate_min: float | None = Query(None, ge=0, le=100),
    winrate_max: float | None = Query(None, ge=0, le=100),
    seed: str | None = None,
    sort: str | None = None,
    build_id: str | None = None,
    players: str | None = None,
    game_mode: str | None = None,
    ascension: int | None = None,
    ascension_min: int | None = None,
    ascension_max: int | None = None,
    build_ids: str | None = None,
    card: str | None = None,
    relic: str | None = None,
    shop: str | None = None,
    today: bool = False,
    has_replay: bool | None = None,
    competitive: str | None = None,
    competitive_bracket: str | None = None,
    steam_id: str | None = None,
    page: int = 1,
    limit: int = 50,
):
    """List submitted runs with optional filters, sorting, and pagination.

    `winrate_min` / `winrate_max` filter runs by their submitter's overall
    win rate percentage; only users with at least 5 submitted runs qualify,
    and anonymous runs never match.

    `has_replay=true` keeps only runs with a replay journal to watch.

    `competitive=cleared` keeps runs whose replay passed the competitive
    check (`flagged` keeps the ones that did not), and
    `competitive_bracket=a10_solo|dread_solo` narrows to one bracket.

    `steam_id=<SteamID64>` lists the runs of the account linked to that Steam
    ID (what the in-game mod sends); an unknown Steam ID lists nothing rather
    than everything.

    `shop` matches runs that bought the item (card, relic, or potion) at a
    shop; comma-separated ids AND together like `card`/`relic`. Mongo only —
    the dev SQLite fallback ignores it, like the card/relic filters.

    Responses carry `total_is_lower_bound`: true when the exact filtered
    count exceeded its time budget and `total` is a capped lower bound
    (10,000), so the frontend can say "more than 10,000 runs" and keep
    paginating; false when `total` is exact.
    """
    # Normalize once so the cache key and the DB filter key off the same
    # case-insensitive value (the runs are matched on username_lower).
    if username:
        username = username.strip().lower()
    if steam_id and not username:
        digits = "".join(ch for ch in steam_id if ch.isdigit())
        owner = None
        if digits and os.environ.get("MONGO_URL", "").strip():
            try:
                from ..services.users_db import get_user_by_steam_id

                owner = get_user_by_steam_id(digits)
            except Exception:
                owner = None
        if not owner or not owner.get("username"):
            return {
                "runs": [],
                "total": 0,
                "page": page,
                "per_page": limit,
                "total_pages": 0,
                "total_is_lower_bound": False,
            }
        username = str(owner["username"]).strip().lower()
    # Browser/edge caching: new runs arrive constantly, but 30s of staleness
    # on a browse page is invisible and lets Cloudflare absorb repeat hits.
    # stale-while-revalidate makes expiry a background refresh instead of one
    # unlucky visitor paying the full origin cost (no s-maxage: Cloudflare
    # disables async revalidation when it's present).
    response.headers["Cache-Control"] = "public, max-age=30, stale-while-revalidate=120"
    # Redis layer (60s TTL): the default landing view and any repeated or
    # shared search serve from cache; the long tail of unique filter combos
    # falls through to Mongo, which the bounded counts + indexes keep fast.
    cache_key = "runs_list:" + ":".join(
        str(v if v is not None else "")
        for v in (
            character,
            win,
            username,
            winrate_min,
            winrate_max,
            seed,
            sort,
            build_id,
            build_ids,
            players,
            game_mode,
            ascension,
            ascension_min,
            ascension_max,
            card,
            relic,
            shop,
            int(today),
            "" if has_replay is None else int(has_replay),
            competitive if competitive in ("cleared", "flagged") else "",
            competitive_bracket
            if competitive_bracket in ("a10_solo", "dread_solo")
            else "",
            page,
            limit,
        )
    )
    cached = app_cache.get_json(cache_key)
    if cached is not None:
        return cached
    if os.environ.get("MONGO_URL", "").strip():
        from ..services.runs_db_mongo import list_runs as _list_runs_mongo

        result = _list_runs_mongo(
            character=character,
            win=win,
            username=username,
            winrate_min=winrate_min,
            winrate_max=winrate_max,
            seed=seed,
            sort=sort,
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
            has_replay=has_replay,
            competitive=competitive,
            competitive_bracket=competitive_bracket,
            page=page,
            limit=limit,
        )
        app_cache.set_json(cache_key, result, ttl_seconds=60)
        return result

    from ..services.runs_db import get_conn

    with get_conn() as conn:
        conditions = []
        params: list = []
        if character:
            conditions.append("character = ?")
            params.append(character.upper())
        if win == "true":
            conditions.append("win = 1")
        elif win == "false":
            conditions.append("win = 0 AND was_abandoned = 0")
        if username:
            # Case-insensitive exact match (replaces the LIKE substring that
            # bled peter->peter123); mirrors the Mongo username_lower path.
            conditions.append("username_lower = ?")
            params.append(username.lower())
        if seed:
            conditions.append("seed LIKE ?")
            params.append(f"%{seed}%")
        if build_id:
            conditions.append("build_id = ?")
            params.append(build_id)
        if players == "single":
            conditions.append("player_count = 1")
        elif players == "multi":
            conditions.append("player_count > 1")
        if game_mode:
            conditions.append("game_mode = ?")
            params.append(game_mode)
        if winrate_min is not None or winrate_max is not None:
            # Mirror the Mongo path: submitter winrate within range, with a
            # 5-run floor so one-run wonders don't flood winrate:100.
            conditions.append(
                "username_lower IN (SELECT username_lower FROM runs "
                "WHERE username_lower IS NOT NULL AND username_lower != '' "
                "GROUP BY username_lower HAVING COUNT(*) >= 5 "
                "AND 100.0 * SUM(win) / COUNT(*) BETWEEN ? AND ?)"
            )
            params.append(winrate_min if winrate_min is not None else 0.0)
            params.append(winrate_max if winrate_max is not None else 100.0)
        if today:
            # "Today's daily" = today's daily seed (prefixed DD_MM_YYYY), not
            # submitted_at (upload time). Mirrors _today_daily_seed_match in the
            # Mongo path.
            from datetime import datetime, timezone

            conditions.append("seed LIKE ?")
            params.append(datetime.now(timezone.utc).strftime("%d_%m_%Y") + "%")
        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""

        # Sort options
        order_clauses = {
            "time_asc": "run_time ASC",
            "time_desc": "run_time DESC",
            "ascension_desc": "ascension DESC, run_time ASC",
            "date": "submitted_at DESC",
        }
        order_by = order_clauses.get(sort, "submitted_at DESC")

        total = conn.execute(
            f"SELECT COUNT(*) as c FROM runs {where}", params
        ).fetchone()["c"]

        per_page = min(limit, 100)
        offset = (max(page, 1) - 1) * per_page
        query_params = list(params) + [per_page, offset]
        rows = conn.execute(
            f"""
            SELECT run_hash, character, win, was_abandoned, ascension, game_mode,
                   run_time, floors_reached, deck_size, relic_count, killed_by,
                   username, submitted_at, build_id
            FROM runs {where}
            ORDER BY {order_by} LIMIT ? OFFSET ?
        """,
            query_params,
        ).fetchall()

        return {
            "runs": [dict(r) for r in rows],
            "total": total,
            "page": max(page, 1),
            "per_page": per_page,
            "total_pages": (total + per_page - 1) // per_page,
        }


@router.get("/leaderboard", tags=["Runs"])
@limiter.limit(rate_limit_config.endpoint_limit("runs.get_leaderboard", "120/minute"))
def get_leaderboard(
    request: Request,
    response: Response,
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
):
    """Leaderboard for winning runs.

    Categories: `fastest`, `highest_ascension`.
    `ascension_min`: only runs at this ascension or higher (e.g. 10 for the
    A10 fastest-wins board); without it the board spans every ascension, so a
    low-ascension speedrun can outrank an A10 win.
    `players`: `single` or `1` (player_count == 1), `2`, `3`, `4` (four or
    more), or `multi` (player_count > 1). A co-op run is one row: the row is
    one of its seats, and `party` lists every seat's `run_hash`, `character`
    and `username`.
    `game_mode`: `standard`, `daily`, `custom`, `blitz`, or `dread`. Each
    mode is its own pool: custom runs ride on custom seeds, Blitz runs are
    condensed and Dread runs carry extra rules, so their times aren't
    comparable to the standard ladder; the frontend defaults to `standard`
    and exposes mode explicitly so users can opt into the other pools.
    Single-player and multiplayer runs aren't directly comparable, so the
    frontend reads them as disjoint pools.

    Responses carry `total_is_lower_bound`: true when the exact count
    exceeded its time budget and `total` is a capped lower bound (10,000),
    false when `total` is exact.
    """
    # Same canonicalize-before-keys rule as /stats: reject unknown spellings
    # instead of minting per-spelling cache keys (an invalid category used to
    # silently get fastest semantics under its own key).
    if category not in ("fastest", "highest_ascension"):
        raise HTTPException(status_code=400, detail="bad category")
    if players not in (None, "", "single", "multi", "1", "2", "3", "4"):
        raise HTTPException(status_code=400, detail="bad players")
    if not is_game_mode_filter(game_mode):
        raise HTTPException(status_code=400, detail="bad game_mode")
    if character:
        character = character.strip().upper()
        if not re.fullmatch(r"[A-Z0-9_]{1,40}", character):
            raise HTTPException(status_code=400, detail="bad character")
    if build_id is not None and not re.fullmatch(r"v[0-9.]{1,15}", build_id):
        raise HTTPException(status_code=400, detail="bad build_id")
    # Edge/browser caching: a minute of ladder staleness is invisible and lets
    # Cloudflare absorb repeat hits; stale-while-revalidate turns expiry into
    # a background refresh instead of a blocking origin round trip.
    response.headers["Cache-Control"] = "public, max-age=60, stale-while-revalidate=300"
    # Redis layer: one cluster-wide copy per filter combination. Stored
    # boards live until they are rebuilt or a run is hidden or deleted (see
    # leaderboard_cache_stamp); today's daily board keeps a plain 60s TTL.
    using_mongo = bool(os.environ.get("MONGO_URL", "").strip())
    cache_key = app_cache.leaderboard_key(
        category=category,
        character=character,
        players="single" if using_mongo and players == "1" else players,
        game_mode=game_mode,
        today=today,
        page=page,
        limit=limit,
        ascension_min=ascension_min,
        winrate_min=winrate_min,
        build_id=build_id,
    )
    board_stamp = None
    if using_mongo and not today:
        from ..services.runs_db_mongo import leaderboard_cache_stamp

        board_stamp = leaderboard_cache_stamp()
    cached = cache_stamp.get(cache_key, board_stamp)
    if cached is not None:
        return cached
    if using_mongo:
        from ..services.runs_db_mongo import (
            LEADERBOARD_CACHE_TTL_SECONDS,
            leaderboard as _lb_mongo,
        )

        result = _lb_mongo(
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
        if board_stamp is None:
            app_cache.set_json(cache_key, result, ttl_seconds=60)
        else:
            cache_stamp.put(
                cache_key, result, board_stamp, LEADERBOARD_CACHE_TTL_SECONDS
            )
        return result

    from ..services.runs_db import get_conn

    with get_conn() as conn:
        conditions = ["win = 1"]
        params: list = []
        if character:
            conditions.append("character = ?")
            params.append(character.upper())
        # SQLite fallback stores player_count from the post-Mongo era; pre-existing
        # rows default to 1 via runs_db.py's schema, so the single filter is safe
        # even on legacy data.
        if players == "single":
            conditions.append("player_count = 1")
        elif players == "multi":
            conditions.append("player_count > 1")
        if game_mode:
            conditions.append("game_mode = ?")
            params.append(game_mode)
        if ascension_min is not None:
            conditions.append("ascension >= ?")
            params.append(ascension_min)
        if build_id:
            conditions.append("build_id = ?")
            params.append(build_id)
        where = "WHERE " + " AND ".join(conditions)

        if category == "highest_ascension":
            order_by = "ascension DESC, run_time ASC"
        else:
            # Default: fastest
            order_by = "run_time ASC"

        total = conn.execute(
            f"SELECT COUNT(*) as c FROM runs {where}", params
        ).fetchone()["c"]

        per_page = min(limit, 100)
        offset = (max(page, 1) - 1) * per_page
        query_params = list(params) + [per_page, offset]
        rows = conn.execute(
            f"""
            SELECT run_hash, character, win, ascension, run_time, floors_reached,
                   deck_size, relic_count, username, submitted_at, killed_by
            FROM runs {where}
            ORDER BY {order_by} LIMIT ? OFFSET ?
        """,
            query_params,
        ).fetchall()

        result = {
            "runs": [dict(r) for r in rows],
            "total": total,
            "page": max(page, 1),
            "per_page": per_page,
            "total_pages": (total + per_page - 1) // per_page,
            "category": category,
        }
        app_cache.set_json(cache_key, result, ttl_seconds=60)
        return result


@router.get("/leaderboard/seed-rank", tags=["Runs"])
@limiter.limit(rate_limit_config.endpoint_limit("runs.get_seed_rank", "120/minute"))
def get_seed_rank(
    request: Request,
    seed: str,
    steam_id: str | None = None,
    run_hash: str | None = None,
):
    """Seed + global standing for the in-game mod (F9 panel, post-run card).

    Pool = completed runs sharing the seed; ranking = winning runs by run_time,
    cross-character. `seed_rank`/`global_rank`/`percentile` are null when the
    caller has no winning run in that pool (the mod hides those lines).
    `run_hash` makes `seed_rank` the place of that one run on the seed.
    """
    seed = (seed or "").strip()
    if not seed or len(seed) > 64:
        raise HTTPException(status_code=400, detail="seed required")
    clean_steam = None
    if steam_id:
        digits = "".join(ch for ch in steam_id if ch.isdigit())
        clean_steam = digits or None

    if os.environ.get("MONGO_URL", "").strip():
        from ..services.runs_db_mongo import seed_rank_for

        clean_hash = (run_hash or "").strip()[:128] or None
        rank_args = [seed, clean_steam]
        if clean_hash:
            rank_args.append(clean_hash)
        cache_key = "seed_rank:" + json.dumps(rank_args)
        cached = app_cache.get_json(cache_key)
        if cached is not None:
            return cached
        if clean_hash:
            result = seed_rank_for(clean_steam, seed, clean_hash)
        else:
            result = seed_rank_for(clean_steam, seed)
        app_cache.set_json(cache_key, result, ttl_seconds=_SEED_RANK_CACHE_TTL_SECONDS)
        return result

    # SQLite fallback: enough shape for the mod to degrade cleanly.
    return {
        "seed": seed,
        "seed_total": 0,
        "seed_wins": 0,
        "seed_rank": None,
        "global_rank": None,
        "global_total": 0,
        "percentile": None,
    }


@router.get("/leaderboard/rank/{run_hash}", tags=["Runs"])
@limiter.limit(rate_limit_config.endpoint_limit("runs.get_run_rank", "120/minute"))
def get_run_rank(request: Request, run_hash: str, category: str = "fastest"):
    """Rank of a single winning run on the leaderboard it appears on: its
    character, its party size (solo, 2, 3, or 4 and up), its game mode, and
    ascensions 0 to 10. A co-op run counts once.

    Ordering matches `/leaderboard`:
    - `fastest`: `run_time ASC`, rank = (wins on that board with run_time < this) + 1
    - `highest_ascension`: `ascension DESC, run_time ASC`, rank = (wins on that
      board with higher ascension, or same ascension and faster) + 1

    Returns `{"rank": None}` for losses, missing hashes, or abandoned runs so
    the caller can render "DNF" / "—" uniformly.
    """
    if os.environ.get("MONGO_URL", "").strip():
        from ..services.runs_db_mongo import get_run_rank as _rank_mongo

        return _rank_mongo(run_hash=run_hash, category=category)

    from ..services.runs_db import get_conn

    with get_conn() as conn:
        row = conn.execute(
            "SELECT win, character, run_time, ascension FROM runs WHERE run_hash = ?",
            [run_hash],
        ).fetchone()
        if not row or not row["win"]:
            return {"rank": None}

        if category == "highest_ascension":
            ahead = conn.execute(
                """
                SELECT COUNT(*) AS c FROM runs
                WHERE win = 1 AND character = ?
                  AND (ascension > ? OR (ascension = ? AND run_time < ?))
            """,
                [
                    row["character"],
                    row["ascension"],
                    row["ascension"],
                    row["run_time"],
                ],
            ).fetchone()["c"]
        else:
            ahead = conn.execute(
                """
                SELECT COUNT(*) AS c FROM runs
                WHERE win = 1 AND character = ?
                  AND run_time < ?
            """,
                [row["character"], row["run_time"]],
            ).fetchone()["c"]
        return {"rank": ahead + 1, "category": category}


_DOMINION_ID = re.compile(r"[A-Z0-9_]{1,64}")


@router.get("/encounter-stats", tags=["Runs"])
@limiter.limit(
    rate_limit_config.endpoint_limit("runs.get_encounter_stats_endpoint", "60/minute")
)
def get_encounter_stats_endpoint(
    request: Request,
    response: Response,
    act: str | None = None,
    room_type: str | None = None,
    multiplayer: str | None = None,
    page: int = 1,
    limit: int = 50,
    bracket: str | None = None,
    build_id: str | None = None,
    encounter: str | None = None,
    game_mode: str | None = None,
    dominion: str | None = None,
):
    """Per-encounter combat stats over submitted runs.

    Served from the precomputed run-entity-stats snapshot (built in the
    same all-runs walk as the entity / community / charts stats), so this
    is an O(rows) slice rather than a per-request walk over every run's
    `map_point_history`. Counts official runs only — Ascension 11+ and
    non-official-character (modded) runs are excluded at snapshot build
    time, matching the rest of the stats.

    Query params:
      * `act` — comma-separated list of acts to include (e.g. `1,2`).
        Omit for all.
      * `room_type` — comma-separated list of room types
        (`monster,elite,boss`). Omit for all.
      * `multiplayer` — `only` returns multiplayer-only runs,
        `exclude` removes multiplayer runs, omit for both.
      * `page` (default 1) + `limit` (default 50, max 200) — pagination
        applied after grouping, sorted by sample size descending.
      * `bracket` — `solo`, `2p`, `3p`, `4p`, or a content bracket: `a10`,
        `wr30`, `wr50`, `wr75` (A10-gated win-rate tiers). Omit for all
        runs; anything else is a 400.
      * `build_id` — one of the recent game versions the snapshot keeps a
        slice for (e.g. `v0.107.1`); an unknown version is a 400.
      * `encounter` — comma-separated encounter ids to keep (a monster
        page asks for just its own fights). Omit for all.
      * `game_mode` — `standard`, `daily`, `custom`, `blitz` or `dread`.
        Omit for every mode together. Combines with `bracket` and
        `build_id`.
      * `dominion` — Dread only: the encounter id of the act boss whose
        dominion was active (e.g. `AEONGLASS_BOSS`). A run file names a
        boss only once the run reaches it, so this covers the fights
        before the boss in acts that got that far, and `fatal` and
        `abandoned` are always 0 under it. Combines with `bracket` and
        `build_id`; any `game_mode` other than `dread` is a 400.

    Each row contains the encounter's total appearances, fatal count,
    avg damage taken, avg turns, plus a `characters` array with the
    same fields scoped per character. Returns `{encounters, page,
    limit, total, has_next}`. Served from the in-memory snapshot, which
    is built on both the Mongo and SQLite paths.
    """
    if bracket is not None and bracket not in (
        "solo",
        "2p",
        "3p",
        "4p",
        "a10",
        "wr30",
        "wr50",
        "wr75",
    ):
        raise HTTPException(status_code=400, detail="bad bracket")
    if not is_game_mode_filter(game_mode):
        raise HTTPException(status_code=400, detail="bad game_mode")
    game_mode = game_mode or None
    dominion = (dominion or "").strip().upper() or None
    if dominion is not None:
        if not _DOMINION_ID.fullmatch(dominion):
            raise HTTPException(status_code=400, detail="bad dominion")
        if game_mode not in (None, "dread"):
            raise HTTPException(
                status_code=400, detail="dominion only applies to dread"
            )

    from ..services.run_entity_stats import (
        get_encounter_stats as _get_encounter_stats,
        get_recent_stat_versions,
    )

    # A version filter must name one of the recent versions we keep a slice for;
    # reject unknowns rather than silently serving the all-versions data.
    if build_id is not None and build_id not in get_recent_stat_versions():
        raise HTTPException(status_code=400, detail="unknown or unsupported version")

    acts = [int(a) for a in act.split(",") if a.strip().isdigit()] if act else None
    room_types = (
        [r.strip().lower() for r in room_type.split(",") if r.strip()]
        if room_type
        else None
    )
    encounters = (
        [e.strip().upper() for e in encounter.split(",") if e.strip()][:50]
        if encounter
        else None
    )
    result = _get_encounter_stats(
        acts=acts,
        room_types=room_types,
        multiplayer=multiplayer,
        page=page,
        limit=limit,
        bracket=bracket,
        build_id=build_id,
        encounters=encounters,
        game_mode=game_mode,
        dominion=dominion,
    )
    # A not-yet-built snapshot answers empty; don't let the edge cache that
    # for an hour and keep serving zeros after the data lands.
    if not result.get("encounters"):
        response.headers["Cache-Control"] = "no-store"
    return result


@router.get("/encounter-series", tags=["Runs"])
@limiter.limit(
    rate_limit_config.endpoint_limit("runs.get_encounter_series_endpoint", "60/minute")
)
def get_encounter_series_endpoint(request: Request, response: Response, encounter: str):
    """The given encounters (comma-separated ids, max 20) rolled up per
    bracket and per recent game version in one response, for the bestiary
    charts. Rows carry the same fields as /encounter-stats."""
    ids = [e.strip().upper() for e in encounter.split(",") if e.strip()][:20]
    if not ids:
        raise HTTPException(status_code=400, detail="encounter required")
    from ..services.run_entity_stats import get_encounter_series

    result = get_encounter_series(ids)
    if not any(result["brackets"].values()):
        response.headers["Cache-Control"] = "no-store"
    else:
        response.headers["Cache-Control"] = (
            "public, max-age=300, stale-while-revalidate=3600"
        )
    return result


@router.get("/versions", tags=["Runs"])
def get_run_versions(request: Request):
    """Return distinct build_id values from submitted runs.

    `versions` includes release-candidate builds (`v0.109.0-rc.1`); those are
    valid version brackets too, with their own cells.
    `stat_versions` is the subset (newest first) the stats snapshot carries a
    per-version encounter slice for — the options the stats-page version
    dropdown should offer, since only these have version-filtered data.
    """
    from ..services.data_service import list_data_versions
    from ..services.run_entity_stats import get_recent_stat_versions

    stat_versions = get_recent_stat_versions()
    data_versions = list_data_versions()
    if os.environ.get("MONGO_URL", "").strip():
        from ..services.runs_db_mongo import distinct_build_ids

        return {
            "versions": distinct_build_ids(),
            "stat_versions": stat_versions,
            "data_versions": data_versions,
        }

    from ..services.runs_db import get_conn

    with get_conn() as conn:
        rows = conn.execute(
            "SELECT DISTINCT build_id FROM runs WHERE build_id IS NOT NULL AND build_id != '' ORDER BY build_id DESC"
        ).fetchall()
        return {
            "versions": [r["build_id"] for r in rows],
            "stat_versions": stat_versions,
        }


@router.get("/shared/{run_hash}", tags=["Runs"])
# Per-IP cap. Legitimate share-link traffic is one request per run; this
# only bites scrapers enumerating hashes — which was sustaining ~8 req/s
# against this single endpoint and pegging the worker at 100% CPU.
@limiter.limit(rate_limit_config.endpoint_limit("runs.get_shared_run", "60/minute"))
def get_shared_run(run_hash: str, request: Request):
    """Retrieve a shared run by its hash, merged with DB-side username.

    The on-disk run JSON is the immutable client-submitted blob — it does
    not contain the submitter's username, since users may attach a name
    AFTER submitting via /api/runs/claim. The username lives in the
    SQLite runs row. Without merging, /shared dropped usernames entirely
    even though /api/runs/list happily reported them.
    """
    using_mongo = bool(os.environ.get("MONGO_URL", "").strip())

    # Redis layer (15min TTL): runs are immutable so this is safe to serve
    # straight from cache; the short TTL absorbs share-link bursts without
    # every viewed run squatting in memory forever. 404s are never cached.
    redis_key = f"run:{run_hash}"
    redis_cached = app_cache.get_json(redis_key)
    if redis_cached is not None:
        return redis_cached

    def _attach_username(blob: dict) -> dict:
        # Flag beta-build runs so the client merges the beta catalog when it
        # resolves deck/relic/potion entities that only exist in the beta data
        # tree. build_id like "v0.107.0" with a matching data-beta dir = beta.
        from ..services.data_service import BETA_DATA_DIR

        bid = (blob.get("build_id") or "").strip()
        blob["is_beta"] = bool(bid) and (BETA_DATA_DIR / bid).exists()
        # Normalize the optional DPS payload (raw client data) into a validated
        # `damage` field and drop the raw key, so the run page reads one shape.
        from ..services.runs_db_mongo import clean_damage

        blob["damage"] = clean_damage(blob.pop("_spirecodex_damage", None))
        # Co-op sibling hashes all serve this same blob; tell the frontend
        # which hash is canonical so sibling pages can canonical-link to it.
        from ..services.runs_db_mongo import primary_share_hash

        primary = primary_share_hash(blob)
        if primary and primary != run_hash:
            blob["primary_hash"] = primary
        # Which players[] entry this hash belongs to, so the page renders the
        # viewed player's character instead of the host's on co-op siblings.
        from ..services.runs_db_mongo import player_index_for_hash

        idx = player_index_for_hash(blob, run_hash)
        if idx is not None:
            blob["player_index"] = idx
        if using_mongo:
            from ..services.runs_db_mongo import get_share_meta_for_hash

            meta = get_share_meta_for_hash(run_hash)
            if meta.get("username"):
                blob["username"] = meta["username"]
            if meta.get("hidden"):
                blob["hidden"] = True
                blob["hidden_reason"] = meta.get("hidden_reason")
            blob["has_replay"] = bool(meta.get("has_replay"))
            if meta.get("competitive"):
                blob["competitive"] = {
                    "state": meta["competitive"],
                    "bracket": meta.get("competitive_bracket"),
                    "reasons": meta.get("competitive_reasons") or [],
                }
            return blob

        from ..services.runs_db import get_conn

        with get_conn() as conn:
            row = conn.execute(
                "SELECT username FROM runs WHERE run_hash = ?", (run_hash,)
            ).fetchone()
            if row and row["username"]:
                blob["username"] = row["username"]
        return blob

    cached = _load_run_blob(run_hash)
    if cached is not None:
        result = _attach_username(json.loads(cached))
        app_cache.set_json(redis_key, result, ttl_seconds=15 * 60)
        return result

    # Fallback for multiplayer: find sibling player runs by seed.
    if using_mongo:
        from ..services.runs_db_mongo import find_sibling_hashes

        siblings = find_sibling_hashes(run_hash)
        if not siblings:
            # Differentiate "no such run" vs "no sibling has a file" — if
            # the hash is unknown to the DB entirely, that's a 404.
            from ..services.runs_db_mongo import _get_collection

            row = _get_collection().find_one({"_id": run_hash}, {"_id": 1})
            if not row:
                raise HTTPException(status_code=404, detail="Run not found")
    else:
        from ..services.runs_db import get_conn

        with get_conn() as conn:
            row = conn.execute(
                "SELECT seed, character FROM runs WHERE run_hash = ?", (run_hash,)
            ).fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Run not found")
            siblings = [
                r["run_hash"]
                for r in conn.execute(
                    "SELECT run_hash FROM runs WHERE seed = ? AND run_hash != ?",
                    (row["seed"], run_hash),
                ).fetchall()
            ]

    for sib_hash in siblings:
        sib_file = _data_dir / "runs" / f"{sib_hash}.json"
        if sib_file.exists():
            with open(sib_file, "r", encoding="utf-8") as f:
                try:
                    sib_data = json.load(f)
                except ValueError:
                    continue
            from ..services.runs_db import write_run_file_atomic

            write_run_file_atomic(_data_dir / "runs" / f"{run_hash}.json", sib_data)
            _load_run_blob.cache_clear()
            result = _attach_username(sib_data)
            app_cache.set_json(redis_key, result, ttl_seconds=15 * 60)
            return result

    raise HTTPException(status_code=404, detail="Run data not available")


# Per-entity run stats — drives the "Stats" tab on each detail page.
# Aggregates which runs picked a specific relic / card / potion, the
# win rate when picked, the per-character distribution, and the most
# recent submission. Cache is precomputed in process memory; first
# request after TTL expiry blocks for the rebuild (a few seconds).
_ENTITY_STATS_TYPES = {"relics", "cards", "potions"}


@router.get("/stats/{entity_type}/{entity_id}", tags=["Runs"])
@limiter.limit(
    rate_limit_config.endpoint_limit("runs.get_entity_run_stats", "120/minute")
)
def get_entity_run_stats(
    request: Request, response: Response, entity_type: str, entity_id: str
):
    """Community run stats for one card, relic, or potion: Codex Score,
    picks, wins, win rate, pick rate, Codex Elo where one exists, plus
    per-bracket (`brackets`) and per-character (`by_character`) splits.
    Zero-filled when the entity hasn't shown up in a submitted run yet.

    The top level and every `brackets` entry also carry the metrics
    table's lift family: `lift` is the win rate in points above what the
    entity's holders' own track records predict (null under the sample
    floor), `lift_n` the seats with a known expectation, `win_rate_ci`
    the Wilson 95% interval in percent, and `hold_rate` the share of the
    bracket's seats that held the entity (null when seats are unknown).
    Each `brackets` entry has its own `baseline_win_rate`, the win rate of
    the average held entity of that type inside the bracket, so a bracket's
    win rate is compared with its own cohort and not the all-runs figure.
    Relic blocks also carry `removed` (seats whose copy left before run
    end) and `removed_rate`."""
    if entity_type not in _ENTITY_STATS_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"entity_type must be one of {sorted(_ENTITY_STATS_TYPES)}",
        )
    # Changes only when a lake generation applies, and the pull purges the
    # /api/runs/stats prefix — so serve it long-lived with background
    # revalidation instead of inheriting the generic 30s /api/runs default
    # (whose expiry kept the edge permanently EXPIRED on entity pages).
    response.headers["Cache-Control"] = (
        "public, max-age=300, stale-while-revalidate=3600"
        if snapshot_loaded()
        else "no-store"
    )
    stats = get_entity_stats(entity_type, entity_id)
    if stats is None:
        # Entity hasn't appeared in any submitted run yet — return a
        # zero-filled stub so the UI can render "No runs yet" gracefully
        # without a separate not-found branch.
        return {
            "entity_type": entity_type,
            "entity_id": entity_id.upper(),
            "picks": 0,
            "wins": 0,
            "win_rate": 0.0,
            "pick_rate": 0.0,
            "total_runs": 0,
            "baseline_win_rate": 0.0,
            "score": None,
            "elo": None,
            "brackets": {},
            "by_character": [],
            "last_submitted_at": None,
            "last_run_hash": None,
        }
    return stats


@router.get("/stats/{entity_type}/{entity_id}/history", tags=["Runs"])
@limiter.limit(
    rate_limit_config.endpoint_limit(
        "runs.get_entity_metric_history_endpoint", "120/minute"
    )
)
def get_entity_metric_history_endpoint(
    request: Request,
    entity_type: str,
    entity_id: str,
    bracket: str = "all",
):
    """Daily Codex Score + Elo history for one entity, for the trend charts.
    Empty until the archive accumulates (it only grows going forward)."""
    if entity_type not in _ENTITY_STATS_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"entity_type must be one of {sorted(_ENTITY_STATS_TYPES)}",
        )
    if bracket not in ("all", "a10", "wr30", "wr50", "wr75"):
        raise HTTPException(status_code=400, detail="bad bracket")
    return {
        "entity_type": entity_type,
        "entity_id": entity_id.upper(),
        "bracket": bracket,
        "points": get_entity_metric_history(entity_type, entity_id, bracket),
    }


_ENTITY_SCORES_TTL_SECONDS = 30 * 60


def _entity_scores_stamp(loaded: bool, folds_cube: bool) -> str | None:
    """Stamp for a scores payload: the entity store, plus the entity cube
    for bracket views. The files on disk for a read, what this worker has
    loaded for a write. None keeps the payload on the plain short TTL."""
    from ..services import lake_stats, run_entity_stats

    try:
        if loaded:
            store = run_entity_stats.lake_overlay_generation()
            cube = lake_stats.entity_cube_loaded_sig() if folds_cube else ()
        else:
            store = lake_stats.entity_store_disk_mtime()
            cube = lake_stats.entity_cube_disk_sig() if folds_cube else ()
    except Exception:
        return None
    if store is None or cube is None:
        return None
    return cache_stamp.release_stamp(f"{store!r}|{cube!r}")


@router.get("/scores/{entity_type}", tags=["Runs"])
@limiter.limit(rate_limit_config.endpoint_limit("runs.get_entity_scores", "60/minute"))
def get_entity_scores(
    request: Request,
    entity_type: str,
    character: str | None = None,
    act: int | None = Query(
        None,
        ge=1,
        le=3,
        description=(
            "Relics only: restrict to pickups made during this act "
            "(3 includes later acts). Scores are graded against a per-act "
            "baseline so survivorship into later acts doesn't inflate them."
        ),
    ),
    bracket: str | None = Query(
        None,
        description=(
            "Content bracket: grade scores within one run bracket instead of all "
            "runs. a10 = Ascension 10; wr30/wr50/wr75 = A10 runs from players "
            "above that overall win rate; also a game version (v0.108.0) or a "
            "key:version composite (a10:v0.108.0). Does not combine with act "
            "or character."
        ),
    ),
    stat_filter: str | None = Query(
        None,
        description=(
            "Alias for bracket using the in-game mod's bracket names: a10, "
            "a10_wr30, a10_wr50, a10_wr75 (map to a10/wr30/wr50/wr75). 'all' is "
            "the default and need not be sent. Takes precedence over bracket."
        ),
    ),
    cohort: str | None = Query(
        None, description="Deprecated alias for `bracket` (the param was renamed)."
    ),
    include_skip: bool = Query(
        False,
        description=(
            "Cards only: add a reserved SKIP pseudo-entry rating the option of "
            "taking nothing. Its Elo comes from the same Bradley-Terry fit "
            "(a picked card beats SKIP; SKIP beats every card on a screen "
            "where nothing was taken). `offered` counts every reward screen, "
            "`picked` the screens skipped, so `pick_rate` is the community "
            "skip rate; off_act/pick_act carry the per-act split. The rating "
            "is all-runs (like Elo generally) regardless of bracket."
        ),
    ),
):
    """All Codex Scores for one entity type, keyed by ID.

    Each entry carries the 0-100 Codex Score plus picks/wins/win_rate, and
    the Codex Elo where one exists (null otherwise). Cards that are
    never a reward pick (curses, statuses, events, tokens, starters) are
    excluded. With `act` set (relics only), stats cover only pickups made
    during that act, graded against that act's baseline. Used by list pages
    to render the score column / sort by tier without N round-trips to
    /stats/{type}/{id}. Cached at the same TTL as the per-entity stats since
    both derive from the same walk.

    `character` (e.g. NECROBINDER) switches each entry to that character's
    slice when its sample is big enough, falling back to global otherwise;
    entries then carry `scope: "character" | "global"`. Used by the in-game
    mod for deck-context scoring. Without it the shape is unchanged.
    """
    if entity_type not in _ENTITY_STATS_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"entity_type must be one of {sorted(_ENTITY_STATS_TYPES)}",
        )
    if act is not None and entity_type != "relics":
        raise HTTPException(
            status_code=400, detail="act filtering is only available for relics"
        )
    char = character.strip().upper() if character else None
    # Back-compat: ?cohort= was renamed to ?bracket=; honor the old name when the
    # new one isn't supplied.
    if cohort and not bracket:
        bracket = cohort
    # The in-game mod sends ?stat_filter= with its StatBracket names; fold those
    # onto the bracket dimension (the website uses ?bracket= directly).
    if stat_filter:
        bracket = _STAT_FILTER_TO_BRACKET.get(stat_filter.strip().lower(), bracket)
    # Lake-foldable brackets (mode axes and composites like solo:standard)
    # pass through even though the snapshot's validator doesn't know them;
    # anything neither side knows is a 400, never a silent all-runs answer.
    try:
        bracket, bchar = split_bracket_character(bracket)
        brk = ensure_known_bracket(bracket)
    except UnknownBracket as e:
        raise HTTPException(status_code=400, detail=f"unknown bracket: {e}")
    if brk == "all":
        brk = None
    # Redis layer: hit constantly by tier-list pages and detail sort columns.
    # Key carries every response-shaping param.
    cache_key = app_cache.entity_scores_key(
        entity_type,
        act=act,
        character=char,
        bracket=f"{brk or 'all'}|char:{bchar}" if bchar else brk,
    )
    folds_cube = bool(brk or bchar)
    cached = cache_stamp.get(cache_key, _entity_scores_stamp(False, folds_cube))
    if cached is not None:
        result = cached
    else:
        built_from = _entity_scores_stamp(True, folds_cube)
        result = get_all_entity_scores(
            entity_type,
            character=char,
            act=act,
            bracket=brk,
            bracket_character=bchar,
        )
        # While the snapshot is rebuilding (post-deploy), the result is an empty
        # shell; caching it would extend the gap past the rebuild for everyone.
        if snapshot_loaded():
            if built_from is None:
                app_cache.set_json(cache_key, result, ttl_seconds=5 * 60)
            else:
                cache_stamp.put(
                    cache_key, result, built_from, _ENTITY_SCORES_TTL_SECONDS
                )
    # Injected after the cache: the SKIP block is store-cached and all-runs,
    # so it doesn't need (or want) a per-bracket cache slot of its own.
    if include_skip and entity_type == "cards":
        from ..services.lake_stats import (
            _SKILL_BRACKET_NAMES,
            _parse_lake_bracket,
            skip_summary,
        )

        skip = skip_summary()
        if skip:
            # Skill brackets get the skip rating from that bracket's own
            # fit; other brackets (and stores predating per-bracket fits)
            # serve the all-runs rating.
            skip_elo = skip.get("elo")
            parsed = _parse_lake_bracket(brk)
            if parsed and (parsed[1] is not None or parsed[2] is not None):
                by_bracket = skip.get("elo_by_bracket") or {}
                key = _SKILL_BRACKET_NAMES.get(parsed[2])
                if f"pl:{parsed[1]}" in by_bracket:
                    key = f"pl:{parsed[1]}:{key}" if key else f"pl:{parsed[1]}"
                if key:
                    skip_elo = by_bracket.get(key, skip_elo)
            offered = skip.get("offered") or 0
            result = dict(result)
            result["SKIP"] = {
                "score": None,
                "elo": skip_elo,
                "elo_source": skip.get("elo_source") or "fit",
                "elo_by_bracket": skip.get("elo_by_bracket"),
                "picks": skip.get("picked"),
                "wins": None,
                "win_rate": None,
                "pick_rate": (
                    round((skip.get("picked") or 0) / offered * 100, 1)
                    if offered
                    else 0.0
                ),
                "offered": offered,
                "off_act": skip.get("off_act"),
                "pick_act": skip.get("pick_act"),
            }
    return result


@router.get("/snapshot-status", tags=["Runs"])
@limiter.limit(
    rate_limit_config.endpoint_limit("runs.runs_snapshot_status", "120/minute")
)
def runs_snapshot_status(request: Request, response: Response):
    """Whether the stats snapshot is loaded, rebuilding after a deploy, or
    serving a previous version while the current one builds. Lets the UI
    show "stats are rebuilding" instead of rendering empty charts as if the
    data were gone."""
    response.headers["Cache-Control"] = "no-store"
    return snapshot_status()


@router.get("/pulse", tags=["Runs"])
@limiter.limit(rate_limit_config.endpoint_limit("runs.runs_pulse", "240/minute"))
def runs_pulse(request: Request, response: Response):
    """Community totals as of the store cursor, plus the hot overlay's
    counters. The hot counters are reported, not added: nothing rebases them
    against the store yet, so adding them counts every upload since the
    cursor a second time. 5s shared cache so the edge absorbs all polling."""
    response.headers["Cache-Control"] = "public, max-age=5, s-maxage=5"
    from ..services.live_overlay import hot_totals
    from ..services.run_entity_stats import global_totals

    base = global_totals()
    hot = hot_totals()
    st = snapshot_status()
    return {
        "total_runs": base.get("total_runs") or 0,
        "total_wins": base.get("total_wins") or 0,
        "hot_runs": hot.get("runs", 0),
        "data_through": st.get("data_through"),
    }


@router.get("/community-stats", tags=["Runs"])
@limiter.limit(rate_limit_config.endpoint_limit("runs.community_stats", "60/minute"))
def community_stats(request: Request, response: Response, bracket: str | None = None):
    """Community / fun stats for the /stats hub and /stats/encounters: per-event
    player decision breakdowns, deadliest encounters/events, headline totals by
    ascension and character, and a few records and quirks. Official game
    content only (modded entities are filtered out). Served from the lake
    when it's loaded, else from the stats snapshot, so this is an in-memory
    read.

    `bracket` takes the same keys as /api/runs/metrics/{entity_type}: plain
    keys (`solo`, `a10`, `wr50`, ...), player:skill composites, a game
    version, or any of those composed with a version (`solo:wr50:v0.107.1`).
    Omit it for all runs. An unknown bracket is a 400."""
    # One grammar for every bracket surface: plain keys, player:skill
    # composites, game versions, and any of those composed with a version
    # (solo:wr50:v0.107.1). Shared with the entity endpoints so this route
    # can't drift from what the snapshot actually materializes.
    # Lake serve mode first: the cube folds ANY mode x players x skill
    # combination -- including composites the snapshot never materialized --
    # so composed brackets must reach the lake before the snapshot-grammar
    # validation can 400 them. Any miss falls through unchanged.
    from ..services import lake_stats

    lake_payload = lake_stats.community_payload(bracket)
    if lake_payload is not None:
        response.headers["Cache-Control"] = "public, max-age=300"
        return lake_payload
    if bracket is not None:
        from ..services.run_entity_stats import is_valid_stat_bracket

        if not is_valid_stat_bracket(bracket):
            raise HTTPException(status_code=400, detail="bad bracket")
    # An empty shell during a post-deploy rebuild must not stick in the
    # edge cache for 5 minutes on top of the rebuild itself.
    response.headers["Cache-Control"] = (
        "public, max-age=300" if snapshot_loaded() else "no-store"
    )
    return get_community_fun_stats(bracket=bracket)


@router.get("/me/picks", tags=["Runs"])
@limiter.limit(rate_limit_config.endpoint_limit("runs.my_picks", "60/minute"))
def my_picks(request: Request, response: Response):
    """The signed-in player's own pick rates across decision surfaces (card
    rewards + ancient 3-relic offers for now). Scoped to the JWT's verified
    steam_id; never accepts an arbitrary steam_id param (self-only)."""
    auth_header = request.headers.get("authorization") or ""
    if not auth_header.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="auth required")
    from ..services.auth_jwt import decode_token
    from ..services import player_stats_cache
    from ..services.runs_db_mongo import get_user_picks

    claims = decode_token(auth_header[7:].strip())
    steam_id = str((claims or {}).get("steam_id") or "")
    if not steam_id.isdigit():
        raise HTTPException(status_code=401, detail="invalid token")

    response.headers["Cache-Control"] = "private, max-age=60"
    return player_stats_cache.cached(
        player_stats_cache.steam_key(steam_id),
        "picks",
        lambda: get_user_picks(steam_id),
    )


def _metrics_response(
    kind: str, bracket: str, character: str | None = None, lang: str | None = None
) -> Response:
    """One metrics table as stored or freshly built JSON text. Edges and
    clients may keep it, except while a post-deploy rebuild runs: an empty
    table cached at the edge would outlive the rebuild."""
    text = metrics_cache.body(kind, bracket, character, lang)
    return Response(
        content=text,
        media_type="application/json",
        headers={
            "Cache-Control": "public, max-age=300, stale-while-revalidate=600"
            if snapshot_loaded()
            else "no-store"
        },
    )


@router.get("/metrics/shops", tags=["Runs"])
@limiter.limit(rate_limit_config.endpoint_limit("runs.get_shop_metrics", "60/minute"))
def get_shop_metrics(request: Request, response: Response, bracket: str = "all"):
    """Shop shelf table for one run bracket, powers /stats/shops.

    One row per (entity_type, id) seen on a shop shelf: `seen` shelf
    appearances (one per seat per visit), `bought`, `buy_rate`, `wins` and
    the win rate of the seats that bought it with a Wilson `win_rate_ci`,
    and `lift` (win rate minus those players' floor-adjusted expected win
    rate at the shop's floor, in percentage points; null under 20 seats).
    `bracket` takes the same keys as /metrics/{entity_type}; an unknown
    bracket is a 400.
    """
    try:
        return _metrics_response("shops", bracket)
    except UnknownBracket as e:
        raise HTTPException(status_code=400, detail=f"unknown bracket: {e}")


@router.get("/metrics/events", tags=["Runs"])
@limiter.limit(rate_limit_config.endpoint_limit("runs.get_event_metrics", "60/minute"))
def get_event_metrics(request: Request, response: Response, bracket: str = "all"):
    """Event choice table for one run bracket, powers /stats/events.

    One row per (event, option): `chosen` seats, `share` of that event's
    choices, `wins` and the win rate of the seats that chose it with a
    Wilson `win_rate_ci`, and `lift` against the floor-adjusted expectation
    at the event's floor (null under 20 seats). `bracket` takes the same
    keys as /metrics/{entity_type}; an unknown bracket is a 400.
    """
    try:
        return _metrics_response("events", bracket)
    except UnknownBracket as e:
        raise HTTPException(status_code=400, detail=f"unknown bracket: {e}")


@router.get("/metrics/campfires", tags=["Runs"])
@limiter.limit(
    rate_limit_config.endpoint_limit("runs.get_campfire_metrics", "60/minute")
)
def get_campfire_metrics(
    request: Request,
    response: Response,
    bracket: str = "all",
    lang: str = Depends(get_lang),
):
    """Rest-site choice table for one run bracket, powers /stats/campfires.

    One row per choice (HEAL, SMITH, ...) with its `name` in `lang`:
    `chosen` seats, `share` of all
    campfire choices, `low_hp_share` (chosen below half HP), `wins` and the
    win rate with a Wilson `win_rate_ci`, and `lift` against the
    floor-adjusted expectation at the campfire's floor (null under 20
    seats). `bracket` takes the same keys as /metrics/{entity_type}; an
    unknown bracket is a 400.
    """
    try:
        return _metrics_response("campfires", bracket, lang=lang)
    except UnknownBracket as e:
        raise HTTPException(status_code=400, detail=f"unknown bracket: {e}")


@router.get("/metrics/upgrades", tags=["Runs"])
@limiter.limit(
    rate_limit_config.endpoint_limit("runs.get_upgrade_metrics", "60/minute")
)
def get_upgrade_metrics(
    request: Request,
    response: Response,
    bracket: str = "all",
    character: str | None = None,
):
    """Which card to upgrade at a campfire Smith, ranked from real Smith choices.

    Each Smith is treated like a card pick: the card upgraded beats every
    other upgradeable card in that deck at that floor, and those head-to-heads
    fit an Upgrade Elo with the same solver as the card-reward Codex Elo. One
    row per card: `elo` (null when the card has too few Smith head-to-heads
    in this slice), `picks` (times it was the card upgraded at a Smith),
    `wins`, and the `win_rate` of those runs with a Wilson `win_rate_ci`.
    Rows come sorted by `elo`, best first. Rank by `elo`: the win rate leans
    toward cards that get upgraded in long runs.

    `bracket` takes the player, skill and game mode keys of
    /metrics/{entity_type} (`solo`, `2p`, `a10`, `wr50`, `standard`,
    `solo:a10`, ...). Game version parts are not supported here and are a
    400, like any unknown bracket. `character` (e.g. IRONCLAD) ranks that
    character's own Smith choices, a co-op seat counting as its own
    character; it combines with any bracket.
    """
    try:
        bracket, bchar = split_bracket_character(bracket)
        bracket = ensure_known_bracket(bracket)
        return _metrics_response("upgrades", bracket, character or bchar)
    except UnknownBracket as e:
        raise HTTPException(status_code=400, detail=f"unknown bracket: {e}")


@router.get("/metrics/{entity_type}", tags=["Runs"])
@limiter.limit(rate_limit_config.endpoint_limit("runs.get_entity_metrics", "60/minute"))
def get_entity_metrics(
    request: Request,
    response: Response,
    entity_type: str,
    bracket: str = "all",
    character: str | None = None,
    cohort: str | None = None,
):
    """Dense metrics table for one entity type, powers /stats/cards, /stats/relics and /stats/potions.

    Each row carries the win-outcome metrics (Codex Score, Win% with a
    Wilson 95% `win_rate_ci`, `lift` = win rate minus those players' own
    expected win rate in percentage points over `lift_n` seats, null under
    20) AND the revealed-preference metrics (Codex Elo, Pick%, per-act pick
    splits) plus raw counts. The expectation behind `lift` is
    floor-adjusted: a seat that acquired the entity at floor f is compared
    with P(win | the run reached f), from that player's other runs when
    they have five that deep, else the community curve. Potions carry no
    pickup floor, so their lift is unadjusted (floor 1). Counts are per
    seat: a 4P run is four seats, `hold_rate` = picks / `total_seats`.
    Cards carry Elo/Pick% from reward screens, relics from free relic
    screens (ancient offers, boss relics, event choices; shop shelves and
    lists where everything was taken are not offers) plus a `wax` block
    for Toy Box copies, relics `removed` / `removed_rate`, potions `used` /
    `use_rate` and no Pick%. Served
    from the lake's entity cube, so it's one in-memory fold per bracket;
    the client sorts and filters the whole table locally.

    `bracket` slices to a run bracket: `all` (default), `solo`, `2p`, `3p`,
    `4p`, `a10` (ascension 10), `daily`, `custom`, `standard`, plus the
    win-rate skill tiers `wr30`/`wr50`/`wr75`, and composites of those
    (`solo:standard`, `solo:a10`). Brackets also compose with game versions:
    a bare version is a bracket (`?bracket=v0.110.0`), and any key composes
    with one (`?bracket=solo:wr30:v0.110.0`); the versions on offer are
    listed by `/api/runs/versions`, and without one the table spans every
    patch. An unknown bracket is a 400, never a quiet all-runs answer.
    `cohort` is a deprecated alias for `bracket` (the param was renamed).

    Source data: every submitted run at Ascension 0-10 played on an official
    character, all game modes included unless a mode bracket says otherwise,
    minus runs hidden by moderation. The win-rate tiers count A10 runs from
    submitters whose lifetime win rate (5-run minimum, on claimed runs)
    beats the tier's threshold.

    `character` (e.g. IRONCLAD) combines with any bracket, including the
    player x skill composites: `?bracket=solo:a10&character=IRONCLAD` is
    Ironclad's solo A10 table. From the lake, character rows carry their own
    Codex Elo (fitted over that character's choice screens only), Pick%,
    per-act splits and lift; the snapshot fallback carries Score and Win%
    only. Character views also return
    `character_runs` / `character_wins`, that character's own run count
    inside the bracket, next to the bracket-wide `total_runs`, so clients
    can show the character's real share. Null when the bracket carries no
    per-character split (daily/custom).
    """
    # Back-compat: ?cohort= was renamed to ?bracket=; honor the old name.
    if cohort is not None and bracket == "all":
        bracket = cohort
    if entity_type not in _ENTITY_STATS_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"entity_type must be one of {sorted(_ENTITY_STATS_TYPES)}",
        )
    try:
        bracket, bchar = split_bracket_character(bracket)
        bracket = ensure_known_bracket(bracket)
    except UnknownBracket as e:
        raise HTTPException(status_code=400, detail=f"unknown bracket: {e}")
    return _metrics_response(entity_type, bracket, character or bchar)


@router.get("/top/{entity_type}/{character}", tags=["Runs"])
@limiter.limit(
    rate_limit_config.endpoint_limit("runs.get_top_for_character", "120/minute")
)
def get_top_for_character(
    request: Request, entity_type: str, character: str, limit: int = 5
):
    """Most-picked entities of a type for one character, ranked by picks.

    Powers the "Top 5 picked" sections on character pages. Returns a
    list of {entity_id, picks, wins, win_rate, score}; empty while the
    snapshot is cold or the character has no runs yet.
    """
    if entity_type not in _ENTITY_STATS_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"entity_type must be one of {sorted(_ENTITY_STATS_TYPES)}",
        )
    limit = max(1, min(limit, 20))
    return get_top_entities_for_character(entity_type, character, limit)


# Stats reads come from the materialized `stats_summary` collection,
# populated by a background refresher (start_stats_refresher) that
# runs in exactly one worker via a Mongo-based lease. The endpoint
# does a single find_one() — sub-millisecond reads, no aggregation on
# the user path.
#
# Filtered combos NOT in the hot list (rare ascension/seed/username
# filters) fall through to the live get_stats() — slow but functional.
# In-process LRU caches those for the duration of the worker so
# repeated rare queries still benefit.
_STATS_FALLBACK_TTL_SECONDS = 300
_STATS_FALLBACK_MAX_ENTRIES = 256
_SEED_RANK_CACHE_TTL_SECONDS = 30
_stats_fallback_cache: dict[tuple, tuple[float, dict]] = {}


def _remember_stats_fallback(cache_key: tuple, result: dict) -> None:
    _stats_fallback_cache.pop(cache_key, None)
    while len(_stats_fallback_cache) >= _STATS_FALLBACK_MAX_ENTRIES:
        del _stats_fallback_cache[next(iter(_stats_fallback_cache))]
    _stats_fallback_cache[cache_key] = (time.monotonic(), result)


_REFRESHER_INTERVAL_SECONDS = 60
_SUMMARY_INTERVAL_SECONDS = max(
    300, int(os.environ.get("STATS_SUMMARY_INTERVAL_SECONDS", "") or 7200)
)
_PREWARM_INTERVAL_SECONDS = max(
    300, int(os.environ.get("CHART_PREWARM_INTERVAL_SECONDS", "") or 7200)
)
_VECTORS_INTERVAL_SECONDS = max(
    3600, int(os.environ.get("RUN_VECTORS_INTERVAL_SECONDS", "") or 86400)
)
_cadence = {"summary": 0.0, "prewarm": 0.0, "vectors": 0.0}
_side_jobs: dict[str, float] = {}
_blob_backfill_kicked = False


def _kick_side_job(name: str, fn) -> None:
    """Run fn on a daemon thread, one in flight per name, so the hour-long
    summary/prewarm jobs never block the every-minute stats tick."""
    import threading

    started = _side_jobs.get(name)
    if started:
        if time.time() - started > 600:
            logger.warning(
                "%s job still in flight after %.0fs; skipping kick",
                name,
                time.time() - started,
            )
        return
    _side_jobs[name] = time.time()

    def _run() -> None:
        try:
            fn()
        except Exception:
            logger.warning("%s job failed", name, exc_info=True)
        finally:
            _side_jobs.pop(name, None)

    threading.Thread(target=_run, daemon=True, name=f"stats-{name}").start()


def _maybe_kick_blob_backfill() -> None:
    """Heal any gap between data/runs files and the run_blobs collection,
    once per process lifetime, on this instance's first leader cycle (i.e.
    in the rebuilder). Kicked after the snapshot tick with the other side
    jobs — the tick's finalize pins the GIL and pegs Mongo, so anything
    started before it just races it — and runs on a side-job thread so it
    never delays the tick or startup. RUN_BLOBS_STARTUP_BACKFILL=off skips
    it entirely."""
    global _blob_backfill_kicked
    if _blob_backfill_kicked:
        return
    if os.environ.get("RUN_BLOBS_STARTUP_BACKFILL", "on").strip().lower() in (
        "off",
        "0",
        "false",
    ):
        return
    _blob_backfill_kicked = True

    def _backfill() -> None:
        from ..services.runs_db_mongo import backfill_run_blobs

        backfill_run_blobs()

    _kick_side_job("blob-backfill", _backfill)


def start_stats_refresher() -> None:
    """Spawn the daemon thread that keeps the materialized stats
    collection fresh.

    Uses a Mongo-based lease so only ONE worker across the pool
    actually runs the heavy aggregation cycle. Others spin idle
    every refresh interval and the lease auto-rotates if the holder
    dies.

    STATS_REFRESHER=off opts an instance out of the lease entirely:
    the web containers set it so the heavy walk runs only in the
    dedicated rebuilder service, whose container survives web deploys
    (which used to kill every in-flight rebuild).
    """
    if os.environ.get("STATS_REFRESHER", "on").strip().lower() in (
        "off",
        "0",
        "false",
        "no",
    ):
        logger.info("stats refresher disabled on this instance (STATS_REFRESHER=off)")
        return
    import threading

    def _loop() -> None:
        # Lazy import — runs_db_mongo only exists when MONGO_URL is set.
        # If we're on the SQLite path this thread is harmless (the
        # imports below raise; we catch and back off).
        while True:
            try:
                from ..services.runs_db_mongo import try_acquire_refresh_lease

                if try_acquire_refresh_lease():
                    # The lease lasts 90s but the snapshot walk inside this
                    # cycle can take 10+ minutes. Without renewal mid-cycle,
                    # leadership rotates while the holder is still walking and
                    # every worker ends up rebuilding concurrently (the
                    # June 11 forty-minute stampede). Heartbeat keeps the
                    # lease ours for as long as the cycle actually runs.
                    hb_stop = threading.Event()

                    def _heartbeat() -> None:
                        while not hb_stop.wait(30):
                            try:
                                try_acquire_refresh_lease()
                            except Exception:
                                pass

                    hb = threading.Thread(
                        target=_heartbeat, daemon=True, name="lease-heartbeat"
                    )
                    hb.start()
                    try:
                        _run_refresh_cycle()
                    finally:
                        hb_stop.set()
            except Exception:
                # Expected on the SQLite path (no Mongo to refresh); a real
                # Mongo deployment failing here must be visible, not silent.
                if os.environ.get("MONGO_URL", "").strip():
                    logger.warning("stats refresher cycle failed", exc_info=True)
            time.sleep(_REFRESHER_INTERVAL_SECONDS)

    def _run_refresh_cycle() -> None:
        from ..services.runs_db_mongo import (
            refresh_home_stats,
            refresh_leaderboard_summary,
        )

        _cyc0 = time.time()
        logger.info("refresh cycle: starting (leader)")

        # Stats aggregations run after the tick: its finalize pins the GIL and
        # pegs Mongo for minutes, so anything kicked before it just races it.
        _kick_side_job("home_stats", refresh_home_stats)

        def _competitive_forfeits() -> None:
            from ..services.competitive_starts import forfeit_stale

            forfeit_stale()

        _kick_side_job("competitive_forfeits", _competitive_forfeits)
        # Startup files -> run_blobs backfill, first leader cycle only.
        _maybe_kick_blob_backfill()

        if (
            os.environ.get("RUN_VECTORS", "on").strip().lower()
            not in ("off", "0", "false")
            and time.time() - _cadence["vectors"] >= _VECTORS_INTERVAL_SECONDS
        ):
            _cadence["vectors"] = time.time()

            def _vectors() -> None:
                from ..services.run_vectors import build_run_vectors

                build_run_vectors()

            _kick_side_job("run_vectors", _vectors)

        if time.time() - _cadence["summary"] >= _SUMMARY_INTERVAL_SECONDS:
            _cadence["summary"] = time.time()

            def _summaries() -> None:
                refresh_leaderboard_summary()
                logger.info(
                    "refresh cycle: leaderboard summary done at %.1fs",
                    time.time() - _cyc0,
                )

            _kick_side_job("summaries", _summaries)
        # Proactive warm of the entity-scores cache so tier pages serve
        # straight from Redis cluster-wide. Only after something was
        # actually persisted; a no-op tick has nothing new to warm.
        try:
            # Never warm Redis from an unloaded cache: that would push
            # empty score maps cluster-wide with the warm TTL.
            if app_cache.enabled() and snapshot_loaded():
                for etype in ("cards", "relics", "potions"):
                    app_cache.set_json(
                        app_cache.entity_scores_key(etype),
                        get_all_entity_scores(etype),
                        ttl_seconds=app_cache.WARM_TTL_SECONDS,
                    )
                for warm_act in (1, 2, 3):
                    app_cache.set_json(
                        app_cache.entity_scores_key("relics", act=warm_act),
                        get_all_entity_scores("relics", act=warm_act),
                        ttl_seconds=app_cache.WARM_TTL_SECONDS,
                    )
        except Exception:
            logger.warning("entity-scores cache warm failed", exc_info=True)

        # Charts prewarm on its own thread and cadence: it can run up to its
        # 15-minute budget and must never block the stats tick.
        # Never alongside a full walk: the prewarm loads its own 1.37M-row
        # charts frame (measured 965s / ~0.6GB on 2026-08-25), and stacking
        # that on top of the walk's accumulators is half of what OOM-killed
        # the rebuilder. The cadence stamp is left alone so it runs on the
        # next cycle once the walk finishes.
        if (
            app_cache.enabled()
            and time.time() - _cadence["prewarm"] >= _PREWARM_INTERVAL_SECONDS
            and not entity_stats_full_walk_in_progress()
        ):
            _cadence["prewarm"] = time.time()

            def _prewarm() -> None:
                from .charts import prewarm_charts

                prewarm_charts()
                logger.info(
                    "refresh cycle: charts prewarm done at %.1fs",
                    time.time() - _cyc0,
                )

            _kick_side_job("prewarm", _prewarm)

    threading.Thread(target=_loop, daemon=True, name="stats-refresher").start()


# The homepage needs only the headline numbers + character table; these four
# arrays are ~4.2MB of the ~4.3MB payload and only the stats page reads them.
_HEAVY_STATS_KEYS = ("top_cards", "pick_rates", "top_relics", "top_potions")


def _compact_stats(doc: dict) -> dict:
    return {k: v for k, v in doc.items() if k not in _HEAVY_STATS_KEYS}


@router.get("/stats", tags=["Runs"])
@limiter.limit(
    rate_limit_config.endpoint_limit("runs.get_community_stats", "120/minute")
)
def get_community_stats(
    request: Request,
    response: Response,
    character: str | None = None,
    win: str | None = None,
    ascension: str | None = None,
    game_mode: str | None = None,
    players: str | None = None,
    username: str | None = None,
    compact: bool = False,
):
    """Get aggregated run stats. Community-wide by default; pass
    `username` to narrow to a single uploader.

    Read path:
      0. Redis (60s TTL, cluster-wide).
      1. Try the materialized stats_summary collection (sub-ms).
      2. If the filter combo isn't in the hot list / hasn't been
         materialized yet, fall through to a process-local TTL cache.
      3. On cache miss, run the live aggregation (slow, ~5-10s).
    """
    # The stats payload changes on the ingest cycle, and the ingest purges
    # this prefix at the edge when it publishes — so serve it long-lived
    # with background revalidation instead of the generic 30s (whose every
    # expiry made one visitor pay the full multi-second origin cost).
    response.headers["Cache-Control"] = (
        "public, max-age=300, stale-while-revalidate=3600"
    )
    # Canonicalize every filter BEFORE any key is built from it. Each raw
    # spelling otherwise mints its own Redis key, lock, TTL-cache entry, and
    # permanent stats_summary document — an unauthenticated amplification
    # vector (e.g. every out-of-range ascension aliased to the same official
    # query under a distinct durable key).
    if username:
        username = username.strip().lower()
        if not re.fullmatch(r"[a-z0-9_\- ]{1,32}", username):
            raise HTTPException(status_code=400, detail="bad username")
    if character:
        character = character.strip().upper()
        if not re.fullmatch(r"[A-Z0-9_]{1,40}", character):
            raise HTTPException(status_code=400, detail="bad character")
    if win not in (None, "", "true", "false", "abandoned"):
        raise HTTPException(status_code=400, detail="bad win filter")
    if not is_game_mode_filter(game_mode):
        raise HTTPException(status_code=400, detail="bad game_mode")
    if players not in (None, "", "single", "multi", "1", "2", "3", "4"):
        raise HTTPException(status_code=400, detail="bad players")
    if ascension is not None and ascension.strip():
        try:
            asc = int(ascension)
        except ValueError:
            raise HTTPException(status_code=400, detail="ascension must be an integer")
        if not 0 <= asc <= 10:
            raise HTTPException(status_code=400, detail="ascension must be 0-10")
        ascension = str(asc)
    # 0. Redis layer: one cluster-wide copy per filter combo, refreshed on
    # the same cadence as the refresher cycle. Misses fall through to the
    # existing chain unchanged.
    key_players = players
    if players == "single" and os.environ.get("MONGO_URL", "").strip():
        key_players = "1"
    redis_key = app_cache.stats_key(
        character=character,
        win=win,
        ascension=ascension,
        game_mode=game_mode,
        players=key_players,
        username=username,
    )
    redis_cached = app_cache.get_json(redis_key)
    if redis_cached is not None:
        return _compact_stats(redis_cached) if compact else redis_cached

    # 1. Materialized view path
    try:
        from ..services.runs_db_mongo import (
            read_stats_summary,
            stats_summary_is_materialized,
        )

        materialized = read_stats_summary(
            character=character,
            win=win,
            ascension=ascension,
            game_mode=game_mode,
            players=players,
            username=username,
        )
        if materialized is not None:
            lake_owned = stats_summary_is_materialized(
                character, win, ascension, game_mode, players, username
            )
            app_cache.set_json(
                redis_key,
                materialized,
                ttl_seconds=app_cache.WARM_TTL_SECONDS if lake_owned else 60,
            )
            return _compact_stats(materialized) if compact else materialized
    except Exception:
        # Not on the Mongo path (SQLite fallback) — keep going.
        pass

    # 2. Process-local TTL cache for rare filter combos
    cache_key = (character, win, ascension, game_mode, players, username)
    now = time.monotonic()
    hit = _stats_fallback_cache.get(cache_key)
    if hit and now - hit[0] < _STATS_FALLBACK_TTL_SECONDS:
        return _compact_stats(hit[1]) if compact else hit[1]
    for k in [
        k
        for k, (t, _) in _stats_fallback_cache.items()
        if now - t >= _STATS_FALLBACK_TTL_SECONDS
    ]:
        del _stats_fallback_cache[k]

    # 3. Slow path: live aggregation. Single-flight per filter combo: the
    # first miss takes a short Redis lock and computes; concurrent misses
    # poll briefly for the winner's Redis write instead of stacking
    # identical multi-second aggregations on Mongo. If the winner's result
    # never lands (Redis down, holder died), fall through and compute
    # anyway — degraded behavior is today's behavior, never worse.
    lock_key = f"lock:{redis_key}"
    lock_acquired = app_cache.acquire_lock(lock_key, ttl_seconds=30)
    if not lock_acquired:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            time.sleep(0.25)
            winner = app_cache.get_json(redis_key)
            if winner is not None:
                return _compact_stats(winner) if compact else winner

    try:
        # Bounded so an aggregation that outgrew the data can never hold the
        # request past the gateway timeout (issue #868): it either finishes
        # inside the cap or aborts into a clear 503, and combos the refresher
        # owns get materialized within minutes regardless.
        try:
            result = get_stats(
                character=character,
                win=win,
                ascension=ascension,
                game_mode=game_mode,
                players=players,
                username=username,
                max_time_ms=20_000,
            )
        except ExecutionTimeout:
            raise HTTPException(
                status_code=503,
                detail=(
                    "Stats for this filter combination took too long to "
                    "compute. Try again later."
                ),
                headers={"Retry-After": "120"},
            )
        _remember_stats_fallback(cache_key, result)
        app_cache.set_json(redis_key, result, ttl_seconds=60)

        # Lazy write-through to stats_summary so subsequent requests for this
        # combo -- on any worker -- serve from the materialized view instead
        # of paying the 5-10s aggregation again. Hot combos still get
        # overwritten by the periodic refresher; non-hot combos persist until
        # something else replaces them.
        try:
            from ..services.runs_db_mongo import write_stats_summary

            # Empty results (junk username, no matching runs) aren't worth a
            # permanent summary document; Redis's 60s copy absorbs repeats.
            if result.get("total_runs"):
                write_stats_summary(
                    result,
                    character=character,
                    win=win,
                    ascension=ascension,
                    game_mode=game_mode,
                    players=players,
                    username=username,
                )
        except Exception:
            pass
    finally:
        if lock_acquired:
            app_cache.delete(lock_key)

    return _compact_stats(result) if compact else result


@router.get("/{run_hash}/similar", tags=["Runs"])
@limiter.limit(rate_limit_config.endpoint_limit("runs.get_similar_runs", "60/minute"))
def get_similar_runs(
    request: Request, response: Response, run_hash: str, lang: str = "eng"
):
    """Nearest winning solo decks to this run, from the nightly composition
    vectors, plus the cards/relics those winners took that this run didn't."""
    run_hash = run_hash.strip()
    cache_key = f"simruns:{run_hash}:{lang}"
    cached = app_cache.get_json(cache_key)
    if cached is not None:
        response.headers["Cache-Control"] = "public, max-age=300"
        return cached
    empty = {
        "run_hash": run_hash,
        "items": [],
        "winners_also_took": [],
        "available": False,
    }
    from ..services.run_vectors import available, similar_runs

    if not (os.environ.get("MONGO_URL", "").strip() and available()):
        response.headers["Cache-Control"] = "no-store"
        return empty
    try:
        result = similar_runs(run_hash)
    except Exception:
        logger.warning("similar-runs lookup failed for %s", run_hash, exc_info=True)
        result = None
    if result is None:
        response.headers["Cache-Control"] = "no-store"
        return empty
    from ..services.run_vectors import full_catalog

    try:
        cards = {
            str(c.get("id", "")).upper(): c.get("name")
            for c in full_catalog("cards", lang)
        }
        relics = {
            str(r.get("id", "")).upper(): r.get("name")
            for r in full_catalog("relics", lang)
        }
    except Exception:
        cards, relics = {}, {}
    for w in result["winners_also_took"]:
        catalog = cards if w["etype"] == "cards" else relics
        w["name"] = catalog.get(w["id"]) or w["id"].replace("_", " ").title()
    arch = result.get("archetype")
    if arch:
        from ..services.run_vectors import archetype_alias

        arch["name"] = archetype_alias(arch["defining_cards"]) or " + ".join(
            cards.get(i) or i.replace("_", " ").title()
            for i in arch["defining_cards"][:2]
        )
    payload = {"run_hash": run_hash, "available": True, **result}
    app_cache.set_json(cache_key, payload, ttl_seconds=6 * 3600)
    response.headers["Cache-Control"] = "public, max-age=300"
    return payload


@router.get(
    "/archetypes",
    tags=["Runs"],
    responses={200: {"model": ArchetypesResponse}},
)
@limiter.limit(rate_limit_config.endpoint_limit("runs.get_archetypes", "60/minute"))
def get_archetypes(
    request: Request,
    response: Response,
    lang: str = Query(
        "eng", description="Language for card and relic names, e.g. eng, deu, jpn."
    ),
):
    """Community deck archetypes per character, the data behind /archetypes.

    Runs are clustered nightly by what they held (cards and relics). Each
    archetype lists the cards and relics that define it, how many runs fall
    in it, its share of the character's runs, its win rate, example run
    hashes, and its share and win rate across recent game versions.

    Only clusters with 50+ runs and at least one defining card are listed;
    shares still count every run, so they don't sum to 100.
    `cards` and `relics` are the wider set each archetype leans on, strongest
    first, for tagging a card or relic with the builds it belongs to.
    `available` is false until the first build exists. Cached for 10 minutes."""
    cache_key = f"archetypes:{lang}"
    cached = app_cache.get_json(cache_key)
    if cached is not None:
        response.headers["Cache-Control"] = "public, max-age=600"
        return cached
    from ..services.run_vectors import load_archetypes

    data = load_archetypes()
    if not data:
        # Mid-rebuild the file can be briefly unreadable; a transient
        # "available: false" here gets baked into ISR and edge caches for
        # hours, so serve the last good payload instead when we have one.
        last_good = app_cache.get_json(f"archetypes:lastgood:{lang}")
        if last_good is not None:
            response.headers["Cache-Control"] = "public, max-age=120"
            return last_good
        response.headers["Cache-Control"] = "no-store"
        return {"available": False, "characters": {}}
    from ..services.run_vectors import full_catalog

    try:
        cards = {
            str(c.get("id", "")).upper(): c.get("name")
            for c in full_catalog("cards", lang)
        }
        relics = {
            str(r.get("id", "")).upper(): r.get("name")
            for r in full_catalog("relics", lang)
        }
    except Exception:
        cards, relics = {}, {}

    def _name(catalog: dict, eid: str) -> str:
        return catalog.get(eid) or eid.replace("_", " ").title()

    def _members(catalog: dict, stored, defining: list) -> list[dict]:
        pairs = stored if stored is not None else [[i, None] for i in defining]
        return [{"id": i, "name": _name(catalog, i), "lift": lift} for i, lift in pairs]

    def _ver_key(v: str):
        try:
            return tuple(int(x) for x in v.lstrip("v").split("."))
        except ValueError:
            return (0,)

    out_chars: dict[str, list] = {}
    for ch, clusters in (data.get("characters") or {}).items():
        char_total = sum(c["size"] for c in clusters) or 1
        ver_totals: dict[str, int] = {}
        for c in clusters:
            for v, sw in (c.get("versions") or {}).items():
                ver_totals[v] = ver_totals.get(v, 0) + sw[0]
        tracked = sorted((v for v, n in ver_totals.items() if n >= 200), key=_ver_key)[
            -6:
        ]
        recent = tracked[-2:]
        rows = []
        for c in clusters:
            if c["size"] < 50:
                continue
            # Archetypes are card-driven: a cluster with no distinctive
            # cards is a character's catch-all deck, not a build, even when
            # a couple of relics cleared the lift bar. Real archetypes'
            # share stays computed against ALL runs so the numbers remain
            # honest.
            if not c["defining_cards"]:
                continue
            trend = None
            if len(recent) == 2:
                now_v, prev_v = recent[1], recent[0]
                share_now = (
                    (c.get("versions", {}).get(now_v, [0])[0]) / ver_totals[now_v]
                )
                share_prev = (
                    (c.get("versions", {}).get(prev_v, [0])[0]) / ver_totals[prev_v]
                )
                trend = {
                    "version": now_v,
                    "delta": round((share_now - share_prev) * 100, 1),
                }
            from ..services.run_vectors import archetype_alias

            history = []
            for v in tracked:
                size_v, wins_v = c.get("versions", {}).get(v, [0, 0])[:2]
                history.append(
                    {
                        "version": v,
                        "share": round(size_v / ver_totals[v] * 100, 1),
                        "win_rate": round(wins_v / size_v * 100, 1) if size_v else 0.0,
                    }
                )
            rows.append(
                {
                    "trend": trend,
                    "history": history,
                    "name": archetype_alias(c["defining_cards"])
                    or " + ".join(_name(cards, i) for i in c["defining_cards"][:2])
                    or ch.title(),
                    "size": c["size"],
                    "share": round(c["size"] / char_total * 100, 1),
                    "win_rate": c["win_rate"],
                    "defining_cards": [
                        {"id": i, "name": _name(cards, i)} for i in c["defining_cards"]
                    ],
                    "defining_relics": [
                        {"id": i, "name": _name(relics, i)}
                        for i in c["defining_relics"]
                    ],
                    "cards": _members(cards, c.get("cards"), c["defining_cards"]),
                    "relics": _members(relics, c.get("relics"), c["defining_relics"]),
                    "example_runs": c["example_runs"],
                }
            )
        out_chars[ch] = rows
    payload = {
        "available": True,
        "built_at": data.get("built_at"),
        "characters": out_chars,
    }
    app_cache.set_json(cache_key, payload, ttl_seconds=1800)
    app_cache.set_json(f"archetypes:lastgood:{lang}", payload, ttl_seconds=7 * 86400)
    response.headers["Cache-Control"] = "public, max-age=600"
    return payload


def _seed_predicates(
    deck: str,
    offered: str,
    relics: str,
    events: str,
    ancient: str | None,
    ancient_act: int | None,
    neow: str,
    bosses: str,
    elites: str,
    shop: str,
    ancient_offers: str,
) -> list:
    """The finder's query language, one comma list per kind. Items are
    ID[:count][@act][<=floor][>=floor][#seat], e.g. BASH:2@1<=5 means at
    least two offers of Bash in act 1 by floor 5. Anything that does not
    parse is a 422, never a silently different search."""
    import re

    from ..services.seed_profiles import (
        MAX_PREDICATES,
        Predicate,
        PredicateError,
    )

    item_re = re.compile(
        r"^(?P<id>[A-Z0-9_]+)(?::(?P<count>\d{1,2}))?(?:@(?P<act>\d))?"
        r"(?:<=(?P<fmax>\d{1,2}))?(?:>=(?P<fmin>\d{1,2}))?(?:#(?P<seat>\d))?$"
    )
    out: list = []

    def take(kind: str, raw: str, act: int | None = None) -> None:
        for part in raw.split(","):
            part = part.strip().upper().replace(" ", "")
            if not part:
                continue
            m = item_re.match(part)
            if not m:
                raise PredicateError(f"cannot read {part!r}")
            out.append(
                Predicate(
                    kind,
                    m.group("id"),
                    act=int(m.group("act")) if m.group("act") else act,
                    floor_max=int(m.group("fmax")) if m.group("fmax") else None,
                    floor_min=int(m.group("fmin")) if m.group("fmin") else None,
                    seat=int(m.group("seat")) if m.group("seat") else None,
                    count=int(m.group("count") or 1),
                )
            )

    take("deck", deck)
    take("offered", offered)
    take("relic", relics)
    take("event", events)
    take("neow", neow, act=1)
    take("ancient_offer", ancient_offers)
    take("boss", bosses)
    take("elite", elites)
    if ancient:
        take("ancient", ancient, act=ancient_act)
    for part in shop.split(","):
        part = part.strip().upper()
        if not part:
            continue
        kind = "shop_card"
        if ":" in part and part.split(":", 1)[0] in ("CARD", "RELIC", "POTION"):
            prefix, part = part.split(":", 1)
            kind = f"shop_{prefix.lower()}"
        take(kind, part)
    if len(out) > MAX_PREDICATES:
        raise PredicateError(f"at most {MAX_PREDICATES} predicates")
    return out


def _legacy_compatible(predicates: list, chars: tuple, build_id, players, win) -> bool:
    """The pre-index scan only knew deck, offered, relic, event and one
    ancient with an act, for one character; anything else has no legacy
    answer and must wait for the index rather than return a looser one."""
    if build_id or players or win or len(chars) > 1:
        return False
    for pr in predicates:
        if pr.kind not in ("deck", "offered", "relic", "event", "ancient"):
            return False
        if pr.floor_max is not None or pr.floor_min is not None or pr.seat is not None:
            return False
        if pr.act is not None and pr.kind != "ancient":
            return False
    return True


@router.get("/seed-finder", tags=["Runs"], include_in_schema=False)
@limiter.limit(rate_limit_config.endpoint_limit("runs.get_seed_finder", "20/minute"))
def get_seed_finder(
    request: Request,
    response: Response,
    character: str | None = None,
    deck: str = "",
    offered: str = "",
    relics: str = "",
    events: str = "",
    ancient: str | None = None,
    ancient_act: int | None = Query(None, ge=1, le=4),
    neow: str = "",
    ancient_offers: str = "",
    bosses: str = "",
    elites: str = "",
    shop: str = "",
    build_id: str | None = Query(None, max_length=24),
    players: int | None = Query(None, ge=1, le=4),
    win: bool = False,
    evidence: Literal["recorded", "predicted", "any"] = "any",
    limit: int = Query(20, ge=1, le=50),
):
    """Find seeds the community has demonstrably played into a combination
    of content: Neow and ancient offers, card rewards (by act, floor window
    and count), relics, events, bosses, elites, shop stock and final deck,
    scoped to a game version, lobby size and characters. Every hit is one
    real run that showed all of it. Ranked by predicates matched, then
    wins, then runs."""
    import hashlib

    from ..services import seed_profiles
    from ..services.seed_profiles import PredicateError

    chars = tuple(
        sorted(
            {
                c.strip()
                for c in (character or "")
                .upper()
                .replace("+", ",")
                .replace(" ", ",")
                .split(",")
                if c.strip() and c.strip() != "ANY"
            }
        )
    )
    try:
        predicates = _seed_predicates(
            deck,
            offered,
            relics,
            events,
            ancient,
            ancient_act,
            neow,
            bosses,
            elites,
            shop,
            ancient_offers,
        )
    except PredicateError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    if not predicates:
        response.headers["Cache-Control"] = "no-store"
        return {"available": False, "detail": "give me at least one predicate"}

    if not seed_profiles.available():
        if evidence != "predicted" and _legacy_compatible(
            predicates, chars, build_id, players, win
        ):
            found = _legacy_seed_finder(
                chars[0] if chars else None,
                deck,
                offered,
                relics,
                events,
                ancient,
                ancient_act,
                limit,
            )
            response.headers["Cache-Control"] = "no-store"
            if not found or found.get("available") is False:
                return {
                    "available": False,
                    "detail": (found or {}).get("detail") or "error",
                }
            return {"available": True, **found}
        response.headers["Cache-Control"] = "no-store"
        response.status_code = 503
        return {"available": False, "detail": "index_building"}

    key_src = "|".join(
        [
            seed_profiles.generation(),
            ",".join(chars),
            ";".join(pr.label() for pr in predicates),
            build_id or "",
            str(players or ""),
            str(win),
            evidence,
            str(limit),
        ]
    )
    cache_key = "seedfind2:" + hashlib.sha1(key_src.encode()).hexdigest()
    cached = app_cache.get_json(cache_key)
    if cached is not None:
        response.headers["Cache-Control"] = "public, max-age=300"
        return cached
    try:
        found = seed_profiles.search(
            predicates,
            seed_profiles.Scope(
                build_id=build_id or None,
                player_count=players,
                characters=chars,
                win_only=win,
                evidence=evidence,
            ),
            limit=limit,
        )
    except PredicateError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except Exception:
        logger.exception("seed finder index query failed")
        response.headers["Cache-Control"] = "no-store"
        response.status_code = 503
        return {"available": False, "detail": "index_error"}
    payload = {
        "available": True,
        "engine": "index",
        "index": seed_profiles.meta(),
        **found,
    }
    app_cache.set_json(cache_key, payload, ttl_seconds=600)
    response.headers["Cache-Control"] = "public, max-age=300"
    return payload


def _legacy_seed_finder(
    char: str | None,
    deck: str,
    offered: str,
    relics: str,
    events: str,
    ancient: str | None,
    ancient_act: int | None,
    limit: int,
) -> dict:
    """The live Mongo scan the finder used before the seed index existed;
    still the answer on a box that has not pulled the index yet, and only
    for the queries it can express."""

    def _counted(raw: str) -> list[tuple[str, int]]:
        out = []
        for part in raw.split(","):
            part = part.strip().upper()
            if not part:
                continue
            pid, _, n = part.partition(":")
            try:
                out.append((pid, max(1, int(n)) if n else 1))
            except ValueError:
                out.append((pid, 1))
        return out

    from ..services.seed_finder import find_seeds

    try:
        found = find_seeds(
            char,
            _counted(deck),
            _counted(offered),
            sorted(r.strip().upper() for r in relics.split(",") if r.strip()),
            sorted(e.strip().upper() for e in events.split(",") if e.strip()),
            (ancient or "").strip().upper() or None,
            ancient_act,
            limit=limit,
        )
    except Exception:
        logger.warning("seed finder failed", exc_info=True)
        return {"available": False, "detail": "error"}
    if found:
        found["engine"] = "legacy"
    return found or {"available": False, "detail": "error"}


@router.get("/seed-finder/meta", tags=["Runs"], include_in_schema=False)
def get_seed_finder_meta(request: Request, response: Response):
    from ..services import seed_profiles

    response.headers["Cache-Control"] = "public, max-age=300"
    return {"available": seed_profiles.available(), **seed_profiles.meta()}


@router.get("/seed-finder/random", tags=["Runs"], include_in_schema=False)
@limiter.limit(
    rate_limit_config.endpoint_limit("runs.get_seed_finder_random", "10/minute")
)
def get_seed_finder_random(
    request: Request,
    response: Response,
    build_id: str | None = Query(None, max_length=24),
    min_runs: int = Query(1, ge=1, le=100),
):
    from ..services import seed_profiles

    response.headers["Cache-Control"] = "no-store"
    if not seed_profiles.available():
        response.status_code = 503
        return {"available": False, "detail": "index_building"}
    try:
        pick = seed_profiles.random_seed(build_id or None, min_runs)
    except Exception:
        logger.exception("seed finder random failed")
        response.status_code = 503
        return {"available": False, "detail": "index_error"}
    if pick is None:
        return {"available": False, "detail": "no_seed"}
    return {"available": True, "seed": pick}


@router.get("/seed-finder/seed/{seed}", tags=["Runs"], include_in_schema=False)
@limiter.limit(rate_limit_config.endpoint_limit("runs.get_seed_profile", "20/minute"))
def get_seed_profile(
    request: Request,
    response: Response,
    seed: str,
    build_id: str | None = Query(None, max_length=24),
    party: str = Query("", max_length=64),
):
    """Everything the community's runs have shown for one seed: Neow offers,
    bosses, ancients, events, card rewards by floor, relics, final deck,
    shop stock and the act 1 map when a replay recorded it, per version and
    party."""
    from ..services import seed_profiles

    cleaned = seed_profiles.normalize_seed(seed)
    if not cleaned:
        raise HTTPException(status_code=422, detail="seed is required")
    characters = tuple(
        ch.strip().upper() for ch in party.replace("+", ",").split(",") if ch.strip()
    )
    if characters and (
        not 1 <= len(characters) <= 4
        or any(ch not in official_characters() for ch in characters)
    ):
        raise HTTPException(status_code=422, detail="unsupported party")
    if not seed_profiles.available() and not (build_id and characters):
        response.headers["Cache-Control"] = "no-store"
        response.status_code = 503
        return {
            "available": False,
            "detail": "index_building",
            "seed": cleaned,
            "variants": [],
        }
    cache_key = f"seedprofile:{seed_profiles.generation()}:{cleaned}:{build_id or ''}:{'+'.join(characters)}"
    cached = app_cache.get_json(cache_key)
    if cached is not None:
        response.headers["Cache-Control"] = "public, max-age=300"
        return cached
    try:
        prof = seed_profiles.profile(cleaned, build_id or None, characters)
    except Exception:
        logger.exception("seed profile failed")
        response.headers["Cache-Control"] = "no-store"
        response.status_code = 503
        return {
            "available": False,
            "detail": "index_error",
            "seed": cleaned,
            "variants": [],
        }
    payload = {"available": True, **prof}
    app_cache.set_json(cache_key, payload, ttl_seconds=600)
    response.headers["Cache-Control"] = "public, max-age=300"
    return payload


_VECTOR_CACHE_TTL_SECONDS = 6 * 60 * 60


def _vector_stamp(loaded: bool) -> str | None:
    """Stamp for payloads computed from the run vectors: the build on disk
    for a read, the build this worker has loaded for a write."""
    from ..services import run_vectors

    try:
        generation = (
            run_vectors.loaded_generation() if loaded else run_vectors.disk_generation()
        )
    except Exception:
        return None
    return cache_stamp.release_stamp(generation)


@router.get("/encounter-builds", tags=["Runs"])
@limiter.limit(
    rate_limit_config.endpoint_limit("runs.get_encounter_builds", "60/minute")
)
def get_encounter_builds(
    request: Request, response: Response, encounter: str, lang: str = "eng"
):
    """Which community archetypes die to an encounter and which walk past it:
    per-archetype death rate at this encounter from the nightly vector build."""
    enc = encounter.strip().upper()
    cache_key = f"encbuilds:{enc}:{lang}"
    cached = cache_stamp.get(cache_key, _vector_stamp(loaded=False))
    if cached is not None:
        response.headers["Cache-Control"] = "public, max-age=600"
        return cached
    from ..services.run_vectors import encounter_builds

    built_from = _vector_stamp(loaded=True)
    try:
        rows = encounter_builds(enc)
    except Exception:
        logger.warning("encounter builds failed", exc_info=True)
        rows = None
    if rows is None or not any(r["deaths"] for r in rows):
        response.headers["Cache-Control"] = "no-store"
        return {"available": False, "encounter": enc, "builds": []}
    from ..services.run_vectors import full_catalog

    try:
        card_names = {
            str(c.get("id", "")).upper(): c.get("name")
            for c in full_catalog("cards", lang)
        }
        relic_names = {
            str(r.get("id", "")).upper(): r.get("name")
            for r in full_catalog("relics", lang)
        }
    except Exception:
        card_names, relic_names = {}, {}

    def _cname(i: str) -> str:
        return card_names.get(i) or i.replace("_", " ").title()

    try:
        from ..services.run_vectors import archetype_alias
    except ImportError:
        archetype_alias = None

    for r in rows:
        raw = r["defining_cards"]
        alias = archetype_alias(raw) if archetype_alias else None
        r["name"] = (
            alias or " + ".join(_cname(i) for i in raw[:2]) or r["character"].title()
        )
        r["defining_cards"] = [{"id": i, "name": _cname(i)} for i in raw]
        r["defining_relics"] = [
            {"id": i, "name": relic_names.get(i) or i.replace("_", " ").title()}
            for i in r["defining_relics"]
        ]
    rows.sort(key=lambda r: -r["death_rate"])
    payload = {"available": True, "encounter": enc, "builds": rows}
    if built_from is None:
        app_cache.set_json(cache_key, payload, ttl_seconds=1800)
    else:
        cache_stamp.put(cache_key, payload, built_from, _VECTOR_CACHE_TTL_SECONDS)
    response.headers["Cache-Control"] = "public, max-age=600"
    return payload


@router.get("/deck-advisor", tags=["Runs"])
@limiter.limit(rate_limit_config.endpoint_limit("runs.get_deck_advisor", "120/minute"))
def get_deck_advisor(
    request: Request,
    response: Response,
    character: str,
    cards: str = "",
    relics: str = "",
    limit: int = Query(8, ge=1, le=20),
    lang: str = "eng",
):
    """Deck advisor: among the winning decks nearest this partial deck, the
    cards and relics they carry that the draft doesn't yet, with the share of
    those winners carrying each."""
    import hashlib

    char = character.strip().upper()
    card_ids = sorted(c.strip().upper() for c in cards.split(",") if c.strip())
    relic_ids = sorted(r.strip().upper() for r in relics.split(",") if r.strip())
    key_src = f"{char}|{','.join(card_ids)}|{','.join(relic_ids)}|{limit}|{lang}"
    cache_key = "deckadv:" + hashlib.sha1(key_src.encode()).hexdigest()
    cached = cache_stamp.get(cache_key, _vector_stamp(loaded=False))
    if cached is not None:
        response.headers["Cache-Control"] = "public, max-age=300"
        return cached
    from ..services.run_vectors import deck_advisor

    built_from = _vector_stamp(loaded=True)
    try:
        recs = deck_advisor(
            char,
            [{"id": c} for c in card_ids],
            [{"id": r} for r in relic_ids],
            limit=limit,
        )
    except Exception:
        logger.warning("deck advisor failed", exc_info=True)
        recs = None
    if recs is None:
        response.headers["Cache-Control"] = "no-store"
        return {"available": False, "items": []}
    from ..services.run_vectors import full_catalog

    try:
        card_names = {
            str(c.get("id", "")).upper(): c.get("name")
            for c in full_catalog("cards", lang)
        }
        relic_names = {
            str(r.get("id", "")).upper(): r.get("name")
            for r in full_catalog("relics", lang)
        }
    except Exception:
        card_names, relic_names = {}, {}
    for r in recs:
        catalog = card_names if r["etype"] == "cards" else relic_names
        r["name"] = catalog.get(r["id"]) or r["id"].replace("_", " ").title()
    payload = {"available": True, "character": char, "items": recs}
    if built_from is None:
        app_cache.set_json(cache_key, payload, ttl_seconds=600)
    else:
        cache_stamp.put(cache_key, payload, built_from, _VECTOR_CACHE_TTL_SECONDS)
    response.headers["Cache-Control"] = "public, max-age=300"
    return payload


@router.get("/pick-coach", tags=["Runs"])
@limiter.limit(rate_limit_config.endpoint_limit("runs.get_pick_coach", "120/minute"))
def get_pick_coach(
    request: Request,
    response: Response,
    character: str,
    cards: str = "",
    relics: str = "",
    offer: str = "",
    target: str | None = None,
    lang: str = "eng",
):
    """Build coach: nearest archetypes for a partial deck, and when cards are
    offered, a per-card score from commitment delta toward the target
    archetype, support among nearby winning decks, and offer-conditioned lift."""
    import hashlib

    char = character.strip().upper()
    card_ids = sorted(c.strip().upper() for c in cards.split(",") if c.strip())
    relic_ids = sorted(r.strip().upper() for r in relics.split(",") if r.strip())
    offer_ids = [o.strip().upper() for o in offer.split(",") if o.strip()][:5]
    key_src = f"{char}|{','.join(card_ids)}|{','.join(relic_ids)}|{','.join(offer_ids)}|{target or ''}|{lang}"
    cache_key = "pickcoach:" + hashlib.sha1(key_src.encode()).hexdigest()
    cached = app_cache.get_json(cache_key)
    if cached is not None:
        response.headers["Cache-Control"] = "public, max-age=300"
        return cached
    from ..services.run_vectors import pick_coach

    try:
        coach = pick_coach(
            char,
            [{"id": c} for c in card_ids],
            [{"id": r} for r in relic_ids],
            offer_ids,
            target=(target or "").strip().upper() or None,
        )
    except Exception:
        logger.warning("pick coach failed", exc_info=True)
        coach = None
    if coach is None:
        response.headers["Cache-Control"] = "no-store"
        return {"available": False}

    if offer_ids:
        try:
            from ..services.draft_recs import score_offer

            held = [f"cards:{c}" for c in card_ids] + [f"relics:{r}" for r in relic_ids]
            lift = {
                r["id"]: r
                for r in (score_offer(held, offer_ids, lang) or {}).get("ranked", [])
            }
            for o in coach["offers"]:
                lr = lift.get(o["id"])
                o["take_score"] = lr.get("score") if lr else None
                o["take_base"] = lr.get("base") if lr else None
        except Exception:
            logger.warning("pick coach lift blend failed", exc_info=True)

    from ..services.run_vectors import full_catalog

    try:
        card_names = {
            str(c.get("id", "")).upper(): c.get("name")
            for c in full_catalog("cards", lang)
        }
        relic_names = {
            str(r.get("id", "")).upper(): r.get("name")
            for r in full_catalog("relics", lang)
        }
    except Exception:
        card_names, relic_names = {}, {}

    def _cname(i: str) -> str:
        return card_names.get(i) or i.replace("_", " ").title()

    try:
        from ..services.run_vectors import archetype_alias
    except ImportError:
        archetype_alias = None

    for o in coach["offers"]:
        o["name"] = _cname(o["id"])
    for grp in [coach["target"], *coach["candidates"]]:
        raw = grp["defining_cards"]
        alias = archetype_alias(raw) if archetype_alias else None
        grp["name"] = alias or " + ".join(_cname(i) for i in raw[:2]) or char.title()
        grp["defining_cards"] = [{"id": i, "name": _cname(i)} for i in raw]
        grp["defining_relics"] = [
            {"id": i, "name": relic_names.get(i) or i.replace("_", " ").title()}
            for i in grp["defining_relics"]
        ]
    payload = {"available": True, "character": char, **coach}
    app_cache.set_json(cache_key, payload, ttl_seconds=600)
    response.headers["Cache-Control"] = "public, max-age=300"
    return payload


@router.post("/{run_hash}/hidden", tags=["Runs"])
def set_hidden_from_run_page(request: Request, run_hash: str, body: dict | None = None):
    """Hide or unhide a run from its own page or the owner's profile.

    Admins can hide any run. The run's owner can hide and unhide their own
    runs, except a run a moderator hid. Hidden runs stay on the site but drop
    out of leaderboards, stats and the run browser. Body: {"hidden": bool}.
    """
    from ..services.auth_jwt import get_current_user, is_admin

    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Sign in to hide a run")
    if not os.environ.get("MONGO_URL", "").strip():
        raise HTTPException(status_code=503, detail="run hiding needs MongoDB")
    hidden = bool((body or {}).get("hidden", True))
    from ..services.runs_db_mongo import (
        drop_moderation_tombstones,
        set_run_hidden,
        set_run_hidden_by_owner,
    )

    if is_admin(user):
        result = set_run_hidden(run_hash.strip(), hidden)
        if not hidden:
            drop_moderation_tombstones(result.get("hashes") or [run_hash.strip()])
        logger.info(
            "admin set hidden=%s on run %s from its page: %s", hidden, run_hash, result
        )
    else:
        result = set_run_hidden_by_owner(run_hash.strip(), user, hidden)
        if result.get("error"):
            status = {
                "Run not found": 404,
                "You do not own this run": 403,
                "This run was hidden by a moderator": 409,
            }.get(result["error"], 400)
            raise HTTPException(status_code=status, detail=result["error"])
    _load_run_blob_cached.cache_clear()
    return {"run_hash": run_hash, "hidden": hidden, **result}
