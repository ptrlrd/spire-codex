"""The run document carries a small digest of its per-room history, so the
run list, the shop potion stats and a player's ancient picks no longer need
the history itself."""

from app.services import runs_db_mongo

HISTORY = [
    [
        {
            "rooms": [{"room_type": "shop", "model_id": "SHOP"}],
            "player_stats": [
                {
                    "potion_choices": [
                        {"choice": "POTION.FIRE", "was_picked": True},
                        {"choice": "POTION.ICE", "was_picked": False},
                    ]
                },
                {"potion_choices": [{"choice": "POTION.FIRE"}]},
            ],
        },
        {
            "rooms": [{"room_type": "monster", "model_id": "ENCOUNTER.JAW"}],
            "player_stats": [{"potion_choices": [{"choice": "POTION.DROP"}]}],
        },
        {
            "rooms": [{"room_type": "Boss", "model_id": "ENCOUNTER.A_BOSS"}],
            "player_stats": [
                {
                    "ancient_choice": [
                        {"TextKey": "RELIC_A", "was_chosen": True},
                        {"TextKey": "RELIC_B", "was_chosen": False},
                    ]
                }
            ],
        },
    ],
    [{"rooms": [{"room_type": "monster"}]}],
    "junk",
]


def test_digest_keeps_bosses_ancients_and_shop_potions():
    out = runs_db_mongo.history_digest(HISTORY)
    assert out["boss_rooms"] == [["ENCOUNTER.A_BOSS"], [], []]
    assert out["ancient_choices"] == [
        {"id": "RELIC_A", "picked": True},
        {"id": "RELIC_B", "picked": False},
    ]
    assert out["shop_potions"] == [
        {"id": "POTION.FIRE", "picked": True},
        {"id": "POTION.ICE", "picked": False},
        {"id": "POTION.FIRE", "picked": False},
    ]


def test_digest_of_a_missing_history_is_empty():
    empty = {"boss_rooms": [], "ancient_choices": [], "shop_potions": []}
    assert runs_db_mongo.history_digest(None) == empty
    assert runs_db_mongo.history_digest("nope") == empty


def test_run_list_prefers_the_stored_boss_rooms():
    field = runs_db_mongo._KEY_PICK_FIELDS["boss_rooms"]
    assert field["$ifNull"][0] == "$boss_rooms"
    assert "$map" in field["$ifNull"][1]


def test_offer_rows_merge_digest_and_legacy_runs():
    merged = runs_db_mongo._merge_offer_rows(
        [{"_id": "A", "picked": 1, "offered": 3}],
        [{"_id": "A", "picked": 2, "offered": 2}, {"_id": "B", "offered": 1}],
    )
    assert sorted(merged, key=lambda r: r["_id"]) == [
        {"_id": "A", "picked": 3, "offered": 5},
        {"_id": "B", "picked": 0, "offered": 1},
    ]


def test_digest_pipeline_only_reads_runs_that_have_the_field():
    stages = runs_db_mongo._digest_offer_pipeline({"steam_id": "s"}, "ancient_choices")
    assert stages[0] == {
        "$match": {"steam_id": "s", "ancient_choices": {"$exists": True}}
    }
    assert stages[1] == {"$unwind": "$ancient_choices"}


def test_upload_stores_the_digest_and_not_the_history():
    import inspect

    source = inspect.getsource(runs_db_mongo._submit_player_run)
    assert '"map_point_history": data.get' not in source
    assert '**history_digest(data.get("map_point_history"))' in source
