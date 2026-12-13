"""Shared cache and prewarm for the /api/runs/metrics tables.

Each finished table is kept in Redis as its response text, stamped with
the lake files it was folded from, so both workers serve it without
folding or encoding again until the ingest publishes new data. After a
worker loads a new generation, one worker across the pool builds the
tables the stats pages open most.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from typing import Any, Iterator

from . import cache, cache_stamp

logger = logging.getLogger(__name__)

ENTITY_KINDS = ("cards", "relics", "potions")
SECTION_KINDS = ("shops", "events", "campfires")
KINDS = ENTITY_KINDS + SECTION_KINDS
UPGRADES = "upgrades"

TTL_SECONDS = 8 * 60 * 60
_REFRESH_BELOW_SECONDS = 2 * 60 * 60
_DONE_TTL_SECONDS = TTL_SECONDS - 60 * 60
_LOCK_TTL_SECONDS = 180
_DONE = "done"

PREWARM_PLAYERS = ("", "solo", "2p", "3p", "4p")
PREWARM_SKILLS = ("", "a10", "wr30", "wr50", "wr75")
PREWARM_MODES = ("", "standard")
DEFAULT_BRACKET = "solo:standard"
DEFAULT_LANG = "eng"

Target = tuple[str, str, str | None, str | None]


def key(
    kind: str, bracket: str, character: str | None = None, lang: str | None = None
) -> str:
    return f"metrics:{kind}:{bracket}:{character or ''}:{lang or ''}"


def _character(character: str | None) -> str | None:
    return (character or "").strip().upper() or None


def stamp(kind: str, bracket: str, character: str | None, loaded: bool) -> str | None:
    """Stamp for one table: the entity cube it folds, the entity store for
    the card, relic and potion tables, the community file a character view
    reads its run totals from, and the beta catalog that decides which ids
    are official. The files on disk for a read, what this worker has
    loaded for a write. None when any of them is missing."""
    from . import lake_stats, official_content, run_entity_stats

    try:
        if kind == UPGRADES:
            if loaded:
                parts: list[Any] = [
                    (lake_stats.entity_store_with_mtime() or (None,))[0],
                    (lake_stats.upgrade_store_with_mtime() or (None,))[0],
                ]
            else:
                parts = [
                    lake_stats.entity_store_disk_mtime(),
                    lake_stats.upgrade_store_disk_mtime(),
                ]
        elif loaded:
            parts = [lake_stats._cube_sig()]
        else:
            parts = [lake_stats.entity_cube_disk_sig()]
        if kind in ENTITY_KINDS:
            if loaded:
                run_entity_stats.kick_snapshot_load()
                parts.append(run_entity_stats.lake_overlay_generation())
            else:
                parts.append(lake_stats.entity_store_disk_mtime())
            if _character(character):
                parts.append(lake_stats.community_source_mtime(bracket, loaded))
        if any(part is None for part in parts):
            return None
        parts.append(official_content._current_beta())
    except Exception:
        return None
    return cache_stamp.release_stamp("|".join(repr(part) for part in parts))


def table(
    kind: str, bracket: str, character: str | None = None, lang: str | None = None
) -> dict[str, Any]:
    from . import run_entity_stats

    if kind in ENTITY_KINDS:
        return run_entity_stats.get_entity_metrics_table(kind, bracket, character)
    if kind == UPGRADES:
        return run_entity_stats.get_upgrade_metrics_table(bracket, character)
    if kind == "shops":
        return run_entity_stats.get_shop_metrics_table(bracket)
    if kind == "events":
        return run_entity_stats.get_event_metrics_table(bracket)
    return run_entity_stats.get_campfire_metrics_table(bracket, lang or DEFAULT_LANG)


def encode(value: Any) -> str:
    """The text FastAPI's default JSON response would send for `value`."""
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def cached(
    kind: str, bracket: str, character: str | None = None, lang: str | None = None
) -> str | None:
    character = _character(character)
    return cache_stamp.get_text(
        key(kind, bracket, character, lang),
        stamp(kind, bracket, character, loaded=False),
    )


def _render(
    kind: str,
    bracket: str,
    character: str | None,
    lang: str | None,
    client: Any = None,
) -> tuple[str, bool]:
    from . import run_entity_stats

    built_from = stamp(kind, bracket, character, loaded=True)
    text = encode(table(kind, bracket, character, lang))
    stored = (
        built_from is not None
        and run_entity_stats.snapshot_loaded()
        and built_from == stamp(kind, bracket, character, loaded=False)
    )
    if stored:
        cache_stamp.put_text(
            key(kind, bracket, character, lang), text, built_from, TTL_SECONDS, client
        )
    return text, stored


def render(
    kind: str, bracket: str, character: str | None = None, lang: str | None = None
) -> str:
    """Build one table and return its response text, storing it when this
    worker built it from the files now on disk. A worker still serving the
    previous generation, or one whose snapshot is not loaded yet, stores
    nothing."""
    return _render(kind, bracket, _character(character), lang)[0]


def body(
    kind: str, bracket: str, character: str | None = None, lang: str | None = None
) -> str:
    """Response text for one table: from Redis while its data is unchanged,
    else built and stored."""
    hit = cached(kind, bracket, character, lang)
    return hit if hit is not None else render(kind, bracket, character, lang)


def _main_version() -> str | None:
    """The game patch the main catalog is on, from the newest site changelog
    that carried a game update."""
    from . import data_service

    newest: tuple[str, str] | None = None
    try:
        paths = list((data_service._resolve_base(None) / "changelogs").glob("*.json"))
    except OSError:
        return None
    for path in paths:
        try:
            with open(path, "r", encoding="utf-8") as f:
                log = json.load(f)
        except (OSError, ValueError):
            continue
        patch = str(log.get("game_patch") or "").strip()
        date = str(log.get("date") or "")
        if patch and (newest is None or date > newest[0]):
            newest = (date, patch if patch.startswith("v") else f"v{patch}")
    return newest[1] if newest else None


def prewarm_versions() -> list[str]:
    """Version parts to prewarm besides "every patch": the main and beta
    versions when the cube carries them, else its newest version."""
    from . import data_service, lake_stats

    offered = lake_stats.cube_versions()
    wanted = [_main_version(), data_service.get_beta_version()]
    out = [v for v in dict.fromkeys(wanted) if v and v in offered]
    return out or offered[:1]


def _combine(player: str, skill: str, mode: str, version: str) -> str:
    return ":".join(p for p in (player, skill, mode, version) if p) or "all"


def prewarm_brackets() -> list[str]:
    """Bracket keys as the stats pages' picker composes them: every player
    and skill pill, with and without the standard mode, for every patch and
    for each prewarmed version. The page default leads."""
    keys = [
        _combine(player, skill, mode, version)
        for version in ("", *prewarm_versions())
        for mode in PREWARM_MODES
        for player in PREWARM_PLAYERS
        for skill in PREWARM_SKILLS
    ]
    return list(dict.fromkeys([DEFAULT_BRACKET, *keys]))


def prewarm_targets() -> Iterator[Target]:
    """(kind, bracket, character, lang) for every table the prewarm builds:
    all six tables per bracket, plus the card table of each character."""
    from .official_content import official_characters_ordered

    characters = official_characters_ordered()
    for bracket in prewarm_brackets():
        for kind in KINDS:
            yield (kind, bracket, None, DEFAULT_LANG if kind == "campfires" else None)
        for character in characters:
            yield ("cards", bracket, character, None)


def _generation() -> str | None:
    """One value naming everything the prewarmed tables are built from, as
    this worker has it loaded. None until the cube and store are loaded."""
    from . import lake_stats, official_content, run_entity_stats

    cube = lake_stats._cube_sig()
    run_entity_stats.kick_snapshot_load()
    store = run_entity_stats.lake_overlay_generation()
    if cube is None or store is None:
        return None
    parts = (
        cube,
        store,
        lake_stats.community_source_mtime("all", loaded=True),
        lake_stats.community_source_mtime(DEFAULT_BRACKET, loaded=True),
        official_content._current_beta(),
        os.environ.get("GIT_SHA", ""),
    )
    return hashlib.sha1(repr(parts).encode()).hexdigest()[:20]


def _enabled() -> bool:
    return os.environ.get("METRICS_PREWARM", "on").strip().lower() not in (
        "off",
        "0",
        "false",
        "no",
    )


_thread: threading.Thread | None = None
_thread_lock = threading.Lock()


def maybe_prewarm() -> bool:
    """Start the prewarm on a background thread when this worker has a
    generation loaded that no worker has finished or is working on. Called
    from the lake warmer every tick; never raises. True when it started."""
    global _thread
    try:
        if not _enabled() or not cache.enabled():
            return False
        with _thread_lock:
            if _thread is not None and _thread.is_alive():
                return False
            client = cache.background_client()
            generation = _generation()
            if client is None or generation is None:
                return False
            name = f"metrics:prewarm:{generation}"
            token = cache_stamp.new_token()
            if not client.set(name, token, nx=True, ex=_LOCK_TTL_SECONDS):
                return False
            _thread = threading.Thread(
                target=_run,
                args=(client, name, token, generation),
                daemon=True,
                name="metrics-prewarm",
            )
            _thread.start()
        return True
    except Exception:
        logger.warning("metrics prewarm not started", exc_info=True)
        return False


def _run(client: Any, name: str, token: str, generation: str) -> None:
    try:
        started = time.monotonic()
        counts = prewarm(client, name, token, generation)
        if counts is None:
            if client.get(name) == token:
                client.delete(name)
            logger.info("metrics prewarm stopped early for %s", generation)
            return
        client.set(name, _DONE, ex=_DONE_TTL_SECONDS)
        logger.info(
            "metrics prewarm: built %d, kept %d, skipped %d, failed %d in %.0fs",
            counts["built"],
            counts["kept"],
            counts["skipped"],
            counts["failed"],
            time.monotonic() - started,
        )
    except Exception:
        logger.warning("metrics prewarm failed", exc_info=True)


def prewarm(
    client: Any, name: str, token: str, generation: str, pause: bool = True
) -> dict[str, int] | None:
    """Build and store every prewarm target that is not already stored for
    this generation with time to spare. Sleeps as long as each build took
    so request threads get at least half the worker. None when another
    worker took the lock, new data arrived mid-run, or this worker is not
    serving the files on disk yet."""
    from . import lake_stats

    counts = {"built": 0, "kept": 0, "skipped": 0, "failed": 0}
    for kind, bracket, character, lang in prewarm_targets():
        if client.get(name) != token or _generation() != generation:
            return None
        client.expire(name, _LOCK_TTL_SECONDS)
        current = stamp(kind, bracket, character, loaded=False)
        if current is None:
            counts["skipped"] += 1
            continue
        if (
            cache_stamp.text_ttl(key(kind, bracket, character, lang), current, client)
            > _REFRESH_BELOW_SECONDS
        ):
            counts["kept"] += 1
            continue
        began = time.monotonic()
        try:
            with lake_stats.uncached_folds():
                stored = _render(kind, bracket, character, lang, client)[1]
        except Exception:
            counts["failed"] += 1
            logger.warning(
                "metrics prewarm: %s %s %s failed",
                kind,
                bracket,
                character or "",
                exc_info=True,
            )
        else:
            if not stored:
                return None
            counts["built"] += 1
        if pause:
            time.sleep(min(2.0, max(0.05, time.monotonic() - began)))
    return counts
