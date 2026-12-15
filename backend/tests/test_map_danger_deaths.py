"""Where you die counts a death only for a lost run that names its killer.
Wins carry the NONE.NONE sentinel and abandons name the room the player quit
in; counting either put every win's last fight down as a death."""

import duckdb
import pytest

from app.services import community_stats
from app.services.lake_stats import _DIED_SQL

_ACT_THREE_BOSSES = [
    [
        {
            "map_point_type": "monster",
            "player_stats": [{"max_hp": 80, "damage_taken": 8}],
        }
    ],
    [{"map_point_type": "elite", "player_stats": [{"max_hp": 80, "damage_taken": 20}]}],
    [
        {
            "map_point_type": "boss",
            "player_stats": [{"max_hp": 80, "damage_taken": 30}],
        },
        {
            "map_point_type": "boss",
            "player_stats": [{"max_hp": 80, "damage_taken": 40}],
        },
    ],
]


def _deaths(blob: dict, *, is_win: bool, is_abandoned: bool = False) -> int:
    acc = community_stats._new_acc_one()
    community_stats._accumulate_one(
        acc,
        {"map_point_history": _ACT_THREE_BOSSES, **blob},
        run_hash="r1",
        is_win=is_win,
        character="ironclad",
        ascension=10,
        is_abandoned=is_abandoned,
    )
    return sum(rec[2] for rec in acc["map_danger"].values())


def test_a_win_is_not_a_death():
    blob = {"killed_by_encounter": "NONE.NONE", "killed_by_event": "NONE.NONE"}
    assert _deaths(blob, is_win=True) == 0


def test_an_abandon_is_not_a_death():
    blob = {"killed_by_encounter": "NONE.NONE", "killed_by_event": "EVENT.NEOW"}
    assert _deaths(blob, is_win=False, is_abandoned=True) == 0


def test_an_abandon_flagged_only_in_the_blob_is_not_a_death():
    blob = {
        "was_abandoned": True,
        "killed_by_encounter": "ENCOUNTER.KAISER_CRAB_BOSS",
        "killed_by_event": "NONE.NONE",
    }
    assert _deaths(blob, is_win=False) == 0


def test_a_loss_dies_at_its_last_node():
    acc = community_stats._new_acc_one()
    community_stats._accumulate_one(
        acc,
        {
            "map_point_history": _ACT_THREE_BOSSES,
            "killed_by_encounter": "ENCOUNTER.KAISER_CRAB_BOSS",
            "killed_by_event": "NONE.NONE",
        },
        run_hash="r1",
        is_win=False,
        character="ironclad",
        ascension=10,
    )
    assert acc["map_danger"][(2, "boss")][2] == 1
    assert acc["map_danger"][(1, "elite")][2] == 0


def test_a_loss_to_an_event_is_a_death():
    blob = {"killed_by_encounter": "NONE.NONE", "killed_by_event": "EVENT.PUNCH_OFF"}
    assert _deaths(blob, is_win=False) == 1


@pytest.mark.parametrize(
    ("win", "abandoned", "encounter", "event", "died"),
    [
        (True, False, "NONE", "NONE", False),
        (False, True, "NONE", "NEOW", False),
        (False, True, "KAISER_CRAB_BOSS", "NONE", False),
        (False, False, "KAISER_CRAB_BOSS", "NONE", True),
        (False, False, "NONE", "PUNCH_OFF", True),
        (False, False, "", None, False),
        (None, None, "KAISER_CRAB_BOSS", None, True),
    ],
)
def test_lake_died_flag_matches_the_walk(win, abandoned, encounter, event, died):
    row = duckdb.execute(
        f"SELECT {_DIED_SQL} FROM (SELECT ?::BOOLEAN AS win, ?::BOOLEAN AS was_abandoned,"
        " ?::VARCHAR AS killed_by_encounter, ?::VARCHAR AS killed_by_event) e",
        [win, abandoned, encounter, event],
    ).fetchone()
    assert row[0] is died
