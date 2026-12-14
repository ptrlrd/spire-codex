import json

import pytest

from app.services import lake_stats, run_entity_stats as res

CELLS = {
    "standard|1|1|2|IRONCLAD": {"BASH": [10, 6], "ANGER": [2, 1]},
    "standard|1|0|0|IRONCLAD": {"BASH": [5, 1]},
    "daily|2|1|0|SILENT": {"NEUTRALIZE": [4, 2]},
}


def test_fold_smith_counts_by_bracket_parts():
    f = lake_stats.fold_smith_counts
    assert f(CELLS) == {"BASH": [15, 7], "ANGER": [2, 1], "NEUTRALIZE": [4, 2]}
    assert f(CELLS, players="1") == {"BASH": [15, 7], "ANGER": [2, 1]}
    assert f(CELLS, skill=0) == {"BASH": [10, 6], "ANGER": [2, 1], "NEUTRALIZE": [4, 2]}
    assert f(CELLS, skill=2) == {"BASH": [10, 6], "ANGER": [2, 1]}
    assert f(CELLS, skill=3) == {}
    assert f(CELLS, mode="daily") == {"NEUTRALIZE": [4, 2]}
    assert f(CELLS, character="IRONCLAD", players="2") == {}


@pytest.fixture
def stores(tmp_path, monkeypatch):
    monkeypatch.setattr(lake_stats, "LAKE_DIR", tmp_path)
    monkeypatch.setattr(lake_stats, "_entity_store_cache", None)
    monkeypatch.setattr(lake_stats, "_upgrade_store_cache", None)
    monkeypatch.setattr(res, "_official_entity_ids", lambda etype: frozenset())
    (tmp_path / "entity_store.json").write_text(
        json.dumps(
            {
                "entities": {
                    "cards": {
                        "BASH": {"upg": {"elo": 1500.0}},
                        "ANGER": {"upg": {"elo": 1600.0}},
                        "NEUTRALIZE": {"upg": {"elo": None}},
                    }
                },
                "bracket_elo": {
                    "upg:pl:1": {"BASH": 1700.0, "ANGER": 1400.0},
                    "upg:char:IRONCLAD": {"BASH": 1650.0},
                },
            }
        )
    )
    (tmp_path / "upgrade_store.json").write_text(
        json.dumps({"cells": CELLS, "data_through": "2026-12-01"})
    )
    return tmp_path


def test_all_runs_table_reads_the_all_runs_upgrade_elo(stores):
    out = res.get_upgrade_metrics_table("all")
    assert [r["id"] for r in out["rows"]] == ["ANGER", "BASH", "NEUTRALIZE"]
    bash = out["rows"][1]
    assert bash["elo"] == 1500.0
    assert (bash["picks"], bash["wins"], bash["win_rate"]) == (15, 7, 46.7)
    assert out["rows"][2]["elo"] is None
    assert out["total_smiths"] == 21
    assert out["data_through"] == "2026-12-01"


def test_bracket_and_character_tables_use_their_own_fits(stores):
    solo = res.get_upgrade_metrics_table("solo")
    assert [(r["id"], r["elo"]) for r in solo["rows"]] == [
        ("BASH", 1700.0),
        ("ANGER", 1400.0),
    ]
    ironclad = res.get_upgrade_metrics_table("all", "ironclad")
    assert ironclad["character"] == "IRONCLAD"
    assert [(r["id"], r["elo"], r["picks"]) for r in ironclad["rows"]] == [
        ("BASH", 1650.0, 15),
        ("ANGER", None, 2),
    ]
    silent = res.get_upgrade_metrics_table("all", "SILENT")
    assert [(r["id"], r["elo"]) for r in silent["rows"]] == [("NEUTRALIZE", None)]


def test_version_brackets_are_rejected(stores):
    with pytest.raises(res.UnknownBracket):
        res.get_upgrade_metrics_table("solo:v0.115.0")
