"""Offer-conditioned draft recommendations: P(pick A | offered A, have B).

Stronger than raw co-occurrence (item_pairings) because it conditions on the
*offer* — the card actually being shown as a reward — which removes the RNG /
rarity confound entirely (you can only "choose" what you're shown). For each
offered card A and each card/relic B already in the deck at that offer, it
measures how much having B shifts the take-rate of A:

  pref(A|B)   picks(A,B) / offers(A,B)        take-rate of A when offered, given B
  pref(A)     picks(A)   / offers(A)          A's baseline take-rate when offered
  lift(A|B)   pref(A|B) / pref(A)             >1 => B makes players want A more

Small (A,B) samples are shrunk toward A's baseline (empirical Bayes) so a
handful of offers can't scream 100%, and pairs below a hard offer floor or a
hard pick floor are dropped. Reads the flattened `card_choices` + `deck`/`relics` (with floor_added)
off the run doc — a temporal replay, but no map_point_history needed.

Decoupled and infrequent like item_pairings (draft patterns move on patches):
run via scripts.build_draft_recs. Two things are stored — per-context docs
("have B -> these get drafted", for entity pages) and a base-rate doc (for the
live offer scorer). A third context doc splits reward-screen outcomes by character,
ascension band and act for the advisor's Skip and win signals. Starters are excluded (reuses item_pairings' official sets).
"""

import logging
import math
import os
from collections import defaultdict
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any

from . import cache as app_cache

logger = logging.getLogger("spire-codex")

DRAFT_RECS_COLLECTION_NAME = "draft_recs"
_BASE_CACHE_KEY = "draft_recs:base"
_CONTEXT_CACHE_KEY = "draft_recs:context"
_BASE_CACHE_TTL_SECONDS = 600

# Minimum offers(A,B) before a recommendation is reported — kills thin-sample
# noise (conditioning already handles rarity, but rare x rare is still sparse).
_MIN_OFFERS = 100
MIN_PICKS = 50
# Empirical-Bayes shrinkage strength: pref(A|B) is pulled toward pref(A) with
# this many pseudo-observations, so small samples sit near baseline.
_SHRINK_ALPHA = 30
# Recommendations kept per context item.
_TOP_N = 12
# Per-term lift clamp for the live scorer, so one lopsided pair can't dominate.
_LIFT_CLAMP = (0.5, 3.0)

# A screen with more cards than this is a shop shelf (five colored cards in
# card_choices): not buying there says nothing about skipping a reward.
_MAX_REWARD_CARDS = 4
_ACTS = 3
# Offers a context slice needs before it is used instead of a broader one.
_MIN_SCOPE_OFFERS = 200
# Takes plus screen skips needed to say whether a card beats taking nothing.
_MIN_VS_SKIP = 100
# A card is "losing" when runs that took it won at least this much less often
# than runs that were offered it and did not, beyond sampling noise.
_LOSING_DELTA = 0.02


def _official_sets():
    # Reuse the pairings catalog (official + starters excluded) so context items
    # and offered cards are drafted content only.
    from .item_pairings import _official_sets as pairing_sets

    return pairing_sets()


def _walk_choices(choices):
    """Yield (act, floor_in_act, run_floor, choice) in stored order.
    card_choices floors restart at each act while floor_added counts across
    the whole run, and the act itself is not stored: a floor going backwards
    starts the next act, and the previous act's last reward floor (the boss)
    is taken as its length."""
    act, offset, last = 1, 0, 0
    for ch in choices or []:
        floor = ch.get("floor") or 0
        if floor < last:
            act += 1
            offset += last
        last = floor
        yield min(act, _ACTS), floor, offset + floor, ch


def _run_context_and_offers(run, off_cards, off_relics):
    """(context timeline, offers) for one run. Context = official deck cards +
    relics with their floor_added; offers = official offered cards + was_picked
    + run-wide floor."""
    ctx = []
    for c in run.get("deck") or []:
        cid = (c.get("id") or "").upper()
        if cid in off_cards:
            ctx.append((c.get("floor_added") or 0, "cards", cid))
    for r in run.get("relics") or []:
        rid = (r.get("id") or "").upper()
        if rid in off_relics:
            ctx.append((r.get("floor_added") or 0, "relics", rid))
    offers = []
    for _, _, floor, ch in _walk_choices(run.get("card_choices")):
        aid = (ch.get("card_id") or "").upper()
        if aid in off_cards:
            offers.append((aid, bool(ch.get("was_picked")), floor))
    return ctx, offers


def _character(value: str | None) -> str:
    """Official character id in upper case, or "" for anything else."""
    from .runs_db_mongo import OFFICIAL_CHARACTERS

    name = (value or "").split(".")[-1].upper()
    return name if name in OFFICIAL_CHARACTERS else ""


def _band(ascension: int) -> str:
    return "a10" if ascension >= 10 else "low"


def _tally_screens(run, off_cards, cards, screens) -> None:
    """Add one run's reward screens to the per-context cells.
    cards: id -> cell -> [offers, picks, pick_wins, pass_wins, skips];
    screens: cell -> [screens, skipped]. A cell is "CHARACTER|band|act"."""
    by_screen: dict[tuple[int, int], list] = defaultdict(list)
    for act, floor, _, ch in _walk_choices(run.get("card_choices")):
        by_screen[(act, floor)].append(ch)
    won = bool(run.get("win"))
    prefix = f"{_character(run.get('character'))}|{_band(run.get('ascension') or 0)}"
    for (act, _), shown in by_screen.items():
        if len(shown) > _MAX_REWARD_CARDS:
            continue
        cell = f"{prefix}|{act}"
        skipped = not any(c.get("was_picked") for c in shown)
        total = screens.setdefault(cell, [0, 0])
        total[0] += 1
        total[1] += skipped
        for ch in shown:
            aid = (ch.get("card_id") or "").upper()
            if aid not in off_cards:
                continue
            row = cards.setdefault(aid, {}).setdefault(cell, [0, 0, 0, 0, 0])
            row[0] += 1
            if ch.get("was_picked"):
                row[1] += 1
                row[2] += won
            else:
                row[3] += won
            row[4] += skipped


def _iter_runs(batch_size: int = 2000):
    """Stream official runs (A0-A10, not hidden), projecting the draft fields."""
    from .runs_db_mongo import _get_collection

    cursor = _get_collection().find(
        {"ascension": {"$gte": 0, "$lte": 10}, "hidden": {"$ne": True}},
        {
            "deck.id": 1,
            "deck.floor_added": 1,
            "relics.id": 1,
            "relics.floor_added": 1,
            "card_choices": 1,
            "win": 1,
            "character": 1,
            "ascension": 1,
        },
        batch_size=batch_size,
    )
    for run in cursor:
        yield run


def compute_recs(runs_iter=None) -> dict[str, Any]:
    """Temporal walk: for every offer, tally picks against the items already in
    the deck. Returns the per-context recommendation docs + base rates."""
    off = _official_sets()
    off_cards, off_relics = off["cards"], off["relics"]
    if runs_iter is None:
        runs_iter = _iter_runs()

    offers = defaultdict(int)  # (A, (bkind, bid)) -> offers of A with B held
    picks = defaultdict(int)  # -> of those, A taken
    picks_win = defaultdict(int)  # -> of those takes, run won
    offers_base = defaultdict(int)  # A -> total offers of A
    picks_base = defaultdict(int)  # A -> total takes of A
    cards: dict[str, dict[str, list[int]]] = {}
    screens: dict[str, list[int]] = {}
    n_runs = 0

    for run in runs_iter:
        _tally_screens(run, off_cards, cards, screens)
        ctx, offs = _run_context_and_offers(run, off_cards, off_relics)
        if not offs:
            continue
        n_runs += 1
        won = bool(run.get("win"))
        for a_id, picked, floor in offs:
            offers_base[a_id] += 1
            if picked:
                picks_base[a_id] += 1
            # Items in the deck strictly before this offer (exclude A itself).
            held = {
                (k, i) for (fa, k, i) in ctx if fa < floor and (k, i) != ("cards", a_id)
            }
            for b in held:
                key = (a_id, b)
                offers[key] += 1
                if picked:
                    picks[key] += 1
                    if won:
                        picks_win[key] += 1

    logger.info(
        "draft-recs: walked %d runs, %d offered cards, %d (offer,context) pairs",
        n_runs,
        len(offers_base),
        len(offers),
    )
    result = _score(offers, picks, picks_win, offers_base, picks_base, n_runs)
    result["context"] = {
        "_id": "__context__",
        "cards": cards,
        "screens": screens,
        "built_at": result["built_at"],
    }
    return result


def _score(offers, picks, picks_win, offers_base, picks_base, n_runs) -> dict[str, Any]:
    pref_base = {
        a: picks_base[a] / offers_base[a] for a in offers_base if offers_base[a]
    }
    ctx_recs: dict[tuple, list] = defaultdict(list)
    for (a_id, b), off_ab in offers.items():
        if off_ab < _MIN_OFFERS:
            continue
        pk = picks[(a_id, b)]
        if pk < MIN_PICKS:
            continue
        pb = pref_base.get(a_id, 0.0)
        # Empirical-Bayes shrinkage toward the baseline take-rate.
        pref = (pk + _SHRINK_ALPHA * pb) / (off_ab + _SHRINK_ALPHA)
        lift = pref / pb if pb > 0 else 0.0
        wr = picks_win[(a_id, b)] / pk if pk else 0.0
        ctx_recs[b].append(
            {
                "id": a_id,
                "pref": round(pref, 4),
                "pref_base": round(pb, 4),
                "lift": round(lift, 4),
                "offers": off_ab,
                "picks": pk,
                "winrate": round(wr, 4),
            }
        )

    now = datetime.now(timezone.utc)
    docs = []
    for (bkind, bid), recs in ctx_recs.items():
        recs.sort(key=lambda r: (r["lift"], r["offers"]), reverse=True)
        docs.append(
            {
                "_id": f"{bkind}:{bid}",
                "kind": bkind,
                "item_id": bid,
                "recommends": recs[:_TOP_N],
                "min_picks": MIN_PICKS,
                "built_at": now,
            }
        )
    base_doc = {
        "_id": "__base__",
        "pref_base": {a: round(pref_base[a], 4) for a in pref_base},
        "built_at": now,
    }
    return {"docs": docs, "base": base_doc, "n_runs": n_runs, "built_at": now}


def store_recs(result: dict[str, Any]) -> int:
    from .runs_db_mongo import _get_collection

    coll = _get_collection().database[DRAFT_RECS_COLLECTION_NAME]
    coll.delete_many({})
    if result["docs"]:
        coll.insert_many(result["docs"], ordered=False)
    coll.replace_one({"_id": "__base__"}, result["base"], upsert=True)
    coll.replace_one({"_id": "__context__"}, result["context"], upsert=True)
    app_cache.delete(_BASE_CACHE_KEY)
    app_cache.delete(_CONTEXT_CACHE_KEY)
    coll.replace_one(
        {"_id": "__meta__"},
        {
            "_id": "__meta__",
            "n_runs": result["n_runs"],
            "context_count": len(result["docs"]),
            "built_at": result["built_at"],
        },
        upsert=True,
    )
    return len(result["docs"])


def build_and_store() -> int:
    if not os.environ.get("MONGO_URL", "").strip():
        logger.warning("draft-recs: MONGO_URL unset; skipping")
        return 0
    result = compute_recs()
    n = store_recs(result)
    logger.info("draft-recs: stored %d contexts from %d runs", n, result["n_runs"])
    return n


@lru_cache(maxsize=32)
def _card_meta(lang: str) -> dict[str, dict[str, str]]:
    """{ID: {name, desc}} for offered cards, for read-time enrichment."""
    from .data_service import load_cards

    try:
        return {
            (c["id"]).upper(): {
                "name": c.get("name") or c["id"],
                "desc": c.get("description") or "",
            }
            for c in load_cards(lang)
            if c.get("id")
        }
    except Exception:
        logger.warning("draft-recs: card meta load failed for %s", lang, exc_info=True)
        return {}


def _enrich(recs: list[dict], lang: str) -> list[dict]:
    meta = _card_meta(lang)
    for r in recs:
        m = meta.get(r["id"]) or {}
        r["name"] = m.get("name", r["id"])
        r["desc"] = m.get("desc", "")
    return recs


def _ranks(rec: dict) -> bool:
    return (rec.get("picks") or 0) >= MIN_PICKS


def get_draft_recs(
    item_type: str, item_id: str, lang: str = "eng"
) -> dict[str, Any] | None:
    """Given a context item you already have (card/relic), the offered cards
    players draft most given it, ranked by lift. Names/descs enriched. A doc
    built with the pick floor carries `min_picks` and holds only rows at or
    above it. A doc from before the floor has no `min_picks` and is returned
    as stored until the next build replaces it."""
    if not os.environ.get("MONGO_URL", "").strip():
        return None
    from .runs_db_mongo import _get_collection

    coll = _get_collection().database[DRAFT_RECS_COLLECTION_NAME]
    doc = coll.find_one({"_id": f"{item_type}:{item_id.upper()}"})
    if not doc:
        return None
    doc.pop("_id", None)
    recs = doc.get("recommends") or []
    if doc.get("min_picks") is not None:
        recs = [r for r in recs if _ranks(r)]
        doc["min_picks"] = MIN_PICKS
    doc["recommends"] = _enrich(recs, lang)
    return doc


def _scopes(character: str, ascension: int | None, act: int | None):
    """Context filters from narrowest to broadest: (dims used, cell filter)."""
    want = (
        character or None,
        None if ascension is None else _band(ascension),
        None if act is None else str(min(act, _ACTS)),
    )
    names = ("character", "ascension", "act")
    seen = []
    # Ascension is dropped first, then act; character is kept the longest.
    for keep in ((0, 1, 2), (0, 2), (0,), ()):
        flt = tuple(want[i] if i in keep else None for i in range(3))
        if flt not in seen:
            seen.append(flt)
            yield [n for n, v in zip(names, flt) if v is not None], flt


def _sum_cells(cells: dict, flt: tuple, width: int) -> list[int]:
    out = [0] * width
    for key, row in cells.items():
        if all(f is None or f == part for f, part in zip(flt, key.split("|"))):
            out = [a + b for a, b in zip(out, row)]
    return out


def _card_stats(cells: dict, scopes: list, lift: float) -> dict[str, Any] | None:
    """One offered card in the narrowest slice with enough offers (the
    broadest one when none has)."""
    for dims, flt in scopes:
        offers, picks, pick_wins, pass_wins, skips = _sum_cells(cells, flt, 5)
        if offers >= _MIN_SCOPE_OFFERS:
            break
    if not offers:
        return None
    passes = offers - picks
    confident = offers >= _MIN_SCOPE_OFFERS and picks + skips >= _MIN_VS_SKIP
    weighted = picks * lift
    vs_skip = weighted / (weighted + skips) if weighted + skips else None
    picked_wr = pick_wins / picks if picks else None
    passed_wr = pass_wins / passes if passes else None
    delta = None
    win_confident = picks >= MIN_PICKS and passes >= MIN_PICKS
    losing = False
    if picked_wr is not None and passed_wr is not None:
        delta = picked_wr - passed_wr
        noise = 1.96 * math.sqrt(
            picked_wr * (1 - picked_wr) / picks + passed_wr * (1 - passed_wr) / passes
        )
        losing = win_confident and delta <= -_LOSING_DELTA and delta + noise < 0

    def _r(value):
        return None if value is None else round(value, 4)

    return {
        "scope": dims,
        "offers": offers,
        "picks": picks,
        "skips": skips,
        "take_rate": round(picks / offers, 4),
        "vs_skip": _r(vs_skip),
        "beats_skip": vs_skip >= 0.5 if confident and vs_skip is not None else None,
        "picked_winrate": _r(picked_wr),
        "passed_winrate": _r(passed_wr),
        "win_delta": _r(delta),
        "win_confident": win_confident,
        "losing": losing,
        "confident": confident,
    }


def _skip_stats(screens: dict, scopes: list) -> dict[str, Any] | None:
    for dims, flt in scopes:
        total, skipped = _sum_cells(screens, flt, 2)
        if total >= _MIN_SCOPE_OFFERS:
            break
    if not total:
        return None
    return {
        "scope": dims,
        "screens": total,
        "skips": skipped,
        "skip_rate": round(skipped / total, 4),
    }


def _advise(ranked: list[dict]) -> dict[str, Any]:
    """Pick the best run_score among cards that beat Skip and are not losing;
    Skip when every card is well sampled and none qualifies."""
    stats = [r["stats"] for r in ranked]
    all_confident = all(s and s["confident"] for s in stats)
    eligible = [
        r
        for r in ranked
        if (s := r["stats"]) and s["confident"] and s["beats_skip"] and not s["losing"]
    ]
    if eligible:
        best = max(eligible, key=lambda r: r["run_score"])
        return {"pick": best["id"], "reason": "top_card", "confident": all_confident}
    if all_confident:
        return {"pick": "SKIP", "reason": "skip_preferred", "confident": True}
    reason = "thin_data" if any(stats) else "no_data"
    return {"pick": None, "reason": reason, "confident": False}


def _cached_doc(coll, key: str, doc_id: str) -> dict:
    doc = app_cache.get_json(key)
    if not isinstance(doc, dict):
        doc = coll.find_one({"_id": doc_id}) or {}
        doc = {k: v for k, v in doc.items() if k in ("cards", "screens")}
        # Cached even when empty, so a database without the doc is not asked
        # on every request. The build clears the key.
        app_cache.set_json(key, doc, _BASE_CACHE_TTL_SECONDS)
    return doc


def score_offer(
    deck: list[str],
    offered: list[str],
    lang: str = "eng",
    character: str | None = None,
    ascension: int | None = None,
    act: int | None = None,
) -> dict[str, Any]:
    """Live advisor: given the items you hold (`deck`, "kind:ID" strings) and the
    cards you're offered (`offered`, card ids), rank the offer. Each offered
    card starts at its baseline take-rate and is nudged by the lift of every
    held item that lists it (naive-Bayes-style product, per-term clamped).

    `score`, `base` and the order of `ranked` use all runs. `run_score`,
    `stats` and `advice` use reward screens from the run's context."""
    if not os.environ.get("MONGO_URL", "").strip():
        return {"ranked": []}
    from .runs_db_mongo import _get_collection

    coll = _get_collection().database[DRAFT_RECS_COLLECTION_NAME]
    offered_up = [o.upper() for o in offered]
    offered_set = set(offered_up)

    base = app_cache.get_json(_BASE_CACHE_KEY)
    if not isinstance(base, dict):
        base = (coll.find_one({"_id": "__base__"}) or {}).get("pref_base", {})
        if base:
            app_cache.set_json(_BASE_CACHE_KEY, base, _BASE_CACHE_TTL_SECONDS)
    scores = {a: base.get(a, 0.0) for a in offered_up}
    reasons: dict[str, list] = {a: [] for a in offered_up}
    lifts = {a: 1.0 for a in offered_up}

    # One query for every held item's context doc. Deck entries are "kind:ID"
    # (bare ids default to a card); normalize to "kind:ID_UPPER".
    def _norm(d: str) -> str:
        kind, _, ident = d.partition(":")
        if not ident:
            kind, ident = "cards", d
        return f"{kind}:{ident.upper()}"

    ids = [_norm(d) for d in deck]
    lo, hi = _LIFT_CLAMP
    for cdoc in coll.find({"_id": {"$in": ids}}):
        for rec in cdoc.get("recommends") or []:
            if rec["id"] in offered_set:
                lift = min(hi, max(lo, rec.get("lift", 1.0)))
                scores[rec["id"]] *= lift
                lifts[rec["id"]] *= lift
                reasons[rec["id"]].append(
                    {
                        "from": cdoc["_id"],
                        "lift": rec.get("lift"),
                        "winrate": rec.get("winrate"),
                    }
                )

    context = _cached_doc(coll, _CONTEXT_CACHE_KEY, "__context__")
    char = _character(character)
    scopes = list(_scopes(char, ascension, act))
    stats = {
        a: _card_stats((context.get("cards") or {}).get(a, {}), scopes, lifts[a])
        for a in offered_up
    }

    meta = _card_meta(lang)
    ranked = sorted(offered_up, key=lambda a: scores.get(a, 0.0), reverse=True)
    out = [
        {
            "id": a,
            "name": (meta.get(a) or {}).get("name", a),
            "score": round(scores.get(a, 0.0), 4),
            "base": round(base.get(a, 0.0), 4),
            "reasons": sorted(reasons[a], key=lambda x: x["lift"] or 0, reverse=True)[
                :5
            ],
            "run_score": (
                round(stats[a]["take_rate"] * lifts[a], 4) if stats[a] else None
            ),
            "stats": stats[a],
        }
        for a in ranked
    ]
    return {
        "ranked": out,
        "advice": {
            **_advise(out),
            "context": {
                "character": char or None,
                "ascension": ascension,
                "act": act,
            },
            "skip": _skip_stats(context.get("screens") or {}, scopes),
        },
    }
