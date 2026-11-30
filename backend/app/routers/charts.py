"""Charts API: pre-aggregated run data for the /stats/charts explorer page.

Every endpoint returns a small, ready-to-plot payload:
{ chart, params, series: [{id, label, points: [{x, y, n?}]}], total_runs }

Metadata charts aggregate the in-memory run frame per request (fast), support
splitting series by character / player count / outcome / ascension band, and
the results are cached. Blob charts (per-floor curves, encounter damage,
event outcomes, per-entity stats) read the snapshot accumulated during the
regular stats walk, or walk a single user's blobs on demand when `username`
is set.
"""

import logging
import os
import re
import time

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from typing import Literal
from ..dependencies import shared_limiter
from ..services import rate_limit_config
from ..services import cache as app_cache
from ..services import cache_stamp
from ..services import charts_blob_lake
from ..services import charts_stats as cs
from ..services.game_modes import is_game_mode_filter
from ..services.official_content import official_characters

from ..services.run_entity_stats import (
    _BRACKET_KEYS,
    UnknownBracket,
    ensure_known_bracket,
    get_charts_blob_stats,
    get_recent_stat_versions,
)

router = APIRouter(prefix="/api/charts", tags=["Charts"])
# client_ip, not slowapi's get_remote_address: behind Cloudflare -> nginx
# the latter reads the proxy address, so every visitor would share ONE
# bucket and these limits would trip fleet-wide (see dependencies.client_ip).
limiter = shared_limiter
logger = logging.getLogger(__name__)

# On-demand entries. Chart data only changes when the snapshot does (one
# refresh cycle, ~2h), so a longer TTL just means the second-through-Nth
# viewers of a filtered slice hit Redis instead of re-aggregating; staleness
# stays bounded by the cycle either way.
_CACHE_TTL = 1800
# Entries the refresher pre-warms each cycle. They're overwritten with fresh
# data every cycle, so the TTL is only a safety net against a dead refresher;
# it must comfortably outlive one full cycle or the warm cache expires while
# the next walk is still running (which is exactly the first-visitor tax the
# prewarm exists to prevent).
_WARM_TTL = 8 * 60 * 60

_ALL_SPLITS = ["character", "players", "outcome", "ascension"]
# Win-rate charts can't split by outcome (a winners-only win rate is 100%).
_ALL_RUNS_CHARTS = frozenset({"runs-over-time", "uploads-over-time"})

_RATE_SPLITS = ["character", "players", "ascension"]

# Registry: which charts exist, how they're built, and which filters apply.
# kind "frame" charts support every filter and series splits; "blob" charts
# support players and username (ascension/mode splits would blow up the
# snapshot, so they're all-ascensions by design and the UI says so).
CHARTS: dict[str, dict] = {
    # ── Win rates (frame) ──
    "winrate-by-floor": {
        "label": "Win rate by floor reached",
        "group": "Win rates",
        "kind": "frame",
        "splits": _RATE_SPLITS,
        "axis": {"x": "Floor reached", "y": "Eventual win %"},
        "desc": "Of the runs that made it to floor X, how many went on to win the run.",
    },
    "winrate-over-time": {
        "label": "Win rate over time",
        "group": "Win rates",
        "kind": "frame",
        "splits": _RATE_SPLITS,
        "axis": {"x": "Week", "y": "Win %"},
        "desc": "Weekly community win rate from submitted runs.",
    },
    "winrate-by-stat": {
        "label": "Win rate vs run stat",
        "group": "Win rates",
        "kind": "frame",
        "needs": ["stat"],
        "splits": _RATE_SPLITS,
        "axis": {"x": "stat", "y": "Win %"},
        "desc": "Win rate of runs bucketed by a run stat (deck size, relics, length, ...).",
    },
    "winrate-by-ascension": {
        "label": "Win rate by ascension",
        "group": "Win rates",
        "kind": "frame",
        "splits": ["character", "players"],
        "axis": {"x": "Ascension", "y": "Win %"},
        "desc": "Win rate at each ascension level.",
    },
    "hardest-dailies": {
        "label": "Daily win rate by date",
        "group": "Win rates",
        "kind": "frame",
        "daily": True,
        "bars": True,
        "splits": [],
        "axis": {"x": "Daily", "y": "Win %"},
        "desc": "Win rate of each daily climb (the seed encodes the daily's date). Low bars were the brutal ones.",
    },
    # ── Survival (frame + blob) ──
    "deaths-by-floor": {
        "label": "Deaths by floor",
        "group": "Survival",
        "kind": "frame",
        "splits": ["character", "players", "ascension"],
        "axis": {"x": "Floor", "y": "% of losses"},
        "desc": "Where losses end. Abandoned runs are excluded.",
    },
    "acts-funnel": {
        "label": "How far runs get (funnel)",
        "group": "Survival",
        "kind": "frame",
        "bars": True,
        "splits": _RATE_SPLITS,
        "axis": {"x": "Stage", "y": "% of runs"},
        "desc": "Share of runs surviving each act boundary, ending in the win rate.",
    },
    "deaths-by-room": {
        "label": "Deaths by room type",
        "group": "Survival",
        "kind": "blob",
        "bars": True,
        "axis": {"x": "Room type", "y": "% of deaths"},
        "desc": "What kind of room runs die in. All ascensions and modes.",
    },
    # ── Run curves (blob) ──
    "hp-trajectory": {
        "label": "HP trajectory, wins vs losses",
        "group": "Run curves",
        "kind": "blob",
        "metric": "hp",
        "axis": {"x": "Floor", "y": "Avg % of max HP"},
        "desc": "Average health per floor for winning and losing runs. All ascensions and modes.",
    },
    "gold-curve": {
        "label": "Gold curve, wins vs losses",
        "group": "Run curves",
        "kind": "blob",
        "metric": "gold",
        "axis": {"x": "Floor", "y": "Avg gold held"},
        "desc": "Average gold held per floor for winning and losing runs. All ascensions and modes.",
    },
    "deck-growth": {
        "label": "Deck growth, wins vs losses",
        "group": "Run curves",
        "kind": "blob",
        "metric": "deck",
        "axis": {"x": "Floor", "y": "Avg cards added"},
        "desc": "Average number of final-deck cards acquired by each floor (removed cards aren't counted). All ascensions and modes.",
    },
    # ── Combat (blob) ──
    "hp-loss-by-floor": {
        "modes": True,
        "label": "% max HP lost per fight floor",
        "group": "Combat",
        "kind": "blob",
        "axis": {"x": "Floor", "y": "Avg % max HP lost"},
        "desc": "Average share of max HP lost in combat at each floor.",
    },
    "encounter-damage": {
        "modes": True,
        "label": "Encounter damage ranking",
        "group": "Combat",
        "kind": "blob",
        "bars": True,
        "horizontal": True,
        "axis": {"x": "Encounter", "y": "Avg % max HP lost"},
        "desc": "Encounters ranked by the average share of max HP they take per fight.",
    },
    "encounter-turns": {
        "modes": True,
        "label": "Slowest encounters (turns)",
        "group": "Combat",
        "kind": "blob",
        "bars": True,
        "horizontal": True,
        "axis": {"x": "Encounter", "y": "Avg turns per fight"},
        "desc": "Encounters ranked by how many turns the fight takes.",
    },
    "encounter-histogram": {
        "modes": True,
        "label": "Encounter damage histogram",
        "group": "Combat",
        "kind": "blob",
        "bars": True,
        "needs": ["encounter"],
        "axis": {"x": "% of max HP lost", "y": "% of fights"},
        "desc": "Damage distribution for one encounter, in 5%-of-max-HP buckets.",
    },
    "avg-win-time-daily": {
        "label": "Average win time by day",
        "group": "Combat",
        "kind": "frame",
        "splits": _RATE_SPLITS,
        "axis": {"x": "Day", "y": "Avg run length (minutes)"},
        "desc": "Daily average length of winning runs. Days with under 10 wins are dropped.",
    },
    # ── Strategy (blob) ──
    "elites-vs-winrate": {
        "label": "Elites fought vs win rate",
        "group": "Strategy",
        "kind": "blob",
        "axis": {"x": "Elite fights in the run", "y": "Win %"},
        "desc": "Do greedy elite routes pay off. All ascensions and modes.",
    },
    "smiths-vs-winrate": {
        "label": "Upgrades taken vs win rate",
        "group": "Strategy",
        "kind": "blob",
        "axis": {"x": "Smith choices in the run", "y": "Win %"},
        "desc": "Win rate by how many rest sites went to upgrading. All ascensions and modes.",
    },
    "event-outcomes": {
        "label": "Event choice outcomes",
        "group": "Strategy",
        "kind": "blob",
        "bars": True,
        "needs": ["event"],
        "axis": {"x": "Option", "y": "%"},
        "desc": "What players pick at one event, and the win rate of runs that picked each option. All ascensions and modes.",
    },
    # ── Cards and relics (blob) ──
    "entity-over-time": {
        "label": "Card / relic / potion over time",
        "group": "Cards and relics",
        "kind": "blob",
        "needs": ["etype", "entity"],
        "axis": {"x": "Week", "y": "%"},
        "desc": "Weekly share of runs holding it, win rate with it, and the overall win rate baseline. All ascensions and modes.",
    },
    "entity-copies": {
        "label": "Copies in deck vs win rate",
        "group": "Cards and relics",
        "kind": "blob",
        "bars": True,
        "needs": ["entity"],
        "etype_fixed": "cards",
        "axis": {"x": "Copies in final deck", "y": "Win %"},
        "desc": "Win rate by how many copies of one card the final deck held. All ascensions and modes.",
    },
    "enchant-winrate": {
        "label": "Win rate by enchantment",
        "group": "Cards and relics",
        "kind": "blob",
        "bars": True,
        "horizontal": True,
        "axis": {"x": "Enchantment", "y": "Win % of runs holding it"},
        "desc": "Win rate of runs whose final deck carried each enchantment. All ascensions and modes.",
    },
    # ── Volume / distributions (frame) ──
    "runs-over-time": {
        "label": "Runs played over time",
        "group": "Volume",
        "kind": "frame",
        "ma": True,
        "splits": _ALL_SPLITS,
        "axis": {"x": "Week", "y": "Runs"},
        "desc": "Weekly runs by the date they were played.",
    },
    "uploads-over-time": {
        "label": "Runs uploaded over time",
        "group": "Volume",
        "kind": "frame",
        "ma": True,
        "splits": _ALL_SPLITS,
        "axis": {"x": "Week", "y": "Runs"},
        "desc": "Weekly runs by the date they reached Spire Codex.",
    },
    "stat-histogram": {
        "label": "Run stat distribution",
        "group": "Distributions",
        "kind": "frame",
        "needs": ["stat"],
        "splits": _ALL_SPLITS,
        "axis": {"x": "stat", "y": "% of runs"},
        "desc": "How a run stat is distributed across the filtered runs.",
    },
    "time-to-win": {
        "label": "How long a winning run takes",
        "group": "Distributions",
        "kind": "frame",
        "splits": _RATE_SPLITS,
        "axis": {"x": "Run length (minutes)", "y": "% of wins"},
        "desc": "Run length of victorious runs in 5-minute buckets. Each series shows its average and median in the legend. Wins only.",
    },
    "stat-scatter": {
        "label": "Stat vs stat scatter",
        "group": "Distributions",
        "kind": "frame",
        "needs": ["x", "y"],
        "scatter": True,
        "splits": _ALL_SPLITS,
        "axis": {"x": "x stat", "y": "y stat"},
        "desc": "Sampled runs plotted stat-vs-stat.",
    },
}


@router.get("/meta")
@limiter.limit(rate_limit_config.endpoint_limit("charts.charts_meta", "120/minute"))
def charts_meta(request: Request):
    """Everything the explorer UI needs to draw its controls, including the
    event list (events actually present in the data) for the outcome chart."""
    chars = cs._official_characters()
    return {
        "charts": [
            {
                "key": key,
                "label": c["label"],
                "group": c["group"],
                "kind": c["kind"],
                "modes": bool(c.get("modes")) or c["kind"] == "frame",
                "needs": c.get("needs", []),
                "splits": c.get("splits", []),
                "scatter": c.get("scatter", False),
                "bars": c.get("bars", False),
                "horizontal": c.get("horizontal", False),
                "daily": c.get("daily", False),
                "etype_fixed": c.get("etype_fixed"),
                "ma": c.get("ma", False),
                "axis": c["axis"],
                "desc": c["desc"],
            }
            for key, c in CHARTS.items()
        ],
        "stats": [{"key": k, "label": v["label"]} for k, v in cs.STATS.items()],
        "characters": [{"id": cid, "name": name} for cid, name in chars.items()],
        # The blob is bracket-keyed ({all: ..., a10: ...}); event_list wants
        # one bracket's stats. Passing the outer dict made the event picker
        # permanently empty.
        "events": cs.event_list((get_charts_blob_stats() or {}).get("all") or {}),
    }


def _build_frame_chart(
    key: str,
    fq: cs.FrameQuery,
    stat: str | None,
    x: str | None,
    y: str | None,
    split: str,
):
    if key == "winrate-by-floor":
        return cs.winrate_by_floor(fq, split)
    if key == "winrate-over-time":
        return cs.winrate_over_time(fq, split)
    if key == "runs-over-time":
        return cs.runs_over_time(fq, split)
    if key == "uploads-over-time":
        return cs.runs_over_time(fq, split, "upload_day")
    if key == "deaths-by-floor":
        return cs.deaths_by_floor(fq, split)
    if key == "winrate-by-ascension":
        return cs.winrate_by_stat(fq, "ascension", split)
    if key == "winrate-by-stat":
        return cs.winrate_by_stat(fq, stat or "deck_size", split)
    if key == "stat-histogram":
        return cs.stat_histogram(fq, stat or "floors_reached", split)
    if key == "time-to-win":
        return cs.time_to_win(fq, split)
    if key == "avg-win-time-daily":
        return cs.time_to_win_daily(fq, split)
    if key == "stat-scatter":
        return cs.stat_scatter(fq, x or "floors_reached", y or "deck_size", split)
    if key == "acts-funnel":
        return cs.acts_funnel(fq, split)
    if key == "hardest-dailies":
        return cs.hardest_dailies(fq)
    raise HTTPException(status_code=404, detail="Unknown chart")


def _build_blob_chart(
    key: str,
    stats: dict,
    spec: dict,
    players: int | None,
    encounter: str | None,
    event: str | None,
    etype: str | None,
    entity: str | None,
):
    if key in ("hp-trajectory", "gold-curve", "deck-growth"):
        return cs.run_trajectory(stats, players, spec["metric"])
    if key == "hp-loss-by-floor":
        return cs.hp_loss_by_floor(stats, players)
    if key == "encounter-damage":
        return cs.encounter_ranking(stats, players, "damage")
    if key == "encounter-turns":
        return cs.encounter_ranking(stats, players, "turns")
    if key == "encounter-histogram":
        if not encounter:
            raise HTTPException(status_code=400, detail="encounter required")
        return cs.encounter_histogram(stats, players, encounter.upper())
    if key == "deaths-by-room":
        return cs.deaths_by_room(stats, players)
    if key == "elites-vs-winrate":
        return cs.elites_vs_winrate(stats, players)
    if key == "smiths-vs-winrate":
        return cs.smiths_vs_winrate(stats, players)
    if key == "event-outcomes":
        if not event:
            raise HTTPException(status_code=400, detail="event required")
        return cs.event_outcomes(stats, event.upper())
    if key == "entity-over-time":
        if not entity:
            raise HTTPException(status_code=400, detail="entity required")
        et = etype if etype in ("cards", "relics", "potions") else "cards"
        return cs.entity_over_time(stats, et, entity.upper())
    if key == "entity-copies":
        if not entity:
            raise HTTPException(status_code=400, detail="entity required")
        return cs.entity_copies(stats, entity.upper())
    if key == "enchant-winrate":
        return cs.enchant_winrate(stats)
    raise HTTPException(status_code=404, detail="Unknown chart")


def _chart_cache_key(
    chart_key,
    players,
    ascension,
    game_mode,
    username,
    split,
    stat,
    x,
    y,
    encounter,
    event,
    etype,
    entity,
    bracket=None,
    build_id=None,
    dominion=None,
) -> str:
    """Redis key for one chart + filter combo. Shared by the live endpoint and
    the prewarmer so a warmed entry is a byte-for-byte hit on a real request."""
    return (
        f"charts:{chart_key}:{players or ''}:{ascension if ascension is not None else ''}:"
        f"{game_mode or ''}:{(username or '').lower()}:{split}:{stat or ''}:{x or ''}:{y or ''}:"
        f"{(encounter or '').lower()}:{(event or '').lower()}:{etype or ''}:{(entity or '').lower()}:"
        f"{bracket or ''}:{build_id or ''}" + (f":dom={dominion}" if dominion else "")
    )


def _loaded_blob_mtime() -> float | None:
    try:
        hit = charts_blob_lake.charts_blob_with_mtime()
    except Exception:
        return None
    return hit[0] if hit else None


def _compute_chart(
    chart_key,
    spec,
    players,
    ascension,
    game_mode,
    username,
    split,
    stat,
    x,
    y,
    encounter,
    event,
    etype,
    entity,
    bracket=None,
    build_id=None,
    dominion=None,
) -> dict:
    """Build one chart payload (no caching). Raises HTTPException for invalid
    blob filters, same as the endpoint."""
    building = False
    if spec["kind"] == "frame":
        mode = "daily" if spec.get("daily") else game_mode
        cs.get_frame()
        fq = cs.frame_query(
            players,
            ascension,
            mode,
            username,
            bracket,
            build_id,
            include_short_abandons=chart_key in _ALL_RUNS_CHARTS,
        )
        series = _build_frame_chart(chart_key, fq, stat, x, y, split)
        total = cs.frame_count(fq)
        # A cold worker's frame is still loading in the background; say so
        # instead of caching a bogus empty chart for the full TTL.
        building = fq.con is None
    else:
        # Blob charts: snapshot rollup (sliced to the requested content bracket
        # and/or game version — the v20 blob keeps bracket x version buckets),
        # or a per-user walk when username set (username is the filter; the
        # bracket doesn't apply there).
        scope = (
            f"dom:{dominion}"
            if dominion
            else f"mode:{game_mode}"
            if game_mode
            else None
        )
        if ascension is not None or (scope and not spec.get("modes")):
            raise HTTPException(
                status_code=400,
                detail="This chart covers all ascensions and modes; drop those filters.",
            )
        if username:
            stats = cs.build_user_blob_stats(username, scope)
        else:
            blob = get_charts_blob_stats()
            if bracket and build_id:
                bkey = f"{bracket}:{build_id}"
            else:
                bkey = build_id or bracket or "all"
            if scope:
                bkey = cs.scope_key(scope, bkey)
            if bkey == "all":
                stats = blob.get("all") or cs.empty_one()
            else:
                # A requested slice the snapshot hasn't materialized yet
                # serves the empty shape, never a silent all-runs fallback.
                stats = blob.get(bkey) or cs.empty_one()
        series = _build_blob_chart(
            chart_key, stats, spec, players, encounter, event, etype, entity
        )
        total = sum(n for _wk, n, _w in stats.get("week_totals") or [])
        # Blob stats land with the first snapshot rebuild after a deploy;
        # until then the cells are missing entirely, which is different from
        # a filter matching nothing. Surface that so the page can say so.
        if not username and scope:
            building = not any(k.startswith("mode:") for k in blob)
        elif not username and not stats.get("week_totals"):
            building = True

    return {
        "chart": chart_key,
        "label": spec["label"],
        "axis": spec["axis"],
        "desc": spec["desc"],
        "params": {
            "players": players,
            "ascension": ascension,
            "game_mode": game_mode,
            "dominion": dominion,
            "username": username,
            "split": split,
            "stat": stat,
            "x": x,
            "y": y,
            "encounter": encounter,
            "event": event,
            "etype": etype,
            "entity": entity,
        },
        "series": series,
        "total_runs": total,
        "building": building,
    }


def prewarm_charts(budget_s: float | None = None) -> int:
    """Precompute chart payloads into the shared cache so filter clicks on
    /stats/charts serve from Redis instead of aggregating live.

    Greedy with a time budget: the slice list covers EVERY combination the
    UI can request — the unfiltered default, each bracket (plain and
    player:skill composites), each game version, and every bracket x version
    composite — ordered so the highest-traffic slices warm first and older
    versions' composites warm last. Warming stops when the budget runs out
    and logs how many slices didn't make it, so coverage is visible, not
    assumed. CHART_PREWARM_BUDGET_S tunes the budget (default 900s); the
    long tail that misses the cut computes on demand and _CACHE_TTL keeps
    its repeat views cheap.

    Charts that wait on a user-picked entity, encounter, or event are
    skipped — they have no default worth warming.

    Called from the stats refresher cycle right after each snapshot rebuild,
    so every cycle overwrites the warm set with fresh data. Returns how many
    payloads were warmed."""
    if budget_s is None:
        try:
            budget_s = float(os.environ.get("CHART_PREWARM_BUDGET_S", "") or 900)
        except ValueError:
            budget_s = 900.0
    # Block until the frame is actually loaded: warming every frame chart
    # from an empty frame would fill Redis with empty payloads for hours.
    # If it still isn't ready at the deadline, warm blob charts only.
    cs.get_frame(wait=True)
    frame_missing = cs.frame_loading()
    if frame_missing:
        logger.warning("chart prewarm: charts frame unavailable; skipping frame charts")
    plain_brackets = [b for b in _BRACKET_KEYS if ":" not in b]
    versions = get_recent_stat_versions()  # newest first
    slices: list[tuple[str | None, str | None]] = [(None, None)]
    slices += [(b, None) for b in plain_brackets]
    slices += [(None, v) for v in versions]
    slices += [(b, None) for b in _BRACKET_KEYS if ":" in b]
    # Full composite grid, newest versions first so a tight budget drops the
    # oldest (least-visited) slices.
    slices += [(b, v) for v in versions for b in _BRACKET_KEYS]

    eligible: list[tuple[str, dict]] = [
        (chart_key, spec)
        for chart_key, spec in CHARTS.items()
        if not any(n in ("entity", "encounter", "event") for n in spec.get("needs", []))
    ]
    warmed = 0
    started = time.monotonic()
    out_of_budget = False
    for si, (bracket, build_id) in enumerate(slices):
        if time.monotonic() - started > budget_s:
            skipped = (len(slices) - si) * len(eligible)
            logger.info(
                "chart prewarm: budget (%.0fs) exhausted at slice %d/%d; "
                "~%d payloads left on-demand",
                budget_s,
                si,
                len(slices),
                skipped,
            )
            out_of_budget = True
            break
        for chart_key, spec in eligible:
            if frame_missing and spec["kind"] == "frame":
                continue
            needs = spec.get("needs", [])
            stat = "deck_size" if "stat" in needs else None
            x = "floors_reached" if "x" in needs else None
            y = "deck_size" if "x" in needs else None
            split = "character"
            try:
                payload = _compute_chart(
                    chart_key,
                    spec,
                    None,
                    None,
                    None,
                    None,
                    split,
                    stat,
                    x,
                    y,
                    None,
                    None,
                    None,
                    None,
                    bracket=bracket,
                    build_id=build_id,
                )
            except Exception:
                logger.warning(
                    "chart prewarm failed for %s (bracket=%s build=%s)",
                    chart_key,
                    bracket,
                    build_id,
                    exc_info=True,
                )
                continue
            key = _chart_cache_key(
                chart_key,
                None,
                None,
                None,
                None,
                split,
                stat,
                x,
                y,
                None,
                None,
                None,
                None,
                bracket=bracket,
                build_id=build_id,
            )
            # Mirror the endpoint: a still-building blob chart caches briefly
            # so it re-warms once the snapshot lands, not for the full TTL.
            app_cache.set_json(key, payload, 30 if payload["building"] else _WARM_TTL)
            warmed += 1
    logger.info(
        "chart prewarm: %d payloads (%d/%d slices%s) in %.1fs",
        warmed,
        min(si + (0 if out_of_budget else 1), len(slices)) if slices else 0,
        len(slices),
        ", budget hit" if out_of_budget else "",
        time.monotonic() - started,
    )
    return warmed


# ── saved charts (chart builder) ─────────────────────────────────────────


class SavedChartFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    search: str | None = Field(None, max_length=60)
    group: str | None = Field(None, max_length=30)
    rarity: str | None = Field(None, max_length=30)
    min_sample: int | None = Field(None, ge=0, le=100000)


class SavedChartSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: Literal["cards", "relics", "potions", "shops", "events", "campfires"]
    bracket: str = Field(max_length=80)
    character: str | None = Field(default=None, max_length=40)
    chart: Literal["bar", "scatter", "hbar"]
    x: str = Field(max_length=80)
    y: Literal[
        "win_rate",
        "lift",
        "elo",
        "pick_rate",
        "hold_rate",
        "picks",
        "score",
        "buy_rate",
        "share",
        "use_rate",
    ]
    filters: SavedChartFilters = Field(default_factory=SavedChartFilters)
    top: int = Field(25, ge=5, le=100)
    sort: Literal["asc", "desc"]

    @field_validator("character")
    @classmethod
    def _official_character(cls, value: str | None) -> str | None:
        if value is not None and value not in official_characters():
            raise ValueError("unknown character")
        return value


class SavedChartCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=80)
    spec: SavedChartSpec
    public: bool = False


class SavedChartPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(None, min_length=1, max_length=80)
    public: bool | None = None
    spec: SavedChartSpec | None = None


def _validated_spec(body: SavedChartCreate | SavedChartPatch) -> dict | None:
    """Model-validated spec dict with the bracket resolved against the
    materialized snapshot slices; raises UnknownBracket past the wrapper."""
    spec = body.spec
    if spec is None:
        return None
    ensure_known_bracket(spec.bracket)
    return spec.model_dump(exclude_none=True)


def _bearer_steam_id(request: Request) -> str:
    auth_header = request.headers.get("authorization") or ""
    if not auth_header.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="auth required")
    from ..services.auth_jwt import decode_token

    claims = decode_token(auth_header[7:].strip())
    steam_id = str((claims or {}).get("steam_id") or "")
    if not steam_id.isdigit():
        raise HTTPException(status_code=401, detail="invalid token")
    return steam_id


def _chart_public_doc(doc: dict, include_owner: bool = False) -> dict:
    from ..services.users_db import get_user_by_steam_id

    out = {
        "id": doc["_id"],
        "title": doc.get("title", ""),
        "spec": doc.get("spec", {}),
        "public": bool(doc.get("public")),
        "created_at": _iso(doc.get("created_at")),
        "updated_at": _iso(doc.get("updated_at")),
        "views": int(doc.get("views", 0)),
    }
    if include_owner:
        owner = get_user_by_steam_id(doc.get("owner_steam_id", ""))
        out["owner_name"] = (owner or {}).get("username") or None
    return out


def _iso(value) -> str | None:
    return value.isoformat() if hasattr(value, "isoformat") else None


@router.get("/mine", tags=["Charts"])
@limiter.limit(rate_limit_config.endpoint_limit("charts.my_saved", "60/minute"))
def my_saved_charts(request: Request, response: Response):
    """The signed-in player's saved charts, newest first. Scoped to the
    JWT's verified steam_id; never accepts an arbitrary steam_id param."""
    steam_id = _bearer_steam_id(request)
    from ..services.runs_db_mongo import list_saved_charts_for_owner

    response.headers["Cache-Control"] = "no-store"
    return [_chart_public_doc(d) for d in list_saved_charts_for_owner(steam_id)]


@router.get("/public", tags=["Charts"])
@limiter.limit(rate_limit_config.endpoint_limit("charts.public_saved", "60/minute"))
def public_saved_charts(
    request: Request, response: Response, limit: int = Query(12, ge=1, le=50)
):
    """Newest public saved charts, for the builder's Recently shared shelf."""
    from ..services.runs_db_mongo import list_public_saved_charts

    response.headers["Cache-Control"] = "public, max-age=60"
    return [
        _chart_public_doc(d, include_owner=True)
        for d in list_public_saved_charts(limit)
    ]


@router.get("/{chart_key}")
@limiter.limit(rate_limit_config.endpoint_limit("charts.get_chart", "120/minute"))
def get_chart(
    request: Request,
    response: Response,
    chart_key: str,
    players: int | None = Query(None, ge=1, le=4, description="Player count filter"),
    ascension: int | None = Query(
        None, ge=0, le=10, description="Exact ascension (A10 is the cap)"
    ),
    game_mode: str | None = Query(
        None, description="standard | daily | custom | blitz | dread (omit for all)"
    ),
    username: str | None = Query(
        None, max_length=64, description="One submitter's runs"
    ),
    split: str | None = Query(
        None, description="Series split: character | players | outcome | ascension"
    ),
    stat: str | None = Query(None, description="Run stat for stat-driven charts"),
    x: str | None = Query(None, description="X stat for the scatter"),
    y: str | None = Query(None, description="Y stat for the scatter"),
    encounter: str | None = Query(None, max_length=80, description="Encounter id"),
    event: str | None = Query(None, max_length=80, description="Event id"),
    etype: str | None = Query(None, description="cards | relics | potions"),
    entity: str | None = Query(None, max_length=80, description="Entity id"),
    bracket: str | None = Query(
        None,
        description="Content bracket: a10 | wr30 | wr50 | wr75",
    ),
    build_id: str | None = Query(
        None,
        max_length=32,
        description="Game version (e.g. v0.107.1); combines with every other filter",
    ),
    dominion: str | None = Query(
        None,
        max_length=64,
        description=(
            "Dread combat charts only: the encounter id of the act boss whose"
            " dominion was active (e.g. AEONGLASS_BOSS). Covers the fights"
            " before the boss in acts that reached it."
        ),
    ),
):
    """One pre-aggregated chart. See /api/charts/meta for the available
    charts, their filters, splits, and the run stats usable for stat/x/y.

    A key that isn't an explorer chart is tried as a saved chart id (the
    10-character ids from POST /api/charts, shared at /charts/{id}): public
    saved charts come back to anyone and count a view, private ones only to
    their owner's bearer token. Anything else is a 404."""
    spec = CHARTS.get(chart_key)
    if not spec:
        saved = _get_saved_chart_response(chart_key, request)
        if saved is not None:
            response.headers["Cache-Control"] = "no-store"
            return saved
        raise HTTPException(status_code=404, detail=f"Unknown chart '{chart_key}'")
    # Brackets now apply to both frame and blob charts (the blob is accumulated
    # per bracket in the snapshot).
    if bracket is not None:
        if spec["kind"] == "blob":
            try:
                ensure_known_bracket(bracket)
            except UnknownBracket:
                raise HTTPException(status_code=400, detail="bad bracket")
        elif bracket not in ("a10", "wr30", "wr50", "wr75"):
            raise HTTPException(status_code=400, detail="bad bracket")
    if build_id is not None and not re.fullmatch(r"v[\d.]+", build_id):
        raise HTTPException(status_code=400, detail="bad build_id")
    if not is_game_mode_filter(game_mode):
        raise HTTPException(status_code=400, detail="bad game_mode")
    dominion = (dominion or "").strip().upper() or None
    if dominion is not None:
        if not re.fullmatch(r"[A-Z0-9_]{1,64}", dominion):
            raise HTTPException(status_code=400, detail="bad dominion")
        if game_mode not in (None, "", "dread") or not spec.get("modes"):
            raise HTTPException(
                status_code=400, detail="dominion only applies to dread combat charts"
            )
    for name, value in (("stat", stat), ("x", x), ("y", y)):
        if value and value not in cs.STATS:
            raise HTTPException(status_code=400, detail=f"unknown {name} '{value}'")
    allowed_splits = spec.get("splits", [])
    if split and split not in allowed_splits:
        raise HTTPException(
            status_code=400, detail=f"split must be one of {allowed_splits or 'none'}"
        )
    username = (username or "").strip() or None
    split = split or "character"

    cache_key = _chart_cache_key(
        chart_key,
        players,
        ascension,
        game_mode,
        username,
        split,
        stat,
        x,
        y,
        encounter,
        event,
        etype,
        entity,
        bracket,
        build_id,
        dominion,
    )
    stamped = spec["kind"] == "blob" and not username
    cached = cache_stamp.get(
        cache_key,
        cache_stamp.release_stamp(charts_blob_lake.disk_mtime()) if stamped else None,
    )
    if cached is not None:
        return cached

    built_from = cache_stamp.release_stamp(_loaded_blob_mtime()) if stamped else None
    payload = _compute_chart(
        chart_key,
        spec,
        players,
        ascension,
        game_mode,
        username,
        split,
        stat,
        x,
        y,
        encounter,
        event,
        etype,
        entity,
        bracket,
        build_id,
        dominion,
    )
    if payload["building"]:
        response.headers["Cache-Control"] = "no-store"
    if payload["building"]:
        app_cache.set_json(cache_key, payload, 30)
    elif built_from is not None:
        cache_stamp.put(cache_key, payload, built_from, _WARM_TTL)
    else:
        app_cache.set_json(cache_key, payload, _CACHE_TTL)
    return payload


def _get_saved_chart_response(chart_id: str, request: Request) -> dict | None:
    """Serve a saved chart by id when the catch-all key isn't an explorer
    chart: public docs go to anyone (and count a view), private ones only
    to the verified owner. None when there's no matching saved chart."""
    from ..services.runs_db_mongo import get_saved_chart, increment_saved_chart_views

    if len(chart_id) != 10 or not all(c.isalnum() or c in "-_" for c in chart_id):
        return None
    doc = get_saved_chart(chart_id)
    if not doc:
        return None
    if doc.get("public"):
        increment_saved_chart_views(chart_id)
        doc = get_saved_chart(chart_id) or doc
        return _chart_public_doc(doc, include_owner=True)
    try:
        steam_id = _bearer_steam_id(request)
    except HTTPException:
        return None
    if doc.get("owner_steam_id") != steam_id:
        return None
    out = _chart_public_doc(doc)
    out["owner_view"] = True
    return out


@router.post("", tags=["Charts"])
@limiter.limit(rate_limit_config.endpoint_limit("charts.save", "20/minute"))
async def save_chart(request: Request, response: Response):
    """Save a chart spec to the signed-in player's profile. Capped at 100
    charts per owner; the metrics data itself is not stored — the share
    page re-reads the live metrics API."""
    steam_id = _bearer_steam_id(request)
    body = await _parse_body(request, SavedChartCreate)
    try:
        spec = _validated_spec(body)
    except UnknownBracket:
        raise HTTPException(status_code=400, detail="bad bracket")
    from ..services.runs_db_mongo import count_saved_charts, create_saved_chart

    if count_saved_charts(steam_id) >= 100:
        raise HTTPException(status_code=409, detail="saved chart limit reached")
    doc = create_saved_chart(steam_id, body.title, spec)
    response.headers["Cache-Control"] = "no-store"
    return _chart_public_doc(doc)


@router.patch("/{chart_id}", tags=["Charts"])
@limiter.limit(rate_limit_config.endpoint_limit("charts.patch_saved", "60/minute"))
async def patch_saved_chart(request: Request, response: Response, chart_id: str):
    """Owner-only update of title, visibility, or the spec."""
    steam_id = _bearer_steam_id(request)
    body = await _parse_body(request, SavedChartPatch)
    try:
        spec = _validated_spec(body)
    except UnknownBracket:
        raise HTTPException(status_code=400, detail="bad bracket")
    from ..services.runs_db_mongo import update_saved_chart

    fields: dict = {}
    if body.title is not None:
        fields["title"] = body.title
    if body.public is not None:
        fields["public"] = body.public
    if spec is not None:
        fields["spec"] = spec
    doc = update_saved_chart(chart_id, steam_id, fields)
    if not doc:
        raise HTTPException(status_code=404, detail="chart not found")
    response.headers["Cache-Control"] = "no-store"
    return _chart_public_doc(doc)


@router.delete("/{chart_id}", tags=["Charts"])
@limiter.limit(rate_limit_config.endpoint_limit("charts.delete_saved", "60/minute"))
def delete_saved_chart(request: Request, response: Response, chart_id: str):
    """Owner-only delete."""
    steam_id = _bearer_steam_id(request)
    from ..services.runs_db_mongo import delete_saved_chart as _delete

    if not _delete(chart_id, steam_id):
        raise HTTPException(status_code=404, detail="chart not found")
    response.headers["Cache-Control"] = "no-store"
    return {"success": True}


async def _parse_body(request: Request, model: type[BaseModel]):
    """Parse + validate a JSON body into `model`, mapping malformed JSON or
    spec violations to 400 (not FastAPI's default 422)."""
    import json as _json
    from pydantic import ValidationError

    try:
        raw = _json.loads((await request.body()) or b"{}")
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    try:
        return model.model_validate(raw)
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc.errors()[:3]))
