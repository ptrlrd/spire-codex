"""Per-entity run statistics — cached aggregator.

For each relic / card / potion, walks every submitted run JSON once,
counts how many runs include it (per character), how many of those
runs were wins, and tracks the most-recent submission. The result is
served from `/api/runs/stats/{entity_type}/{entity_id}` to power the
"Stats" tab on each detail page.

Cache strategy:
- The heavy walk of `data/runs/*.json` (100k+ files) runs in a SINGLE
  leader process via the existing stats-refresher Mongo lease, and the
  result is persisted to the `entity_stats_snapshot` collection.
- Every worker reads that shared snapshot into process memory (keyed by
  (entity_type, entity_id)) instead of walking the files itself. This
  is what stops N workers each pegging a CPU rebuilding the same data
  and serving inconsistent (some empty) tier lists.
- Workers reload the snapshot every `_SNAPSHOT_LOAD_SECONDS`; the leader
  rebuilds it every `_SNAPSHOT_REBUILD_SECONDS`.
- On the SQLite path (no Mongo) there's no shared snapshot, so each
  process builds locally on demand — fine at that scale.
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .game_modes import normalize_game_mode
from .runs_db import get_conn
from .stats_math import lift_of, padded_counts, wilson_interval


class UnknownBracket(ValueError):
    """A ?bracket= value neither the lake parser nor the snapshot's bracket
    list knows; routers answer it with a 400 instead of quietly serving
    the all-runs numbers."""


def ensure_known_bracket(bracket: str | None) -> str:
    """The bracket to serve, or UnknownBracket. "all" and an empty value
    mean every run."""
    b = (bracket or "").strip() or "all"
    if b == "all" or is_valid_stat_bracket(b):
        return b
    try:
        from .lake_stats import _parse_lake_bracket

        if _parse_lake_bracket(b) is not None:
            return b
    except Exception:
        pass
    raise UnknownBracket(b)


def split_bracket_character(bracket: str | None) -> tuple[str | None, str | None]:
    """(bracket, CHARACTER) for a bracket carrying a character part
    ("solo:standard:fool" -> ("solo:standard", "FOOL")); (bracket, None)
    without one. Two characters in one bracket is UnknownBracket."""
    b = (bracket or "").strip()
    if not b:
        return bracket, None
    try:
        from .lake_stats import _split_character
    except Exception:
        return bracket, None
    rest, character = _split_character(b)
    if rest is None:
        raise UnknownBracket(b)
    return rest, (character.upper() if character else None)


_USING_MONGO = bool(os.environ.get("MONGO_URL", "").strip())

logger = logging.getLogger(__name__)

# `RELIC.SOZU` → ("relics", "SOZU"). We strip the namespace prefix so
# the cache key matches the URL slug used by every other endpoint.
_PREFIX_TO_TYPE = {
    "RELIC": "relics",
    "CARD": "cards",
    "POTION": "potions",
}

# Codex Score formula constants — see _compute_score for derivation.
# PRIOR_WEIGHT is how many "virtual baseline picks" we add to every
# entity to shrink low-N noise toward the baseline. 50 means a
# 5-pick perfect-record card lands ~mid-tier, not S-tier. SCALE_RANGE
# is the win-rate delta (vs the per-type baseline) that maps to the
# edges of the 0-100 scale; ±15pp covers the real-world spread of card/
# relic win rates around the per-type average without saturating
# moderate over/underperformers.
_SCORE_PRIOR_WEIGHT = 50
_SCORE_SCALE_RANGE = 0.15

# Codex Score → letter tier bands. Mirrors the bands documented on
# /stats/scoring so the metrics table and the scoring page agree.
_TIER_BANDS = (
    (90, "S"),
    (78, "A"),
    (65, "B"),
    (50, "C"),
    (35, "D"),
    (0, "F"),
)

# Codex Elo: a revealed-preference rating built from card-reward picks
# (NOT win rate). Every reward screen is treated as a round-robin where
# the card you take "beats" the cards you skip; a Bradley-Terry model
# over every such head-to-head yields a skill-robust "which card do
# players actually want when offered" score. Independent of who plays
# the card and whether they won, which is the whole point: it sidesteps
# the win-rate confound that the Codex Score can't.
#   ANCHOR / SPREAD set the readable scale: strengths are normalized to a
#   geometric mean of 1, then mapped to ANCHOR + SPREAD*log10(strength),
#   so a card picked 10x as often as the field average sits ~SPREAD above
#   the anchor. MIN_GAMES drops cards with too few head-to-heads to rate.
#   PRIOR_GAMES is the Bayesian shrinkage: every card also "plays" this many
#   virtual head-to-heads against a fixed average card (strength 1, Elo
#   1500) and splits them, so a card seen on a handful of screens sits near
#   the anchor until real contests move it, instead of a near-undefeated
#   thin-bracket card running away to the top of the chart. With thousands
#   of real contests the prior is a rounding error.
#   MAX_ITERS / TOL bound the MM solver.
_ELO_ANCHOR = 1500.0
_ELO_SPREAD = 400.0
_ELO_MIN_GAMES = 20
_ELO_PRIOR_GAMES = 20.0
_ELO_MAX_ITERS = 200
_ELO_TOL = 1e-6
# How many act buckets the per-act pick-rate split tracks (A1/A2/A3).
# Acts beyond the third fold into the last bucket.
_ACT_BUCKETS = 3

# Minimum acquisitions in an act before a relic appears in that act's tier view.
# The act split shrinks each relic's sample ~3x, and a relic rarely grabbed in an
# act (e.g. a lategame relic bought from an act-1 shop) carries a survivorship-
# inflated win rate that otherwise tops the list. The real act relics sit in the
# thousands, the noise under ~150, so this cleanly separates them. Tunable.
_ACT_MIN_PICKS = 200

# Run brackets the metrics table can be sliced by. "all" is the default and
# lives in the top-level entity fields (also what scores/stats read). The
# rest are pre-built in the same snapshot walk and stored nested per entity,
# so switching bracket on the page is still a single cached read with no
# per-request aggregation. A run contributes to "all" plus every bracket it
# matches (a solo A10 daily run lands in solo, a10, daily).
# Player-count and skill brackets that combine on the metrics page. A run in
# both (a solo run from a >50%-WR player) also feeds the composite key
# "solo:wr50", so the metrics table can filter by player count AND skill at once
# without a live join. Only the entity cache reads composites; the community /
# encounter / charts blobs filter to their own key sets and skip them.
_PLAYER_BRACKETS = ("solo", "2p", "3p", "4p")
_SKILL_BRACKETS = ("a10", "wr30", "wr50", "wr75")
_COMPOSITE_BRACKETS = [f"{p}:{c}" for p in _PLAYER_BRACKETS for c in _SKILL_BRACKETS]
# Fast membership test in the hot per-run walk. Composites carry the full
# reward-pairwise / Codex Elo + Pick% build like every other bracket (v16); it's
# the heaviest part of the walk, so this build leans on the parallel rebuild.
# Cards below the per-bracket head-to-head floor still get no Elo in that slice.
_COMPOSITE_BRACKETS_SET = frozenset(_COMPOSITE_BRACKETS)

_BRACKET_KEYS = [
    "solo",
    "2p",
    "3p",
    "4p",
    "a10",
    "standard",
    "daily",
    "custom",
    # Win-rate skill brackets (see _winrate_brackets).
    "wr30",
    "wr50",
    "wr75",
] + _COMPOSITE_BRACKETS


_MODE_BRACKET_KEYS = ("standard", "daily", "custom")


def _community_blob_brackets(
    mp_blob_brackets: list[str], extra_brackets: list[str]
) -> list[str]:
    """Blob brackets the community accumulator slices by: the player-count set,
    the player x skill composites (solo:wr50, ...) so the page can combine both
    axes like the tier list, and the run's game mode. Modes occupy the whole
    base slot (they never compose with players or skill), but they DO compose
    with versions via the caller's version step. The mode keys were silently
    dropped by allowlists until snapshot v26 — the mode pills served blobs
    nothing had ever accumulated into."""
    return (
        mp_blob_brackets
        + [c for c in extra_brackets if c in _COMPOSITE_BRACKETS_SET]
        + [c for c in extra_brackets if c in _MODE_BRACKET_KEYS]
    )


def _run_extra_brackets(player_count: int, ascension: int, game_mode: str) -> list[str]:
    """Non-"all" bracket keys a single run belongs to (from per-run fields only;
    the win-rate brackets come from _winrate_brackets since they need the
    submitter's identity, not just the run)."""
    out: list[str] = []
    pc = player_count or 1
    if pc <= 1:
        out.append("solo")
    elif pc == 2:
        out.append("2p")
    elif pc == 3:
        out.append("3p")
    elif pc >= 4:
        out.append("4p")
    if (ascension or 0) >= 10:
        out.append("a10")
    gm = normalize_game_mode(game_mode)
    if gm in _MODE_BRACKET_KEYS:
        out.append(gm)
    return out


# Win-rate skill brackets. An A10-gated quality ladder: a run counts toward wrNN
# when it is an Ascension-10 run AND its submitter's overall win rate exceeds
# NN%. Nested by construction (a 0.80 player lands in wr30, wr50, and wr75). The
# win rate is the username-keyed lifetime rate from get_user_winrates (5-run
# floor), so these brackets mean the same thing as the /api/runs/list winrate
# filter. Anonymous / below-floor submitters resolve to None -> no wr bracket.
_WR_TIERS = (("wr30", 0.30), ("wr50", 0.50), ("wr75", 0.75))

# Brackets whose per-entity data also carries a per-character split (so the
# entity detail page's character table can re-slice by bracket). Only the tiers
# the page actually shows, to keep the other brackets' snapshot data lean.
_CHAR_BRACKETS = ("a10", "wr30", "wr50", "wr75")


def _winrate_brackets(ascension: int, winrate: float | None) -> list[str]:
    """wrNN bracket keys a single run belongs to, given its submitter's overall
    win rate. Empty unless this is an A10 run by a player above the threshold."""
    if winrate is None or (ascension or 0) < 10:
        return []
    return [k for k, thr in _WR_TIERS if winrate > thr]


_RUNS_DIR = (
    Path(os.environ.get("DATA_DIR", Path(__file__).resolve().parents[3] / "data"))
    / "runs"
)


def _read_blob_file(run_hash: str) -> dict | None:
    path = _RUNS_DIR / f"{run_hash}.json"
    if not path.exists():
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        logger.warning("skipping unreadable run %s: %s", run_hash, e)
        return None


class _PreloadedBlobs:
    def __init__(self, blobs: dict):
        self._blobs = blobs

    def get(self, run_hash: str):
        return self._blobs.get(run_hash)


class _BlobProvider:
    """Batched, in-row-order run blob reads: Mongo first, file fallback."""

    _BATCH = 300

    def __init__(self, hashes: list[str]):
        self._hashes = hashes
        self._pos = 0
        self._buf: dict[str, dict | None] = {}

    def get(self, run_hash: str) -> dict | None:
        if run_hash in self._buf:
            return self._buf.pop(run_hash)
        while self._pos < len(self._hashes):
            batch = self._hashes[self._pos : self._pos + self._BATCH]
            self._pos += self._BATCH
            fetched: dict[str, dict] = {}
            if _USING_MONGO:
                from .runs_db_mongo import get_run_blobs

                fetched = get_run_blobs(batch)
            self._buf = {
                h: (fetched.get(h) if h in fetched else _read_blob_file(h))
                for h in batch
            }
            if run_hash in self._buf:
                return self._buf.pop(run_hash)
        return _read_blob_file(run_hash)


# Time-series archive of per-entity Codex Score + Elo: one row per
# entity/bracket/day, appended at the end of each snapshot rebuild. Powers the
# entity-page score/elo trend charts. TTL-pruned, and it only accumulates going
# forward (no backfill) because the live snapshot is overwritten each rebuild.
HISTORY_COLLECTION_NAME = "entity_metric_history"
_HISTORY_RETENTION_DAYS = 90


# Leader rebuilds the heavy walk at most this often. The walk reads every run
# blob (~750k files). Serial it was ~80 min, so a short interval pinned one core
# in a back-to-back walk that starved the DB and slowed the whole site — hence
# the conservative 2h default. With the parallel rebuild
# (ENTITY_STATS_REBUILD_WORKERS>1) the walk is far shorter, so the interval can be
# lowered for fresher public numbers. Tunable via
# ENTITY_STATS_REBUILD_INTERVAL_SECONDS; keep it comfortably above the observed
# walk duration so the box isn't perpetually mid-rebuild (the walk now pegs all
# the rebuild workers, not one core). Floored at 300s against a runaway loop.
# Workers reload the snapshot from Mongo this often (cheap read).
_SNAPSHOT_LOAD_SECONDS = 5 * 60

# In-memory cache: { (entity_type, entity_id): aggregate_dict }
# `_cache_built_at` is the unix timestamp of the last full rebuild.
# `_global_totals` holds total_runs / total_wins so callers can compute
# pick rate without re-querying the DB.
_lock = threading.Lock()
_cache: dict[tuple[str, str], dict[str, Any]] = {}
_global_totals: dict[str, int] = {"total_runs": 0, "total_wins": 0}
# Pick-weighted average win-rate per entity type (cards/relics/potions).
# Used as the scoring baseline instead of the global run win rate: an
# entity is graded against the typical entity OF ITS TYPE, not against
# the global run win rate. The global rate is dragged down by abandoned
# / early-quit runs that contain almost no entities, which pushed nearly
# every card and relic above baseline and piled everything into S-tier.
_type_baselines: dict[str, float] = {}
# Per-bracket baselines + totals for the metrics table's run-bracket filter
# (solo/2p/3p/4p/a10/daily/custom). Keyed by bracket, then entity type.
_bracket_baselines: dict[str, dict[str, float]] = {}
_bracket_totals: dict[str, dict[str, int]] = {}
# Community / fun stats (event decisions, deaths, headline numbers, records).
# Built in the same run-file walk and carried through the snapshot meta doc.
_community_stats: dict[str, Any] = {}
# Blob-derived chart cells (per-floor damage, encounter damage, death rooms)
# for /api/charts, accumulated in the same walk and carried the same way.
_charts_blob_stats: dict[str, Any] = {}
# Per-encounter combat cells for /api/runs/encounter-stats, accumulated in
# the same walk and carried through the snapshot, rolled up per request.
_encounter_blob_stats: dict[str, Any] = {}
# The recent game versions (build_ids) the encounter blob carries per-version
# buckets for — the options the stats-page version dropdown offers. Newest
# first. Empty until the first v15+ snapshot is built/loaded.
_recent_stat_versions: list[str] = []
# How many game versions get their own per-version bucket. None = every
# release version that has a submitted run (the dropdowns go back to the
# first patch, not just the recent window). Per-version buckets are small,
# so unbounded growth tracks the game's release cadence, not run volume —
# but every version also multiplies the per-bracket Elo fits and blob
# shards, so ENTITY_STATS_RECENT_VERSIONS_N caps it when that cost
# outgrows the box. Capping to N hides versions older than the newest N
# from every stats-page version dropdown (stat_versions in
# /api/runs/versions) AND makes /api/runs/list reject a build_id filter
# naming a dropped version, so the default stays unbounded.


def _env_recent_versions_n() -> int | None:
    raw = (os.environ.get("ENTITY_STATS_RECENT_VERSIONS_N") or "").strip()
    if not raw:
        return None
    try:
        n = int(raw)
    except ValueError:
        logger.warning("ignoring non-integer ENTITY_STATS_RECENT_VERSIONS_N=%r", raw)
        return None
    return n if n > 0 else None


_RECENT_VERSIONS_N: int | None = _env_recent_versions_n()
_cache_built_at: float = 0.0
_building: bool = False
# (submitted_at, run_hash) the loaded snapshot is current through; the anchor
# for the live-overlay stage and the "stats current through" UI.
_data_through: list | None = None


def _strip_prefix(raw: str) -> tuple[str, str] | None:
    """`RELIC.SOZU` → ('relics', 'SOZU'); unrecognized prefix → None."""
    if not raw or "." not in raw:
        return None
    prefix, rest = raw.split(".", 1)
    entity_type = _PREFIX_TO_TYPE.get(prefix.upper())
    if not entity_type:
        return None
    return entity_type, rest


def _strip_character_prefix(raw: str | None) -> str:
    """`CHARACTER.DEFECT` → 'DEFECT'; bare values pass through."""
    if not raw:
        return ""
    return raw.split(".", 1)[1] if raw.startswith("CHARACTER.") else raw


def _official_ids_with_beta(loader) -> frozenset[str]:
    """Uppercase catalog ids from the MAIN channel plus the current beta.

    Beta-only entities are official content (they ship in the Steam beta
    build) and players on that branch submit runs containing them, so the
    modded-id filters must accept both channels — otherwise every new beta
    card/relic vanishes from the tier list and metrics until the patch
    promotes. Genuinely modded ids stay filtered: they're in neither
    catalog. An empty result (unreadable catalog) means "don't filter"."""
    from . import data_service

    ids = {(r.get("id") or "").upper() for r in loader() if r.get("id")}
    if ids and data_service.get_beta_version():
        token = data_service.current_channel.set("beta")
        try:
            ids.update((r.get("id") or "").upper() for r in loader() if r.get("id"))
        except Exception:
            logger.warning("beta catalog overlay failed", exc_info=True)
        finally:
            data_service.current_channel.reset(token)
    return frozenset(ids)


_official_characters_cache: frozenset[str] | None = None


def _official_character_ids() -> frozenset[str]:
    """Uppercase ids of the official playable characters (the real cast).

    A run played as a modded character carries an id outside this set, so the
    stats exclude it (a modded character means a modded run). Loaded once from
    the character catalog (main + beta); an empty set (catalog unreadable)
    means "don't filter" so a transient read failure can't blank every stat.
    """
    global _official_characters_cache
    if _official_characters_cache is None:
        try:
            from .data_service import load_characters

            _official_characters_cache = _official_ids_with_beta(load_characters)
        except Exception:
            _official_characters_cache = frozenset()
    return _official_characters_cache


_official_relics_cache: frozenset[str] | None = None


def _official_relic_ids() -> frozenset[str]:
    """Uppercase ids of the official relics (main + beta catalogs).

    Runs can carry modded relic ids (e.g. forge/rune entities) that aren't real
    relics; the act tier view excludes them. Loaded once; an empty set (catalog
    unreadable) means "don't filter" so a transient read failure can't blank the
    list.
    """
    global _official_relics_cache
    if _official_relics_cache is None:
        try:
            from .data_service import load_relics

            _official_relics_cache = _official_ids_with_beta(load_relics)
        except Exception:
            _official_relics_cache = frozenset()
    return _official_relics_cache


_official_potions_cache: frozenset[str] | None = None


def _official_potion_ids() -> frozenset[str]:
    """Uppercase ids of the official potions (main + beta catalogs). Runs can
    carry modded potion ids; like _official_relic_ids, an empty set (unreadable
    catalog) means "don't filter" so a transient read failure can't blank the
    list."""
    global _official_potions_cache
    if _official_potions_cache is None:
        try:
            from .data_service import load_potions

            _official_potions_cache = _official_ids_with_beta(load_potions)
        except Exception:
            _official_potions_cache = frozenset()
    return _official_potions_cache


_official_rest_sites_cache: frozenset[str] | None = None


def _official_rest_site_ids() -> frozenset[str]:
    """Uppercase ids of the game's rest-site options (main + beta), from
    the generated rest_site_options.json. Empty means "don't filter"."""
    global _official_rest_sites_cache
    if _official_rest_sites_cache is None:
        try:
            from .data_service import load_rest_site_options

            _official_rest_sites_cache = _official_ids_with_beta(load_rest_site_options)
        except Exception:
            _official_rest_sites_cache = frozenset()
    return _official_rest_sites_cache


_official_event_options_cache: dict[str, frozenset[str]] | None = None


def _official_event_options() -> dict[str, frozenset[str]]:
    """{EVENT_ID: option ids} over every page of the official events
    catalog (main + beta). Empty means "don't filter"."""
    global _official_event_options_cache
    if _official_event_options_cache is None:
        out: dict[str, set[str]] = {}

        def _collect() -> None:
            from .data_service import load_events

            for ev in load_events():
                eid = (ev.get("id") or "").upper()
                if not eid:
                    continue
                opts = out.setdefault(eid, set())
                for o in ev.get("options") or []:
                    if o.get("id"):
                        opts.add(str(o["id"]).upper())
                for page in ev.get("pages") or []:
                    for o in page.get("options") or []:
                        if o.get("id"):
                            opts.add(str(o["id"]).upper())

        try:
            from . import data_service

            _collect()
            if out and data_service.get_beta_version():
                token = data_service.current_channel.set("beta")
                try:
                    _collect()
                except Exception:
                    logger.warning("beta events overlay failed", exc_info=True)
                finally:
                    data_service.current_channel.reset(token)
        except Exception:
            logger.warning("could not load the events catalog", exc_info=True)
            out = {}
        _official_event_options_cache = {k: frozenset(v) for k, v in out.items()}
    return _official_event_options_cache


_official_cards_cache: frozenset[str] | None = None


def _official_card_ids() -> frozenset[str]:
    """Uppercase ids of the official cards (main + beta catalogs). A card id
    absent from both is fully modded (a mod's custom card). Empty set means
    "don't filter"."""
    global _official_cards_cache
    if _official_cards_cache is None:
        try:
            from .data_service import load_cards

            _official_cards_cache = _official_ids_with_beta(load_cards)
        except Exception:
            _official_cards_cache = frozenset()
    return _official_cards_cache


def _official_entity_ids(entity_type: str) -> frozenset[str]:
    """The official-catalog id set for a stats entity type (cards/relics/potions).
    An empty set means "don't filter" (unreadable catalog or an unknown type), so
    callers use `if official and eid not in official` to fail open."""
    if entity_type == "cards":
        return _official_card_ids()
    if entity_type == "relics":
        return _official_relic_ids()
    if entity_type == "potions":
        return _official_potion_ids()
    return frozenset()


# Card colors that are never a real card-reward choice: curses and status
# cards are forced into the deck, event/quest cards come from events, and
# tokens are generated mid-combat. A forced grant isn't a revealed
# preference, so these are excluded from Codex Elo / Pick% (where they'd read
# as "offered and always picked" → top of every ranking) and dropped from the
# metrics table entirely.
_NON_REWARD_CARD_COLORS = frozenset({"curse", "status", "event", "quest", "token"})
_excluded_card_ids_cache: frozenset[str] | None = None


def _cards_both_channels() -> list[dict]:
    """Card catalog rows from the MAIN channel plus beta-only additions.

    The property sets below (non-reward colors, tokens, starters, co-op-only,
    upgradeable) must see beta-only cards too: a new beta curse or co-op card
    that misses its set leaks into the metrics as a pickable solo card. Main
    rows win for ids in both channels."""
    from . import data_service
    from .data_service import load_cards

    rows = [c for c in load_cards() if c.get("id")]
    if rows and data_service.get_beta_version():
        seen = {c["id"] for c in rows}
        token = data_service.current_channel.set("beta")
        try:
            rows.extend(c for c in load_cards() if c.get("id") and c["id"] not in seen)
        except Exception:
            logger.warning("beta card catalog overlay failed", exc_info=True)
        finally:
            data_service.current_channel.reset(token)
    return rows


_multiplayer_card_ids_cache: frozenset[str] | None = None


def _multiplayer_card_ids() -> frozenset[str]:
    """Co-op-only card ids (multiplayer_only in the catalog). Solo bracket
    views drop these rows: the card can't legitimately be in a solo deck, so
    any solo run carrying one is console-tampered data."""
    global _multiplayer_card_ids_cache
    if _multiplayer_card_ids_cache is None:
        try:
            _multiplayer_card_ids_cache = frozenset(
                c["id"] for c in _cards_both_channels() if c.get("multiplayer_only")
            )
        except Exception:
            logger.warning("multiplayer card ids load failed", exc_info=True)
            _multiplayer_card_ids_cache = frozenset()
    return _multiplayer_card_ids_cache


def _excluded_card_ids() -> frozenset[str]:
    """Card ids (bare, e.g. "DOUBT") excluded from card metrics. Loaded once
    from the game card data by color; empty if the data can't be read."""
    global _excluded_card_ids_cache
    if _excluded_card_ids_cache is None:
        try:
            _excluded_card_ids_cache = frozenset(
                c["id"]
                for c in _cards_both_channels()
                if (c.get("color") or "").lower() in _NON_REWARD_CARD_COLORS
            )
        except Exception:
            logger.warning(
                "could not load card colors for metrics exclusion", exc_info=True
            )
            _excluded_card_ids_cache = frozenset()
    return _excluded_card_ids_cache


_token_card_ids_cache: frozenset[str] | None = None


def _token_card_ids() -> frozenset[str]:
    """Token card ids (color "token": Shiv, Soul, Giant Rock, the Minion cards,
    ...). Tokens are generated mid-combat and can't be obtained in the official
    game, so any per-entity stats for them come only from modded runs and are
    meaningless. Empty if the card data can't be read."""
    global _token_card_ids_cache
    if _token_card_ids_cache is None:
        try:
            _token_card_ids_cache = frozenset(
                c["id"]
                for c in _cards_both_channels()
                if (c.get("color") or "").lower() == "token"
            )
        except Exception:
            logger.warning(
                "could not load card colors for token exclusion", exc_info=True
            )
            _token_card_ids_cache = frozenset()
    return _token_card_ids_cache


_starter_card_ids_cache: frozenset[str] | None = None


def _starter_card_ids() -> frozenset[str]:
    """Starter card ids (rarity "Basic": STRIKE_*, DEFEND_*, BASH, ...).

    These carry real character colors so _excluded_card_ids misses them, but
    they're never reward-pickable, sit in nearly every deck, and crater on
    exposure-time bias. Dropped from the Codex Score tier surfaces so a
    misleading "rating" isn't implied for them. Empty if data can't be read."""
    global _starter_card_ids_cache
    if _starter_card_ids_cache is None:
        try:
            _starter_card_ids_cache = frozenset(
                c["id"]
                for c in _cards_both_channels()
                if (c.get("rarity_key") or c.get("rarity") or "").lower() == "basic"
            )
        except Exception:
            logger.warning(
                "could not load card rarities for score exclusion", exc_info=True
            )
            _starter_card_ids_cache = frozenset()
    return _starter_card_ids_cache


_ancient_card_ids_cache: frozenset[str] | None = None


def _ancient_card_ids() -> frozenset[str]:
    """Ancient-rarity card ids. The act's Ancient offers them (recorded in
    `ancient_choice`, never in a card-reward screen), so reward preference
    and tier ratings for them are meaningless. Empty if data can't be read."""
    global _ancient_card_ids_cache
    if _ancient_card_ids_cache is None:
        try:
            _ancient_card_ids_cache = frozenset(
                c["id"]
                for c in _cards_both_channels()
                if (c.get("rarity_key") or c.get("rarity") or "").lower() == "ancient"
            )
        except Exception:
            logger.warning(
                "could not load card rarities for ancient exclusion", exc_info=True
            )
            _ancient_card_ids_cache = frozenset()
    return _ancient_card_ids_cache


def _non_reward_card_ids() -> frozenset[str]:
    """Every card that cannot come from a card-reward screen: non-reward colors,
    starters, tokens and Ancient-rarity cards. The one set behind the metrics
    table, the tier list and the lake's choice rows."""
    return (
        _excluded_card_ids()
        | _starter_card_ids()
        | _token_card_ids()
        | _ancient_card_ids()
    )


_starter_relic_ids_cache: frozenset[str] | None = None


def _starter_relic_ids() -> frozenset[str]:
    """Starter relics (rarity "Starter") from both catalogs: never offered
    on a choice screen, so never in relic choice rows, relic offers or the
    relic Elo fit. Empty if the catalog can't be read."""
    global _starter_relic_ids_cache
    if _starter_relic_ids_cache is None:
        try:
            from .data_service import load_relics

            def _starters():
                return [
                    r
                    for r in load_relics()
                    if (r.get("rarity_key") or r.get("rarity") or "").lower()
                    == "starter"
                ]

            _starter_relic_ids_cache = _official_ids_with_beta(_starters)
        except Exception:
            logger.warning("could not load relic rarities", exc_info=True)
            _starter_relic_ids_cache = frozenset()
    return _starter_relic_ids_cache


_upgradeable_card_ids_cache: frozenset[str] | None = None


def _upgradeable_card_ids() -> frozenset[str]:
    """Card ids that have an upgrade (a non-null `upgrade` block in the game
    data). Used to keep the Upgrade Elo head-to-heads honest: only cards that
    can actually be smithed belong in the "eligible but not chosen" pool."""
    global _upgradeable_card_ids_cache
    if _upgradeable_card_ids_cache is None:
        try:
            _upgradeable_card_ids_cache = frozenset(
                c["id"] for c in _cards_both_channels() if c.get("upgrade")
            )
        except Exception:
            logger.warning(
                "could not load card upgrades for upgrade-elo", exc_info=True
            )
            _upgradeable_card_ids_cache = frozenset()
    return _upgradeable_card_ids_cache


def _walk_run_entities(blob: dict) -> Iterable[tuple[str, str]]:
    """Emit every (entity_type, entity_id) seen in this run.

    Cards from the deck dedupe per-instance — if a deck has 5 Strikes
    we count 5 picks of Strike, NOT one. That matches user intuition
    ("how often does this card appear in runs"). To switch to "runs
    that contain at least one X" instead, set() the iterable.
    """
    for player in blob.get("players") or []:
        for relic in player.get("relics") or []:
            stripped = _strip_prefix(relic.get("id", ""))
            if stripped:
                yield stripped
        for card in player.get("deck") or []:
            stripped = _strip_prefix(card.get("id", ""))
            if stripped:
                yield stripped
        for potion in player.get("potions") or []:
            stripped = _strip_prefix(potion.get("id", ""))
            if stripped:
                yield stripped


def _walk_deck_upgrade_split(blob: dict) -> tuple[set[str], set[str]]:
    """Per-run card-id sets: those present at base level vs upgraded
    (current_upgrade_level > 0). A card lands in both sets if the deck holds
    a base AND an upgraded copy. Used so the metrics table can show, e.g.,
    Aggression and Aggression+ as separate rows."""
    base_cards: set[str] = set()
    upg_cards: set[str] = set()
    for player in blob.get("players") or []:
        for card in player.get("deck") or []:
            stripped = _strip_prefix(card.get("id", ""))
            if not stripped or stripped[0] != "cards":
                continue
            if (card.get("current_upgrade_level") or 0) > 0:
                upg_cards.add(stripped[1])
            else:
                base_cards.add(stripped[1])
    return base_cards, upg_cards


def _walk_card_reward_screens(blob: dict) -> Iterable[tuple[int, list[str], list[str]]]:
    """Emit one (act_index, picked_ids, skipped_ids) tuple per card-reward
    screen in this run.

    A "screen" is a single `card_choices` list under one floor's
    `player_stats` entry, exactly the set of cards offered together. The
    cards flagged `was_picked` beat the rest in that screen's round-robin.
    `act_index` is the 0-based outer index of `map_point_history` (0 → A1).
    Only CARD entities are emitted; ids are namespace-stripped to match
    the cache keys ("CARD.ADRENALINE" → "ADRENALINE").
    """
    excluded = _non_reward_card_ids()
    for act_index, act_floors in enumerate(blob.get("map_point_history") or []):
        for floor in act_floors or []:
            for ps in floor.get("player_stats") or []:
                choices = ps.get("card_choices") or []
                if not choices:
                    continue
                picked: list[str] = []
                skipped: list[str] = []
                for choice in choices:
                    raw = (choice.get("card") or {}).get("id", "")
                    stripped = _strip_prefix(raw)
                    if not stripped or stripped[0] != "cards":
                        continue
                    cid = stripped[1]
                    # Not reward-pickable: forced grants, starters, tokens, Ancient picks.
                    if cid in excluded:
                        continue
                    if choice.get("was_picked"):
                        picked.append(cid)
                    else:
                        skipped.append(cid)
                if picked or skipped:
                    yield act_index, picked, skipped


# Rest-site action recorded when a player chooses to upgrade (Smith) a card.
_SMITH_REST_CHOICE = "SMITH"


def _walk_rest_upgrade_choices(blob: dict) -> Iterable[tuple[list[str], list[str]]]:
    """Emit (upgraded_ids, eligible_skipped_ids) per rest-site Smith decision.

    At a rest site a player may choose SMITH and upgrade a specific card. The
    card they upgrade is a revealed preference: it "beats" the other cards
    that were in the deck and eligible to upgrade at that point but weren't
    chosen. Those head-to-heads feed a Bradley-Terry "Upgrade Elo" for the
    upgraded variants, the upgrade-decision analogue of card-reward Codex Elo
    (which only ever covers base cards, since rewards never offer upgrades).

    The eligible pool is reconstructed from the final deck via
    `floor_added_to_deck` (cards present by this floor), minus cards already
    smithed earlier in the run and minus non-upgradeable cards. It's
    approximate, it ignores mid-run removals and non-Smith upgrades, but it's
    a sound preference signal at the card-type level. ids are namespace-
    stripped ("CARD.WISP" -> "WISP") to match the cache keys.
    """
    upgradeable = _upgradeable_card_ids()
    players = blob.get("players") or []
    solo = len(players) == 1
    for player in players:
        pid = player.get("id")
        # (floor_added, card_id) for this player's final deck, upgradeable only.
        deck_cards: list[tuple[int, str]] = []
        for c in player.get("deck") or []:
            stripped = _strip_prefix(c.get("id", ""))
            if not stripped or stripped[0] != "cards":
                continue
            cid = stripped[1]
            # Empty upgradeable set (catalog read failed) -> don't filter, like
            # the other modded scrubs, so a transient failure can't blank the
            # Upgrade Elo. Official upgradeable cards only otherwise.
            if not upgradeable or cid in upgradeable:
                deck_cards.append((c.get("floor_added_to_deck") or 0, cid))
        if not deck_cards:
            continue
        already: set[str] = set()
        gfloor = 0
        for act_floors in blob.get("map_point_history") or []:
            for floor in act_floors or []:
                gfloor += 1
                for ps in floor.get("player_stats") or []:
                    # Match this player's stats; in solo runs accept all rows
                    # so a player_id/id scheme mismatch can't drop the signal.
                    if not solo and ps.get("player_id") != pid:
                        continue
                    if _SMITH_REST_CHOICE not in (ps.get("rest_site_choices") or []):
                        continue
                    winners = []
                    for raw in ps.get("upgraded_cards") or []:
                        stripped = _strip_prefix(raw)
                        # Official upgradeable cards only (empty set = catalog
                        # unavailable -> don't filter, matching the deck side and
                        # the other modded scrubs), so a modded rest-site upgrade
                        # never feeds the Upgrade Elo.
                        if (
                            stripped
                            and stripped[0] == "cards"
                            and (not upgradeable or stripped[1] in upgradeable)
                        ):
                            winners.append(stripped[1])
                    if not winners:
                        continue
                    eligible = {cid for fa, cid in deck_cards if fa <= gfloor}
                    losers = sorted(eligible - set(winners) - already)
                    already.update(winners)
                    if winners and losers:
                        yield winners, losers


def _components(
    nodes: list[str], games: dict[str, dict[str, float]]
) -> list[list[str]]:
    """Connected components of the comparison graph. The prior anchors every
    card to the same reference, but the real contests only tie cards within
    a component, so the scale step below runs per component and adding an
    unrelated group of cards can't move existing ratings."""
    seen: set[str] = set()
    out: list[list[str]] = []
    for start in nodes:
        if start in seen:
            continue
        comp: list[str] = []
        stack = [start]
        seen.add(start)
        while stack:
            n = stack.pop()
            comp.append(n)
            for m in games.get(n, {}):
                if m not in seen:
                    seen.add(m)
                    stack.append(m)
        out.append(comp)
    return out


def _prior_scale(strengths: list[float], prior_games: float) -> float:
    """The common factor c that maximizes the prior term along a
    component's scale direction: the real-contest likelihood is invariant
    to scaling a component, the prior is not, and its optimum along that
    line is where the component's virtual win share averages one half,
    i.e. sum(c*q/(1+c*q)) == len(q)/2. Monotone in c, so bisect in log c.
    """
    if prior_games <= 0 or not strengths:
        return 1.0
    target = len(strengths) / 2.0
    lo, hi = -80.0, 80.0
    for _ in range(200):
        mid = (lo + hi) / 2.0
        c = math.exp(mid)
        total = 0.0
        for q in strengths:
            cq = c * q
            total += cq / (1.0 + cq)
        if total < target:
            lo = mid
        else:
            hi = mid
        if hi - lo < 1e-12:
            break
    return math.exp((lo + hi) / 2.0)


def _compute_codex_elo(
    pair_wins: dict[tuple[str, str], int],
    warm: dict[str, float] | None = None,
    *,
    backend: str = "auto",
) -> tuple[dict[str, float], dict[str, float]]:
    """Bradley-Terry MM solver → Codex Elo per card.

    `pair_wins[(i, j)]` is the number of reward screens where card i was
    taken over card j. We fit latent strengths p_i maximizing the
    Bradley-Terry likelihood via the standard minorization-maximization
    update p_i ← W_i / Σ_j n_ij/(p_i+p_j), where W_i is i's total wins and
    n_ij the total i-vs-j comparisons, plus `_ELO_PRIOR_GAMES` virtual
    contests per card against a fixed reference card of strength 1, split
    evenly (a Beta(m/2+1, m/2+1) prior on each card's win probability
    against the reference). The prior fixes the scale, so strengths are
    NOT renormalized; instead each iteration rescales every connected
    component to the prior's optimum along its scale direction
    (`_prior_scale`), which the plain update only approaches slowly on
    lopsided data. With the prior disabled the old geometric-mean
    normalization applies. Strengths map to a readable Elo via
    ANCHOR + SPREAD·log10(p); the reference card sits at ANCHOR.

    Cards with fewer than `_ELO_MIN_GAMES` total head-to-heads are dropped
    (too thin to rate). `warm` seeds the strengths from a previous fit so
    near-identical data converges in a few iterations instead of hundreds.
    `backend` is "auto" (numpy when installed), "numpy", or "python"; both
    paths compute the same update. A fit that runs out of iterations is
    logged and still returned.
    Returns (elo, strengths); strengths feed the next warm start.
    """
    if backend not in ("auto", "numpy", "python"):
        raise ValueError(f"backend must be auto, numpy, or python, not {backend!r}")
    if not pair_wins:
        return {}, {}
    wins: dict[str, float] = {}
    games: dict[str, dict[str, float]] = {}
    total_games: dict[str, float] = {}
    for (i, j), c in pair_wins.items():
        if c <= 0 or i == j:
            continue
        wins[i] = wins.get(i, 0.0) + c
        wins.setdefault(j, 0.0)
        games.setdefault(i, {}).setdefault(j, 0.0)
        games.setdefault(j, {}).setdefault(i, 0.0)
        games[i][j] += c
        games[j][i] += c
        total_games[i] = total_games.get(i, 0.0) + c
        total_games[j] = total_games.get(j, 0.0) + c
    nodes = list(games.keys())
    if not nodes:
        return {}, {}
    prior = float(_ELO_PRIOR_GAMES)
    prior_wins = prior / 2.0
    # Without the prior the model is scale-invariant and needs a strictly
    # positive win total per card to stay identifiable; the prior already
    # gives every card virtual wins.
    eps = 0.0 if prior > 0 else 1e-3
    components = _components(nodes, games)
    idx = {n: k for k, n in enumerate(nodes)}
    comp_idx = [[idx[n] for n in comp] for comp in components]

    def seed(n: str) -> float:
        v = warm.get(n) if warm else None
        return v if v is not None and math.isfinite(v) and v > 0 else 1.0

    _np = None
    if backend != "python":
        try:
            import numpy as _np
        except ImportError:
            if backend == "numpy":
                raise
            _np = None

    converged = False
    if _np is not None:
        edges = [
            (idx[i], idx[j], c) for (i, j), c in pair_wins.items() if c > 0 and i != j
        ]
        ei = _np.fromiter((e[0] for e in edges), dtype=_np.int64, count=len(edges))
        ej = _np.fromiter((e[1] for e in edges), dtype=_np.int64, count=len(edges))
        en = _np.fromiter(
            (float(e[2]) for e in edges), dtype=_np.float64, count=len(edges)
        )
        p_arr = _np.fromiter(
            (seed(n) for n in nodes), dtype=_np.float64, count=len(nodes)
        )
        w_arr = _np.fromiter(
            (wins.get(n, 0.0) + eps + prior_wins for n in nodes),
            dtype=_np.float64,
            count=len(nodes),
        )
        for _ in range(_ELO_MAX_ITERS):
            contrib = en / (p_arr[ei] + p_arr[ej])
            denom = (
                prior / (p_arr + 1.0)
                if prior > 0
                else _np.zeros(len(nodes), dtype=_np.float64)
            )
            _np.add.at(denom, ei, contrib)
            _np.add.at(denom, ej, contrib)
            new_p = _np.where(denom > 0, w_arr / denom, p_arr)
            if prior > 0:
                for members in comp_idx:
                    new_p[members] *= _prior_scale(new_p[members].tolist(), prior)
            else:
                gmean = float(_np.exp(_np.mean(_np.log(_np.maximum(new_p, 1e-300)))))
                if gmean > 0:
                    new_p = new_p / gmean
            delta = float(_np.max(_np.abs(_np.log(new_p) - _np.log(p_arr))))
            p_arr = new_p
            if delta < _ELO_TOL:
                converged = True
                break
        strengths = {n: float(p_arr[k]) for n, k in idx.items()}
    else:
        p = {n: seed(n) for n in nodes}
        w = {n: wins.get(n, 0.0) + eps + prior_wins for n in nodes}
        for _ in range(_ELO_MAX_ITERS):
            new_p: dict[str, float] = {}
            for i in nodes:
                pi = p[i]
                denom = prior / (pi + 1.0)
                for j, n_ij in games[i].items():
                    denom += n_ij / (pi + p[j])
                new_p[i] = w[i] / denom if denom > 0 else pi
            if prior > 0:
                for comp in components:
                    c = _prior_scale([new_p[n] for n in comp], prior)
                    for n in comp:
                        new_p[n] *= c
            else:
                log_sum = sum(math.log(v) for v in new_p.values() if v > 0)
                gmean = math.exp(log_sum / len(new_p))
                if gmean > 0:
                    for n in new_p:
                        new_p[n] /= gmean
            delta = max(abs(math.log(new_p[n]) - math.log(p[n])) for n in nodes)
            p = new_p
            if delta < _ELO_TOL:
                converged = True
                break
        strengths = p

    if not converged:
        logger.warning(
            "codex elo fit hit %d iterations without converging (%d cards)",
            _ELO_MAX_ITERS,
            len(nodes),
        )
    out: dict[str, float] = {}
    for n in nodes:
        strength = strengths[n]
        if (
            total_games.get(n, 0.0) < _ELO_MIN_GAMES
            or strength <= 0
            or not math.isfinite(strength)
        ):
            continue
        out[n] = round(_ELO_ANCHOR + _ELO_SPREAD * math.log10(strength), 1)
    return out, strengths


def _score_to_tier(score: int | None) -> str | None:
    """Map a 0-100 Codex Score to its S/A/B/C/D/F letter tier."""
    if score is None:
        return None
    for floor_, tier in _TIER_BANDS:
        if score >= floor_:
            return tier
    return "F"


def _empty_pick_entry() -> dict[str, Any]:
    return {
        "offered": 0,
        "picked": 0,
        "off_act": [0] * _ACT_BUCKETS,
        "pick_act": [0] * _ACT_BUCKETS,
    }


def _accumulate_screen(
    pick_counts: dict[str, dict[str, Any]],
    pair_wins: dict[tuple[str, str], int],
    act_index: int,
    picked_ids: list[str],
    skipped_ids: list[str],
) -> None:
    """Fold one card-reward screen into a (pick_counts, pair_wins) pair.

    Shared by the all-runs pass and each bracket pass so the offer/pick and
    head-to-head bookkeeping stays identical across brackets.
    """
    bucket = min(act_index, _ACT_BUCKETS - 1)
    for cid in picked_ids:
        pc = pick_counts.setdefault(cid, _empty_pick_entry())
        pc["offered"] += 1
        pc["picked"] += 1
        pc["off_act"][bucket] += 1
        pc["pick_act"][bucket] += 1
    for cid in skipped_ids:
        pc = pick_counts.setdefault(cid, _empty_pick_entry())
        pc["offered"] += 1
        pc["off_act"][bucket] += 1
    for winner in picked_ids:
        for loser in skipped_ids:
            if winner == loser:
                continue
            key = (winner, loser)
            pair_wins[key] = pair_wins.get(key, 0) + 1


def _new_bracket_acc() -> dict[str, Any]:
    """Lightweight per-bracket accumulator (the metrics table doesn't need
    by_character / last-submission, so brackets carry only what it reads)."""
    return {
        "cache": {},  # (etype, eid) -> {picks, wins}
        "pick_counts": {},  # cid -> pick entry
        "pair_wins": {},  # (i, j) -> count
        "totals": {"total_runs": 0, "total_wins": 0},
    }


def _finalize_bracket(
    acc: dict[str, Any],
    elo_state: dict | None = None,
    refit: bool = True,
) -> tuple[dict, dict]:
    """Turn a bracket accumulator into (entities, type_baselines).

    entities[(etype, eid)] = {picks, wins, offered, picked, off_act,
    pick_act, elo}. Mirrors the all-runs finalize so a bracket row reads
    the same as an all-runs row. `elo_state` carries the previous fit's
    strengths (warm start) and elo values; refit=False reuses the previous
    elo outright while still refreshing every counter.
    """
    cache = acc["cache"]
    if refit or elo_state is None or "elo" not in elo_state:
        elo, strengths = _compute_codex_elo(
            acc["pair_wins"], warm=(elo_state or {}).get("strengths")
        )
        if elo_state is not None:
            elo_state["elo"] = elo
            elo_state["strengths"] = strengths
    else:
        elo = elo_state["elo"]
    for cid, pc in acc["pick_counts"].items():
        key = ("cards", cid)
        agg = cache.setdefault(key, {"picks": 0, "wins": 0})
        agg["offered"] = pc["offered"]
        agg["picked"] = pc["picked"]
        agg["off_act"] = pc["off_act"]
        agg["pick_act"] = pc["pick_act"]
        agg["elo"] = elo.get(cid)
    # Per-type pick-weighted baseline within this bracket.
    type_totals: dict[str, dict[str, int]] = {}
    for (etype, _), agg in cache.items():
        tt = type_totals.setdefault(etype, {"wins": 0, "picks": 0})
        tt["wins"] += agg["wins"]
        tt["picks"] += agg["picks"]
    baselines = {
        etype: (tt["wins"] / tt["picks"]) if tt["picks"] else 0.5
        for etype, tt in type_totals.items()
    }
    return cache, baselines


def _accumulate(rows, official_chars, wr_map, recent_versions=(), preloaded_blobs=None):
    """Accumulate a chunk of run rows into the raw (pre-finalize) accumulators.

    Pure over its inputs (no module-global mutation) so N chunks can run in
    parallel and have their raw accumulators merged. `preloaded_blobs` skips
    the store round-trip when the caller already holds the run JSON (the
    live-overlay single-run path).
    """
    new_cache: dict[tuple[str, str], dict[str, Any]] = {}
    new_totals = {"total_runs": 0, "total_wins": 0}

    # Card-reward pick stats (offered/picked, overall + per act) and the
    # pairwise preference matrix that feeds Codex Elo. Keyed by stripped
    # card id; cards only (rewards never offer relics/potions this way).
    pick_counts: dict[str, dict[str, Any]] = {}
    pair_wins: dict[tuple[str, str], int] = {}
    # Rest-site Smith decisions → Upgrade Elo for upgraded card variants.
    # All-runs only; the metrics table doesn't split base/upg per bracket.
    upgrade_pair_wins: dict[tuple[str, str], int] = {}
    # Community / fun stats, folded in from the same blob read (no 2nd walk).
    from . import charts_stats, community_stats, encounter_stats

    community_acc = community_stats.new_accumulator(recent_versions)
    charts_acc = charts_stats.new_accumulator(recent_versions)
    # Seed one encounter bucket per recent version so per-version runs have a
    # bucket to fold into (accumulate() only fills buckets that already exist).
    encounter_acc = encounter_stats.new_accumulator(recent_versions)
    _recent_versions_set = set(recent_versions)
    # Parallel lightweight accumulators, one per non-"all" bracket. Seeded
    # with every key the walk can emit: the static keys, one per release
    # version, and every static-key x version composite. The walk indexes
    # these directly (no setdefault), so a missing seed is a hard KeyError
    # mid-walk - which is exactly how the un-seeded version keys killed
    # every v18-v20 rebuild the first time one actually ran to this point.
    bracket_accs: dict[str, dict[str, Any]] = {
        k: _new_bracket_acc() for k in _BRACKET_KEYS
    }
    for _v in recent_versions:
        bracket_accs[_v] = _new_bracket_acc()
        for _b in _BRACKET_KEYS:
            bracket_accs[f"{_b}:{_v}"] = _new_bracket_acc()

    if preloaded_blobs is not None:
        blobs = _PreloadedBlobs(preloaded_blobs)
    else:
        blobs = _BlobProvider([r["run_hash"] for r in rows])

    for row in rows:
        # Official runs only: the game's ascensions are A0-A10. A11+ are modded
        # and a negative/placeholder like A-1 is bad data; both must be skipped
        # from entity scores and the community stats accumulated in this walk.
        _asc = row.get("ascension") or 0
        if _asc < 0 or _asc > 10:
            continue
        # A run played as a non-official character is a modded run too, so the
        # per-entity "Picks by character" table only shows the real cast.
        character = _strip_character_prefix(row["character"])
        if official_chars and character.upper() not in official_chars:
            continue
        new_totals["total_runs"] += 1
        if row["win"]:
            new_totals["total_wins"] += 1
        run_hash = row["run_hash"]
        is_win = bool(row["win"])
        extra_brackets = _run_extra_brackets(
            row.get("player_count") or 1,
            row.get("ascension") or 0,
            row.get("game_mode") or "standard",
        )
        # Skill brackets: append the A10-gated win-rate brackets the submitter
        # qualifies for, so they flow through every downstream consumer of
        # extra_brackets (totals, deck membership, card-reward picks) unchanged.
        uname = (row.get("username") or "").lower()
        if uname:
            extra_brackets = extra_brackets + _winrate_brackets(_asc, wr_map.get(uname))
        # Player-count x skill composites (solo:wr50, ...) so the metrics page can
        # slice by both at once. Cheap: the run already matched both sides. Only
        # the entity cache reads these; the blob-bracket lists below filter to
        # their own keys and skip composites.
        _pc = [b for b in extra_brackets if b in _PLAYER_BRACKETS]
        _sk = [b for b in extra_brackets if b in _SKILL_BRACKETS]
        if _pc and _sk:
            extra_brackets = extra_brackets + [f"{p}:{c}" for p in _pc for c in _sk]
        # Version brackets: a run's build_id becomes one more bracket key AND
        # composes with every bracket key the run already matched (player,
        # skill, mode, player:skill), so any filter combo the UI can express
        # has a materialized slice (solo:a10:v0.107.1). This doubles the
        # per-run key count, which is what the sharded persistence and the
        # ~2x walk cost in the PR notes account for.
        _bid = (row.get("build_id") or "").strip()
        _has_ver = _bid in _recent_versions_set
        if _has_ver:
            extra_brackets = (
                extra_brackets + [f"{b}:{_bid}" for b in extra_brackets] + [_bid]
            )
        for ck in extra_brackets:
            ct = bracket_accs[ck]["totals"]
            ct["total_runs"] += 1
            if is_win:
                ct["total_wins"] += 1
        submitted = row["submitted_at"]
        # Mongo returns datetimes; SQLite returns ISO strings. Normalise
        # to ISO string so the max() comparison below sorts correctly.
        if submitted is not None and hasattr(submitted, "isoformat"):
            submitted = submitted.isoformat()

        blob = blobs.get(run_hash)
        if blob is None:
            continue

        # The content brackets this run feeds, shared by the community, charts,
        # and encounter blobs so all three re-slice by skill: "all" plus the
        # A10-gated win-rate brackets it already matched above.
        blob_brackets = ["all"] + [
            c for c in extra_brackets if c in ("a10", "wr30", "wr50", "wr75")
        ]
        # Community + encounter blobs additionally slice by exact player count
        # (solo/2p/3p/4p) so those pages can filter by co-op size. Charts blobs
        # stay lean (content brackets only) — the charts player filter runs on
        # the metadata frame, not the blob, so bloating it here would be wasted.
        mp_blob_brackets = blob_brackets + [
            c for c in extra_brackets if c in ("solo", "2p", "3p", "4p")
        ]
        community_blob_brackets = _community_blob_brackets(
            mp_blob_brackets, extra_brackets
        )
        # Version slices: one accumulator per game version, plus the version
        # composed onto every other blob bracket ("all:version" collapses to
        # the bare version key), so /community-stats combines version with
        # players and skill like the entity cache does.
        if _has_ver:
            community_blob_brackets = (
                community_blob_brackets
                + [f"{b}:{_bid}" for b in community_blob_brackets if b != "all"]
                + [_bid]
            )

        # Community / fun stats, accumulated from the same blob. Guarded so
        # one malformed blob can't abort the whole snapshot rebuild.
        try:
            community_stats.accumulate(
                community_acc,
                blob,
                brackets=community_blob_brackets,
                run_hash=run_hash,
                is_win=is_win,
                character=character,
                ascension=row.get("ascension") or 0,
            )
        except Exception:
            logger.warning(
                "community-stats accumulate failed for %s", run_hash, exc_info=True
            )

        # Chart cells for /api/charts, same guard. The blob charts combine
        # their skill brackets with versions the same way the entity cache
        # does, so the charts version filter isn't frame-charts-only.
        charts_blob_brackets = blob_brackets
        if _has_ver:
            charts_blob_brackets = (
                blob_brackets
                + [f"{b}:{_bid}" for b in blob_brackets if b != "all"]
                + [_bid]
            )
        try:
            # Chart time buckets key on when the run was PLAYED; `submitted`
            # stays the incremental cursor anchor below and must not change.
            played = row.get("played_at") or row["submitted_at"]
            if played is not None and hasattr(played, "isoformat"):
                played = played.isoformat()
            charts_stats.accumulate(
                charts_acc,
                blob,
                brackets=charts_blob_brackets,
                is_win=is_win,
                character=character,
                player_count=row.get("player_count") or 1,
                played=played,
            )
        except Exception:
            logger.warning(
                "charts-stats accumulate failed for %s", run_hash, exc_info=True
            )

        # Per-encounter combat stats for /api/runs/encounter-stats, folded
        # into the same blob read so the endpoint serves a precomputed
        # snapshot instead of a per-request triple-$unwind over every run.
        # Also fold this run into its game-version bucket ("ver:<build_id>",
        # the legacy bare-version key the endpoint still reads) AND into the
        # version composed with every content/player bracket, so the
        # encounters page can combine bracket + version instead of the
        # version overriding the bracket.
        enc_brackets = mp_blob_brackets
        if _has_ver:
            enc_brackets = (
                mp_blob_brackets
                + [f"{b}:{_bid}" for b in mp_blob_brackets if b != "all"]
                + [f"ver:{_bid}"]
            )
        try:
            encounter_stats.accumulate(
                encounter_acc,
                blob,
                brackets=enc_brackets,
                character=character,
                is_win=is_win,
                player_count=row.get("player_count") or 1,
                killed_by=row.get("killed_by"),
                is_abandoned=bool(row.get("was_abandoned")),
            )
        except Exception:
            logger.warning(
                "encounter-stats accumulate failed for %s", run_hash, exc_info=True
            )

        # Dedupe per-run: a deck with 5 Strikes still only counts ONE
        # pick of "this run had Strike". We count run-level membership
        # so the win-rate metric is "win rate when X is in your deck"
        # rather than skewed by deck composition.
        seen: set[tuple[str, str]] = set()
        for entity in _walk_run_entities(blob):
            seen.add(entity)

        for entity in seen:
            agg = new_cache.setdefault(
                entity,
                {
                    "picks": 0,
                    "wins": 0,
                    "by_character": {},
                    "last_submitted_at": None,
                    "last_run_hash": None,
                },
            )
            agg["picks"] += 1
            if is_win:
                agg["wins"] += 1
            char_agg = agg["by_character"].setdefault(
                character, {"picks": 0, "wins": 0}
            )
            char_agg["picks"] += 1
            if is_win:
                char_agg["wins"] += 1
            # ISO-string timestamps sort lexicographically with the
            # right semantics, so a max() comparison "just works".
            if not agg["last_submitted_at"] or (
                submitted and submitted > agg["last_submitted_at"]
            ):
                agg["last_submitted_at"] = submitted
                agg["last_run_hash"] = run_hash

            # Deck membership for each matched bracket (lighter: picks/wins),
            # plus a per-character split on every bracket (v17) so the metrics
            # table and detail pages can combine character with player count,
            # skill tier, mode, and the player x skill composites.
            for ck in extra_brackets:
                cagg = bracket_accs[ck]["cache"].setdefault(
                    entity, {"picks": 0, "wins": 0}
                )
                cagg["picks"] += 1
                if is_win:
                    cagg["wins"] += 1
                cch = cagg.setdefault("by_character", {}).setdefault(
                    character, {"picks": 0, "wins": 0}
                )
                cch["picks"] += 1
                if is_win:
                    cch["wins"] += 1

        # Base vs upgraded deck membership, so the metrics table can split
        # each card into its base and "+" rows. The merged picks/wins above
        # stays the source for the Codex Score / tier list (unchanged).
        base_cards, upg_cards = _walk_deck_upgrade_split(blob)
        for cid in base_cards:
            agg = new_cache.get(("cards", cid))
            if agg is None:
                continue
            sub = agg.setdefault("base", {"picks": 0, "wins": 0})
            sub["picks"] += 1
            if is_win:
                sub["wins"] += 1
        for cid in upg_cards:
            agg = new_cache.get(("cards", cid))
            if agg is None:
                continue
            sub = agg.setdefault("upg", {"picks": 0, "wins": 0})
            sub["picks"] += 1
            if is_win:
                sub["wins"] += 1

        # Rest-site Smith decisions: the upgraded card beats the other
        # eligible-but-unupgraded cards in the deck. Feeds the Upgrade Elo.
        # Guarded like the community walk: a weird blob skips, never aborts.
        try:
            for winners, losers in _walk_rest_upgrade_choices(blob):
                for winner in winners:
                    for loser in losers:
                        if winner == loser:
                            continue
                        key = (winner, loser)
                        upgrade_pair_wins[key] = upgrade_pair_wins.get(key, 0) + 1
        except Exception:
            logger.warning("smith-choice walk failed for %s", run_hash, exc_info=True)

        # Relic acquisition act: bucket each relic pickup into A1/A2/A3+ by
        # comparing its global pickup floor (floor_added_to_deck) against this
        # run's act lengths from map_point_history. Powers the act filter on
        # the relic tier list. Acts past the third fold into the last bucket.
        try:
            act_floors_list = blob.get("map_point_history") or []
            # A run carrying a modded relic id is a modded-content run: mods can
            # grant relics on any floor, so its floor_added_to_deck is unreliable
            # (that is how act-2/3 ancients like Meat Cleaver leaked into act 1).
            # Skip its act attribution entirely so each act keeps only its real
            # relics. Fail-open: an empty catalog means "don't filter".
            official_relics = _official_relic_ids()
            is_modded_run = bool(official_relics) and any(
                (s := _strip_prefix(rel.get("id", "")))
                and s[0] == "relics"
                and s[1] not in official_relics
                for player in (blob.get("players") or [])
                for rel in (player.get("relics") or [])
            )
            if act_floors_list and not is_modded_run:
                bounds: list[int] = []
                running = 0
                for act_floors in act_floors_list:
                    running += len(act_floors or [])
                    bounds.append(running)
                seen_relic_acts: set[tuple[str, int]] = set()
                for player in blob.get("players") or []:
                    for rel in player.get("relics") or []:
                        fl = rel.get("floor_added_to_deck")
                        stripped = _strip_prefix(rel.get("id", ""))
                        if (
                            not stripped
                            or stripped[0] != "relics"
                            or not isinstance(fl, (int, float))
                            or fl < 1
                        ):
                            continue
                        bucket = _ACT_BUCKETS - 1
                        for i, bound in enumerate(bounds):
                            if fl <= bound:
                                bucket = min(i, _ACT_BUCKETS - 1)
                                break
                        seen_relic_acts.add((stripped[1], bucket))
                for rid, bucket in seen_relic_acts:
                    agg = new_cache.get(("relics", rid))
                    if agg is None:
                        continue
                    arr_p = agg.setdefault("act_picks", [0] * _ACT_BUCKETS)
                    arr_w = agg.setdefault("act_wins", [0] * _ACT_BUCKETS)
                    arr_p[bucket] += 1
                    if is_win:
                        arr_w[bucket] += 1
        except Exception:
            logger.warning("relic act walk failed for %s", run_hash, exc_info=True)

        # Card-reward decisions: count offers/picks per act and record the
        # picked-beats-skipped head-to-heads for the Bradley-Terry fit, for
        # the all-runs pass AND every bracket this run belongs to.
        for act_index, picked_ids, skipped_ids in _walk_card_reward_screens(blob):
            _accumulate_screen(
                pick_counts, pair_wins, act_index, picked_ids, skipped_ids
            )
            for ck in extra_brackets:
                # Every bracket, composites included, accumulates the reward
                # pairwise so it gets its own Codex Elo + Pick%. This is the
                # heaviest part of the walk (why v13 skipped composites); it's
                # feasible again on the parallel rebuild.
                _accumulate_screen(
                    bracket_accs[ck]["pick_counts"],
                    bracket_accs[ck]["pair_wins"],
                    act_index,
                    picked_ids,
                    skipped_ids,
                )

    return {
        "new_cache": new_cache,
        "new_totals": new_totals,
        "pick_counts": pick_counts,
        "pair_wins": pair_wins,
        "upgrade_pair_wins": upgrade_pair_wins,
        "bracket_accs": bracket_accs,
        "community_acc": community_acc,
        "charts_acc": charts_acc,
        "encounter_acc": encounter_acc,
    }


def _finalize(
    new_cache,
    new_totals,
    pick_counts,
    pair_wins,
    upgrade_pair_wins,
    bracket_accs,
    community_acc,
    charts_acc,
    encounter_acc,
    *,
    changed_brackets=None,
    changed_blobs=None,
    bracket_baselines_memo=None,
    blob_final_memo=None,
    elo_memo=None,
    elo_refit=None,
) -> tuple[dict, dict, dict, dict]:
    """Fold the merged raw accumulators into the finalized snapshot payload.

    With `changed_brackets`/`changed_blobs`, only touched slices are
    re-finalized; untouched ones come from the memos, which the caller owns
    and which persist across ticks (and through the checkpoint).
    """
    from . import charts_stats, community_stats, encounter_stats

    # Fold the card-reward pick stats + fitted Codex Elo into the cache.
    # Cards that were offered but never decked still get an entry (picks=0
    # → no Win%/Score, but a valid Pick%/Elo). Starter cards that are
    # never offered keep no pick stats (correct, they have no reward Elo).
    ememo = elo_memo if elo_memo is not None else {}
    _gstate = ememo.setdefault("__global__", {})
    elo, _gs = _compute_codex_elo(pair_wins, warm=_gstate.get("strengths"))
    _gstate["strengths"] = _gs
    for cid, pc in pick_counts.items():
        key = ("cards", cid)
        agg = new_cache.setdefault(
            key,
            {
                "picks": 0,
                "wins": 0,
                "by_character": {},
                "last_submitted_at": None,
                "last_run_hash": None,
            },
        )
        agg["offered"] = pc["offered"]
        agg["picked"] = pc["picked"]
        agg["off_act"] = pc["off_act"]
        agg["pick_act"] = pc["pick_act"]
        agg["elo"] = elo.get(cid)

    # Upgrade Elo: fit the same Bradley-Terry solver over the Smith
    # head-to-heads and hang it on each card's "upg" sub-aggregate, so the
    # metrics table's "+" row carries its own preference rating instead of
    # echoing the base card's reward Elo. Only cards that actually appear
    # upgraded in a deck have an "upg" block to attach it to.
    _ustate = ememo.setdefault("__upgrade__", {})
    upgrade_elo, _us = _compute_codex_elo(
        upgrade_pair_wins, warm=_ustate.get("strengths")
    )
    _ustate["strengths"] = _us
    for (etype, cid), agg in new_cache.items():
        if etype != "cards":
            continue
        upg = agg.get("upg")
        if upg is not None:
            upg["elo"] = upgrade_elo.get(cid)

    # Per-type baselines: pick-weighted average win rate across all
    # entities of each type. Computed once per rebuild so scoring reads
    # are O(1).
    type_totals: dict[str, dict[str, int]] = {}
    for (etype, _), agg in new_cache.items():
        tt = type_totals.setdefault(etype, {"wins": 0, "picks": 0})
        tt["wins"] += agg["wins"]
        tt["picks"] += agg["picks"]
    new_type_baselines = {
        etype: (tt["wins"] / tt["picks"]) if tt["picks"] else 0.5
        for etype, tt in type_totals.items()
    }

    # Finalize each bracket and embed it nested under the entity it belongs
    # to. An entity only carries a bracket key if it has data in that bracket.
    bracket_baselines: dict[str, dict[str, float]] = {}
    bracket_totals: dict[str, dict[str, int]] = {}
    memo = bracket_baselines_memo if bracket_baselines_memo is not None else {}
    for ck, acc in bracket_accs.items():
        bracket_totals[ck] = acc["totals"]
        # Untouched brackets already have their blocks embedded in new_cache
        # from the previous finalize; skipping them is what makes an
        # incremental tick proportional to the new runs, not the grammar.
        if changed_brackets is not None and ck not in changed_brackets and ck in memo:
            bracket_baselines[ck] = memo[ck]
            continue
        _estate = ememo.setdefault(ck, {})
        _refit = elo_refit is None or ck in elo_refit or "elo" not in _estate
        bracket_cache, baselines = _finalize_bracket(acc, _estate, _refit)
        memo[ck] = baselines
        bracket_baselines[ck] = baselines
        for entity, cagg in bracket_cache.items():
            host = new_cache.get(entity)
            if host is None:
                # Card seen only in this bracket's reward screens (never in
                # an all-runs deck/choice). Rare, but keep it addressable.
                host = new_cache.setdefault(
                    entity,
                    {
                        "picks": 0,
                        "wins": 0,
                        "by_character": {},
                        "last_submitted_at": None,
                        "last_run_hash": None,
                    },
                )
            host.setdefault("brackets", {})[ck] = {
                "picks": cagg.get("picks", 0),
                "wins": cagg.get("wins", 0),
                "offered": cagg.get("offered", 0),
                "picked": cagg.get("picked", 0),
                "off_act": cagg.get("off_act", [0] * _ACT_BUCKETS),
                "pick_act": cagg.get("pick_act", [0] * _ACT_BUCKETS),
                "elo": cagg.get("elo"),
                # Per-character split for the char-brackets (empty otherwise).
                "by_character": cagg.get("by_character", {}),
            }
    bmemo = blob_final_memo if blob_final_memo is not None else {}

    def _blob_final(mod, acc, blob_id):
        touched = None if changed_blobs is None else changed_blobs.get(blob_id)
        prev = bmemo.get(blob_id)
        if touched is None or prev is None:
            out = mod.finalize(acc)
        else:
            fresh = mod.finalize({k: acc[k] for k in touched if k in acc})
            out = {**prev, **fresh}
        bmemo[blob_id] = out
        return out

    bracket_meta = {
        "baselines": bracket_baselines,
        "totals": bracket_totals,
        "community": _blob_final(community_stats, community_acc, "community"),
        "charts": _blob_final(charts_stats, charts_acc, "charts"),
        "encounters": _blob_final(encounter_stats, encounter_acc, "encounters"),
    }
    return new_cache, new_totals, new_type_baselines, bracket_meta


# ── Parallel rebuild (map-reduce over run chunks) ────────────────────────────
# The walk is CPU-bound in the pure-Python accumulation, so it parallelizes
# across cores: split the rows into chunks, accumulate each in its own process
# (reusing _accumulate verbatim), merge the raw accumulators, finalize once.
# Every accumulator is a plain sum (or min/max for the three records), so the
# merge is lossless. OFF by default; ENTITY_STATS_REBUILD_WORKERS=N (N>1) enables
# it, with an automatic fall back to serial on any error.
_PARALLEL_MIN_RUNS = 5000


def _rebuild_workers() -> int:
    try:
        n = int(os.environ.get("ENTITY_STATS_REBUILD_WORKERS", "1"))
    except ValueError:
        n = 1
    return max(1, min(n, os.cpu_count() or 1))


def _merge_cache_entry(dst: dict, src: dict) -> None:
    """Merge one entity aggregate `src` into `dst` (pre-finalize shape: picks/
    wins plus optional by_character / base / upg / act_picks / act_wins /
    last-submission)."""
    dst["picks"] += src["picks"]
    dst["wins"] += src["wins"]
    sbc = src.get("by_character")
    if sbc:
        dbc = dst.setdefault("by_character", {})
        for ch, cs in sbc.items():
            dc = dbc.setdefault(ch, {"picks": 0, "wins": 0})
            dc["picks"] += cs["picks"]
            dc["wins"] += cs["wins"]
    for k in ("base", "upg"):
        sk = src.get(k)
        if sk:
            dk = dst.setdefault(k, {"picks": 0, "wins": 0})
            dk["picks"] += sk["picks"]
            dk["wins"] += sk["wins"]
    # Per-act relic pickup arrays (relics only): element-wise add.
    for k in ("act_picks", "act_wins"):
        sk = src.get(k)
        if sk:
            dk = dst.get(k)
            if dk is None:
                dst[k] = list(sk)
            else:
                for i, x in enumerate(sk):
                    dk[i] += x
    # last submission: keep the later; the earlier chunk (already in dst) wins a
    # tie, matching the serial walk's first-seen-on-tie (chunks merge in order).
    sla = src.get("last_submitted_at")
    if sla and (not dst.get("last_submitted_at") or sla > dst["last_submitted_at"]):
        dst["last_submitted_at"] = sla
        dst["last_run_hash"] = src.get("last_run_hash")


def _merge_pick_counts(dst: dict, src: dict) -> None:
    for cid, pc in src.items():
        dp = dst.get(cid)
        if dp is None:
            dst[cid] = pc
            continue
        dp["offered"] += pc["offered"]
        dp["picked"] += pc["picked"]
        for i, x in enumerate(pc["off_act"]):
            dp["off_act"][i] += x
        for i, x in enumerate(pc["pick_act"]):
            dp["pick_act"][i] += x


def _merge_counter(dst: dict, src: dict) -> None:
    for k, v in src.items():
        dst[k] = dst.get(k, 0) + v


def _merge_raw(dst: dict, src: dict) -> None:
    """Merge one chunk's raw accumulators `src` into `dst` in place."""
    from . import charts_stats, community_stats, encounter_stats

    for ent, se in src["new_cache"].items():
        de = dst["new_cache"].get(ent)
        if de is None:
            dst["new_cache"][ent] = se
        else:
            _merge_cache_entry(de, se)
    dst["new_totals"]["total_runs"] += src["new_totals"]["total_runs"]
    dst["new_totals"]["total_wins"] += src["new_totals"]["total_wins"]
    _merge_pick_counts(dst["pick_counts"], src["pick_counts"])
    _merge_counter(dst["pair_wins"], src["pair_wins"])
    _merge_counter(dst["upgrade_pair_wins"], src["upgrade_pair_wins"])
    for ck, sacc in src["bracket_accs"].items():
        dacc = dst["bracket_accs"][ck]
        for ent, se in sacc["cache"].items():
            de = dacc["cache"].get(ent)
            if de is None:
                dacc["cache"][ent] = se
            else:
                _merge_cache_entry(de, se)
        _merge_pick_counts(dacc["pick_counts"], sacc["pick_counts"])
        _merge_counter(dacc["pair_wins"], sacc["pair_wins"])
        dacc["totals"]["total_runs"] += sacc["totals"]["total_runs"]
        dacc["totals"]["total_wins"] += sacc["totals"]["total_wins"]
    community_stats.merge(dst["community_acc"], src["community_acc"])
    charts_stats.merge(dst["charts_acc"], src["charts_acc"])
    encounter_stats.merge(dst["encounter_acc"], src["encounter_acc"])


def _accumulate_worker(args):
    """Top-level (picklable) entry point for a parallel chunk."""
    rows, official_chars, wr_map, recent_versions = args
    return _accumulate(rows, official_chars, wr_map, recent_versions)


def _accumulate_parallel(rows, official_chars, wr_map, recent_versions, workers):
    """Map-reduce _accumulate across processes. Contiguous chunks keep record
    tie-breaks aligned with the serial order."""
    import concurrent.futures
    import math
    import multiprocessing

    n = len(rows)
    size = math.ceil(n / workers)
    chunks = [rows[i : i + size] for i in range(0, n, size)]
    # Use "spawn": this runs inside the leader's refresher thread, and forking a
    # multithreaded process can deadlock the child (a lock held by another thread
    # at fork stays locked) — which would hang the refresher and stop all
    # rebuilds. Spawn re-imports cleanly instead. Workers need only the run files
    # + the args, so the ~1s startup is negligible against the walk.
    try:
        ctx = multiprocessing.get_context("spawn")
    except ValueError:
        ctx = None
    with concurrent.futures.ProcessPoolExecutor(
        max_workers=len(chunks), mp_context=ctx
    ) as ex:
        # Stream-merge each partial as it arrives instead of materializing
        # all of them at once. Every partial is a near-full-size accumulator
        # (each chunk touches most entities), so list(ex.map(...)) held N
        # complete copies in the parent simultaneously — with the per-bracket
        # blocks the walk now materializes, that peak is what OOM-killed the
        # last parallel attempt. ex.map already yields in submission order,
        # which keeps record tie-breaks aligned with the serial walk.
        raw = None
        for p in ex.map(
            _accumulate_worker,
            [(c, official_chars, wr_map, recent_versions) for c in chunks],
        ):
            if raw is None:
                raw = p
            else:
                _merge_raw(raw, p)
    return raw


def _version_sort_key(build_id: str) -> tuple:
    """Numeric ordering key for a build_id like "v0.107.0" / "1.0.20". Plain
    string sort is wrong (v0.9 > v0.107, 1.0.9 > 1.0.20), so sort on the tuple
    of integer components instead."""
    import re

    return tuple(int(x) for x in re.findall(r"\d+", build_id or ""))


def _pick_recent_versions(rows, n: int | None = None) -> list[str]:
    """Distinct release build_ids present in the run rows, newest first.
    These get their own per-version bucket; anything else folds into "all".
    Only release-shaped ids (v0.107.1) qualify — dev/modded builds like
    NON-RELEASE-VERSION stay out per the modded-content policy. `n` caps
    the list; None keeps every release version."""
    import re

    seen = {r.get("build_id") for r in rows if r.get("build_id")}
    releases = [b for b in seen if re.fullmatch(r"v\d+(\.\d+)*", b or "")]
    ordered = sorted(releases, key=_version_sort_key, reverse=True)
    return ordered[:n] if n else ordered


def _build_cache_data(stash: bool = False) -> tuple[dict, dict, dict, dict]:
    """Walk every run JSON + DB row and return (cache, totals,
    type_baselines, bracket_meta) WITHOUT mutating module globals. The heavy
    100k-file walk lives here so the leader refresher can compute + persist a
    snapshot, and the in-process fallback can reuse the same logic.

    The all-runs aggregate lives in the top-level entity fields (what
    scores/stats read). Each run ALSO feeds the brackets it matches
    (solo/2p/3p/4p/a10/daily/custom); those land nested under each entity's
    ``brackets`` key, and `bracket_meta` carries their baselines + totals.
    """
    # Phase timing so a stalled rebuild is diagnosable from the logs (the walk is
    # otherwise silent until it completes). Which phase the last log names tells
    # us where a rebuild that never finishes is stuck.
    _t0 = time.time()
    logger.info("snapshot rebuild: starting (loading run rows from the DB)")

    # Source of truth depends on which DB the app is using. Either way we end
    # up with rows carrying win/character/submission + the bracket fields
    # (player_count / ascension / game_mode).
    if _USING_MONGO:
        from .runs_db_mongo import _get_collection

        coll = _get_collection()
        # Reshape straight off the cursor. This used to build the full list of
        # raw BSON dicts FIRST and then reshape it into a second full list, so
        # 1.35M row dicts existed twice at once — roughly 2GB of transient peak
        # before a single accumulator was touched, which is real weight on a
        # 15.6G box that OOM-killed this walk three days running (2026-08-21
        # through 23). The cursor streams, so only the reshaped list survives.
        rows = [
            {
                "run_hash": d["_id"],
                "character": d.get("character") or "",
                "win": bool(d.get("win")),
                "submitted_at": d.get("submitted_at"),
                "played_at": d.get("played_at"),
                "player_count": d.get("player_count") or 1,
                "ascension": d.get("ascension") or 0,
                "game_mode": d.get("game_mode") or "standard",
                "killed_by": d.get("killed_by"),
                "username": d.get("username") or "",
                "build_id": d.get("build_id") or "",
            }
            for d in coll.find(
                {"hidden": {"$ne": True}},
                {
                    "_id": 1,
                    "character": 1,
                    "win": 1,
                    "submitted_at": 1,
                    "played_at": 1,
                    "player_count": 1,
                    "ascension": 1,
                    "game_mode": 1,
                    "killed_by": 1,
                    # Owner key for the win-rate skill brackets (wr30/50/75).
                    "username": 1,
                    # Game version (e.g. "v0.107.0") for the per-version
                    # encounter buckets.
                    "build_id": 1,
                },
            )
        ]
    else:
        with get_conn() as conn:
            rows = conn.execute(
                "SELECT run_hash, character, win, submitted_at, "
                "player_count, ascension, game_mode, killed_by, username, "
                "build_id FROM runs"
            ).fetchall()
            rows = [dict(r) for r in rows]

    logger.info(
        "snapshot rebuild: loaded %d run rows in %.1fs, now walking blob files",
        len(rows),
        time.time() - _t0,
    )

    official_chars = _official_character_ids()

    # Per-username overall win rate (fraction, 5-run floor) for the skill-bracket
    # brackets. Computed from the loaded rows (username + win) so it's DB-agnostic
    # (works on the SQLite fallback too) yet matches get_user_winrates exactly,
    # the same definition the /api/runs/list winrate filter uses: every run
    # counted, abandoned = loss, with a 5-run floor.
    try:
        from .runs_db_mongo import WINRATE_MIN_RUNS
    except Exception:
        WINRATE_MIN_RUNS = 5
    _wr_counts: dict[str, list[int]] = {}
    for row in rows:
        uname = (row.get("username") or "").lower()
        if not uname:
            continue
        c = _wr_counts.setdefault(uname, [0, 0])
        c[0] += 1
        if row.get("win"):
            c[1] += 1
    wr_map: dict[str, float] = {
        u: (w / t)
        for u, (t, w) in _wr_counts.items()
        if t >= WINRATE_MIN_RUNS and t > 0
    }

    # The recent versions that get their own encounter bucket, computed once so
    # every worker seeds the same buckets and out-of-window runs collapse to
    # "all" consistently.
    recent_versions = _pick_recent_versions(rows, _RECENT_VERSIONS_N)

    workers = _rebuild_workers()
    if workers > 1 and len(rows) >= _PARALLEL_MIN_RUNS:
        logger.info(
            "snapshot rebuild: accumulating in parallel across %d workers", workers
        )
        try:
            raw = _accumulate_parallel(
                rows, official_chars, wr_map, recent_versions, workers
            )
        except Exception:
            logger.warning(
                "parallel rebuild failed; falling back to serial", exc_info=True
            )
            raw = _accumulate(rows, official_chars, wr_map, recent_versions)
    else:
        raw = _accumulate(rows, official_chars, wr_map, recent_versions)
    logger.info(
        "snapshot rebuild: blob walk done in %.1fs (%d entities), finalizing "
        "(Codex Elo fits + bracket serialization)",
        time.time() - _t0,
        len(raw["new_cache"]),
    )

    if stash and _USING_MONGO:
        last_key = None
        for r in rows:
            ts = r.get("submitted_at")
            if ts is None or not hasattr(ts, "timestamp"):
                continue
            k = (ts, str(r["run_hash"]))
            if last_key is None or k > last_key:
                last_key = k
        global _incr
        _incr = {
            "raw": raw,
            "wr_counts": _wr_counts,
            "wr_min": WINRATE_MIN_RUNS,
            "official_chars": official_chars,
            "recent_versions": recent_versions,
            "last_key": last_key,
            "pending": 0,
            "last_persist_ts": time.time(),
            "last_full_ts": time.time(),
            "pending_brackets": set(),
            "pending_blobs": {"community": set(), "charts": set(), "encounters": set()},
            "bracket_baselines_memo": {},
            "blob_final_memo": {},
            "elo_memo": {},
            "elo_pending": {},
        }

    fin_kwargs = {}
    if stash and _USING_MONGO and _incr is not None:
        fin_kwargs = {
            "bracket_baselines_memo": _incr["bracket_baselines_memo"],
            "blob_final_memo": _incr["blob_final_memo"],
            "elo_memo": _incr["elo_memo"],
        }
    _t_fin = time.time()
    result = _finalize(**raw, **fin_kwargs)
    # The finalize used to be an unlogged gap between the walk-done line above
    # and the "snapshot rebuilt" line; time it like the incremental tick does.
    logger.info(
        "snapshot rebuild: finalize done in %.1fs (%d brackets)",
        time.time() - _t_fin,
        len(raw["bracket_accs"]),
    )
    # Advertise which versions actually got their own bucket, so the read path
    # and the version dropdown only offer versions that have data. result[3] is
    # the bracket_meta dict.
    result[3]["recent_versions"] = recent_versions
    return result


def _apply_cache(
    cache: dict, totals: dict, baselines: dict, bracket_meta: dict | None = None
) -> None:
    """Swap freshly-built (or snapshot-loaded) data into module globals."""
    global _cache, _cache_built_at, _global_totals, _type_baselines
    global _bracket_baselines, _bracket_totals, _community_stats, _charts_blob_stats
    global _encounter_blob_stats, _recent_stat_versions
    _cache = cache
    _global_totals = totals
    _type_baselines = baselines
    bracket_meta = bracket_meta or {}
    _bracket_baselines = bracket_meta.get("baselines", {})
    _bracket_totals = bracket_meta.get("totals", {})
    _community_stats = bracket_meta.get("community") or {}
    _charts_blob_stats = bracket_meta.get("charts") or {}
    _encounter_blob_stats = bracket_meta.get("encounters") or {}
    _recent_stat_versions = bracket_meta.get("recent_versions") or []
    _cache_built_at = time.time()
    global _lake_overlay_mtime, _lake_overlay_checked
    _lake_overlay_mtime = 0.0
    _lake_overlay_checked = 0.0


def _build_cache() -> None:
    """Local fallback: build from files and apply to globals in-process.

    Only used when the Mongo snapshot is unavailable (SQLite path, or a
    cold start before the leader has written the first snapshot)."""
    cache, totals, baselines, bracket_meta = _build_cache_data()
    _apply_cache(cache, totals, baselines, bracket_meta)
    logger.info(
        "run-entity-stats cache rebuilt (local): %d entities across %d runs",
        len(cache),
        totals["total_runs"],
    )


# ── Shared Mongo snapshot ────────────────────────────────────────────────


_history_indexes_ready = False


def _history_coll():
    """The per-entity Score/Elo time-series collection, with its indexes
    created once per process on first access."""
    from .runs_db_mongo import _get_collection

    global _history_indexes_ready
    coll = _get_collection().database[HISTORY_COLLECTION_NAME]
    if not _history_indexes_ready:
        try:
            # TTL prune of old points (single-field, required for a TTL index).
            coll.create_index(
                "date", expireAfterSeconds=_HISTORY_RETENTION_DAYS * 86400
            )
            # Serves the per-entity/bracket history query, already date-ordered.
            coll.create_index(
                [("entity_type", 1), ("entity_id", 1), ("bracket", 1), ("date", 1)]
            )
            _history_indexes_ready = True
        except Exception as e:  # noqa: BLE001
            logger.warning("could not create entity_metric_history indexes: %s", e)
    return coll


def archive_entity_metric_history_from_lake() -> int:
    """Ingest-stage revival of the daily score/Elo history appends: the old
    writer only ran from the retired snapshot rebuilder, so the sparklines
    froze. get_entity_stats now serves lake-built brackets (overlay + cube
    folds), so walking the store's entities through it writes the same doc
    shape the charts already read. Returns rows written."""
    from pymongo import UpdateOne

    from . import lake_stats

    loaded = lake_stats.entity_store_with_mtime()
    if not loaded:
        return 0
    _maybe_overlay_lake_entities()
    day = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    day_key = day.strftime("%Y-%m-%d")
    ops = []
    for etype, entries in (loaded[1].get("entities") or {}).items():
        for eid in entries:
            stats = get_entity_stats(etype, eid)
            if not stats:
                continue
            for bkey, bd in (stats.get("brackets") or {}).items():
                score, elo = bd.get("score"), bd.get("elo")
                if score is None and elo is None:
                    continue
                ops.append(
                    UpdateOne(
                        {"_id": f"{etype}:{eid}:{bkey}:{day_key}"},
                        {
                            "$set": {
                                "entity_type": etype,
                                "entity_id": eid,
                                "bracket": bkey,
                                "date": day,
                                "score": score,
                                "elo": elo,
                            }
                        },
                        upsert=True,
                    )
                )
    if ops:
        _history_coll().bulk_write(ops, ordered=False)
    logger.info("lake metric history archived: %d rows", len(ops))
    return len(ops)


def get_entity_metric_history(
    entity_type: str, entity_id: str, bracket: str = "all"
) -> list[dict]:
    """Daily Codex Score + Elo points for one entity/bracket, oldest first.
    Empty until the archive has accumulated (it only grows going forward)."""
    try:
        rows = (
            _history_coll()
            .find(
                {
                    "entity_type": entity_type,
                    "entity_id": entity_id.upper(),
                    "bracket": bracket,
                },
                {"_id": 0, "date": 1, "score": 1, "elo": 1},
            )
            .sort("date", 1)
        )
        out = []
        for r in rows:
            d = r.get("date")
            out.append(
                {
                    "date": d.strftime("%Y-%m-%d") if hasattr(d, "strftime") else d,
                    "score": r.get("score"),
                    "elo": r.get("elo"),
                }
            )
        return out
    except Exception:  # noqa: BLE001
        return []


_full_walk_active = False


def full_walk_in_progress() -> bool:
    """True while this process is inside a full snapshot walk. Callers use it
    to hold off other memory-hungry background work (the chart prewarm loads
    a 1.37M-row frame of its own) until the walk is done."""
    return _full_walk_active


def global_totals() -> dict[str, int]:
    return dict(_global_totals)


def snapshot_loaded() -> bool:
    """True once any compatible snapshot (or local build) is in memory.
    While False, snapshot-backed endpoints serve empty shells; callers use
    this to keep those empties out of Redis and edge caches."""
    return bool(_cache)


def snapshot_status() -> dict[str, Any]:
    """Cheap in-memory status so the UI can tell "no data" apart from
    "warming up after a deploy". Lake-era: the only warm-up is the entity
    overlay loading from the pulled artifacts."""
    data_through = (
        _data_through[0].isoformat()
        if _data_through and hasattr(_data_through[0], "isoformat")
        else None
    )
    if data_through is None:
        data_through = _lake_data_through()
    return {
        "building": not _cache,
        "built_at": _cache_built_at or None,
        "data_through": data_through,
        "total_runs": (_global_totals or {}).get("total_runs", 0),
    }


def _lake_data_through() -> str | None:
    """The ingest-built store's cursor, then the cube's. The snapshot-era
    `_data_through` is never set now that the lake builds the stats."""
    try:
        from . import lake_stats

        hit = lake_stats.entity_store_with_mtime()
        if hit and hit[1].get("data_through"):
            return str(hit[1]["data_through"])
        through = lake_stats.entity_cube_data_through()
        if through:
            return str(through)
    except Exception:
        logger.warning("lake data_through read failed", exc_info=True)
    return None


_lake_overlay_mtime = 0.0
_lake_overlay_checked = 0.0


def lake_overlay_generation() -> float | None:
    """Mtime of the entity store the in-memory cache was built from, None
    off the lake path or before the first overlay."""
    return _lake_overlay_mtime if _USING_MONGO and _lake_overlay_mtime else None


def _maybe_overlay_lake_entities() -> None:
    """Overlay the ingest-built lake aggregates onto the snapshot cache:
    the all-bracket fields (picks/wins/by_character/reward metrics/Elos/
    base-upg/act buckets) come from the store each cycle; per-bracket
    blocks fold from the cube at read time. No-op without a built store.
    The merged view is built on copies and swapped in once, so request
    threads iterating the cache never see it change size."""
    global _lake_overlay_mtime, _lake_overlay_checked
    global _cache, _type_baselines, _global_totals
    now = time.time()
    if now - _lake_overlay_checked < 30:
        return
    _lake_overlay_checked = now
    try:
        from . import lake_stats

        loaded = lake_stats.entity_store_with_mtime()
        if not loaded or loaded[0] == _lake_overlay_mtime:
            return
        mtime, store = loaded
        merged = dict(_cache)
        n = 0
        for etype, entries in (store.get("entities") or {}).items():
            for eid, entry in entries.items():
                key = (etype, eid)
                old = merged.get(key)
                new_entry = dict(entry)
                if old and old.get("brackets"):
                    new_entry["brackets"] = old["brackets"]
                merged[key] = new_entry
                n += 1
        baselines = {**_type_baselines, **(store.get("baselines") or {})}
        # The store's run totals must ride along: live picks divided by the
        # frozen snapshot's total_runs skewed every headline pick rate, the
        # /pulse baseline, and the relic bracket prior (2026-08-29 audit).
        totals = store.get("totals") or {}
        new_totals = (
            {**_global_totals, **totals} if totals.get("total_runs") else _global_totals
        )
        _cache = merged
        _type_baselines = baselines
        _global_totals = new_totals
        _lake_overlay_mtime = mtime
        logger.info("lake entity overlay applied: %d entities", n)
    except Exception:
        logger.warning("lake entity overlay failed", exc_info=True)


def _maybe_rebuild() -> None:
    """Refresh the in-memory entity cache. On Mongo (prod) the lake overlay
    is the only source — the frozen snapshot is gone. The SQLite dev path
    keeps its background local build."""
    _maybe_overlay_lake_entities()
    if _USING_MONGO:
        return
    global _building
    age = time.time() - _cache_built_at
    if age < _SNAPSHOT_LOAD_SECONDS:
        return
    with _lock:
        if _building:
            return
        if time.time() - _cache_built_at < _SNAPSHOT_LOAD_SECONDS:
            return
        _building = True

    def _run() -> None:
        global _building
        try:
            _build_cache()
        finally:
            with _lock:
                _building = False

    threading.Thread(target=_run, name="entity-stats-local-build", daemon=True).start()


def kick_snapshot_load() -> None:
    """Warm the entity cache at worker startup (the lake overlay on prod,
    the local build on dev) instead of on the first visitor's request."""
    _maybe_rebuild()


def _baseline_win_rate() -> float:
    """Global win rate across every submitted run, or 0.5 if empty."""
    total = _global_totals["total_runs"]
    if not total:
        return 0.5
    return _global_totals["total_wins"] / total


def _type_baseline(entity_type: str) -> float:
    """Pick-weighted average win rate across entities of one type.

    This is the scoring baseline: an entity is graded relative to the
    typical entity of its type. Falls back to the global run win rate
    if the type hasn't been aggregated yet (cold cache)."""
    return _type_baselines.get(entity_type, _baseline_win_rate())


def _bracket_prior(bracket_total: int) -> float:
    """Shrinkage prior for a bracket-scoped score, scaled to the bracket's
    share of all runs. The fixed 50-pick prior was tuned against the full
    dataset; against a small bracket (wr75 is ~0.1% of runs, so a
    well-sampled relic has ~30 picks there) it swamps the data and
    compresses every score toward the baseline — the "everything is B/C
    in the wr75 tier list" deflation. Floor of 10 keeps a lucky 5-pick
    streak from topping a bracket."""
    all_total = _global_totals.get("total_runs", 0)
    if not all_total or not bracket_total or bracket_total >= all_total:
        return _SCORE_PRIOR_WEIGHT
    return max(10.0, _SCORE_PRIOR_WEIGHT * bracket_total / all_total)


def _compute_score(
    wins: int, picks: int, baseline: float, prior: float | None = None
) -> int | None:
    """0-100 Codex Score for an entity.

    Step 1 — Bayesian shrinkage: blend the entity's wins/picks with
    `prior` (default `_SCORE_PRIOR_WEIGHT`) virtual picks at the baseline
    win rate. This keeps a 5-pick card at 100% win rate from outranking a
    500-pick card at 60% (the high-confidence one wins).

    Step 2 — Map the shrunk delta to 0-100. baseline → 50 (neutral),
    +SCORE_SCALE_RANGE → 100 (S-tier), -SCORE_SCALE_RANGE → 0 (F-tier).
    Clamped — saturating cards genuinely belong at the edges.
    """
    if picks <= 0:
        return None
    weight = _SCORE_PRIOR_WEIGHT if prior is None else prior
    shrunk = (wins + baseline * weight) / (picks + weight)
    delta = shrunk - baseline
    raw = (delta / _SCORE_SCALE_RANGE + 1) * 50
    return max(0, min(100, round(raw)))


def _pick_bracket_blob(blob: dict, bracket: str | None, empty_one):
    """Pick one bracket's finalized sub-blob from a per-bracket blob. A
    requested-but-absent bracket returns the EMPTY shape, not the "all"
    fallback: silently serving all-runs data for a version slice the
    snapshot hasn't materialized yet reads as wrong numbers, while an empty
    state honestly says "no data for this slice" (it self-heals when the
    current-version snapshot finishes rebuilding). A pre-v9 FLAT blob (no
    per-bracket keys) is served as-is; an empty/missing blob -> empty."""
    if not blob:
        return empty_one()
    if "all" in blob:  # per-bracket shape {all: ..., a10: ..., ...}
        if bracket and bracket != "all":
            return blob.get(bracket) or empty_one()
        return blob.get("all") or empty_one()
    return blob  # flat pre-v9 blob; the bracket can't apply until it rebuilds


def get_community_stats(bracket: str | None = None) -> dict[str, Any]:
    """Community / fun stats (event decisions, deaths, headline numbers,
    records) for one content bracket. Lake-first: the ingest-built payload
    and cube serve every foldable bracket, and the frozen snapshot blob
    only backfills what the lake can't fold — the insights comparisons and
    the player-Elo anchors read this function and were silently frozen
    while only the router had the lake hook (2026-08-29 audit)."""
    try:
        from . import lake_stats

        live = lake_stats.community_payload(bracket)
        if live is not None:
            return live
    except Exception:
        logger.warning("lake community payload failed", exc_info=True)
    _maybe_rebuild()
    from . import community_stats

    return _pick_bracket_blob(
        _community_stats or community_stats.empty(),
        bracket,
        community_stats.empty_one,
    )


def get_charts_blob_stats() -> dict[str, Any]:
    """Blob-derived chart cells for /api/charts (per-floor damage, encounter
    damage, death rooms). Lake-built: current generation, else previous,
    else the empty shape — per the fallback ruling the frozen snapshot copy
    is never served (it powered charts that visibly ended at the freeze
    date, 2026-08-29 audit)."""
    try:
        from . import charts_blob_lake

        hit = charts_blob_lake.charts_blob_with_mtime()
        if hit is not None:
            return hit[1]
    except Exception:
        logger.warning("lake charts blob load failed", exc_info=True)
    from . import charts_stats

    return charts_stats.empty()


def is_valid_stat_bracket(bracket: str | None) -> bool:
    """True when `bracket` names a materialized snapshot slice: a plain
    bracket key (solo, a10, solo:wr50, ...), a bare game version
    (v0.107.1), or any plain key composed with a version
    (solo:a10:v0.107.1). The single source of truth for ?bracket=
    validation, so the endpoints can't drift from what _accumulate
    actually materializes."""
    if not bracket:
        return False
    _maybe_rebuild()
    versions = set(get_recent_stat_versions())
    if bracket in _BRACKET_KEYS or bracket in versions:
        return True
    base, sep, ver = bracket.rpartition(":")
    return bool(sep) and ver in versions and base in _BRACKET_KEYS


_SERIES_BRACKETS = ("all", "a10", "wr30", "wr50", "wr75", "solo", "2p", "3p", "4p")


def get_encounter_series(encounters: list[str]) -> dict[str, Any]:
    """One call for a monster page: the requested encounters rolled up per
    skill/player bracket and per recent game version, so the page can draw
    its charts without a request per slice."""
    from . import encounter_stats, lake_stats

    hit = lake_stats.encounter_store_with_mtime()
    store = hit[1] if hit else {}

    def slice_for(key: str) -> list[dict]:
        sub = store.get(key)
        if sub is None:
            return []
        return encounter_stats.rollup(sub, limit=50, encounters=encounters)[
            "encounters"
        ]

    versions = get_recent_stat_versions()
    return {
        "brackets": {k: slice_for(k) for k in _SERIES_BRACKETS},
        "versions": {v: slice_for(f"ver:{v}") for v in versions},
        "version_order": versions,
    }


def get_recent_stat_versions() -> list[str]:
    """Game versions for the version dropdowns, newest first. Lake-first:
    the cube's versions keep new patches selectable (the snapshot's frozen
    list silently dropped every patch shipped after the rebuilder retired,
    2026-08-29 audit), unioned with the snapshot list so any version only
    the old blob can still slice stays reachable."""
    _maybe_rebuild()
    merged = list(_recent_stat_versions)
    if True:
        try:
            from . import lake_stats

            for v in lake_stats.cube_versions():
                if v not in merged:
                    merged.append(v)
        except Exception:
            logger.warning("cube version list failed", exc_info=True)
    import re as _re

    merged.sort(key=lambda v: [int(x) for x in _re.findall(r"\d+", v)], reverse=True)
    return merged


def get_encounter_stats(
    acts: list[int] | None = None,
    room_types: list[str] | None = None,
    multiplayer: str | None = None,
    page: int = 1,
    limit: int = 50,
    bracket: str | None = None,
    build_id: str | None = None,
    encounters: list[str] | None = None,
    game_mode: str | None = None,
    dominion: str | None = None,
) -> dict[str, Any]:
    """Per-encounter combat stats for /api/runs/encounter-stats, rolled up
    from the precomputed snapshot cells for one content bracket. Same lifecycle
    as the community / charts stats: built in the walk, carried through the
    snapshot, O(rows) to slice — no per-request walk over every run's
    map_point_history.

    `build_id` selects the per-version slice ("ver:<build_id>") instead of a
    content bracket, for comparing an enemy across balance patches. Only the
    versions in `get_recent_stat_versions()` have a bucket; an unknown one
    returns the empty shape (never a silent all-runs fallback)."""
    _maybe_rebuild()
    from . import encounter_stats

    # bracket + build_id COMBINE (v20 keeps bracket x version buckets); a
    # bare version reads the legacy "ver:" bucket.
    from .lake_stats import encounter_store_key

    key = encounter_store_key(bracket, build_id, game_mode, dominion)
    # Lake path: the ingest-built encounter store carries the same finalized
    # per-bracket shape, refreshed every cycle — the snapshot below froze
    # when the rebuilder retired. Missing store or key falls through.
    if True:
        try:
            from . import lake_stats

            hit = lake_stats.encounter_store_with_mtime()
            if hit is not None:
                sub = hit[1].get(key or "all")
                if sub is not None:
                    return encounter_stats.rollup(
                        sub,
                        acts=acts,
                        room_types=room_types,
                        multiplayer=multiplayer,
                        page=page,
                        limit=limit,
                        encounters=encounters,
                    )
        except Exception:
            logger.warning(
                "lake encounter store failed; snapshot fallback", exc_info=True
            )
    sub = _pick_bracket_blob(
        _encounter_blob_stats or encounter_stats.empty(),
        key,
        encounter_stats.empty_one,
    )
    return encounter_stats.rollup(
        sub,
        acts=acts,
        room_types=room_types,
        multiplayer=multiplayer,
        page=page,
        encounters=encounters,
        limit=limit,
    )


def get_all_entity_scores(
    entity_type: str,
    character: str | None = None,
    act: int | None = None,
    bracket: str | None = None,
    min_character_picks: int = 30,
    bracket_character: str | None = None,
) -> dict[str, dict[str, Any]]:
    """All entities of one type, keyed by ID, with score + counts + elo.

    Drives list-page tier sorting and the (planned) tooltip-widget
    score badge — fetched once by the client and cached locally instead
    of N round-trips to /stats/{type}/{id}.

    With `character` set (e.g. "NECROBINDER", used by the in-game mod for
    deck-context scoring), each entry's score/picks/wins/win_rate come from
    that character's slice of the same snapshot when it has at least
    `min_character_picks` picks, else the global numbers. The entry then
    carries `scope: "character" | "global"` saying which was used. Without
    `character` the response shape is unchanged (no `scope` key).

    `elo` is the Codex Elo (revealed-preference rating) where it exists, else
    null. It only exists for reward-offered cards, so starters and upgraded
    variants are null — that's the basis for the dual Score/Elo tier view.

    `act` (relics only, 1-3 where 3 folds in later acts) restricts the stats
    to pickups made during that act: picks/wins/score come from the act
    bucket, graded against a per-act baseline. Later-act pickups only happen
    in runs that already got there, so their raw win rates are survivorship-
    inflated; comparing act-mates against each other cancels that out. Modded
    relic ids and relics with fewer than `_ACT_MIN_PICKS` acquisitions in the
    act are omitted (a relic rarely grabbed that act is survivorship noise).

    `bracket_character` is the character part of a bracket
    ("solo:standard:fool"): every entry then comes from that character's
    seats in the bracket, graded against that character's own baseline,
    with no fallback to wider numbers.
    """
    _maybe_rebuild()
    if act is not None:
        return _entity_scores_for_act(entity_type, act)
    baseline = _type_baseline(entity_type)
    excluded = _non_reward_card_ids() if entity_type == "cards" else frozenset()
    # Fully-modded ids (in no official catalog) leak from the run walk, which
    # only gates ascension + character, not per-entity content. Drop them for
    # every type; the per-act relic view already does this via _official_relic_ids.
    official = _official_entity_ids(entity_type)
    # Lake path first: the entity cube folds ANY mode x players x skill x
    # version bracket (composable, like community stats), not just the
    # snapshot's fixed buckets — this is what lets the tier pages combine
    # mode with the other axes. Elo comes from the all-runs store (it isn't
    # refit per bracket in the lake). Unknown brackets or a missing cube
    # fall through to the snapshot buckets below.
    bchar = (bracket_character or "").strip().upper() or None
    if bracket or bchar:
        lake_bracket = bracket or "all"
        char_entries: dict | None = None
        try:
            from . import lake_stats

            fold = lake_stats.entity_bracket_fold(entity_type, lake_bracket)
            if fold and bchar:
                cfold = lake_stats.entity_character_fold(entity_type, lake_bracket)
                char_entries = {
                    eid: chars[bchar]
                    for eid, chars in (cfold or {}).items()
                    if chars.get(bchar) and chars[bchar][0]
                }
        except Exception:
            fold = None
            logger.warning("lake entity cube fold failed", exc_info=True)
        if bchar and not fold:
            return {}
        if fold:
            entries = char_entries if bchar else fold["entries"]
            btot = fold["total_runs"]
            base_p = sum(pw[0] for pw in entries.values())
            base_w = sum(pw[1] for pw in entries.values())
            c_baseline = (base_w / base_p) if base_p else _baseline_win_rate()
            prior = _bracket_prior(btot) if entity_type == "relics" else None
            # Skill-ladder brackets get their own Elo fit (store bracket_elo
            # maps); a card missing from the map is below the head-to-head
            # floor in that slice and stays null. Player-count parts read
            # their own fits; mode and version parts fall back to the
            # all-runs rating.
            bmap = None
            if entity_type in ("cards", "relics"):
                try:
                    if bchar:
                        bmap = (
                            lake_stats.bracket_elo_for(lake_bracket, entity_type, bchar)
                            or {}
                        )
                    elif entity_type == "cards":
                        bmap = lake_stats.bracket_elo_for(bracket)
                    else:
                        bmap = lake_stats.bracket_elo_for(bracket, entity_type)
                except Exception:
                    bmap = None
            cube_out: dict[str, dict[str, Any]] = {}
            bseats = fold.get("total_seats") or btot
            for eid, counts in entries.items():
                cpicks, cwins = int(counts[0]), int(counts[1])
                if eid in excluded or (official and eid not in official):
                    continue
                cube_out[eid] = {
                    "score": _compute_score(cwins, cpicks, c_baseline, prior),
                    "elo": bmap.get(eid)
                    if bmap is not None
                    else (_cache.get((entity_type, eid)) or {}).get("elo"),
                    "picks": cpicks,
                    "wins": cwins,
                    "win_rate": round(cwins / cpicks * 100, 1) if cpicks else 0.0,
                    "pick_rate": round(cpicks / bseats * 100, 1) if bseats else 0.0,
                }
            return cube_out
    # Bracket view (the content brackets: a10 / wr30 / wr50 / wr75 etc.): grade
    # each entity against that bracket's baseline using its nested per-bracket
    # counts, mirroring get_entity_metrics_table. character scoping isn't tracked
    # per bracket, so it's ignored here; act + bracket don't combine (act returns
    # above). Unknown bracket falls through to the all-runs path below.
    if bracket and is_valid_stat_bracket(bracket):
        c_baseline = _bracket_baselines.get(bracket, {}).get(
            entity_type, _baseline_win_rate()
        )
        btot = _bracket_totals.get(bracket, {}).get("total_runs", 0)
        prior = _bracket_prior(btot) if entity_type == "relics" else None
        bracket_out: dict[str, dict[str, Any]] = {}
        for (etype, eid), agg in _cache.items():
            if etype != entity_type or eid in excluded:
                continue
            if official and eid not in official:
                continue
            data = (agg.get("brackets") or {}).get(bracket)
            if not data:
                continue
            cpicks = data.get("picks", 0)
            cwins = data.get("wins", 0)
            bracket_out[eid] = {
                "score": _compute_score(cwins, cpicks, c_baseline, prior),
                "elo": data.get("elo"),
                "picks": cpicks,
                "wins": cwins,
                "win_rate": round(cwins / cpicks * 100, 1) if cpicks else 0.0,
                # Inclusion pick rate within the bracket (picks / runs in it), so
                # the stats page's bracket view can show a Pick% column.
                "pick_rate": round(cpicks / btot * 100, 1) if btot else 0.0,
            }
        return bracket_out
    out: dict[str, dict[str, Any]] = {}
    for (etype, eid), agg in _cache.items():
        if etype != entity_type:
            continue
        if eid in excluded or (official and eid not in official):
            continue
        picks = agg["picks"]
        wins = agg["wins"]
        entry = {
            "score": _compute_score(wins, picks, baseline),
            "elo": agg.get("elo"),
            "picks": picks,
            "wins": wins,
            "win_rate": round(wins / picks * 100, 1) if picks else 0.0,
        }
        if character:
            ch = agg.get("by_character", {}).get(character)
            if ch and ch["picks"] >= min_character_picks:
                cp, cw = ch["picks"], ch["wins"]
                entry.update(
                    score=_compute_score(cw, cp, baseline),
                    picks=cp,
                    wins=cw,
                    win_rate=round(cw / cp * 100, 1) if cp else 0.0,
                    scope="character",
                )
            else:
                entry["scope"] = "global"
        out[eid] = entry
    return out


def _entity_scores_for_act(entity_type: str, act: int) -> dict[str, dict[str, Any]]:
    """Scores restricted to pickups made during one act (1-based; 3 = act 3+).

    Same shape as the all-acts response (`elo` stays null: Codex Elo is a
    card-reward signal, not a relic one). The baseline is the pick-weighted
    average win rate of every official pickup in that act, so each entity is
    graded against its act-mates rather than the global pool.

    Two filters keep the list honest: non-official (modded) relic ids are
    dropped, and a relic must clear `_ACT_MIN_PICKS` acquisitions in the act to
    appear, since a relic rarely grabbed in that act (e.g. a lategame relic
    bought from an act-1 shop) carries a survivorship-inflated win rate that
    would otherwise top the list. The baseline still spans every official pickup
    so it stays representative.
    """
    idx = min(max(act, 1), _ACT_BUCKETS) - 1
    official = _official_relic_ids() if entity_type == "relics" else frozenset()
    total_picks = total_wins = 0
    for (etype, eid), agg in _cache.items():
        if etype != entity_type or (official and eid not in official):
            continue
        act_picks = agg.get("act_picks")
        if act_picks:
            total_picks += act_picks[idx]
            total_wins += (agg.get("act_wins") or [0] * _ACT_BUCKETS)[idx]
    baseline = (total_wins / total_picks) if total_picks else _baseline_win_rate()
    out: dict[str, dict[str, Any]] = {}
    for (etype, eid), agg in _cache.items():
        if etype != entity_type or (official and eid not in official):
            continue
        act_picks = agg.get("act_picks")
        if not act_picks or act_picks[idx] < _ACT_MIN_PICKS:
            continue
        picks = act_picks[idx]
        wins = (agg.get("act_wins") or [0] * _ACT_BUCKETS)[idx]
        out[eid] = {
            "score": _compute_score(wins, picks, baseline),
            "elo": None,
            "picks": picks,
            "wins": wins,
            "win_rate": round(wins / picks * 100, 1),
        }
    return out


def _character_run_totals(
    bracket: str, character: str | None
) -> tuple[int | None, int | None]:
    """(runs, wins) of one character inside a bracket from the community
    stats' by_character split; (None, None) without a character or for a
    bracket that carries no split (daily/custom)."""
    if not character:
        return None, None
    try:
        blob = get_community_stats(bracket)
    except Exception:
        return None, None
    for ch in blob.get("by_character") or []:
        if ch.get("id") == character.lower():
            return ch.get("runs"), ch.get("wins")
    return None, None


def get_entity_metrics_table(
    entity_type: str, bracket: str = "all", character: str | None = None
) -> dict[str, Any]:
    """Dense per-entity metrics for the /stats/cards, /stats/relics and
    /stats/potions tables.

    One row per entity carrying both the win-outcome metrics (Codex Score,
    Win%) and the revealed-preference metrics (Codex Elo, Pick%, per-act
    pick splits), plus raw counts. Pre-aggregated from the same snapshot
    walk so the route is a single in-memory pass, no per-request DB work.
    The frontend renders + sorts this table entirely client-side.
    Relic rows also carry `removed` (seats whose copy left before run end)
    and `removed_rate`.

    `bracket` slices to a pre-built run bracket. "all" reads the top-level
    entity fields; any of _BRACKET_KEYS reads the nested per-bracket block
    (its own picks/wins/offered/picked/elo + baseline). Callers validate
    with ensure_known_bracket first, so an unknown bracket never reaches
    here; the router answers it with a 400.

    `character` re-scopes every row to that character's seats within the
    bracket, so bracket=solo:a10 + character=IRONCLAD is Ironclad's solo
    A10 table. From the lake's entity cube a character view carries its
    own Codex Elo (fitted over that character's choice screens only),
    Pick%, per-act splits and lift; the snapshot fallback carries Score
    and Win% only. Scores use the view's own baseline.
    """
    _maybe_rebuild()
    character = (character or "").strip().upper() or None
    # Lake path first: the entity cube folds ANY mode x players x skill x
    # version bracket — including mode composites (solo:standard) the
    # snapshot never had, and the player:skill composites its frozen copy
    # never materialized for current versions. Character views fold the
    # cube's character axis once it carries per-character offers; a
    # missing cube or unknown bracket falls through unchanged.
    lake_fold: dict | None = None
    char_entries: dict | None = None
    try:
        from . import lake_stats

        lake_fold = lake_stats.entity_bracket_fold(entity_type, bracket)
        if (
            character is not None
            and lake_fold
            and lake_stats.cube_has_character_offers()
        ):
            cfold = lake_stats.entity_character_fold(entity_type, bracket) or {}
            char_entries = {
                eid: chars[character]
                for eid, chars in cfold.items()
                if chars.get(character) and chars[character][0]
            }
    except Exception:
        lake_fold = None
        char_entries = None
        logger.warning("lake metrics fold failed", exc_info=True)
    if character is None:
        fold = lake_fold if bracket != "all" else None
    else:
        fold = lake_fold if char_entries else None
        lake_fold = None
    if fold:
        if character:
            entries = char_entries or {}
            offers = (
                lake_stats.entity_character_offers_fold(entity_type, bracket, character)
                or {}
            )
            wax_fold = {}
            levels_fold = {}
            removed_fold = None
            used_fold = {}
        else:
            entries = fold["entries"]
            offers = fold.get("offers") or {}
            wax_fold = fold.get("wax") or {}
            levels_fold = fold.get("levels") or {}
            removed_fold = fold.get("removed")
            used_fold = fold.get("used") or {}
        btot = fold["total_runs"]
        bseats = fold.get("total_seats") or btot
        base_p = sum(pw[0] for pw in entries.values())
        base_w = sum(pw[1] for pw in entries.values())
        baseline = (base_w / base_p) if base_p else _baseline_win_rate()
        prior = _bracket_prior(btot) if entity_type == "relics" else None
        excluded_cards = (
            _non_reward_card_ids() if entity_type == "cards" else frozenset()
        )
        solo_cards = (
            _multiplayer_card_ids()
            if entity_type == "cards" and fold["parsed"][1] == "1"
            else frozenset()
        )
        official = _official_entity_ids(entity_type)
        bmap = None
        if entity_type in ("cards", "relics"):
            try:
                bmap = lake_stats.bracket_elo_for(bracket, entity_type, character)
                if character and bmap is None:
                    bmap = {}
            except Exception:
                bmap = None
        upg_bmap = None
        if entity_type == "cards":
            try:
                upg_bmap = lake_stats.bracket_elo_for(bracket, "upg", character)
            except Exception:
                upg_bmap = None
        z3 = [0] * _ACT_BUCKETS
        rows = []
        for eid, counts in entries.items():
            picks, wins, n_exp, wins_exp, exp_sum = padded_counts(counts, 5)
            if eid in excluded_cards or eid in solo_cards:
                continue
            if official and eid not in official:
                continue
            off = offers.get(eid) or {}
            offered = off.get("offered", 0)
            picked = off.get("picked", 0)
            off_act = off.get("off_act") or z3
            pick_act = off.get("pick_act") or z3
            score = _compute_score(wins, picks, baseline, prior)
            row = {
                "id": eid,
                "upgraded": False,
                "score": score,
                "tier": _score_to_tier(score),
                "elo": bmap.get(eid)
                if bmap is not None
                else (_cache.get((entity_type, eid)) or {}).get("elo"),
                "win_rate": round(wins / picks * 100, 1) if picks else None,
                "win_rate_ci": wilson_interval(wins, picks),
                "pick_rate": round(picked / offered * 100, 1) if offered else None,
                "hold_rate": round(picks / bseats * 100, 1) if bseats else None,
                "lift": lift_of(n_exp, wins_exp, exp_sum),
                "lift_n": n_exp,
                "picks": picks,
                "wins": wins,
                "losses": picks - wins,
                "offered": offered,
                "picked": picked,
                "pick_rate_by_act": [
                    round(pick_act[i] / off_act[i] * 100, 1) if off_act[i] else None
                    for i in range(_ACT_BUCKETS)
                ],
            }
            upgraded_row = None
            if entity_type == "cards":
                row["levels"] = _levels_block(levels_fold.get(eid))
                upgraded_row = _upgraded_row(
                    eid,
                    (row["levels"] or {}).get("upgraded"),
                    baseline,
                    prior,
                    bseats,
                    (upg_bmap or {}).get(eid),
                )
            if entity_type == "relics":
                row["wax"] = _wax_block(wax_fold.get(eid))
                removed = removed_fold.get(eid, 0) if removed_fold is not None else None
                row["removed"] = int(removed) if removed is not None else None
                row["removed_rate"] = (
                    round(removed / picks * 100, 1)
                    if removed is not None and picks
                    else None
                )
            if entity_type == "potions":
                used = used_fold.get(eid)
                row["used"] = int(used or 0)
                row["use_rate"] = (
                    round(used / picks * 100, 1) if picks and used else None
                )
            rows.append(row)
            if upgraded_row:
                rows.append(upgraded_row)
        character_runs, character_wins = _character_run_totals(bracket, character)
        return {
            "entity_type": entity_type,
            "bracket": bracket,
            "character": character,
            "baseline_win_rate": round(baseline * 100, 1),
            "total_runs": btot,
            "total_seats": bseats,
            "total_wins": fold.get("total_wins"),
            "data_through": fold.get("data_through"),
            "character_runs": character_runs,
            "character_wins": character_wins,
            "rows": rows,
        }
    use_bracket = is_valid_stat_bracket(bracket)
    if use_bracket:
        baseline = _bracket_baselines.get(bracket, {}).get(
            entity_type, _baseline_win_rate()
        )
        total_runs = _bracket_totals.get(bracket, {}).get("total_runs", 0)
    else:
        bracket = "all"
        baseline = _type_baseline(entity_type)
        total_runs = _global_totals["total_runs"]
    prior = (
        _bracket_prior(total_runs) if use_bracket and entity_type == "relics" else None
    )

    # Character views also report that character's own run count within the
    # bracket, so clients get a real denominator (total_runs stays the whole
    # bracket). Read from the community blob's by_character split, which the
    # snapshot already materializes per bracket; daily/custom carry no
    # community blob, so those honestly return null instead of a guess.
    character_runs, character_wins = _character_run_totals(bracket, character)

    # The old "average the per-player-bracket Elos" blend is retired: it
    # read the frozen snapshot's bracket cells, so the default metrics view
    # disagreed with the tier list's live rating for the same card
    # (2026-08-29 audit). Rows now carry the live store rating — the
    # per-bracket fit when the view has a skill component, all-runs
    # otherwise — matching /scores exactly.
    _skill_bmap: dict | None = None
    if (
        bracket in _SKILL_BRACKETS
        or bracket in _PLAYER_BRACKETS
        or bracket in _COMPOSITE_BRACKETS
    ):
        try:
            from . import lake_stats as _ls

            _skill_bmap = _ls.bracket_elo_for(bracket)
        except Exception:
            _skill_bmap = None
    _char_fold: dict | None = None
    if character and use_bracket:
        try:
            from . import lake_stats as _ls

            _char_fold = _ls.entity_character_fold(entity_type, bracket)
        except Exception:
            _char_fold = None

    def _live_elo(agg: dict, eid: str, fallback) -> float | None:
        if _skill_bmap is not None:
            return _skill_bmap.get(eid)
        return fallback

    z3 = [0] * _ACT_BUCKETS

    total_seats = (
        (lake_fold or {}).get("total_seats")
        or (_global_totals.get("total_seats") if not use_bracket else None)
        or total_runs
    )
    lake_entries = (lake_fold or {}).get("entries") or {}
    lake_wax = (lake_fold or {}).get("wax") or {}
    lake_used = (lake_fold or {}).get("used") or {}
    lake_removed = (lake_fold or {}).get("removed")

    def _row(
        eid,
        picks,
        wins,
        *,
        elo,
        offered,
        picked,
        off_act,
        pick_act,
        upgraded,
        agg=None,
    ):
        score = _compute_score(wins, picks, baseline, prior)
        lift = lift_n = None
        if not upgraded and not character:
            _p, _w, n_exp, wins_exp, exp_sum = padded_counts(lake_entries.get(eid), 5)
            lift, lift_n = lift_of(n_exp, wins_exp, exp_sum), n_exp
        row = {
            "id": eid,
            "upgraded": upgraded,
            "score": score,
            "tier": _score_to_tier(score),
            "elo": elo,
            "win_rate": round(wins / picks * 100, 1) if picks else None,
            "win_rate_ci": wilson_interval(wins, picks),
            "pick_rate": round(picked / offered * 100, 1) if offered else None,
            "hold_rate": round(picks / total_seats * 100, 1) if total_seats else None,
            "lift": lift,
            "lift_n": lift_n or 0,
            "picks": picks,
            "wins": wins,
            "losses": picks - wins,
            "offered": offered,
            "picked": picked,
            # Per-act pick rate (A1/A2/A3); None where the card was never
            # offered in that act so the cell reads blank not "0%".
            "pick_rate_by_act": [
                round(pick_act[i] / off_act[i] * 100, 1) if off_act[i] else None
                for i in range(_ACT_BUCKETS)
            ],
        }
        if entity_type == "relics":
            wax = lake_wax.get(eid) if lake_fold else None
            if wax is None and agg and agg.get("wax"):
                wax = [agg["wax"].get("picks", 0), agg["wax"].get("wins", 0)]
            row["wax"] = _wax_block(wax)
            removed = lake_removed.get(eid, 0) if lake_removed is not None else None
            if removed is None and agg:
                removed = agg.get("removed")
            row["removed"] = int(removed) if removed is not None else None
            row["removed_rate"] = (
                round(removed / picks * 100, 1)
                if removed is not None and picks
                else None
            )
        if entity_type == "potions":
            used = lake_used.get(eid) if lake_fold else None
            if used is None and agg:
                used = agg.get("used")
            used = int(used or 0)
            row["used"] = used
            row["use_rate"] = round(used / picks * 100, 1) if picks else None
        return row

    rows: list[dict[str, Any]] = []
    excluded_cards = _non_reward_card_ids() if entity_type == "cards" else frozenset()
    solo_excluded_cards = (
        _multiplayer_card_ids()
        if entity_type == "cards" and (bracket == "solo" or bracket.startswith("solo:"))
        else frozenset()
    )
    official = _official_entity_ids(entity_type)
    for (etype, eid), agg in _cache.items():
        if etype != entity_type:
            continue
        # Drop curses/status/event/token cards (not reward-pickable) and
        # fully-modded ids (in no official catalog) of any type.
        if eid in excluded_cards or (official and eid not in official):
            continue
        # Solo views drop co-op-only cards: a Demonic Shield in a "solo" run is
        # console-tampered data, not a legitimate solo pick (issue reported on
        # the zhs metrics page).
        if eid in solo_excluded_cards:
            continue
        # Character view: one merged row per entity. Bracketed views fold
        # from the cube's character axis (the fossil bracket cells are gone
        # per the fallback ruling); the all-runs view reads the live
        # store-overlaid split. Score + Win% only — Elo/Pick%/per-act
        # aren't tracked per character — and no base/upg split either.
        if character:
            if use_bracket:
                cb_pw = ((_char_fold or {}).get(eid) or {}).get(character)
                cb = {"picks": cb_pw[0], "wins": cb_pw[1]} if cb_pw else None
            else:
                cb = (agg.get("by_character") or {}).get(character)
            if not cb or not cb.get("picks"):
                continue
            rows.append(
                _row(
                    eid,
                    cb.get("picks", 0),
                    cb.get("wins", 0),
                    elo=None,
                    offered=0,
                    picked=0,
                    off_act=z3,
                    pick_act=z3,
                    upgraded=False,
                )
            )
            continue
        if use_bracket:
            # Bracket views stay merged (no base/upg split is tracked per bracket).
            data = (agg.get("brackets") or {}).get(bracket)
            if not data:
                continue
            rows.append(
                _row(
                    eid,
                    data.get("picks", 0),
                    data.get("wins", 0),
                    elo=_live_elo(agg, eid, data.get("elo")),
                    offered=data.get("offered", 0),
                    picked=data.get("picked", 0),
                    off_act=data.get("off_act") or z3,
                    pick_act=data.get("pick_act") or z3,
                    upgraded=False,
                )
            )
            continue
        # All-runs view: split cards into base + "+" rows. Reward Pick%/per-act
        # only exist for the base card (reward screens never offer the upgraded
        # version). Elo differs by row: the base row carries the card-reward
        # Codex Elo, the "+" row carries the Upgrade Elo from Smith decisions.
        if entity_type == "cards" and ("base" in agg or "upg" in agg):
            base = agg.get("base") or {"picks": 0, "wins": 0}
            rows.append(
                _row(
                    eid,
                    base["picks"],
                    base["wins"],
                    elo=_live_elo(agg, eid, agg.get("elo")),
                    offered=agg.get("offered", 0),
                    picked=agg.get("picked", 0),
                    off_act=agg.get("off_act") or z3,
                    pick_act=agg.get("pick_act") or z3,
                    upgraded=False,
                )
            )
            upg = agg.get("upg")
            if upg and upg.get("picks", 0) > 0:
                # Reward screens never offer the upgraded card, so the "+" row
                # has no reward Pick%/per-act; its Elo is the Upgrade Elo (which
                # cards players choose to Smith), not the base card's reward Elo.
                rows.append(
                    _row(
                        eid,
                        upg["picks"],
                        upg["wins"],
                        elo=upg.get("elo"),
                        offered=0,
                        picked=0,
                        off_act=z3,
                        pick_act=z3,
                        upgraded=True,
                    )
                )
        else:
            rows.append(
                _row(
                    eid,
                    agg.get("picks", 0),
                    agg.get("wins", 0),
                    elo=_live_elo(agg, eid, agg.get("elo")),
                    offered=agg.get("offered", 0),
                    picked=agg.get("picked", 0),
                    off_act=agg.get("off_act") or z3,
                    pick_act=agg.get("pick_act") or z3,
                    upgraded=False,
                    agg=agg,
                )
            )
    return {
        "entity_type": entity_type,
        "bracket": bracket,
        "character": character,
        "baseline_win_rate": round(baseline * 100, 1),
        "total_runs": total_runs,
        "total_seats": total_seats,
        "total_wins": (lake_fold or {}).get("total_wins")
        or (_global_totals.get("total_wins") if not use_bracket else None),
        "data_through": (lake_fold or {}).get("data_through"),
        "character_runs": character_runs,
        "character_wins": character_wins,
        "rows": rows,
    }


def _upgraded_row(eid, upg, baseline, prior, seats, elo=None) -> dict | None:
    """The "+" row of a bracket's card table: seats holding an upgraded
    copy. Reward screens never offer the upgraded card, so it carries no
    pick rate, its Elo is the bracket's upgrade Elo when one is fit, and
    lift is only known for the merged row."""
    if not upg or not upg.get("picks"):
        return None
    picks, wins = upg["picks"], upg["wins"]
    score = _compute_score(wins, picks, baseline, prior)
    return {
        "id": eid,
        "upgraded": True,
        "score": score,
        "tier": _score_to_tier(score),
        "elo": elo,
        "win_rate": upg["win_rate"],
        "win_rate_ci": upg["win_rate_ci"],
        "pick_rate": None,
        "hold_rate": round(picks / seats * 100, 1) if seats else None,
        "lift": None,
        "lift_n": 0,
        "picks": picks,
        "wins": wins,
        "losses": picks - wins,
        "offered": 0,
        "picked": 0,
        "pick_rate_by_act": [None] * _ACT_BUCKETS,
    }


def _levels_block(counts) -> dict | None:
    """Base and upgraded holders of one card, each with its own win rate.
    None when the cube carries no split for it."""
    if not counts:
        return None
    base_p, base_w, upg_p, upg_w = (int(v) for v in padded_counts(counts, 4))
    if not base_p and not upg_p:
        return None
    return {
        "base": _wax_block([base_p, base_w]),
        "upgraded": _wax_block([upg_p, upg_w]),
    }


def _wax_block(counts) -> dict | None:
    if not counts or not counts[0]:
        return None
    picks, wins = int(counts[0]), int(counts[1])
    return {
        "picks": picks,
        "wins": wins,
        "win_rate": round(wins / picks * 100, 1),
        "win_rate_ci": wilson_interval(wins, picks),
    }


def _removed_fields(removed, picks) -> tuple[int | None, float | None]:
    """(removed, removed_rate) for one relic block: seats where the relic
    left before run end over seats that ever held it, in percent. None
    when the store predates the counter."""
    if removed is None:
        return None, None
    removed = int(removed)
    return removed, (round(removed / picks * 100, 1) if picks else None)


def _section_table(name: str, bracket: str) -> dict[str, Any] | None:
    from . import lake_stats

    bracket = ensure_known_bracket(bracket)
    getter = {
        "shops": lake_stats.shop_bracket_fold,
        "events": lake_stats.event_bracket_fold,
        "campfires": lake_stats.campfire_bracket_fold,
    }[name]
    try:
        return getter(bracket)
    except Exception:
        logger.warning("lake %s fold failed", name, exc_info=True)
        return None


def get_shop_metrics_table(bracket: str = "all") -> dict[str, Any]:
    """Shop shelf rows for one bracket: how often each card, relic and
    potion was seen on a shelf, how often it was bought, and how the
    seats that bought it fared."""
    fold = _section_table("shops", bracket)
    rows: list[dict[str, Any]] = []
    if fold:
        official = {t: _official_entity_ids(t) for t in ("cards", "relics", "potions")}
        for etype, ids in (fold["rows"] or {}).items():
            allowed = official.get(etype) or frozenset()
            for eid, counts in ids.items():
                seen, bought, wins_b, n_exp, wins_exp, exp_sum = padded_counts(
                    counts, 6
                )
                if allowed and eid not in allowed:
                    continue
                rows.append(
                    {
                        "entity_type": etype,
                        "id": eid,
                        "seen": seen,
                        "bought": bought,
                        "buy_rate": round(bought / seen * 100, 1) if seen else None,
                        "wins": wins_b,
                        "win_rate": round(wins_b / bought * 100, 1) if bought else None,
                        "win_rate_ci": wilson_interval(wins_b, bought),
                        "lift": lift_of(n_exp, wins_exp, exp_sum),
                        "lift_n": n_exp,
                    }
                )
    return {
        "bracket": bracket or "all",
        "total_runs": (fold or {}).get("total_runs", 0),
        "total_seats": (fold or {}).get("total_seats", 0),
        "total_wins": (fold or {}).get("total_wins", 0),
        "data_through": (fold or {}).get("data_through"),
        "rows": rows,
    }


def get_event_metrics_table(bracket: str = "all") -> dict[str, Any]:
    """Event option rows for one bracket: how often each option was taken,
    its share of the event's choices, and how the seats that took it
    fared."""
    fold = _section_table("events", bracket)
    rows: list[dict[str, Any]] = []
    if fold:
        official = _official_event_options()
        for event, options in (fold["rows"] or {}).items():
            allowed = official.get(event) if official else None
            if official and allowed is None:
                continue
            kept = {
                option: counts
                for option, counts in options.items()
                if not allowed or option in allowed
            }
            total = sum(padded_counts(c, 5)[0] for c in kept.values())
            for option, counts in kept.items():
                chosen, wins, n_exp, wins_exp, exp_sum = padded_counts(counts, 5)
                rows.append(
                    {
                        "event": event,
                        "option": option,
                        "chosen": chosen,
                        "share": round(chosen / total * 100, 1) if total else None,
                        "wins": wins,
                        "win_rate": round(wins / chosen * 100, 1) if chosen else None,
                        "win_rate_ci": wilson_interval(wins, chosen),
                        "lift": lift_of(n_exp, wins_exp, exp_sum),
                        "lift_n": n_exp,
                    }
                )
    return {
        "bracket": bracket or "all",
        "total_runs": (fold or {}).get("total_runs", 0),
        "total_seats": (fold or {}).get("total_seats", 0),
        "total_wins": (fold or {}).get("total_wins", 0),
        "data_through": (fold or {}).get("data_through"),
        "rows": rows,
    }


def _rest_site_names(lang: str) -> dict[str, str]:
    try:
        from .data_service import load_rest_site_options

        return {
            (o.get("id") or "").upper(): o["name"]
            for o in load_rest_site_options(lang)
            if o.get("id") and o.get("name")
        }
    except Exception:
        return {}


def get_campfire_metrics_table(
    bracket: str = "all", lang: str = "eng"
) -> dict[str, Any]:
    """Rest-site choice rows for one bracket: how often each action was
    taken, its share of all campfire choices, the share taken below half
    HP, and how the seats that took it fared. `name` is the option's title
    in `lang` (English when untranslated, the id when unknown)."""
    fold = _section_table("campfires", bracket)
    rows: list[dict[str, Any]] = []
    if fold:
        official = _official_rest_site_ids()
        names = _rest_site_names(lang)
        if lang != "eng":
            names = {**_rest_site_names("eng"), **names}
        choices = {
            choice: counts
            for choice, counts in (fold["rows"] or {}).items()
            if not official or choice in official
        }
        total = sum(padded_counts(c, 6)[0] for c in choices.values())
        for choice, counts in choices.items():
            chosen, wins, low, n_exp, wins_exp, exp_sum = padded_counts(counts, 6)
            rows.append(
                {
                    "choice": choice,
                    "name": names.get(choice) or choice.title(),
                    "chosen": chosen,
                    "share": round(chosen / total * 100, 1) if total else None,
                    "wins": wins,
                    "win_rate": round(wins / chosen * 100, 1) if chosen else None,
                    "win_rate_ci": wilson_interval(wins, chosen),
                    "lift": lift_of(n_exp, wins_exp, exp_sum),
                    "lift_n": n_exp,
                    "low_hp_share": round(low / chosen * 100, 1) if chosen else None,
                }
            )
    return {
        "bracket": bracket or "all",
        "total_runs": (fold or {}).get("total_runs", 0),
        "total_seats": (fold or {}).get("total_seats", 0),
        "total_wins": (fold or {}).get("total_wins", 0),
        "data_through": (fold or {}).get("data_through"),
        "rows": rows,
    }


def get_upgrade_metrics_table(
    bracket: str = "all", character: str | None = None
) -> dict[str, Any]:
    """Smith rankings for one bracket: per card, its Upgrade Elo (fitted
    over Smith choices, the card upgraded beating the rest of the
    upgradeable deck), how often it was the card upgraded at a Smith, and
    the win rate of those runs. A bracket with a game version part is
    UnknownBracket: Smith choices are not split by version."""
    from . import lake_stats

    parsed = lake_stats._parse_lake_bracket(bracket)
    if parsed is None or parsed[3] is not None:
        raise UnknownBracket(bracket)
    mode, player, skill, _version = parsed
    character = (character or "").strip().upper() or None

    elo_map = lake_stats.bracket_elo_for(bracket, "upg", character)
    if elo_map is None:
        if character:
            elo_map = {}
        else:
            hit = lake_stats.entity_store_with_mtime()
            cards = ((hit[1] if hit else {}).get("entities") or {}).get("cards") or {}
            elo_map = {
                cid: agg["upg"]["elo"]
                for cid, agg in cards.items()
                if (agg.get("upg") or {}).get("elo") is not None
            }
    store = lake_stats.upgrade_store_with_mtime()
    cells = (store[1] if store else {}).get("cells") or {}
    counts = lake_stats.fold_smith_counts(cells, mode, player, skill, character)

    official = _official_entity_ids("cards")
    rows = []
    for cid in set(elo_map) | set(counts):
        if official and cid not in official:
            continue
        picks, wins = counts.get(cid, (0, 0))
        rows.append(
            {
                "id": cid,
                "elo": elo_map.get(cid),
                "picks": picks,
                "wins": wins,
                "win_rate": round(wins / picks * 100, 1) if picks else None,
                "win_rate_ci": wilson_interval(wins, picks),
            }
        )
    rows.sort(key=lambda r: (r["elo"] is None, -(r["elo"] or 0), -r["picks"], r["id"]))
    return {
        "bracket": bracket or "all",
        "character": character,
        "total_smiths": sum(r["picks"] for r in rows),
        "data_through": (store[1] if store else {}).get("data_through"),
        "rows": rows,
    }


def get_top_entities_for_character(
    entity_type: str, character: str, limit: int = 5
) -> list[dict[str, Any]]:
    """Most-picked entities of one type for a single character.

    Scans the per-entity `by_character` breakdown and ranks by that
    character's pick count, e.g. the cards Ironclad runs include most
    often. Score is the same Bayesian-shrunk metric, computed from the
    character's own wins/picks against the type baseline.
    """
    _maybe_rebuild()
    char = character.upper()
    baseline = _type_baseline(entity_type)
    official = _official_entity_ids(entity_type)
    excluded = _non_reward_card_ids() if entity_type == "cards" else frozenset()
    rows: list[dict[str, Any]] = []
    for (etype, eid), agg in _cache.items():
        if etype != entity_type:
            continue
        if eid in excluded or (official and eid not in official):
            continue
        cstats = agg["by_character"].get(char)
        if not cstats or cstats["picks"] <= 0:
            continue
        picks = cstats["picks"]
        wins = cstats["wins"]
        rows.append(
            {
                "entity_id": eid,
                "picks": picks,
                "wins": wins,
                "win_rate": round(wins / picks * 100, 1) if picks else 0.0,
                "score": _compute_score(wins, picks, baseline),
            }
        )
    rows.sort(key=lambda r: r["picks"], reverse=True)
    return rows[:limit]


def get_entity_stats(entity_type: str, entity_id: str) -> dict[str, Any] | None:
    """Public accessor — returns the aggregate for one entity or None.

    Triggers a cache rebuild if the existing one is stale. First call
    blocks while the initial build runs (a few seconds at current run
    counts); subsequent calls within the TTL window are O(1).
    """
    # Tokens can't be obtained in the official game, so any aggregate for them is
    # mod-only noise. Report no data (the endpoint renders a zero-filled stub).
    if entity_type == "cards" and entity_id.upper() in _token_card_ids():
        return None
    # Same for a fully-modded id (in no official catalog). Fail open on an
    # unreadable catalog so a transient read failure can't blank real entities.
    official = _official_entity_ids(entity_type)
    if official and entity_id.upper() not in official:
        return None
    _maybe_rebuild()
    key = (entity_type, entity_id.upper())
    agg = _cache.get(key)
    if agg is None:
        return None
    picks = agg["picks"]
    wins = agg["wins"]

    def _shape_chars(char_map: dict) -> list[dict]:
        return [
            {
                "character": ch,
                "picks": s["picks"],
                "wins": s["wins"],
                "win_rate": round(s["wins"] / s["picks"] * 100, 1)
                if s["picks"]
                else 0.0,
            }
            for ch, s in sorted(
                (char_map or {}).items(),
                key=lambda kv: kv[1]["picks"],
                reverse=True,
            )
        ]

    by_character = _shape_chars(agg["by_character"])
    total_runs = _global_totals["total_runs"]
    all_seats = _global_totals.get("total_seats") or total_runs
    baseline = _type_baseline(entity_type)
    try:
        from . import lake_stats

        all_fold = lake_stats.entity_bracket_fold(entity_type, "all") or {}
    except Exception:
        logger.warning("lake all-runs fold failed", exc_info=True)
        all_fold = {}
    all_entry = (all_fold.get("entries") or {}).get(key[1]) or []
    fold_seats = all_fold.get("total_seats") or 0
    all_removed = all_fold.get("removed")
    top_removed = top_removed_rate = None
    if entity_type == "relics":
        top_removed, top_removed_rate = _removed_fields(
            all_removed.get(key[1], 0) if all_removed is not None else None, picks
        )

    def _lift_block(counts, seats: int) -> dict[str, Any]:
        """Lift-family keys for one bracket block, from a cube fold entry;
        empty counts and unknown seats yield the null/0 fallback shape."""
        p, w, n_exp, wins_exp, exp_sum = padded_counts(counts, 5)
        return {
            "lift": lift_of(n_exp, wins_exp, exp_sum),
            "lift_n": n_exp,
            "win_rate_ci": wilson_interval(w, p),
            "hold_rate": round(p / seats * 100, 1) if seats else None,
        }

    # Per-bracket breakdown for the entity detail page: All + A10 + the win-rate
    # skill tiers, each with Win%, Codex Elo, picks, and Codex Score (graded
    # against that bracket's own baseline). Elo is card-reward only, so it's null
    # for relics/potions and for non-offered cards. Brackets with no data in
    # this entity are omitted.
    agg_brackets = agg.get("brackets") or {}
    brackets: dict[str, Any] = {
        "all": {
            "picks": picks,
            "removed": top_removed,
            "removed_rate": top_removed_rate,
            "wins": wins,
            "win_rate": round(wins / picks * 100, 1) if picks else 0.0,
            "elo": agg.get("elo"),
            "score": _compute_score(wins, picks, baseline),
            # Pick rate within the bracket: picks / runs in that bracket, so the
            # detail page can re-scope it instead of always dividing by the
            # global run count.
            "total_runs": total_runs,
            "baseline_win_rate": round(baseline * 100, 1),
            "pick_rate": round(picks / all_seats * 100, 1) if all_seats else 0.0,
            **_lift_block(all_entry, fold_seats),
            # "All" reuses the global per-character split.
            "by_character": by_character,
        }
    }
    # Skill tiers first (they carry per-character splits), then the player
    # counts and player x skill composites (picks/wins only) so the detail
    # page can filter by co-op size like the metrics table does.
    # Version slices (bare "v0.108.0" and composed "a10:v0.108.0") ride the
    # same agg dict; without them the entity-page version picker changed the
    # bracket to a key the payload never carried and silently fell back to
    # all-runs.
    import re

    version_keys = sorted(
        k
        for k in agg_brackets
        if re.match(r"^v\d", k.rpartition(":")[2]) and agg_brackets[k].get("picks")
    )
    for ck in (
        "a10",
        "wr30",
        "wr50",
        "wr75",
        *_PLAYER_BRACKETS,
        *_COMPOSITE_BRACKETS,
        *version_keys,
    ):
        cd = agg_brackets.get(ck)
        if not cd:
            continue
        cp = cd.get("picks", 0)
        cw = cd.get("wins", 0)
        cbase = _bracket_baselines.get(ck, {}).get(entity_type, _baseline_win_rate())
        ctot = _bracket_totals.get(ck, {}).get("total_runs", 0)
        brackets[ck] = {
            "picks": cp,
            "wins": cw,
            "win_rate": round(cw / cp * 100, 1) if cp else 0.0,
            "elo": cd.get("elo"),
            "score": _compute_score(
                cw,
                cp,
                cbase,
                _bracket_prior(ctot) if entity_type == "relics" else None,
            ),
            "total_runs": ctot,
            "baseline_win_rate": round(cbase * 100, 1),
            "pick_rate": round(cp / ctot * 100, 1) if ctot else 0.0,
            "lift": None,
            "lift_n": 0,
            "win_rate_ci": None,
            "hold_rate": None,
            "by_character": _shape_chars(cd.get("by_character") or {}),
        }
        if entity_type == "relics":
            brackets[ck]["removed"], brackets[ck]["removed_rate"] = _removed_fields(
                cd.get("removed"), cp
            )
    # Live overlay: every bracket cell the cube can fold replaces the
    # frozen snapshot's number (the retired rebuilder left agg_brackets
    # permanently stale — a card page showed a weeks-old 82.1% next to the
    # live path's 89.5%, 2026-08-29). Character splits ride along from the
    # fossil where present (the cube has no per-character cells), and the
    # version keys come from the cube so new patches appear without a
    # snapshot rebuild. Skill brackets read the store's per-bracket Elo.
    if True:
        try:
            from . import lake_stats

            eid = key[1]
            lake_versions = lake_stats.cube_versions()
            lake_keys = [
                "a10",
                "wr30",
                "wr50",
                "wr75",
                *_PLAYER_BRACKETS,
                *_COMPOSITE_BRACKETS,
                *lake_versions,
                *(f"a10:{v}" for v in lake_versions),
            ]
            for ck in lake_keys:
                fold = lake_stats.entity_bracket_fold(entity_type, ck)
                if not fold:
                    continue
                pw = (fold.get("entries") or {}).get(eid)
                if not pw or not pw[0]:
                    # The live corpus says this entity has no picks in the
                    # bracket; a lingering fossil cell would resurrect them.
                    brackets.pop(ck, None)
                    continue
                cp, cw = int(pw[0]), int(pw[1])
                base_p = sum(x[0] for x in fold["entries"].values())
                base_w = sum(x[1] for x in fold["entries"].values())
                cbase = (base_w / base_p) if base_p else _baseline_win_rate()
                ctot = fold["total_runs"]
                cseats = fold.get("total_seats") or ctot
                celo = None
                if entity_type == "cards":
                    bmap = lake_stats.bracket_elo_for(ck)
                    celo = bmap.get(eid) if bmap is not None else agg.get("elo")
                elif entity_type == "relics":
                    bmap = lake_stats.bracket_elo_for(ck, "relics")
                    celo = bmap.get(eid) if bmap is not None else agg.get("elo")
                try:
                    cfold = lake_stats.entity_character_fold(entity_type, ck)
                except Exception:
                    cfold = None
                chars = (cfold or {}).get(eid) or {}
                by_char_rows = [
                    {
                        "character": ch2,
                        "picks": pw2[0],
                        "wins": pw2[1],
                        "win_rate": round(pw2[1] / pw2[0] * 100, 1) if pw2[0] else 0.0,
                    }
                    for ch2, pw2 in sorted(
                        chars.items(), key=lambda kv: kv[1][0], reverse=True
                    )
                ]
                brackets[ck] = {
                    "picks": cp,
                    "wins": cw,
                    "win_rate": round(cw / cp * 100, 1) if cp else 0.0,
                    "elo": celo,
                    "score": _compute_score(
                        cw,
                        cp,
                        cbase,
                        _bracket_prior(ctot) if entity_type == "relics" else None,
                    ),
                    "total_runs": ctot,
                    "baseline_win_rate": round(cbase * 100, 1),
                    "pick_rate": round(cp / cseats * 100, 1) if cseats else 0.0,
                    **_lift_block(pw, cseats),
                    "by_character": by_char_rows,
                }
                if entity_type == "cards":
                    brackets[ck]["levels"] = _levels_block(
                        (fold.get("levels") or {}).get(eid)
                    )
                if entity_type == "relics":
                    rmap = fold.get("removed")
                    brackets[ck]["removed"], brackets[ck]["removed_rate"] = (
                        _removed_fields(
                            rmap.get(eid, 0) if rmap is not None else None, cp
                        )
                    )
        except Exception:
            logger.warning("lake bracket overlay failed", exc_info=True)
    all_levels = None
    if entity_type == "cards":
        base_agg = agg.get("base") or {}
        upg_agg = agg.get("upg") or {}
        all_levels = _levels_block(
            [
                base_agg.get("picks", 0),
                base_agg.get("wins", 0),
                upg_agg.get("picks", 0),
                upg_agg.get("wins", 0),
            ]
        )
        brackets["all"]["levels"] = all_levels
    return {
        "entity_type": entity_type,
        "entity_id": entity_id.upper(),
        "picks": picks,
        "wins": wins,
        "win_rate": round(wins / picks * 100, 1) if picks else 0.0,
        "pick_rate": round(picks / all_seats * 100, 1) if all_seats else 0.0,
        "removed": top_removed,
        "removed_rate": top_removed_rate,
        **_lift_block(all_entry, fold_seats),
        "total_runs": total_runs,
        "total_seats": all_seats,
        "baseline_win_rate": round(baseline * 100, 1),
        "score": _compute_score(wins, picks, baseline),
        "elo": agg.get("elo"),
        "brackets": brackets,
        **({"levels": all_levels} if entity_type == "cards" else {}),
        "by_character": by_character,
        "last_submitted_at": agg["last_submitted_at"],
        "last_run_hash": agg["last_run_hash"],
    }
