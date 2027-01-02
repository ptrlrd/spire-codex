"""Titles for entities whose localization table lacks a plain `ID.title`."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app" / "parsers"))

from loc_titles import localized_title, readable_class_name, title_map  # noqa: E402

CARDS = {
    "BASH.title": "Bash",
    "DINGY_DAGGER.title.fine": "Fine Dagger",
    "DINGY_DAGGER.title.dingy": "薄汚れた短剣",
    "DINGY_DAGGER.title.pristine": "Pristine Dagger",
}


def test_a_plain_title_wins():
    assert localized_title(CARDS, "BASH", "Bash") == "Bash"


def test_a_title_with_forms_uses_the_one_named_in_the_id():
    assert localized_title(CARDS, "DINGY_DAGGER", "DingyDagger") == "薄汚れた短剣"
    assert title_map(CARDS)["DINGY_DAGGER"] == "薄汚れた短剣"


def test_other_title_keys_do_not_become_entity_titles():
    table = {"SEA_GLASS.title": "Sea Glass", "SEA_GLASS.IRONCLAD.title": "Red"}
    assert title_map(table) == {
        "SEA_GLASS": "Sea Glass",
        "SEA_GLASS.IRONCLAD": "Red",
    }


def test_no_title_spells_the_class_name_as_words():
    assert localized_title({}, "DINGY_DAGGER", "DingyDagger") == "Dingy Dagger"
    assert readable_class_name("Bash") == "Bash"
    assert readable_class_name("TheABCRelic") == "The ABC Relic"
