"""Community / fun stats aggregated from run blobs.

These are the light, shareable numbers (the kind Mega Crit run in their
"Spire Stats" newsletter): per-event player decision breakdowns, what kills
players most, headline totals, and a few records / quirks.

The heavy lifting piggybacks on the single run-file walk in
``run_entity_stats._build_cache_data`` so we never read the 100k+ run blobs
twice. That walk calls :func:`accumulate` per run and :func:`finalize` once,
then stashes the result in the shared Mongo snapshot. This module owns only
the aggregation + display-name resolution; it must not import
``run_entity_stats`` (the dependency runs the other way).
"""

from __future__ import annotations

import logging
import os
import re
from functools import lru_cache
from typing import Any

from .official_content import official_characters_ordered

logger = logging.getLogger(__name__)

# Namespaces stripped off raw ids ("CARD.WISP" -> "WISP",
# "ENCOUNTER.AXEBOTS_NORMAL" -> "AXEBOTS_NORMAL").
_NAMESPACES = frozenset(
    {"CARD", "RELIC", "ENCOUNTER", "EVENT", "POTION", "ENCHANTMENT", "NONE"}
)
_SMITH = "SMITH"
# How many rows to keep in each ranked list (events keeps all, they're finite).
_TOP_N = 15
# Minimum times a relic must have been offered at Ancient screens before its
# take rate is published. Each of the eight ancients draws from its own relic
# pool, so any one relic's offered-count climbs slowly; the default keeps thin
# beta samples out of the in-game tip, but the beta env sets it to 1 so take
# rates show from the first offers (the tip prints "(N offers)" for context).
# `.strip() or "20"` so a docker-compose `${VAR:-}` passthrough (empty string,
# not an absent key) still falls back to the default instead of crashing int("").
MIN_ANCIENT_OFFERS = int(os.getenv("COMMUNITY_ANCIENT_MIN_OFFERS", "").strip() or "20")


def _bare(raw: str | None) -> str | None:
    """Strip a leading namespace token. None for empty / NONE sentinels."""
    if not raw:
        return None
    parts = raw.split(".")
    if len(parts) > 1 and parts[0] in _NAMESPACES:
        bare = ".".join(parts[1:])
    else:
        bare = raw
    if not bare or bare.upper().startswith("NONE"):
        return None
    return bare


def _prettify(raw: str) -> str:
    """Fallback label for an id we couldn't resolve from game data:
    "EXOSKELETONS_NORMAL" -> "Exoskeletons Normal"."""
    return raw.replace("_", " ").title()


def _merge_starter(cid: str | None) -> str | None:
    """Collapse the per-character basics into one entry so most-removed shows
    a single "Strike"/"Defend" instead of STRIKE_IRONCLAD, STRIKE_SILENT, etc."""
    if not cid:
        return cid
    if cid.startswith("STRIKE_"):
        return "STRIKE"
    if cid.startswith("DEFEND_"):
        return "DEFEND"
    return cid


COMMUNITY_VERSION = 1
# Brackets the blob is accumulated per: "all", the exact player-count buckets
# (solo/2p/3p/4p), the A10-gated win-rate ladder, AND their player x skill
# composites (solo:wr50, ...) so the community page can combine co-op size and
# skill at once (like the tier list). Keep the composite keys in sync with
# _COMPOSITE_BRACKETS in run_entity_stats.py.
_PLAYER_BRACKETS = ("solo", "2p", "3p", "4p")
_SKILL_BRACKETS = ("a10", "wr30", "wr50", "wr75")
# Game-mode keys share the single ?bracket= slot (a mode replaces the
# player/skill selection, like daily/custom always did on the entity side).
_MODE_BRACKETS = ("standard", "daily", "custom")
_BLOB_BRACKETS = (
    ["all"]
    + list(_PLAYER_BRACKETS)
    + list(_SKILL_BRACKETS)
    + list(_MODE_BRACKETS)
    + [f"{p}:{c}" for p in _PLAYER_BRACKETS for c in _SKILL_BRACKETS]
)


def _new_acc_one() -> dict[str, Any]:
    """A fresh, mutable accumulator for one full run-file walk (one bracket)."""
    return {
        "total_runs": 0,
        "total_wins": 0,
        "total_abandoned": 0,
        "by_ascension": {},  # asc(int) -> [runs, wins, abandoned]
        "by_character": {},  # char_id -> [runs, wins, abandoned]
        "events": {},  # event_id -> {option_id -> count}
        # (act_index, map_point_type) -> [player_visits, dmg_pct_sum, deaths]. Feeds the
        # in-game map danger tinting (avg HP% lost + death rate per node type per act).
        "map_danger": {},
        "deaths_encounter": {},  # encounter_id -> count
        "deaths_event": {},  # event_id -> count
        # rest-site choice -> [count, wins, low_hp_count]; low = the player was
        # below 50% max HP walking INTO the campfire (previous floor's HP, so a
        # Heal doesn't reclassify itself as a high-HP choice).
        "rest": {},
        "ancient": {},  # relic_id -> [chosen, offered] (the 3-relic offer take-rate)
        "removed": {},  # card_id -> count (purged at a shop/event)
        "char_removes": {},  # char_id -> count (chosen removals, per character)
        "char_asc": {},  # char_id -> {asc(int) -> [runs, wins]} (heatmap)
        "char_rest": {},  # char_id -> {choice -> count}
        "floors": {},  # floors_reached(int) -> [runs, wins] (survival curve)
        "stolen": {},  # card_id -> count (taken by the Thieving Hopper)
        "reward_screens": 0,
        "reward_skips": 0,
        "fastest_win": None,  # (run_time, run_hash)
        "longest_run": None,  # (run_time, run_hash)
        "biggest_deck": None,  # (deck_size, run_hash)
    }


def new_accumulator(recent_versions: tuple | list = ()) -> dict[str, Any]:
    """Per-bracket accumulators; accumulate() folds each run into every content
    bracket it belongs to. `recent_versions` adds one accumulator per game
    version (build_id keys) plus one per bracket x version composite
    ("solo:wr50:v0.107.1"), so the blob serves every combination the
    community page can express ("all:version" collapses to the bare
    version key)."""
    versions = [v for v in recent_versions if v]
    keys = (
        list(_BLOB_BRACKETS)
        + versions
        + [f"{b}:{v}" for b in _BLOB_BRACKETS if b != "all" for v in versions]
    )
    return {b: _new_acc_one() for b in keys}


# Field groups for merging two accumulators (from parallel run-chunk walks).
# `_INT_FIELDS` add; `_LIST_DICT_FIELDS` add element-wise per key; `events` is a
# nested event -> {option -> count}; the counter dicts add per key; the three
# records keep the best (min run_time / max run_time / max deck_size).
_COMMUNITY_INT_FIELDS = (
    "total_runs",
    "total_wins",
    "total_abandoned",
    "reward_screens",
    "reward_skips",
)
# "ancient" belongs here, NOT in the counters: its values became
# [chosen, offered] lists when the take-rate tip shipped, and merging it as
# an int counter is the TypeError that broke every parallel rebuild.
_COMMUNITY_LIST_DICT_FIELDS = (
    "by_ascension",
    "by_character",
    "map_danger",
    "rest",
    "ancient",
    "floors",
)
_COMMUNITY_COUNTER_FIELDS = (
    "deaths_encounter",
    "deaths_event",
    "removed",
    "stolen",
    "char_removes",
)


def merge(dst: dict, src: dict) -> None:
    """Fold accumulator `src` into `dst` (both from new_accumulator()). Called in
    run-chunk order, so records tie-break to the earlier chunk (matching the
    serial walk's first-seen-wins on an exact tie)."""
    for bracket, s in src.items():
        d = dst.get(bracket)
        if d is None:
            dst[bracket] = s
            continue
        for f in _COMMUNITY_INT_FIELDS:
            d[f] += s[f]
        for f in _COMMUNITY_LIST_DICT_FIELDS:
            df = d[f]
            for k, v in s[f].items():
                cur = df.get(k)
                if cur is None:
                    df[k] = list(v)
                else:
                    for i, x in enumerate(v):
                        cur[i] += x
        for f in _COMMUNITY_COUNTER_FIELDS:
            df = d[f]
            for k, v in s[f].items():
                df[k] = df.get(k, 0) + v
        # char_asc: char_id -> {asc -> [runs, wins]}, element-wise adds.
        dca = d.setdefault("char_asc", {})
        for cid, per_asc in s.get("char_asc", {}).items():
            cur_c = dca.setdefault(cid, {})
            for a, v in per_asc.items():
                cur = cur_c.get(a)
                if cur is None:
                    cur_c[a] = list(v)
                else:
                    cur[0] += v[0]
                    cur[1] += v[1]
        # events: event_id -> {option_id -> count}; char_rest merges the same
        # nested-counter way (char_id -> {choice -> count}).
        for nested in ("events", "char_rest"):
            dn = d.setdefault(nested, {})
            for eid, opts in s.get(nested, {}).items():
                cur = dn.setdefault(eid, {})
                for opt, n in opts.items():
                    cur[opt] = cur.get(opt, 0) + n
        # Records: replace only when src is STRICTLY better, so the earlier chunk
        # (already in dst) wins ties, matching the serial walk.
        if s["fastest_win"] is not None and (
            d["fastest_win"] is None or s["fastest_win"][0] < d["fastest_win"][0]
        ):
            d["fastest_win"] = s["fastest_win"]
        if s["longest_run"] is not None and (
            d["longest_run"] is None or s["longest_run"][0] > d["longest_run"][0]
        ):
            d["longest_run"] = s["longest_run"]
        if s["biggest_deck"] is not None and (
            d["biggest_deck"] is None or s["biggest_deck"][0] > d["biggest_deck"][0]
        ):
            d["biggest_deck"] = s["biggest_deck"]


def _count(rec: list, is_win: bool, is_abandoned: bool) -> None:
    """[runs, wins, abandoned]; older cells stored two-element rows."""
    if len(rec) < 3:
        rec.extend([0] * (3 - len(rec)))
    rec[0] += 1
    if is_win:
        rec[1] += 1
    if is_abandoned:
        rec[2] += 1


def _abandoned(rec: list) -> int:
    return rec[2] if len(rec) > 2 else 0


RARITY_SPLIT_EVENTS = ("THE_FUTURE_OF_POTIONS",)


@lru_cache(maxsize=1)
def _potion_rarities() -> dict[str, str]:
    from .data_service import load_potions

    return {
        str(p["id"]).upper(): str(p["rarity_key"]).upper()
        for p in load_potions()
        if p.get("id") and p.get("rarity_key")
    }


def _rarity_option(option_id: str, ps: dict) -> str:
    for raw in ps.get("potion_discarded") or []:
        rarity = _potion_rarities().get(str(raw).split(".")[-1].upper())
        if rarity:
            return f"{option_id}_{rarity}"
    return option_id


def _bump(d: dict, key: Any, n: int = 1) -> None:
    d[key] = d.get(key, 0) + n


def accumulate(
    acc: dict[str, Any],
    blob: dict,
    *,
    brackets,
    run_hash: str,
    is_win: bool,
    character: str,
    ascension: int,
    is_abandoned: bool = False,
) -> None:
    """Fold one run into the sub-accumulator of every bracket it belongs to."""
    for b in brackets:
        sub = acc.get(b)
        if sub is not None:
            _accumulate_one(
                sub,
                blob,
                run_hash=run_hash,
                is_win=is_win,
                character=character,
                ascension=ascension,
                is_abandoned=is_abandoned,
            )


def _accumulate_one(
    acc: dict[str, Any],
    blob: dict,
    *,
    run_hash: str,
    is_win: bool,
    character: str,
    ascension: int,
    is_abandoned: bool = False,
) -> None:
    """Fold one run into ONE bracket's accumulator. Safe on partial/old blobs:
    every field is read defensively so a missing key never aborts the walk."""
    acc["total_runs"] += 1
    if is_win:
        acc["total_wins"] += 1
    if is_abandoned:
        acc["total_abandoned"] += 1

    asc = acc["by_ascension"].setdefault(int(ascension or 0), [0, 0, 0])
    _count(asc, is_win, is_abandoned)
    # Normalize "character.necrobinder" / "NECROBINDER" -> "necrobinder".
    char_id = (character or "unknown").split(".")[-1].lower()
    ch = acc["by_character"].setdefault(char_id, [0, 0, 0])
    _count(ch, is_win, is_abandoned)
    ca = acc["char_asc"].setdefault(char_id, {}).setdefault(int(ascension or 0), [0, 0])
    ca[0] += 1
    if is_win:
        ca[1] += 1
    # players[].id keys the per-floor player_stats rows, so co-op tallies can
    # attribute each player's choices to their own character, not the doc's.
    pid_char = {
        p.get("id"): (p.get("character") or "").split(".")[-1].lower()
        for p in blob.get("players") or []
        if p.get("id") is not None and p.get("character")
    }
    floors_reached = sum(len(a or []) for a in blob.get("map_point_history") or [])
    if floors_reached:
        frec = acc["floors"].setdefault(int(floors_reached), [0, 0])
        frec[0] += 1
        if is_win:
            frec[1] += 1

    # How you died (losses only). killed_by_* are top-level on the blob.
    if not is_win:
        enc = _bare(blob.get("killed_by_encounter"))
        if enc:
            _bump(acc["deaths_encounter"], enc)
        kev = _bare(blob.get("killed_by_event"))
        if kev:
            _bump(acc["deaths_event"], kev)

    # Records. Standard, modifier-free runs only: custom games (Sealed Deck,
    # Hoarder, ...) produce absurd decks and times that would hold the
    # record forever.
    if (blob.get("game_mode") or "standard").lower() == "standard" and not blob.get(
        "modifiers"
    ):
        run_time = blob.get("run_time")
        if isinstance(run_time, (int, float)) and run_time > 0:
            if is_win and (
                acc["fastest_win"] is None or run_time < acc["fastest_win"][0]
            ):
                acc["fastest_win"] = (int(run_time), run_hash)
            if acc["longest_run"] is None or run_time > acc["longest_run"][0]:
                acc["longest_run"] = (int(run_time), run_hash)
        for player in blob.get("players") or []:
            size = len(player.get("deck") or [])
            if size and (acc["biggest_deck"] is None or size > acc["biggest_deck"][0]):
                acc["biggest_deck"] = (size, run_hash)

    # Map danger: per (act, node type), tally visits, HP% lost, and deaths. The death is
    # attributed to the run's final visited node, but only when the blob says the player
    # actually died. Wins carry the "NONE.NONE" sentinel, and abandons name the room the
    # player quit in, so neither counts.
    died = (
        not is_win
        and not (is_abandoned or blob.get("was_abandoned"))
        and bool(
            _bare(blob.get("killed_by_encounter")) or _bare(blob.get("killed_by_event"))
        )
    )
    last_key: tuple[int, str] | None = None
    for act_idx, act_floors in enumerate(blob.get("map_point_history") or []):
        for floor in act_floors or []:
            ptype = (floor.get("map_point_type") or "").lower()
            if not ptype:
                continue
            key = (act_idx, ptype)
            last_key = key
            rec = acc["map_danger"].setdefault(key, [0, 0.0, 0])
            for ps in floor.get("player_stats") or []:
                max_hp = ps.get("max_hp") or 0
                if max_hp <= 0:
                    continue
                dmg = max(0, ps.get("damage_taken") or 0)
                rec[0] += 1
                rec[1] += min(100.0, dmg * 100.0 / max_hp)
    if died and last_key is not None:
        acc["map_danger"][last_key][2] += 1

    # Per-floor choices. rest_last_hp carries each player's HP across floors so a
    # campfire choice is banded by the HP they ARRIVED with (a Heal would otherwise
    # reclassify itself as a high-HP choice).
    rest_last_hp: dict[Any, tuple[int, int]] = {}
    for act_floors in blob.get("map_point_history") or []:
        for floor in act_floors or []:
            # The Thieving Hopper steals cards mid-fight; those show up in
            # cards_removed on its encounter floor. Route them to "stolen" so
            # most-removed only counts removals the player chose.
            hopper_floor = any(
                "THIEVING_HOPPER" in (room.get("model_id") or "")
                for room in floor.get("rooms") or []
                if isinstance(room, dict)
            )
            for ps in floor.get("player_stats") or []:
                # Event decisions: keys look like
                # "BYRDONIS_NEST.pages.INITIAL.options.TAKE.title".
                for ec in ps.get("event_choices") or []:
                    title = ec.get("title") or {}
                    if title.get("table") != "events":
                        continue
                    key = title.get("key") or ""
                    if ".options." not in key:
                        continue
                    event_id = key.split(".", 1)[0]
                    option_id = key.split(".options.", 1)[1].split(".", 1)[0]
                    if not event_id or not option_id:
                        continue
                    if event_id in RARITY_SPLIT_EVENTS:
                        option_id = _rarity_option(option_id, ps)
                    opts = acc["events"].setdefault(event_id, {})
                    _bump(opts, option_id)

                # Rest-site actions (SMITH / HEAL / HATCH / CLONE / ...), banded by
                # the HP the player walked in with and tied to the run outcome.
                rest_choices = ps.get("rest_site_choices") or []
                if rest_choices:
                    pid = ps.get("player_id")
                    prev = rest_last_hp.get(pid)
                    hp_ref = prev or (ps.get("current_hp"), ps.get("max_hp") or 0)
                    low = bool(
                        hp_ref[1]
                        and hp_ref[0] is not None
                        and hp_ref[0] * 2 < hp_ref[1]
                    )
                    ps_char = pid_char.get(ps.get("player_id")) or char_id
                    for choice in rest_choices:
                        if not choice:
                            continue
                        rec = acc["rest"].setdefault(choice, [0, 0, 0])
                        rec[0] += 1
                        if is_win:
                            rec[1] += 1
                        if low:
                            rec[2] += 1
                        _bump(acc["char_rest"].setdefault(ps_char, {}), choice)

                # 3-relic "ancient" offers: count chosen AND offered per relic, so
                # the in-game tip can say "taken X% of the time it's offered".
                for offer in ps.get("ancient_choice") or []:
                    rid = offer.get("TextKey") or _bare(
                        (offer.get("title") or {}).get("key")
                    )
                    if not rid:
                        continue
                    arec = acc["ancient"].setdefault(rid, [0, 0])
                    arec[1] += 1
                    if offer.get("was_chosen"):
                        arec[0] += 1

                # Cards purged at a shop / event, or stolen by the Hopper.
                for rem in ps.get("cards_removed") or []:
                    raw = rem.get("id") if isinstance(rem, dict) else rem
                    if isinstance(rem, dict) and "card" in rem:
                        raw = (rem.get("card") or {}).get("id")
                    cid = _merge_starter(_bare(raw))
                    if cid:
                        _bump(acc["stolen" if hopper_floor else "removed"], cid)
                        if not hopper_floor:
                            _bump(
                                acc["char_removes"],
                                pid_char.get(ps.get("player_id")) or char_id,
                            )

                # Card-reward screens: a screen with nothing picked is a skip.
                choices = ps.get("card_choices") or []
                if choices:
                    acc["reward_screens"] += 1
                    if not any(c.get("was_picked") for c in choices):
                        acc["reward_skips"] += 1

                # Carry HP forward for the next floor's campfire banding.
                hp_now = ps.get("current_hp")
                max_now = ps.get("max_hp") or 0
                if hp_now is not None and max_now:
                    rest_last_hp[ps.get("player_id")] = (hp_now, max_now)


# ── Finalize: resolve names + compute percentages ────────────────────────────


_VERSION_KEY_RE = re.compile(r"v\d+(\.\d+)*(-rc\.\d+)?")


def _version_key(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in v.lstrip("v").split(".") if x.isdigit())


def _bracket_version(bracket: str | None) -> str | None:
    """The game-version segment of a bracket key ("solo:a10:v0.107.1" ->
    "v0.107.1"), or None for a bracket that spans every version."""
    for part in (bracket or "").split(":"):
        if _VERSION_KEY_RE.fullmatch(part):
            return part
    return None


def _archive_versions() -> list[str]:
    """Archived per-version catalogs, newest first."""
    from . import data_service

    try:
        return data_service.list_data_versions()
    except Exception:
        logger.warning("community-stats archive listing failed", exc_info=True)
        return []


def _archived_rows(entity: str, version: str) -> list[dict]:
    """One archived version's catalog file, read without the process cache:
    the union pass touches every archive once and keeps only id -> name."""
    import json

    from . import data_service

    base = data_service._resolve_base(version)
    path = base / data_service.DEFAULT_LANG / f"{entity}.json"
    if not path.exists():
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        logger.warning("community-stats archive load failed: %s", path, exc_info=True)
        return []


def _catalog_version(version: str | None) -> str | None:
    """The archived catalog that describes runs on `version`: the exact
    archive when one exists, else the newest archive not newer than it
    (an rc or hotfix build plays the content of the release it patches).
    None when nothing fits, which falls back to the every-version union."""
    if not version:
        return None
    archives = _archive_versions()
    if version in archives:
        return version
    want = _version_key(version)
    if not want:
        return None
    for v in archives:
        if _version_key(v) <= want:
            return v
    return None


@lru_cache(maxsize=32)
def _name_maps(version: str | None = None) -> dict[str, dict[str, str]]:
    """Build id -> display-name lookups from the game data. Each is best
    effort; a failed load just means we fall back to a prettified id.

    `version` pins the lookup to the catalog that shipped with that game
    version, so a version bracket only knows the content players could
    meet on it. Without a version the lookup is the current catalog plus
    every archived one: content the game shipped and later removed (the
    Act 3 boss before Aeonglass) stays named in the all-versions lists
    because those runs really did meet it.

    Memoized: per-bracket finalize calls this once per bracket, but the catalog
    is stable within a process (a beta promotion is a deploy = restart), so the
    underlying data loads happen once."""
    from . import data_service

    out: dict[str, dict[str, str]] = {}
    pinned = _catalog_version(version)

    def _rows(loader, entity: str) -> list[dict]:
        if pinned:
            return _archived_rows(entity, pinned)
        return loader()

    def _index(
        loader, key="id", name="name", entity: str | None = None
    ) -> dict[str, str]:
        try:
            rows = _rows(loader, entity) if entity else loader()
            names = {
                r[key]: r.get(name) or _prettify(r[key]) for r in rows if r.get(key)
            }
        except Exception:
            logger.warning("community-stats name load failed", exc_info=True)
            return {}
        if pinned or not names or not entity:
            return names
        for v in _archive_versions():
            for r in _archived_rows(entity, v):
                rid = r.get(key)
                if rid and rid not in names:
                    names[rid] = r.get(name) or _prettify(rid)
        return names

    # Ids that exist ONLY in the current beta, per type. Feeds the beta
    # spotlight in `finalize`: beta entities can't outrank main content in
    # the global top-N lists (the beta branch is a few percent of all
    # runs), so their numbers get their own uncapped section.
    beta_only: dict[str, set[str]] = {}

    def _index_with_beta(tkey: str, loader, key="id", name="name") -> dict[str, str]:
        """Main catalog names, plus names for entities that only exist in
        the current beta. Beta-only entities are official content (they
        ship in the Steam beta build) and players on that branch submit
        runs containing them, so they must pass the modded-ID filter in
        `_ranked` - otherwise deaths to a beta boss silently vanish from
        every list until the beta promotes. Genuinely modded ids stay
        filtered: they're in neither catalog. Main names win for entities
        in both."""
        names = _index(loader, key, name, entity=tkey)
        beta_only[tkey] = set()
        if pinned or not names or not data_service.get_beta_version():
            return names
        token = data_service.current_channel.set("beta")
        try:
            for r in loader():
                rid = r.get(key)
                if rid and rid not in names:
                    names[rid] = r.get(name) or _prettify(rid)
                    beta_only[tkey].add(rid)
        except Exception:
            logger.warning("community-stats beta name overlay failed", exc_info=True)
        finally:
            data_service.current_channel.reset(token)
        return names

    out["events"] = _index_with_beta("events", data_service.load_events)
    out["encounters"] = _index_with_beta("encounters", data_service.load_encounters)
    out["relics"] = _index_with_beta("relics", data_service.load_relics)
    out["cards"] = _index_with_beta("cards", data_service.load_cards)
    out["_beta_only"] = beta_only  # type: ignore[assignment]
    # The merged starter ids most-removed uses aren't real catalog cards, so
    # name them here (and only when the catalog loaded, to keep the modded
    # filter's empty-map fallback intact).
    if out["cards"]:
        out["cards"].setdefault("STRIKE", "Strike")
        out["cards"].setdefault("DEFEND", "Defend")
    # Characters keyed lowercase so "necrobinder" resolves "NECROBINDER".
    cast_names = (
        _index(data_service.load_characters, entity="characters") if pinned else {}
    )
    if not cast_names:
        cast_names = _index(data_service.load_characters)
    out["characters"] = {k.lower(): v for k, v in cast_names.items()}
    if out["characters"] and not pinned:
        from . import official_content

        cast = official_content.official_character_names(strip_article=False)
        for cid, cname in cast.items():
            out["characters"].setdefault(cid.lower(), cname)
    # Per-event option id -> title ("TAKE" -> "Take the Egg"), plus the full
    # option-id allowlist per event (see _harvest_option_ids).
    event_opts: dict[str, dict[str, str]] = {}
    event_opt_ids: dict[str, set[str]] = {}
    try:
        event_rows: list[dict] = list(_rows(data_service.load_events, "events"))
        if not pinned:
            seen = {e.get("id") for e in event_rows}
            for v in _archive_versions():
                for e in _archived_rows("events", v):
                    if e.get("id") and e["id"] not in seen:
                        seen.add(e["id"])
                        event_rows.append(e)
        for e in event_rows:
            eid = e.get("id")
            if not eid:
                continue
            labels: dict[str, str] = {}
            for opt in e.get("options") or []:
                if opt.get("id"):
                    labels[opt["id"]] = opt.get("title") or _prettify(opt["id"])
            event_opts[eid] = labels
            event_opt_ids[eid] = _harvest_option_ids(
                {"options": e.get("options"), "pages": e.get("pages")}
            )
    except Exception:
        logger.warning("community-stats event options load failed", exc_info=True)
    out["_event_options"] = event_opts  # type: ignore[assignment]
    out["_event_option_ids"] = event_opt_ids  # type: ignore[assignment]
    return out


def _harvest_option_ids(node: Any) -> set[str]:
    """Every id in an event's options/pages tree, uppercase. The top-level
    options list alone misses the multi-stage picks (HOLD_ON_1..6, LINGER,
    ...), so the official-option allowlist walks the whole tree."""
    ids: set[str] = set()
    if isinstance(node, dict):
        oid = node.get("id")
        if isinstance(oid, str):
            ids.add(oid.upper())
        for value in node.values():
            ids |= _harvest_option_ids(value)
    elif isinstance(node, list):
        for item in node:
            ids |= _harvest_option_ids(item)
    return ids


def _quest_card_ids() -> frozenset[str]:
    """Quest items (Byrdonis Egg, Lantern Key, ...). They only enter and
    leave a deck through events, so counting them as removals is noise."""
    from . import data_service

    try:
        return frozenset(
            c["id"]
            for c in data_service.load_cards()
            if c.get("id") and (c.get("color") or "").lower() == "quest"
        )
    except Exception:
        logger.warning("community-stats quest card load failed", exc_info=True)
        return frozenset()


def _pct(part: int, whole: int) -> float:
    return round(part / whole * 100, 1) if whole else 0.0


def _ranked(counts: dict[str, int], names: dict[str, str], limit: int) -> list[dict]:
    # Only official catalog entries: modded ids aren't in `names`, so they get
    # dropped. Skip the filter if the catalog failed to load (empty map) so a
    # data hiccup doesn't blank the whole list.
    if names:
        counts = {k: v for k, v in counts.items() if k in names}
    total = sum(counts.values())
    rows = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    return [
        {
            "id": cid,
            "name": names.get(cid) or _prettify(cid),
            "count": n,
            "pct": _pct(n, total),
        }
        for cid, n in rows
    ]


def _beta_spotlight(acc: dict[str, Any], names: dict) -> dict[str, Any]:
    """Death counts for beta-only encounters/events, unranked against main
    content. Empty dict when no beta is staged or nothing recorded yet."""
    beta_only = names.get("_beta_only") or {}
    out: dict[str, Any] = {}
    for section, counts_key, names_key in (
        ("encounters", "deaths_encounter", "encounters"),
        ("events", "deaths_event", "events"),
    ):
        ids = beta_only.get(names_key) or set()
        if not ids:
            continue
        rows = [
            {"id": i, "name": names[names_key].get(i) or _prettify(i), "count": n}
            for i, n in sorted(
                acc[counts_key].items(), key=lambda kv: kv[1], reverse=True
            )
            if i in ids
        ]
        if rows:
            out.setdefault("deaths", {})[section] = rows
    return out


def finalize(acc: dict[str, Any]) -> dict[str, Any]:
    """Per-bracket finalized blob for the snapshot: {bracket: <datasets>}."""
    return {
        b: _finalize_one(sub, version=_bracket_version(b)) for b, sub in acc.items()
    }


def _finalize_one(acc: dict[str, Any], version: str | None = None) -> dict[str, Any]:
    """Turn one bracket's raw accumulator into the JSON the API/page render.
    `version` names the game version the accumulator is sliced to, so the
    official-content filter uses that version's catalog."""
    names = _name_maps(version)
    ev_names = names["events"]
    ev_opts = names["_event_options"]  # type: ignore[index]
    ev_opt_ids = names["_event_option_ids"]  # type: ignore[index]

    total_runs = acc["total_runs"]
    total_wins = acc["total_wins"]
    total_abandoned = acc.get("total_abandoned") or 0

    by_ascension = [
        {
            "ascension": a,
            "runs": rw[0],
            "wins": rw[1],
            "abandoned": _abandoned(rw),
            "win_rate": _pct(rw[1], rw[0]),
        }
        for a, rw in sorted(acc["by_ascension"].items())
    ]
    chars = names["characters"]
    by_character = [
        {
            "id": cid,
            "name": chars.get(cid) or _prettify(cid),
            "runs": rw[0],
            "wins": rw[1],
            "abandoned": _abandoned(rw),
            "win_rate": _pct(rw[1], rw[0]),
            "share": _pct(rw[0], total_runs),
        }
        for cid, rw in sorted(
            acc["by_character"].items(), key=lambda kv: kv[1][0], reverse=True
        )
        # Official characters only (modded character ids aren't in the catalog).
        if not chars or cid in chars
    ]

    # Event decisions: every event with a real multi-option split, sorted by
    # how many players hit it. Options sorted by popularity.
    events = []
    for eid, opts in acc["events"].items():
        # Skip modded events (not in the official events catalog).
        if ev_names and eid not in ev_names:
            continue
        # Official options only: mods inject extra picks into official events
        # (every installed card-pool mod shows up as a Colorful Philosophers
        # option), so anything outside the event's own option tree is dropped
        # and the percentages are computed over the real options. Events whose
        # catalog tree has no options at all (the Ancient dialogues, Neow, ...)
        # never record choices in vanilla runs, so an empty allowlist drops
        # everything rather than letting a modded response through unfiltered.
        # Only skipped when the catalog itself failed to load.
        if ev_opt_ids:
            allowed = ev_opt_ids.get(eid) or set()
            opts = {oid: n for oid, n in opts.items() if oid.upper() in allowed}
        total = sum(opts.values())
        if total <= 0:
            continue
        labels = ev_opts.get(eid, {})
        options = sorted(opts.items(), key=lambda kv: kv[1], reverse=True)
        events.append(
            {
                "id": eid,
                "name": ev_names.get(eid) or _prettify(eid),
                "total": total,
                "options": [
                    {
                        "id": oid,
                        "label": labels.get(oid) or _prettify(oid),
                        "count": n,
                        "pct": _pct(n, total),
                    }
                    for oid, n in options
                ],
            }
        )
    events.sort(key=lambda e: e["total"], reverse=True)

    def _rec(rec, value_key):
        if not rec:
            return None
        return {value_key: rec[0], "run_hash": rec[1]}

    quest_ids = _quest_card_ids()
    removed = {k: v for k, v in acc["removed"].items() if k not in quest_ids}

    # Map danger: [{act, types: {monster: {visits, avg_dmg_pct, death_rate}, ...}}, ...].
    # Sample-gated so a barely-visited node type doesn't show a junk number.
    danger_acts: dict[int, dict[str, Any]] = {}
    for (act_idx, ptype), (visits, dmg_sum, deaths) in acc["map_danger"].items():
        if visits < 50:
            continue
        danger_acts.setdefault(act_idx, {})[ptype] = {
            "visits": visits,
            "avg_dmg_pct": round(dmg_sum / visits, 1),
            "death_rate": round(deaths * 100.0 / visits, 2),
        }
    map_danger = [
        {"act": a, "types": types} for a, types in sorted(danger_acts.items())
    ]

    return {
        "total_runs": total_runs,
        "total_wins": total_wins,
        "total_losses": total_runs - total_wins - total_abandoned,
        "total_abandoned": total_abandoned,
        "win_rate": _pct(total_wins, total_runs),
        "by_ascension": by_ascension,
        "by_character": by_character,
        "events": events,
        "map_danger": map_danger,
        "deaths": {
            "encounters": _ranked(acc["deaths_encounter"], names["encounters"], _TOP_N),
            "events": _ranked(acc["deaths_event"], names["events"], _TOP_N),
        },
        # Beta spotlight: numbers for entities that only exist in the
        # current beta. They can't crack the global top-N (the beta branch
        # is a few percent of all runs), so they get their own uncapped
        # list; empties out on its own when the beta promotes to main.
        "beta": _beta_spotlight(acc, names),
        "rest_sites": _rest_sites(acc),
        "ancient_picks": _ancient_picks(acc, names),
        # Complete per-relic ancient-offer stats for the in-game tip (the top-N
        # ancient_picks list above stays as the site page renders it). Gated at
        # 20 offers so thin samples don't produce junk take rates.
        "ancient_offers": {
            rid: {
                "picks": rec[0],
                "offered": rec[1],
                "take_rate": _pct(rec[0], rec[1]),
            }
            for rid, rec in acc["ancient"].items()
            # Official relics only: modded relic ids aren't in the catalog, so
            # drop them (matches _ranked; skipped if the catalog failed to load).
            if rec[1] >= MIN_ANCIENT_OFFERS
            and (not names["relics"] or rid in names["relics"])
        },
        "most_removed": _ranked(removed, names["cards"], _TOP_N),
        "character_behavior": _character_behavior(acc),
        "survival": _survival(acc),
        # char -> {asc -> {runs, wins, win_rate}} for the ascension heatmap.
        "ascension_matrix": {
            cid: {
                str(asc): {
                    "runs": rec[0],
                    "wins": rec[1],
                    "win_rate": _pct(rec[1], rec[0]),
                }
                for asc, rec in sorted(per_asc.items())
            }
            for cid in _OFFICIAL_CHARS
            for per_asc in [(acc.get("char_asc") or {}).get(cid) or {}]
            if per_asc
        },
        "hopper_stolen": _ranked(acc.get("stolen") or {}, names["cards"], 10),
        "reward_skip_rate": _pct(acc["reward_skips"], acc["reward_screens"]),
        "records": {
            "fastest_win": _rec(acc["fastest_win"], "run_time"),
            "longest_run": _rec(acc["longest_run"], "run_time"),
            "biggest_deck": _rec(acc["biggest_deck"], "size"),
        },
    }


# The game's campfire options, one per *RestSiteOption class in the decompiled
# MegaCrit.Sts2.Core.Entities.RestSite namespace (identical on main and beta as
# of v0.110.0). Mods register their own options (AUTOTHESPIRE-MERGE, TRADE,
# GODREMOVE, ...) which land in run files like any other choice, so anything
# outside this set must be dropped at finalize.
_OFFICIAL_REST_OPTIONS = frozenset(
    ("SMITH", "HEAL", "MEND", "DIG", "CLONE", "COOK", "LIFT", "HATCH", "KINDLE")
)


_OFFICIAL_CHARS = tuple(c.lower() for c in official_characters_ordered())


def _character_behavior(acc: dict[str, Any]) -> list[dict]:
    """Per-character habit comparison (chosen removals per run, campfire
    action split), in the site's canonical character order."""
    removes = acc.get("char_removes") or {}
    out = []
    for cid in _OFFICIAL_CHARS:
        runs = (acc["by_character"].get(cid) or [0, 0])[0]
        if not runs:
            continue
        rests = (acc.get("char_rest") or {}).get(cid) or {}
        rest_total = sum(rests.values())
        out.append(
            {
                "id": cid,
                "runs": runs,
                "removes": removes.get(cid, 0),
                "removes_per_run": round(removes.get(cid, 0) / runs, 2),
                "rest": {
                    k: _pct(v, rest_total)
                    for k, v in sorted(rests.items(), key=lambda kv: -kv[1])[:6]
                },
            }
        )
    return out


# The deepest a legitimate run can go: 45 floors + one extra act-3 floor on
# A10 + two extra act-2 floors from the Golden Compass. ~1-2% of blobs log
# duplicate floor records (doubled bosses / rest sites), so anything past
# this clamps into the last bucket instead of stretching the curve.
_MAX_REAL_FLOOR = 48


def _survival(acc: dict[str, Any]) -> list[dict]:
    """Share of runs still alive at each floor (reached floor >= f), floor 1
    to the deepest observed. Abandons count as ending where they ended."""
    hist: dict[int, list[int]] = {}
    for f, rec in (acc.get("floors") or {}).items():
        cur = hist.setdefault(min(int(f), _MAX_REAL_FLOOR), [0, 0])
        cur[0] += rec[0]
        cur[1] += rec[1]
    total = sum(v[0] for v in hist.values())
    if not total:
        return []
    out = []
    remaining = total
    for f in range(1, max(hist) + 1):
        out.append({"floor": f, "alive_pct": _pct(remaining, total)})
        remaining -= (hist.get(f) or [0, 0])[0]
    return out


def _rest_sites(acc: dict[str, Any]) -> list[dict]:
    """Campfire choices with win correlation and HP-band shares.

    pct = share of all campfire decisions; pct_low_hp / pct_high_hp = share of
    decisions made while below / at-or-above 50% max HP (walking in); win_rate
    = how often runs that made this choice won. Keeps the original
    id/label/count/pct keys so the site page is unaffected. Official options
    only, and the percentages are over the official total so dropped modded
    picks don't dilute them.
    """
    rest = {
        c: rec for c, rec in acc["rest"].items() if c.upper() in _OFFICIAL_REST_OPTIONS
    }
    total = sum(rec[0] for rec in rest.values())
    low_total = sum(rec[2] for rec in rest.values())
    high_total = total - low_total
    out = []
    for c, (count, wins, low) in sorted(
        rest.items(), key=lambda kv: kv[1][0], reverse=True
    ):
        out.append(
            {
                "id": c,
                "label": _prettify(c),
                "count": count,
                "pct": _pct(count, total),
                "win_rate": _pct(wins, count),
                "pct_low_hp": _pct(low, low_total),
                "pct_high_hp": _pct(count - low, high_total),
            }
        )
    return out


def _ancient_picks(acc: dict[str, Any], names: dict) -> list[dict]:
    """Ancient 3-relic offers, ranked by picks, with per-relic take rate
    (chosen / offered) so the in-game tip can say "taken X% when offered".
    Same id/name/count/pct keys as the old _ranked output."""
    chosen_counts = {rid: rec[0] for rid, rec in acc["ancient"].items() if rec[0] > 0}
    ranked = _ranked(chosen_counts, names["relics"], _TOP_N)
    for entry in ranked:
        rec = acc["ancient"].get(entry["id"])
        if rec and rec[1] > 0:
            entry["take_rate"] = _pct(rec[0], rec[1])
            entry["offered"] = rec[1]
    return ranked


def empty() -> dict[str, Any]:
    """Per-bracket empty blob, before any snapshot exists."""
    return finalize(new_accumulator())


def empty_one() -> dict[str, Any]:
    """One bracket's empty finalized blob (the read-side fallback)."""
    return _finalize_one(_new_acc_one())
