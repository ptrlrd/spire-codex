from scripts import slim_run_docs
from scripts.slim_run_docs import plan

HISTORY = [[{"rooms": [{"room_type": "boss", "model_id": "ENCOUNTER.A_BOSS"}]}]]


def digest(history):
    return {
        "boss_rooms": [["ENCOUNTER.A_BOSS"]] if history else [],
        "ancient_choices": [],
        "shop_potions": [],
    }


def test_digest_is_added_and_history_kept_without_strip():
    update, outcomes = plan({"map_point_history": HISTORY}, digest, False, True)
    assert update == {
        "$set": {
            "boss_rooms": [["ENCOUNTER.A_BOSS"]],
            "ancient_choices": [],
            "shop_potions": [],
        }
    }
    assert outcomes == ["digest"]


def test_strip_removes_history_only_when_backed_up():
    doc = {"map_point_history": HISTORY, **digest(HISTORY)}
    assert plan(doc, digest, True, True) == (
        {"$unset": {"map_point_history": ""}},
        ["strip"],
    )
    assert plan(doc, digest, True, False) == ({}, ["no_backup"])


def test_digest_and_strip_land_in_one_update():
    update, outcomes = plan({"map_point_history": HISTORY}, digest, True, True)
    assert set(update) == {"$set", "$unset"}
    assert outcomes == ["digest", "strip"]


def test_a_differing_blob_keeps_the_history():
    doc = {"map_point_history": HISTORY, **digest(HISTORY)}
    update, outcomes = plan(doc, digest, True, True, blob_history=[])
    assert update == {}
    assert outcomes == ["mismatch"]
    update, outcomes = plan(doc, digest, True, True, blob_history=HISTORY)
    assert outcomes == ["strip"]


def test_a_run_without_history_takes_its_digest_from_the_blob():
    update, outcomes = plan({}, digest, True, True, fallback=HISTORY)
    assert update["$set"]["boss_rooms"] == [["ENCOUNTER.A_BOSS"]]
    assert "$unset" not in update
    assert outcomes == ["digest"]
    update, outcomes = plan({}, digest, True, False)
    assert update["$set"]["boss_rooms"] == []
    assert outcomes == ["no_source", "digest"]


def test_a_finished_run_is_left_alone():
    assert plan(digest(HISTORY), digest, True, True) == ({}, [])


def test_existing_digest_fields_are_not_overwritten():
    doc = {"map_point_history": HISTORY, "boss_rooms": [["KEEP"]]}
    update, _ = plan(doc, digest, False, True)
    assert "boss_rooms" not in update["$set"]
    assert set(update["$set"]) == {"ancient_choices", "shop_potions"}


def test_dry_run_is_bounded():
    assert slim_run_docs.DRY_RUN_LIMIT == 2000
