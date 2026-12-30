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
        [_run(_screen(17, "GOOD"), shop, _screen(2), win=True)]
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
    monkeypatch.setattr(draft_recs, "_context_local", None)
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
    assert trap["stats"]["win_delta"] < -0.15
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
    # 240/300, shrunk toward the card's all-runs 345/1350.
    assert near["run_score"] == round((240 + 30 * 345 / 1350) / 330, 4)
    assert near["base"] == 0.3
    wide = _advise(monkeypatch, cards, ["GOOD"], act=2, **ctx)["ranked"][0]
    assert wide["stats"]["scope"] == ["character"]
    assert wide["stats"]["offers"] == 350


def test_missing_floor_does_not_start_an_act(catalog):
    rows = _screen(14) + _screen(None, "GOOD") + _screen(0) + _screen(15)
    walked = list(draft_recs._walk_choices(rows))
    assert {act for act, *_ in walked} == {1}
    assert [r for _, f, r, _ in walked if f] == [14] * 3 + [15] * 3
    assert {(f, r) for _, f, r, _ in walked if not f} == {(None, 0)}
    out = draft_recs.compute_recs([_run(rows)])
    assert out["context"]["screens"] == {"IRONCLAD|a10|1": [2, 2]}
    assert out["base"]["pref_base"]["GOOD"] == 0.25


def test_out_of_order_shop_row_stays_in_its_act():
    shop = _screen(4, offered=("GOOD", "WEAK", "TRAP", "A", "B"))
    rows = _screen(16) + shop + _screen(17) + _screen(2) + _screen(9)
    walked = [(act, r) for act, _, r, _ in draft_recs._walk_choices(rows)]
    assert sorted(set(walked)) == [(1, 4), (1, 16), (1, 17), (2, 19), (2, 26)]


def test_small_drops_and_single_act_runs_never_advance():
    for rows, acts in ((_screen(9) + _screen(3), None), (_screen(16) + _screen(3), 1)):
        assert {a for a, *_ in draft_recs._walk_choices(rows, acts)} == {1}


def test_lift_alone_neither_picks_nor_skips(monkeypatch):
    stats = draft_recs._card_stats(
        {KEY: _cell(1000, 100, 150)}, list(draft_recs._scopes("", None, None)), 3.0
    )
    assert stats["vs_skip"] == 0.4
    assert stats["beats_skip"] is False and stats["skip_clear"] is False
    assert draft_recs._advise([{"id": "GOOD", "run_score": 0.3, "stats": stats}]) == {
        "pick": None,
        "reason": "no_clear_choice",
        "confident": False,
    }


def test_a_close_call_is_not_a_skip(monkeypatch):
    out = _advise(monkeypatch, {"GOOD": {KEY: _cell(1000, 95, 105)}}, ["GOOD"])
    assert out["ranked"][0]["stats"]["beats_skip"] is False
    assert out["advice"]["reason"] == "no_clear_choice"


def test_a_win_gap_inside_the_noise_is_not_losing(monkeypatch):
    cards = {"GOOD": {KEY: _cell(400, 100, 50, picked_wr=0.45, passed_wr=0.5)}}
    stats = _advise(monkeypatch, cards, ["GOOD"])["ranked"][0]["stats"]
    assert stats["win_delta"] < -0.02 and stats["win_confident"]
    assert stats["losing"] is False


def test_thin_slices_are_shrunk_toward_the_card(monkeypatch):
    cards = {
        "GOOD": {
            KEY: _cell(200, 200, 0, picked_wr=1.0),
            "SILENT|a10|1": _cell(1800, 200, 900),
        }
    }
    stats = _advise(monkeypatch, cards, ["GOOD"], character="IRONCLAD")
    assert stats["ranked"][0]["stats"]["take_rate"] == round(206 / 230, 4)
    assert stats["ranked"][0]["stats"]["picked_winrate"] < 1.0


@pytest.mark.parametrize("configured", [True, False])
def test_empty_answers_keep_the_advice_shape(monkeypatch, configured):
    if configured:
        monkeypatch.setenv("MONGO_URL", "mongodb://unused")
        offered = []
    else:
        monkeypatch.delenv("MONGO_URL", raising=False)
        offered = ["GOOD"]
    assert draft_recs.score_offer([], offered, act=2) == {
        "ranked": [],
        "advice": {
            "pick": None,
            "reason": "no_data",
            "confident": False,
            "context": {"character": None, "ascension": None, "act": 2},
            "skip": None,
        },
    }


def test_the_context_doc_is_read_once_per_process(monkeypatch):
    reads = []

    class Coll:
        def find_one(self, query):
            reads.append(query["_id"])
            return {"cards": {}, "screens": {}}

    monkeypatch.setattr(draft_recs, "_context_local", None)
    monkeypatch.setattr(draft_recs.app_cache, "get_json", lambda key: None)
    monkeypatch.setattr(draft_recs.app_cache, "set_json", lambda *a: None)
    draft_recs._context_doc(Coll())
    draft_recs._context_doc(Coll())
    assert reads == ["__context__"]


def test_request_limits():
    from pydantic import ValidationError

    from app.routers.draft import DraftAdviceRequest

    DraftAdviceRequest(deck=["A"] * 500, offered=["A"] * 50, ascension=20, act=10)
    for bad in (
        {"deck": ["A"] * 501},
        {"offered": ["A"] * 51},
        {"ascension": 21},
        {"act": 11},
    ):
        with pytest.raises(ValidationError):
            DraftAdviceRequest(**bad)
