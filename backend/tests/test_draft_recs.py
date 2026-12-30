from collections import defaultdict

import pytest

from app.services import draft_recs


def _counts(pairs):
    offers, picks, wins = defaultdict(int), defaultdict(int), defaultdict(int)
    offers_base, picks_base = defaultdict(int), defaultdict(int)
    for a_id, off, pk, won in pairs:
        key = (a_id, ("cards", "OFFERING"))
        offers[key], picks[key], wins[key] = off, pk, won
        offers_base[a_id], picks_base[a_id] = off * 10, pk * 5
    return offers, picks, wins, offers_base, picks_base


def test_thin_pick_counts_never_rank():
    floor = draft_recs.MIN_PICKS
    out = draft_recs._score(
        *_counts(
            [
                ("THIN", 438, 9, 8),
                ("EDGE", 600, floor - 1, 30),
                ("REAL", 900, floor, 20),
            ]
        ),
        n_runs=10,
    )
    recs = {d["_id"]: d["recommends"] for d in out["docs"]}["cards:OFFERING"]
    assert [r["id"] for r in recs] == ["REAL"]
    assert recs[0]["picks"] == floor and recs[0]["offers"] == 900
    assert recs[0]["winrate"] == round(20 / floor, 4)


def _read(monkeypatch, stored):
    class Coll:
        database = {}

        def find_one(self, query):
            return dict(stored) if query["_id"] == stored["_id"] else None

        def find(self, query):
            return [dict(stored)] if stored["_id"] in query["_id"]["$in"] else []

    coll = Coll()
    coll.database = {draft_recs.DRAFT_RECS_COLLECTION_NAME: coll}
    from app.services import runs_db_mongo

    monkeypatch.setenv("MONGO_URL", "mongodb://unused")
    monkeypatch.setattr(runs_db_mongo, "_get_collection", lambda: coll)
    monkeypatch.setattr(draft_recs, "_card_meta", lambda lang: {})


def _stored(**extra):
    floor = draft_recs.MIN_PICKS
    return {
        "_id": "cards:OFFERING",
        "kind": "cards",
        "item_id": "OFFERING",
        "recommends": [
            {"id": "THIN", "lift": 2.2, "offers": 438, "picks": 9, "winrate": 0.89},
            {"id": "REAL", "lift": 1.4, "offers": 900, "picks": floor, "winrate": 0.4},
        ],
        **extra,
    }


def test_built_docs_carry_the_floor():
    out = draft_recs._score(*_counts([("REAL", 900, 60, 20)]), n_runs=10)
    assert out["docs"][0]["min_picks"] == draft_recs.MIN_PICKS


def test_docs_built_with_the_floor_are_filtered_on_read(monkeypatch):
    _read(monkeypatch, _stored(min_picks=draft_recs.MIN_PICKS))
    doc = draft_recs.get_draft_recs("cards", "offering")
    assert [r["id"] for r in doc["recommends"]] == ["REAL"]
    assert doc["min_picks"] == draft_recs.MIN_PICKS


def test_docs_from_before_the_floor_are_served_as_stored(monkeypatch):
    _read(monkeypatch, _stored())
    doc = draft_recs.get_draft_recs("cards", "offering")
    assert [r["id"] for r in doc["recommends"]] == ["THIN", "REAL"]
    assert "min_picks" not in doc


def test_offer_scoring_still_uses_every_stored_row(monkeypatch):
    _read(monkeypatch, _stored())
    out = draft_recs.score_offer(["cards:OFFERING"], ["THIN"])
    assert out["ranked"][0]["reasons"][0]["lift"] == 2.2


@pytest.fixture
def catalog(monkeypatch):
    cards = frozenset({"GOOD", "WEAK", "TRAP", "HELD"})
    monkeypatch.setattr(
        draft_recs, "_official_sets", lambda: {"cards": cards, "relics": frozenset()}
    )


def _screen(floor, picked=None, offered=("GOOD", "WEAK", "TRAP")):
    return [{"card_id": c, "was_picked": c == picked, "floor": floor} for c in offered]


def _run(*screens, win=False, character="IRONCLAD", ascension=10, deck=()):
    return {
        "character": character,
        "ascension": ascension,
        "win": win,
        "deck": list(deck),
        "card_choices": [c for s in screens for c in s],
    }


def test_acts_and_run_floors_come_from_floors_restarting():
    walked = draft_recs._walk_choices(
        _screen(3) + _screen(17) + _screen(2) + _screen(16) + _screen(4)
    )
    seen = sorted({(act, floor, run_floor) for act, floor, run_floor, _ in walked})
    assert seen == [(1, 3, 3), (1, 17, 17), (2, 2, 19), (2, 16, 33), (3, 4, 37)]


def test_later_act_offers_see_cards_added_earlier(catalog):
    run = _run(_screen(17), _screen(5), deck=[{"id": "HELD", "floor_added": 12}])
    ctx, offs = draft_recs._run_context_and_offers(run, {"GOOD", "HELD"}, frozenset())
    assert [floor for _, _, floor in offs] == [17, 22]
    assert ctx == [(12, "cards", "HELD")]


def test_build_splits_screens_and_ignores_shop_shelves(catalog):
    shop = _screen(8, offered=("GOOD", "WEAK", "TRAP", "A", "B"))
    out = draft_recs.compute_recs(
        [_run(_screen(3, "GOOD"), shop, _screen(2), win=True)]
    )
    context = out["context"]
    assert context["screens"] == {"IRONCLAD|a10|1": [1, 0], "IRONCLAD|a10|2": [1, 1]}
    assert context["cards"]["GOOD"]["IRONCLAD|a10|1"] == [1, 1, 1, 0, 0]
    assert context["cards"]["WEAK"]["IRONCLAD|a10|1"] == [1, 0, 0, 1, 0]
    assert context["cards"]["WEAK"]["IRONCLAD|a10|2"] == [1, 0, 0, 1, 1]


def _advise(monkeypatch, cards, offered, screens=None, **kwargs):
    docs = {
        "__base__": {"pref_base": {c: 0.3 for c in cards}},
        "__context__": {"cards": cards, "screens": screens or {}},
    }

    class Coll:
        def find_one(self, query):
            return docs.get(query["_id"])

        def find(self, query):
            return []

    coll = Coll()
    coll.database = {draft_recs.DRAFT_RECS_COLLECTION_NAME: coll}
    from app.services import runs_db_mongo

    monkeypatch.setenv("MONGO_URL", "mongodb://unused")
    monkeypatch.setattr(runs_db_mongo, "_get_collection", lambda: coll)
    monkeypatch.setattr(draft_recs, "_card_meta", lambda lang: {})
    monkeypatch.setattr(draft_recs.app_cache, "get_json", lambda key: None)
    monkeypatch.setattr(draft_recs.app_cache, "set_json", lambda *a: None)
    return draft_recs.score_offer([], offered, **kwargs)


def _cell(offers, picks, skips, picked_wr=0.5, passed_wr=0.5):
    return [
        offers,
        picks,
        round(picks * picked_wr),
        round((offers - picks) * passed_wr),
        skips,
    ]


KEY = "IRONCLAD|a10|1"


def test_skip_when_every_card_loses_to_taking_nothing(monkeypatch):
    cards = {c: {KEY: _cell(1000, 100, 500)} for c in ("GOOD", "WEAK")}
    out = _advise(monkeypatch, cards, ["GOOD", "WEAK"], screens={KEY: [900, 450]})
    assert out["advice"]["pick"] == "SKIP" and out["advice"]["confident"]
    assert out["advice"]["skip"]["skip_rate"] == 0.5


def test_popular_but_losing_card_is_not_pushed(monkeypatch):
    cards = {
        "TRAP": {KEY: _cell(2000, 1200, 100, picked_wr=0.3, passed_wr=0.5)},
        "GOOD": {KEY: _cell(2000, 600, 100)},
    }
    out = _advise(monkeypatch, cards, ["TRAP", "GOOD"])
    trap = out["ranked"][0]
    assert trap["stats"]["losing"] and trap["run_score"] == 0.6
    assert out["advice"]["pick"] == "GOOD"


def test_thin_data_gives_no_pick(monkeypatch):
    out = _advise(monkeypatch, {"GOOD": {KEY: _cell(40, 30, 1)}}, ["GOOD", "NEW"])
    assert out["advice"] == {
        "pick": None,
        "reason": "thin_data",
        "confident": False,
        "context": {"character": None, "ascension": None, "act": None},
        "skip": None,
    }
    assert out["ranked"][1]["stats"] is None


def test_cache_from_before_the_context_doc(monkeypatch):
    out = _advise(monkeypatch, {}, ["GOOD"], character="IRONCLAD")
    assert out["advice"]["reason"] == "no_data"
    assert out["ranked"][0]["run_score"] is None


def test_context_narrows_then_widens_when_thin(monkeypatch):
    cards = {
        "GOOD": {
            KEY: _cell(300, 240, 10),
            "IRONCLAD|a10|2": _cell(50, 5, 20),
            "SILENT|a10|2": _cell(1000, 100, 400),
        }
    }
    ctx = {"character": "character.ironclad", "ascension": 10}
    near = _advise(monkeypatch, cards, ["GOOD"], act=1, **ctx)["ranked"][0]
    assert near["stats"]["scope"] == ["character", "ascension", "act"]
    assert near["run_score"] == 0.8 and near["base"] == 0.3
    wide = _advise(monkeypatch, cards, ["GOOD"], act=2, **ctx)["ranked"][0]
    assert wide["stats"]["scope"] == ["character"]
    assert wide["stats"]["offers"] == 350
