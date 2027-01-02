"""Offer-conditioned draft recommendations + the live draft advisor.

Read-only over the `draft_recs` cache built by `scripts.build_draft_recs`:
- GET  /api/draft-recs/{item_type}/{item_id}  — "you have this, players draft…"
- POST /api/draft-advice                        — rank an actual offer given a deck
Empty until that job has run.
"""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ..services.draft_recs import get_draft_recs, score_offer

router = APIRouter(prefix="/api", tags=["Draft"])


@router.get("/draft-recs/{item_type}/{item_id}")
def get_recs(item_type: str, item_id: str, lang: str = "eng"):
    """Given a card/relic you already have, the cards players most often draft
    when offered them, ranked by lift over each card's baseline take-rate. Each
    entry carries `pref` (take-rate given this context), `pref_base` (the card's
    overall take-rate), `lift`, `offers` and `picks` (sample sizes), and
    `winrate` (of the runs that picked it). When `min_picks` is present, pairs
    with fewer picks than that are left out; a cache built before the pick
    floor has no `min_picks` and can hold thinner rows. Empty `recommends`
    until the build job has run."""
    if item_type not in ("cards", "relics"):
        raise HTTPException(status_code=400, detail="bad item_type")
    doc = get_draft_recs(item_type, item_id, lang)
    if not doc:
        return {"kind": item_type, "item_id": item_id.upper(), "recommends": []}
    return doc


# Far past real play; a longer list or a number outside the range is a 422.
_MAX_DECK = 500
_MAX_OFFERED = 50


class DraftAdviceRequest(BaseModel):
    deck: list[str] = Field(
        default_factory=list,
        max_length=_MAX_DECK,
        description='Items already held, as "cards:ID" / "relics:ID" (bare ids default to a card).',
    )
    offered: list[str] = Field(
        default_factory=list,
        max_length=_MAX_OFFERED,
        description="Card ids currently offered in the reward.",
    )
    lang: str = "eng"
    character: str | None = Field(
        None, description='Character being played, e.g. "IRONCLAD".'
    )
    ascension: int | None = Field(
        None, ge=0, le=20, description="Ascension of the run (10 and up share data)."
    )
    act: int | None = Field(
        None,
        ge=1,
        le=10,
        description="Current act, counting from 1 (3 and up share data).",
    )


@router.post("/draft-advice")
def draft_advice(req: DraftAdviceRequest):
    """Rank the offered cards for the current deck. Each offered card starts at
    its baseline take-rate and is nudged by the lift of every held item that
    lists it (per-term clamped, naive-Bayes-style), so the result reflects what
    players who reached this state actually pick. Returns ranked cards with a
    score, the baseline, and the held items driving each one (`reasons`).

    `score`, `base` and the order of `ranked` cover all runs. Each card also
    has `run_score` and `stats` from reward screens matching `character`,
    `ascension` (10 or below 10) and `act`; `stats.scope` names the filters
    that had enough data. `advice.pick` is a card id, "SKIP", or null when the
    data is thin or unclear, and `advice.confident` says whether every offered
    card was well sampled. Win rates are observational, not causal.

    At most 500 `deck` entries and 50 `offered`, `ascension` 0-20, `act` 1-10;
    anything over is rejected with a 422, not truncated."""
    return score_offer(
        req.deck,
        req.offered,
        req.lang,
        character=req.character,
        ascension=req.ascension,
        act=req.act,
    )
