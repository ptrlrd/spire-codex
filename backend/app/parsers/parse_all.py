"""Run all parsers and generate structured JSON data files."""

import sys
from card_parser import main as parse_cards
from character_parser import main as parse_characters
from relic_parser import main as parse_relics
from monster_parser import main as parse_monsters
from potion_parser import main as parse_potions
from enchantment_parser import main as parse_enchantments
from encounter_parser import main as parse_encounters
from event_parser import main as parse_events
from power_parser import main as parse_powers
from keyword_parser import main as parse_keywords_etc
from badge_parser import main as parse_badges
from epoch_parser import main as parse_epochs
from act_parser import main as parse_acts
from ascension_parser import main as parse_ascensions
from game_mode_parser import main as parse_game_modes
from pool_parser import main as parse_pools
from translation_parser import main as parse_translations
from news_parser import main as parse_news
from localization_parser import main as parse_localizations
from parser_paths import loc_dir

LANGUAGES = [
    "ara",
    "deu",
    "eng",
    "esp",
    "fra",
    "ind",
    "ita",
    "jpn",
    "kor",
    "pol",
    "ptb",
    "rus",
    "spa",
    "tha",
    "tur",
    "zhs",
    # Traditional Chinese: added to the game in v0.109.0 (2026-07-16 patch),
    # with English fallback for strings not yet translated.
    "zht",
]


def languages_with_text(languages: list[str]) -> list[str]:
    """The languages this game build ships localization for. Parsing one it
    lacks would write rows named after C# classes over that language's data."""
    return [lang for lang in languages if loc_dir(lang).is_dir()]


def parse_language(lang: str):
    """Run all parsers for a single language."""
    parse_cards(lang)
    parse_characters(lang)
    parse_relics(lang)
    # Encounters must run before monsters: monster_parser reads the
    # parsed encounters.json to back-link "this monster appears in
    # encounter X" into each monster record. Running them out of order
    # silently nulled every monster's `encounters` field on the first
    # pass against a fresh data dir — caught when cutting beta v0.105.0
    # against an empty data-beta/v0.105.0/.
    parse_encounters(lang)
    parse_monsters(lang)
    parse_potions(lang)
    parse_enchantments(lang)
    parse_events(lang)
    parse_powers(lang)
    parse_keywords_etc(lang)
    parse_badges(lang)
    parse_epochs(lang)
    parse_acts(lang)
    parse_ascensions(lang)
    parse_game_modes(lang)
    parse_pools(lang)  # Must run after potions
    parse_translations(lang)
    parse_localizations(lang)


if __name__ == "__main__":
    # Usage: python3 parse_all.py [--lang LANG|all]
    lang_arg = "all"
    if "--lang" in sys.argv:
        idx = sys.argv.index("--lang")
        if idx + 1 < len(sys.argv):
            lang_arg = sys.argv[idx + 1]

    if lang_arg == "all":
        languages = LANGUAGES
    else:
        languages = [lang_arg]

    print("=== Parsing Slay the Spire 2 Game Data ===\n")
    parseable = languages_with_text(languages)
    for lang in languages:
        if lang not in parseable:
            print(f"\n--- Language: {lang} skipped, no localization in this build ---")
            continue
        print(f"\n--- Language: {lang} ---")
        parse_language(lang)
    # Guides are language-independent
    from guide_parser import main as parse_guides

    parse_guides()

    # Steam news is language-agnostic — fetch once after the per-lang sweep.
    parse_news()

    # Ancient relic pools — language-agnostic. GENERATES
    # `data/ancient_pools.json` straight from the C# event sources so relic
    # additions/moves can never silently drift the /ancients page (the recurring
    # bug behind PR #170 and the v0.107.1 follow-up). Conditions/descriptions
    # are carried forward from the previous file; membership comes from the C#.
    from ancient_pool_parser import main as parse_ancient_pools

    parse_ancient_pools()

    # Rest-site options, generated from the C# option classes so the
    # campfire stats can reject modded choices without a hand list.
    from rest_site_parser import main as parse_rest_site_options

    parse_rest_site_options(languages)

    # Merchant pricing config — language-agnostic. Pulls card / potion /
    # relic / removal cost constants from the C# entry classes so the
    # frontend `/merchant` page can render from data instead of hardcoded
    # numbers (which silently desync on every Mega Crit balance pass).
    from merchant_parser import main as parse_merchant_config

    parse_merchant_config()

    # Mechanics page constants — language-agnostic. Pulls named numeric
    # constants out of the C# odds files so the /mechanics pages have
    # an authoritative source instead of hand-typed numbers (which
    # drift silently on every Mega Crit balance pass).
    from mechanics_constants_parser import main as parse_mechanics_constants

    parse_mechanics_constants()

    from card_enchantment_parser import main as parse_card_enchantments

    parse_card_enchantments()

    print("\n=== Done! ===")
