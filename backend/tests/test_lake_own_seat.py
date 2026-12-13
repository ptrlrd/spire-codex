"""The lake keeps one seat per run document, so a co-op sibling's rows sit
on its own seat index, not seat 1. Readers that pair two seat tables must
meet on that index."""

import duckdb

from app.services import lake_stats, run_entity_stats as res


def test_smith_pairs_follow_the_documents_own_seat(tmp_path, monkeypatch):
    monkeypatch.setattr(lake_stats, "LAKE_DIR", tmp_path)
    monkeypatch.setattr(res, "_upgradeable_card_ids", lambda: frozenset())
    con = duckdb.connect()

    def write(name, sql):
        con.execute(f"COPY ({sql}) TO '{tmp_path}/{name}.parquet' (FORMAT parquet)")

    write(
        "runs",
        "SELECT * FROM (VALUES"
        " ('guest', 'SILENT', 5, NULL::VARCHAR, true, 'standard', 2, ''),"
        " ('solo', 'IRONCLAD', 5, NULL::VARCHAR, true, 'standard', 1, ''))"
        " t(run_hash, character, ascension, username, win, game_mode,"
        " player_count, build_id)",
    )
    write("excluded", "SELECT 'x' AS run_hash WHERE false")
    write(
        "players",
        "SELECT * FROM (VALUES ('guest', 2, 77, 'SILENT'),"
        " ('solo', 1, 76561198000000001, 'IRONCLAD'))"
        " t(run_hash, player_idx, player_id, character)",
    )
    write(
        "upgrades",
        "SELECT * FROM (VALUES ('guest', 6, 77, 'NEUTRALIZE'), ('solo', 6, 1, 'BASH'))"
        " t(run_hash, floor, player_id, card)",
    )
    write(
        "deck",
        "SELECT * FROM (VALUES ('guest', 2, 'NEUTRALIZE', 0), ('guest', 2, 'SURVIVOR', 0),"
        " ('solo', 1, 'BASH', 0), ('solo', 1, 'ANGER', 3))"
        " t(run_hash, player_idx, card, floor_added)",
    )
    assert lake_stats.upgrade_pair_counts_by_tier(con) == {
        (0, 0, 2, "SILENT"): {("NEUTRALIZE", "SURVIVOR"): 1},
        (0, 0, 1, "IRONCLAD"): {("BASH", "ANGER"): 1},
    }
    assert lake_stats.smith_extract(con)[1] == {
        "standard|2|0|0|SILENT": {"NEUTRALIZE": [1, 1]},
        "standard|1|0|0|IRONCLAD": {"BASH": [1, 1]},
    }
    assert lake_stats.upgrade_pair_counts(con) == {
        ("NEUTRALIZE", "SURVIVOR"): 1,
        ("BASH", "ANGER"): 1,
    }
