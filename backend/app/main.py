"""Spire Codex API - FastAPI Application."""

import logging
import os
import re
import time
from datetime import datetime, timezone

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.datastructures import MutableHeaders
from pathlib import Path
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from pymongo.errors import ExecutionTimeout

from .routers import (
    cards,
    localizations,
    search,
    characters,
    relics,
    monsters,
    potions,
    enchantments,
    encounters,
    events,
    powers,
    keywords,
    intents,
    orbs,
    afflictions,
    modifiers,
    game_modes,
    achievements,
    badges,
    epochs,
    stories,
    images,
    changelogs,
    feedback,
    acts,
    ascensions,
    names,
    exports,
    competitive,
    leaderboards,
    entity_history,
    update_history,
    ancient_pools,
    runs,
    sandbox,
    pairings,
    draft,
    charts,
    beta,
    replays,
    replays_browse,
    admin,
    admin_searches,
    admin_mentions,
    admin_news,
    admin_thanks,
    mentions_ingest,
    thanks,
    admin_rate_limits,
    admin_api_keys,
    admin_replays,
    admin_cheat_review,
    api_keys,
    glossary,
    guides,
    versions,
    unlocks,
    news,
    merchant,
    mechanics,
    auth_steam,
    auth_discord,
    auth_twitch,
    auth_patreon,
    auth_overwolf,
    auth,
    uninstall,
    qa_feedback,
    tierlists,
    mod_meta,
    players,
    presence,
    announcements,
    telemetry,
)
from .services.data_service import (
    current_channel,
    current_version,
    get_stats,
    list_data_versions,
    load_translation_maps,
)
from .dependencies import get_lang, VALID_LANGUAGES, LANGUAGE_NAMES
from .services import rate_limit_config, route_memo
from .services.replays_db import MAX_GZ_BYTES as REPLAY_MAX_GZ_BYTES
from prometheus_fastapi_instrumentator import Instrumentator

from .metrics import (
    api_errors,
    requests_in_flight,
    requests_by_tier,
    response_size,
    entity_views,
    entity_list_views,
    search_queries,
    language_usage,
    version_usage,
    widget_loads,
    compare_views,
    read_lake_generation,
    read_lake_latest_attempt,
    read_lake_last_full,
    refresh_lake_gauges,
    sweep_dead_worker_gauges,
)

# ── Structured logging ────────────────────────────────────────
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s — %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("spire-codex")

# ── Sentry (optional — set SENTRY_DSN env var to enable) ──────
SENTRY_DSN = os.environ.get("SENTRY_DSN", "")
if SENTRY_DSN:
    try:
        import sentry_sdk

        sentry_sdk.init(
            dsn=SENTRY_DSN,
            traces_sample_rate=0.1,
            environment=os.environ.get("SENTRY_ENV", "production"),
        )
        logger.info("Sentry initialized")
    except ImportError:
        logger.warning("SENTRY_DSN set but sentry-sdk not installed")
    except Exception as e:
        logger.warning("Sentry init failed: %s", e)

# Beta backend deployment marker. `docker-compose.beta.yml` sets
# DISABLE_RUN_SUBMISSIONS=1 on the beta-tagged container (stable
# never sets it), so presence of the var uniquely identifies "this
# process is the beta deployment." Used to tag the default
# `version_usage` counter so beta dashboards see baseline traffic
# without requiring every client to set `?version=latest`.
IS_BETA_BACKEND = os.environ.get("DISABLE_RUN_SUBMISSIONS") == "1"

# Default 300/minute (5 rps) per *real* visitor IP — generous enough
# for honest browsing + embedded tooltip widgets that fan out to several
# /api/* lookups per page, low enough to choke off scraping. Endpoints
# that want a tighter cap (guide submission, auth, feedback) declare
# `@limiter.limit(...)` at the router level and override this default.
# Tier-aware, runtime-tunable via /api/admin/rate-limits. rate_limit_key buckets
# by API key (and carries its tier) or by IP; tier_limit_value reads that tier's
# cap, with per-path endpoint overrides beating the tier cap. slowapi
# re-evaluates both per request, so config changes need no restart.
# key_style="endpoint" scopes each counter by ROUTE, not URL — slowapi's default
# "url" gave every distinct path its own counter, so a scraper enumerating
# /api/cards/{id} across hundreds of ids got the full cap on each one.
# headers_enabled: responses carry X-RateLimit-Limit/Remaining/Reset (and 429s
# a Retry-After) so API consumers can see their quota and back off politely.
# storage_kwargs points the counters at Redis when REDIS_URL is set, so all
# workers share them and a cap means exactly what it says (previously each of
# the 4 workers kept its own in-memory count, ~4x the configured cap).
limiter = Limiter(
    key_func=rate_limit_config.rate_limit_key,
    default_limits=[rate_limit_config.tier_limit_value],
    key_style="endpoint",
    headers_enabled=True,
    **rate_limit_config.storage_kwargs(),
)

app = FastAPI(
    title="Spire Codex API",
    description="Comprehensive API for Slay the Spire 2 game data — cards, characters, relics, monsters, potions, powers, enchantments, encounters, events, epochs, keywords, orbs, afflictions, modifiers, achievements, and more.",
    version="1.0.0",
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


async def _query_time_limit_handler(request: Request, exc: ExecutionTimeout):
    logger.warning("query hit its time limit: %s", request.url.path)
    return JSONResponse(
        status_code=503,
        content={"detail": "This query took too long. Try again shortly."},
    )


app.add_exception_handler(ExecutionTimeout, _query_time_limit_handler)
# Without SlowAPIMiddleware, slowapi's `default_limits` is a no-op
# — it only applies to routes that explicitly use `@limiter.limit()`.
# Roughly 70/85 routes (every entity GET route, exports, news, mechanics
# pages) had no throttle at all before this middleware landed: a scraper
# could hit /api/cards or /api/exports/{lang} in a tight loop and the
# only resistance was the box's actual CPU and bandwidth.
#
# Adding the middleware applies the limiter's `default_limits` to every
# request before it reaches the route handler. Routes that already have
# a `@limiter.limit(...)` decorator keep their explicit limit (slowapi
# uses the tightest applicable limit per request); the middleware just
# closes the unthrottled-by-default gap.
route_memo.install()
app.add_middleware(SlowAPIMiddleware)


# Pre-warm the per-entity run-stats cache in a background thread on
# startup so the first user request to /api/runs/stats/<type>/<id>
# doesn't block on a 5-10s walk of every submitted run JSON. Run in
# the background so container readiness probes don't have to wait on
# it; beta deploys (no run submissions) skip the warm-up.
@app.on_event("startup")
def _build_search_index() -> None:
    try:
        from .services import search_index

        search_index.start_background_build()
    except Exception:
        logger.warning("search-index: startup build not scheduled", exc_info=True)


@app.on_event("startup")
def _warm_run_entity_stats() -> None:
    if IS_BETA_BACKEND:
        return
    # On the Mongo path, skip the local walk entirely: the leader refresher
    # builds ONE shared snapshot and every worker loads it. This pre-warm
    # predates that design, and with 4 workers it meant five concurrent
    # 216k-file walks on every deploy, which thrashed small boxes into
    # near-hour warmups. Only the SQLite path still needs a local build.
    if os.environ.get("MONGO_URL", "").strip():
        try:
            from .routers.runs import start_stats_refresher

            start_stats_refresher()
        except Exception:
            pass
        # Kick the charts metadata-frame load now (it's a 60-100s scan of
        # every run row) so it happens during the deploy window instead of
        # inside the first visitor's chart request. get_frame() without
        # wait just starts the background thread and returns.
        try:
            from .services import charts_stats

            charts_stats.get_frame()
        except Exception:
            pass
        # Same idea for the shared entity-stats snapshot: start loading it
        # from Mongo now so the post-deploy "stats are rebuilding" window
        # is the load's actual duration, not "until someone asks + load".
        try:
            from .services.run_entity_stats import kick_snapshot_load

            kick_snapshot_load()
        except Exception:
            pass
        # Pre-parse the lake serving artifacts and keep them warm across
        # pulls; without this each pull cold-starts every worker's caches
        # inside a visitor's request.
        try:
            from .services import lake_stats

            lake_stats.start_artifact_warmer()
        except Exception:
            pass
        return
    import threading

    from .services.run_entity_stats import _build_cache

    def _warm():
        try:
            _build_cache()
        except Exception:
            # Best-effort warm-up — if it fails, the lazy first-request
            # path still rebuilds correctly.
            pass

    threading.Thread(target=_warm, daemon=True, name="run-stats-warmup").start()

    # Kick off the /api/runs/stats refresher — keeps the per-filter
    # cache hot so users always hit memory, never wait on a 5-10s
    # Mongo aggregation.
    try:
        from .routers.runs import start_stats_refresher

        start_stats_refresher()
    except Exception:
        pass


@app.on_event("startup")
def _start_mentions_poller() -> None:
    try:
        from .services import mentions

        mentions.start_poller()
    except Exception:
        logger.warning("mentions: poller not started", exc_info=True)


_VERSION_RE = re.compile(r"^v?\d+\.\d+")


_CATALOG_PREFIXES = tuple(
    f"/api/{name}"
    for name in (
        "achievements",
        "acts",
        "afflictions",
        "ancient-pools",
        "ascensions",
        "badges",
        "cards",
        "characters",
        "enchantments",
        "encounters",
        "epochs",
        "events",
        "game-modes",
        "glossary",
        "intents",
        "keywords",
        "localizations",
        "mechanics",
        "merchant",
        "modifiers",
        "monsters",
        "orbs",
        "potions",
        "powers",
        "relics",
        "stats",
        "stories",
        "translations",
        "unlocks",
    )
)


def _is_catalog_path(path: str) -> bool:
    return any(path == p or path.startswith(p + "/") for p in _CATALOG_PREFIXES)


class VersionMiddleware:
    """Set the data_service contextvars for the request: the legacy
    ?version= selector, and the content channel.

    Channel resolution: an explicit ?channel=beta|stable|all wins ("all" is
    the main catalog plus beta-only rows); otherwise a
    beta.* Host header means beta (so every client written against
    beta.spire-codex.com/api keeps getting beta data through the unified
    backend with zero changes); otherwise stable."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        version = request.query_params.get("version")
        if (
            version
            and version != "latest"
            and _is_catalog_path(request.url.path)
            and version not in list_data_versions()
        ):
            response = JSONResponse(
                {"detail": "Unknown version. See /api/versions for the list."},
                status_code=404,
            )
            await response(scope, receive, send)
            return
        if version and version != "latest" and _VERSION_RE.match(version):
            token = current_version.set(version)
        else:
            token = current_version.set(None)

        channel = request.query_params.get("channel")
        if channel not in ("beta", "stable", "all"):
            host = (request.headers.get("host") or "").split(":")[0].lower()
            channel = "beta" if host.startswith("beta.") else "stable"
        channel_token = current_channel.set(channel)
        try:
            await self.app(scope, receive, send)
        finally:
            current_version.reset(token)
            current_channel.reset(channel_token)


_NOINDEX_PATHS = frozenset(("/docs", "/redoc", "/openapi.json"))


class CORSStaticMiddleware:
    """Add CORS + Cache-Control headers.

    Cloudflare's edge respects origin Cache-Control as authoritative. Without
    explicit headers it falls back to a ~4h heuristic for static assets, which
    combined with ~200 PoPs caching per-file per-region produced ~75 req/sec of
    backend traffic just refilling /static across the planet. The split below
    pins each path class to a TTL appropriate to how often the content can
    actually change:

      /static/*    immutable, 1y           — sprite/image filenames are stable;
                                             re-renders are rare and handled by
                                             a manual CF purge on the affected
                                             path.
      /qa/*        max-age=86400            — temporary card-render QA mount.
                                             ~576 normal + ~543 upgrade PNGs at
                                             ~1 MB each is heavy on first paint;
                                             a day of cache makes follow-up
                                             reviews near-instant. When new
                                             renders are rsync'd, manually
                                             purge /qa/* on CF.
      /api/auth/*  private, no-store        — per-user authed endpoints (profile
                                             runs, claim flow, sign-in state).
                                             Without this they fell under the
                                             /api/* branch below and got
                                             s-maxage=3600, which let Cloudflare
                                             cache one user's response and risk
                                             serving it to another. Today CF
                                             bypasses on cookie heuristics but
                                             the origin should declare intent
                                             explicitly.
      /api/presence  no-store             - live "who is in a run now" feed:
                                             30s heartbeats, 90s server TTL.
                                             Any shared caching makes the
                                             roster lie; the generic /api/*
                                             hour froze the first-ever empty
                                             response at the edge (2026-06-12).
      /api/runs/*  s-maxage=30             — user-submitted runs need to appear
                                             in lists/leaderboards within a
                                             minute, not an hour.
      /api/*       s-maxage=3600           — entity data only changes on deploy
                                             (every few days). Browsers still
                                             revalidate every 5 min via max-age.
      /metrics     no-store                 — Prometheus scrapes the public URL
      /health      no-store                   every 30s; CF's default 4h
                                             heuristic was freezing the scrape
                                             on a 4h-old snapshot, making
                                             counters appear stuck and gauges
                                             rewind on cache refresh.

    Endpoints that set Cache-Control themselves win: the middleware only
    fills in a default when the handler didn't declare one. Several handlers
    rely on that (snapshot-status at no-store, community-stats and metrics
    flipping to no-store while the stats snapshot rebuilds) and were being
    silently overwritten, which let the edge cache empty rebuild-window
    responses despite their own guards.

    Cache headers are only applied to successful GETs. Caching 4xx/5xx on
    /static would prevent recovery by simply uploading the missing file.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                self._decorate(scope, message)
            await send(message)

        await self.app(scope, receive, send_with_headers)

    @staticmethod
    def _decorate(scope, message) -> None:
        headers = MutableHeaders(scope=message)
        path = scope["path"]
        headers["Access-Control-Allow-Origin"] = "*"
        headers["X-Content-Type-Options"] = "nosniff"
        if path.startswith("/api/") or path in _NOINDEX_PATHS:
            headers["X-Robots-Tag"] = "noindex"
        headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        if scope["method"] != "GET" or message["status"] >= 400:
            return
        # A handler that declared its own Cache-Control knows better than
        # these path-prefix defaults; never overwrite it.
        if "cache-control" in headers:
            return
        if path.startswith("/static/"):
            headers["Cache-Control"] = "public, max-age=31536000, immutable"
        elif path.startswith("/qa/"):
            headers["Cache-Control"] = (
                "public, max-age=86400, s-maxage=86400, stale-while-revalidate=86400"
            )
        elif path in ("/metrics", "/health"):
            headers["Cache-Control"] = "no-store"
        elif path.startswith("/api/auth/"):
            headers["Cache-Control"] = "private, no-store"
        elif path.startswith("/api/tierlists") and not path.startswith(
            "/api/tierlists/shared"
        ):
            # Per-user lists + owner-scoped reads must never be cached — the
            # generic /api/* rule below would let the CDN serve one user's
            # tier lists to everyone (and stale them for an hour after a save).
            # The public /api/tierlists/shared/* reads fall through and cache.
            headers["Cache-Control"] = "private, no-store"
        elif path.startswith("/api/presence"):
            # Live "who is in a run now" feed: 30s heartbeats, 90s server TTL.
            # Any shared caching makes the roster lie; the generic /api/* hour
            # froze the first-ever empty response at the edge (2026-06-12).
            headers["Cache-Control"] = "no-store"
        elif path.startswith("/api/runs/"):
            # No s-maxage on purpose: its presence makes Cloudflare block on
            # revalidation at expiry; with max-age + stale-while-revalidate
            # the edge serves stale and refreshes in the background.
            headers["Cache-Control"] = "public, max-age=30, stale-while-revalidate=120"
        elif path.startswith("/api/keys") or path.startswith("/api/admin"):
            # Per-user (API keys) and operator (admin) responses must never land
            # in a shared cache: the public catch-all below let Cloudflare cache
            # an authed /api/keys response at the edge for an hour, serving one
            # user's (stale) key list to everyone.
            headers["Cache-Control"] = "private, no-store"
        elif path.startswith("/api/"):
            headers["Cache-Control"] = "public, max-age=300, s-maxage=3600"


_SKIP_PATHS = frozenset(
    ("/health", "/metrics", "/docs", "/openapi.json", "/favicon.ico")
)

# Entity types that have detail routes: /api/{type}/{id}
_ENTITY_TYPES = frozenset(
    (
        "cards",
        "characters",
        "relics",
        "monsters",
        "potions",
        "powers",
        "events",
        "encounters",
        "enchantments",
        "keywords",
        "intents",
        "orbs",
        "afflictions",
        "modifiers",
        "achievements",
        "badges",
        "epochs",
        "stories",
        "acts",
        "ascensions",
        "guides",
        "localizations",
    )
)


_KNOWN_VERSIONS_TTL = 300.0
_known_versions: tuple[float, frozenset[str]] = (0.0, frozenset())


def _version_label(version: str) -> str:
    """Prometheus label for a ?version= value: only versions the data tree
    can serve get their own series."""
    global _known_versions
    if version == "latest":
        return version
    loaded_at, known = _known_versions
    if not known or time.monotonic() - loaded_at > _KNOWN_VERSIONS_TTL:
        from .services.data_service import list_data_versions

        known = frozenset(list_data_versions())
        _known_versions = (time.monotonic(), known)
    return version if version in known else "other"


def _normalize_path(request: Request) -> str:
    """Collapse a request path to a bounded label for Prometheus.

    Prometheus label values live for the lifetime of the process, and the
    cost of every scrape grows with the number of distinct label
    combinations across every series — so any path containing a free
    parameter (a run hash, a news gid, a card id, a static-asset filename)
    has to be templated before it's used as a label, otherwise the metric
    silently grows until /metrics serialization eats real CPU. We saw this
    burn ~3 CPU cores at ~40 req/sec because `spire_codex_response_size_bytes`
    had ~4,000 series spread across raw paths.

    Strategy: prefer FastAPI's matched route template (eg
    `/api/cards/{card_id}`) because the router has already done the
    templating work. Fall back to a coarse bucket for paths the router
    didn't match (StaticFiles mounts, 404s, scraper noise).
    """
    route = request.scope.get("route")
    if route is not None:
        path_template = getattr(route, "path", None)
        if path_template:
            return path_template
    path = request.url.path
    if path.startswith("/static/"):
        return "/static/"
    if path.startswith("/widget/"):
        return "/widget/"
    if path.startswith("/api/"):
        # Unmatched /api/* — likely a 404 or scraped URL. Collapse to the
        # leaf segment to keep cardinality bounded without losing all signal.
        parts = path.strip("/").split("/")
        if len(parts) >= 2:
            return f"/api/{parts[1]}/*"
        return "/api/*"
    return "other"


class _SeenResponse:
    __slots__ = ("status_code", "headers", "elapsed_ms")

    def __init__(self, message, elapsed_ms: float):
        self.status_code = message["status"]
        self.headers = MutableHeaders(scope=message)
        self.elapsed_ms = elapsed_ms


class RequestLoggingMiddleware:
    """Log every request and track detailed metrics."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        if request.url.path in _SKIP_PATHS:
            if request.url.path == "/metrics":
                sweep_dead_worker_gauges()
                refresh_lake_gauges()
            await self.app(scope, receive, send)
            return

        # Resolve the rate-limit tier BEFORE SlowAPIMiddleware runs (this
        # middleware is outside it): slowapi parses the default limits, which
        # read the tier/path contextvars, before it ever calls the key_func.
        if request.url.path.startswith("/api/"):
            rate_limit_config.prepare_request(request)

        seen: list[_SeenResponse] = []

        async def watching_send(message):
            if message["type"] == "http.response.start" and not seen:
                seen.append(
                    _SeenResponse(message, (time.perf_counter() - start) * 1000)
                )
            await send(message)

        requests_in_flight.inc()
        start = time.perf_counter()
        try:
            await self.app(scope, receive, watching_send)
        finally:
            requests_in_flight.dec()
        if not seen:
            return
        response = seen[0]
        elapsed_ms = response.elapsed_ms

        # Response size tracking — must use the templated path (eg
        # `/api/cards/{card_id}`), not the raw URL, otherwise every
        # unique id/hash/gid creates a fresh series. See _normalize_path.
        normalized = _normalize_path(request)
        content_length = response.headers.get("content-length")
        if content_length:
            response_size.labels(
                method=request.method,
                endpoint=normalized,
            ).observe(int(content_length))

        lang = request.query_params.get("lang")
        if lang:
            language_usage.labels(
                lang=lang if lang in VALID_LANGUAGES else "other"
            ).inc()
        version = request.query_params.get("version")
        if version:
            version_usage.labels(version=_version_label(version)).inc()
        elif IS_BETA_BACKEND:
            # No explicit ?version= on a beta-deployment request means
            # the client is browsing whatever `latest` points at right
            # now. The Host-header version of this check only worked
            # when nginx preserved the public hostname; the env-var
            # check is deterministic regardless of proxy layer.
            version_usage.labels(version="latest").inc()

        # Track usage by rate-limit tier. The limiter's key_func already
        # classified this request (memoized on request.state as "tier|domain");
        # read it back so per-tier volume and 429 pressure are graphable, and
        # keyed traffic bumps its per-key daily counter.
        path = request.url.path
        if path.startswith("/api/"):
            bucket = getattr(request.state, "_rl_bucket", None) or "browse|"
            tier, _, domain = bucket.partition("|")
            requests_by_tier.labels(
                tier=tier, status=f"{response.status_code // 100}xx"
            ).inc()
            if domain.startswith("k:"):
                from .services import api_key_usage

                api_key_usage.record(domain[2:])

        # Track entity views and searches from API paths
        if path.startswith("/api/") and request.method == "GET":
            parts = path.strip("/").split("/")
            if len(parts) >= 2 and parts[1] in _ENTITY_TYPES:
                etype = parts[1]
                if len(parts) == 3:
                    # Detail view: /api/cards/{id}
                    entity_views.labels(entity_type=etype).inc()
                elif len(parts) == 2:
                    # List view: /api/cards
                    entity_list_views.labels(entity_type=etype).inc()
                    if request.query_params.get("search"):
                        search_queries.labels(entity_type=etype).inc()

            # Compare views
            if len(parts) == 3 and parts[1] == "compare" and response.status_code < 400:
                compare_views.labels(pair=parts[2]).inc()

        # Widget script loads
        if path.startswith("/widget/"):
            if "tooltip" in path:
                widget_loads.labels(widget_type="tooltip").inc()
            elif "changelog" in path:
                widget_loads.labels(widget_type="changelog").inc()

        # Error tracking and logging.
        # The api_errors counter uses `path` as a label; a raw path label
        # turned every unique URL (e.g. every scraped `/static/...` 404)
        # into its own time series. Scrapers hitting thousands of unique
        # URLs bloated the counter and pegged memory/CPU until the
        # container OOM-killed. _normalize_path collapses to a bounded
        # template set regardless of traffic.
        # Presence 404s are the protocol, not errors: the overlay and
        # compendium poll /api/presence/<steam_id> and 404 means "not in
        # a run right now". Counting them buried real errors (they were
        # ~250/min of a 253/min "error" rate on 2026-08-11).
        is_presence_miss = response.status_code == 404 and path.startswith(
            "/api/presence/"
        )
        if response.status_code >= 400 and not is_presence_miss:
            api_errors.labels(
                status_code=str(response.status_code),
                method=request.method,
                path=normalized,
            ).inc()
            # Skip per-line WARNING logs for 404s on `/static/` — a
            # scrape burst can emit hundreds per second of identical-shape
            # noise that drowns out real signal and adds real I/O cost.
            if not (response.status_code == 404 and path.startswith("/static/")):
                logger.warning(
                    "%s %s %d %.0fms",
                    request.method,
                    path,
                    response.status_code,
                    elapsed_ms,
                )
        else:
            logger.info(
                "%s %s %d %.0fms",
                request.method,
                path,
                response.status_code,
                elapsed_ms,
            )


# The large cap must clear the batch upload route's own maximum (100 files x
# 512KB) plus multipart overhead: a 16MB cap shipped on 2026-09-02 and 413'd
# every batch upload over ~30 runs. Every other route gets the small default
# unless it is listed in _BODY_LIMITS.
_MAX_BODY_BYTES = int(os.environ.get("MAX_REQUEST_BODY_BYTES", "") or 64 * 1024 * 1024)
_DEFAULT_BODY_BYTES = int(
    os.environ.get("DEFAULT_REQUEST_BODY_BYTES", "") or 1024 * 1024
)
_BODY_LIMITS: tuple[tuple[re.Pattern[str], int], ...] = (
    (re.compile(r"^/api/auth/runs/upload/?$"), _MAX_BODY_BYTES),
    (
        re.compile(r"^/api/runs/(?:[^/]+/)?replay/?$"),
        max(_DEFAULT_BODY_BYTES, 2 * REPLAY_MAX_GZ_BYTES),
    ),
    (re.compile(r"^/api/tierlists/[^/]+/?$"), 6 * 1024 * 1024),
    (
        re.compile(r"^/api/admin/thanks/supporters/(?:preview|import)/?$"),
        8 * 1024 * 1024,
    ),
)
_BODY_TOO_LARGE = "request body too large"


def _body_limit(path: str) -> int:
    for pattern, limit in _BODY_LIMITS:
        if pattern.match(path):
            return limit
    return _DEFAULT_BODY_BYTES


class BodyLimitMiddleware:
    """Cap request bodies per route: by Content-Length before anything is
    parsed, and by counting bytes as they arrive for bodies sent without one.
    Inner middleware can turn the abort into some other error, so once the
    cap is passed whatever response comes back is replaced with the 413."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = _body_limit(scope.get("path", ""))
        declared = b""
        for name, value in scope.get("headers") or ():
            if name == b"content-length":
                declared = value
                break
        if declared.isdigit() and int(declared) > limit:
            await self._reject(scope, receive, send)
            return

        seen = 0
        exceeded = False
        started = False
        rejected = False

        async def limited_receive():
            nonlocal seen, exceeded
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body") or b"")
                if seen > limit:
                    exceeded = True
                    raise HTTPException(status_code=413, detail=_BODY_TOO_LARGE)
            return message

        async def guarded_send(message):
            nonlocal started, rejected
            if exceeded and not started:
                if not rejected:
                    rejected = True
                    await self._reject(scope, receive, send)
                return
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except Exception:
            if not exceeded or started:
                raise
            if not rejected:
                await self._reject(scope, receive, send)

    @staticmethod
    async def _reject(scope, receive, send):
        response = JSONResponse({"detail": _BODY_TOO_LARGE}, status_code=413)
        await response(scope, receive, send)


# /metrics is scraped over the public URL. With METRICS_TOKEN set, the
# scrape must present it (Authorization: Bearer <token>); unset keeps the
# endpoint open so enabling it is a coordinated change with the scraper.
_METRICS_TOKEN = os.environ.get("METRICS_TOKEN", "").strip()


class MetricsAuthMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and _METRICS_TOKEN and scope["path"] == "/metrics":
            import hmac

            auth = Request(scope).headers.get("authorization", "")
            ok = auth.startswith("Bearer ") and hmac.compare_digest(
                auth[7:].strip(), _METRICS_TOKEN
            )
            if not ok:
                response = JSONResponse({"detail": "unauthorized"}, status_code=401)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


app.add_middleware(VersionMiddleware)
app.add_middleware(RequestLoggingMiddleware)
app.add_middleware(CORSStaticMiddleware)
app.add_middleware(BodyLimitMiddleware)
app.add_middleware(MetricsAuthMiddleware)
app.add_middleware(GZipMiddleware, minimum_size=1000)
_cors_origins = os.environ.get("CORS_ORIGINS", "").strip()
# Response headers a browser client is allowed to read; wildcard allow_headers
# only covers the *request* side. X-Next-Cursor carries the run-export keyset
# token (GET /api/exports/runs).
_cors_expose_headers = [
    "X-Next-Cursor",
    "X-Export-Dump",
    "X-Export-Generated-At",
    "X-Export-Data-Through",
    # Quota headers, so browser-side API clients can read their remaining budget.
    "X-RateLimit-Limit",
    "X-RateLimit-Remaining",
    "X-RateLimit-Reset",
    "Retry-After",
]
if _cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins.split(","),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=_cors_expose_headers,
    )
else:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=_cors_expose_headers,
    )

# ── Prometheus metrics ────────────────────────────────────────
Instrumentator(
    excluded_handlers=["/health", "/metrics", "/docs", "/openapi.json"],
).instrument(app).expose(app, endpoint="/metrics", include_in_schema=False)

app.include_router(presence.router)
app.include_router(cards.router)
app.include_router(search.router)
app.include_router(characters.router)
app.include_router(relics.router)
app.include_router(monsters.router)
app.include_router(potions.router)
app.include_router(enchantments.router)
app.include_router(encounters.router)
app.include_router(events.router)
app.include_router(powers.router)
app.include_router(keywords.router)
app.include_router(intents.router)
app.include_router(orbs.router)
app.include_router(afflictions.router)
app.include_router(modifiers.router)
app.include_router(game_modes.router)
app.include_router(achievements.router)
app.include_router(badges.router)
app.include_router(epochs.router)
app.include_router(stories.router)
app.include_router(images.router)
app.include_router(changelogs.router)
# Hidden from the OpenAPI schema (/docs): feedback intake endpoints.
app.include_router(feedback.router, include_in_schema=False)
app.include_router(uninstall.router, include_in_schema=False)
app.include_router(qa_feedback.router, include_in_schema=False)
app.include_router(acts.router)
app.include_router(ascensions.router)
app.include_router(names.router)
app.include_router(exports.router)
app.include_router(leaderboards.router)
app.include_router(competitive.router)
app.include_router(entity_history.router)
app.include_router(update_history.router)
app.include_router(ancient_pools.router)
app.include_router(runs.router)
app.include_router(sandbox.router)
app.include_router(pairings.router)
app.include_router(draft.router)
app.include_router(charts.router)
app.include_router(beta.router)
app.include_router(replays.router)
app.include_router(replays_browse.router)
# Hidden from the OpenAPI schema (/docs): internal admin surface.
app.include_router(admin.router, include_in_schema=False)
app.include_router(admin_searches.router, include_in_schema=False)
app.include_router(admin_rate_limits.router, include_in_schema=False)
app.include_router(admin_news.router, include_in_schema=False)
app.include_router(admin_thanks.router, include_in_schema=False)
app.include_router(admin_mentions.router, include_in_schema=False)
app.include_router(mentions_ingest.router, include_in_schema=False)
app.include_router(thanks.router)
app.include_router(admin_api_keys.router, include_in_schema=False)
app.include_router(admin_replays.router, include_in_schema=False)
app.include_router(admin_cheat_review.router, include_in_schema=False)
# Key management (create/list/revoke) is session-authed and site-internal, so
# it stays out of /docs; only the public tier info (/api/rate-limits) shows.
app.include_router(api_keys.router, include_in_schema=False)
app.include_router(api_keys.info_router)
app.include_router(glossary.router)
app.include_router(guides.router)
app.include_router(versions.router)
app.include_router(unlocks.router)
app.include_router(news.router)
app.include_router(merchant.router)
app.include_router(mechanics.router)
# Hidden from the OpenAPI schema (/docs): auth and OAuth callback routes.
app.include_router(auth_steam.router, include_in_schema=False)
app.include_router(auth_discord.router, include_in_schema=False)
app.include_router(auth_twitch.router, include_in_schema=False)
app.include_router(auth_patreon.router, include_in_schema=False)
app.include_router(auth_overwolf.router, include_in_schema=False)
app.include_router(auth.router, include_in_schema=False)
app.include_router(tierlists.router)
app.include_router(mod_meta.router)
app.include_router(players.router)
app.include_router(announcements.router)
# Hidden from the OpenAPI schema (/docs): the mod's DAU ping is an internal
# endpoint, not part of the public API surface.
app.include_router(telemetry.router, include_in_schema=False)
app.include_router(localizations.router)
# Overlay-direct OpenID flow uses /auth/steam-popup as Steam's return_to.
# This is intentionally outside /api/* — it's a user-facing HTML page,
# not a JSON API — so it's mounted at the app level rather than under
# the auth_steam router's /api/auth/steam prefix.
from fastapi.responses import HTMLResponse  # noqa: E402

app.add_api_route(
    "/auth/steam-popup",
    auth_steam.steam_popup,
    methods=["GET"],
    response_class=HTMLResponse,
    include_in_schema=False,
)


@app.get("/api/languages", tags=["Languages"])
def languages(request: Request):
    """Get list of available languages."""
    return [
        {"code": code, "name": LANGUAGE_NAMES.get(code, code)}
        for code in sorted(VALID_LANGUAGES)
    ]


@app.get("/api/translations", tags=["Languages"], deprecated=True)
def translations(request: Request, lang: str = Depends(get_lang)):
    """Get translation maps for the given language (section titles, descriptions, character names, filter labels)."""
    return load_translation_maps(lang)


@app.get("/api/stats", tags=["Stats"])
def stats(request: Request, lang: str = Depends(get_lang)):
    """Get total counts of all game entities."""
    return get_stats(lang)


@app.get("/health", tags=["Health"])
def health(request: Request):
    """Health check — verifies the API is running and data is accessible.

    Also reports deploy + data identity: the git SHA the image was built
    from and the lake stores' freshness, so "is the box actually running
    the merged code / fresh data" is one curl instead of docker inspect.
    """
    data_dir = Path(
        os.environ.get("DATA_DIR", Path(__file__).resolve().parents[1] / "data")
    )
    eng_dir = data_dir / "eng"
    data_ok = eng_dir.exists() and any(eng_dir.glob("*.json"))

    lake_dir = Path(os.environ.get("LAKE_DIR", "/lake"))
    lake: dict[str, str | None] = {}
    for label, name in (
        ("community_payload", "community_payload.json"),
        ("entity_store", "entity_store.json"),
        ("frame_parquet", "frame.parquet"),
    ):
        try:
            ts = (lake_dir / name).stat().st_mtime
            lake[label] = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
        except OSError:
            lake[label] = None
    # The ingest publishes this manifest last, after every artifact of a
    # cycle landed, so it names the newest COMPLETE generation; individual
    # store mtimes above can run ahead of it mid-cycle.
    generation = read_lake_generation(lake_dir)
    data_through = (generation or {}).get("source_watermark")
    # The newest ATTEMPT, complete or not — a failing cron would otherwise
    # be invisible here (the manifest only ever shows the last success).
    latest_attempt = read_lake_latest_attempt(lake_dir)

    return {
        "status": "ok" if data_ok else "degraded",
        "data_available": data_ok,
        "git_sha": os.environ.get("GIT_SHA") or None,
        "lake": lake,
        "data_through": data_through,
        "generation": generation,
        "latest_attempt": latest_attempt,
        "last_full_cycle": read_lake_last_full(lake_dir),
    }


@app.get("/", tags=["Root"])
def root(request: Request):
    return {
        "name": "Spire Codex API",
        "version": "1.0.0",
        "docs": "/docs",
        "endpoints": {
            "cards": "/api/cards",
            "characters": "/api/characters",
            "relics": "/api/relics",
            "monsters": "/api/monsters",
            "potions": "/api/potions",
            "enchantments": "/api/enchantments",
            "encounters": "/api/encounters",
            "events": "/api/events",
            "powers": "/api/powers",
            "keywords": "/api/keywords",
            "intents": "/api/intents",
            "orbs": "/api/orbs",
            "afflictions": "/api/afflictions",
            "modifiers": "/api/modifiers",
            "game_modes": "/api/game-modes",
            "achievements": "/api/achievements",
            "epochs": "/api/epochs",
            "stories": "/api/stories",
            "acts": "/api/acts",
            "ascensions": "/api/ascensions",
            "ancient_pools": "/api/ancient-pools",
            "runs": "/api/runs",
            "run_stats": "/api/runs/stats",
            "glossary": "/api/glossary",
            "images": "/api/images",
            "changelogs": "/api/changelogs",
            "stats": "/api/stats",
            "languages": "/api/languages",
            "translations": "/api/translations",
            "localizations": "/api/localizations",
        },
    }


# Per-version beta asset tree. The beta deployment mounts `./data-beta`
# at `/data` (see docker-compose.beta.yml), so DATA_DIR resolves to that
# tree on the beta backend. Exposing it under `/static/data-beta` lets
# version-aware image URLs (e.g.
# `/static/data-beta/v0.105.0/images/cards/wither.webp`) resolve without
# any extra routing layer. Registered BEFORE `/static` so Starlette's
# in-order route matching reaches the more-specific prefix first
# (otherwise the broader `/static` mount catches every URL and the
# StaticFiles 404 short-circuits before this mount sees the request).
# On the stable backend DATA_DIR is the unversioned `./data` tree (no
# `vX.Y.Z/` subdirs), so this mount adds no useful URLs but is
# harmless — its contents mirror what the API already serves as JSON.
_BETA_ASSETS_DIR = Path(
    os.environ.get("DATA_DIR", Path(__file__).resolve().parents[1] / "data")
)
_BETA_ASSET_SUFFIXES = {".webp", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".avif"}


class _ImageOnlyStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope):
        if Path(path).suffix.lower() not in _BETA_ASSET_SUFFIXES:
            raise StarletteHTTPException(status_code=404)
        return await super().get_response(path, scope)


if _BETA_ASSETS_DIR.exists():
    app.mount(
        "/static/data-beta",
        _ImageOnlyStaticFiles(directory=str(_BETA_ASSETS_DIR)),
        name="data-beta-static",
    )

STATIC_DIR = Path(__file__).resolve().parents[1] / "static"
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# Temporary card-render QA mount. Wires up only when the operator sets
# QA_DIR to a real directory (typically rsync'd onto the host volume at
# /data/qa). `html=True` makes `/qa/` serve index.html so the modal
# review page is the entry point. Designed to be deleted after the audit
# completes — unset QA_DIR or drop the rendered files to disable.
QA_DIR_PATH = Path(os.environ.get("QA_DIR", ""))
if str(QA_DIR_PATH) and QA_DIR_PATH.exists() and QA_DIR_PATH.is_dir():
    app.mount(
        "/qa",
        StaticFiles(directory=str(QA_DIR_PATH), html=True),
        name="qa",
    )
    logger.info("QA mount enabled at /qa → %s", QA_DIR_PATH)

logger.info("Spire Codex API ready")
