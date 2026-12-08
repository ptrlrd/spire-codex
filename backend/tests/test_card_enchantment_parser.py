import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app" / "parsers"))

import card_enchantment_parser as parser  # noqa: E402


def card(kind="Skill", rarity="Common", extra=""):
    return (
        "public sealed class Thing : CardModel\n{\n"
        f"{extra}\n"
        "\tpublic Thing()\n"
        f"\t\t: base(1, CardType.{kind}, CardRarity.{rarity}, TargetType.Self)\n"
        "\t{\n\t}\n}\n"
    )


def enchantment(body=""):
    return f"public sealed class Thing : EnchantmentModel\n{{\n{body}\n}}\n"


TYPE_ATTACK = (
    "\tpublic override bool CanEnchantCardType(CardType cardType)\n\t{\n"
    "\t\treturn cardType == CardType.Attack;\n\t}\n"
)
TYPE_ATTACK_OR_SKILL = (
    "\tpublic override bool CanEnchantCardType(CardType cardType)\n\t{\n"
    "\t\tif ((uint)(cardType - 1) <= 1u)\n\t\t{\n\t\t\treturn true;\n\t\t}\n"
    "\t\treturn false;\n\t}\n"
)
GAINS_BLOCK = (
    "\tpublic override bool CanEnchant(CardModel card)\n\t{\n"
    "\t\tif (base.CanEnchant(card))\n\t\t{\n\t\t\treturn card.GainsBlock;\n\t\t}\n"
    "\t\treturn false;\n\t}\n"
)
BASIC_STRIKE_OR_DEFEND = (
    "\tpublic override bool CanEnchant(CardModel c)\n\t{\n"
    "\t\tif (base.CanEnchant(c) && c.Rarity == CardRarity.Basic)\n\t\t{\n"
    "\t\t\tif (!c.Tags.Contains(CardTag.Strike))\n\t\t\t{\n"
    "\t\t\t\treturn c.Tags.Contains(CardTag.Defend);\n\t\t\t}\n"
    "\t\t\treturn true;\n\t\t}\n\t\treturn false;\n\t}\n"
)
LOCAL_EXHAUST = (
    "\tpublic override bool CanEnchant(CardModel card)\n\t{\n"
    "\t\tif (!base.CanEnchant(card))\n\t\t{\n\t\t\treturn false;\n\t\t}\n"
    "\t\tif (!card.GetKeywordsWithSources(KeywordSources.Local)"
    ".Contains(CardKeyword.Exhaust))\n\t\t{\n\t\t\treturn false;\n\t\t}\n"
    "\t\treturn true;\n\t}\n"
)
PLAYABLE_NOT_X = (
    "\tpublic override bool CanEnchant(CardModel card)\n\t{\n"
    "\t\tif (base.CanEnchant(card) && "
    "!card.Keywords.Contains(CardKeyword.Unplayable))\n\t\t{\n"
    "\t\t\treturn !card.EnergyCost.CostsX;\n\t\t}\n\t\treturn false;\n\t}\n"
)
EXHAUST = (
    "\tpublic override IEnumerable<CardKeyword> CanonicalKeywords => "
    "new List<CardKeyword>(CardKeyword.Exhaust);\n"
)
UNPLAYABLE = (
    "\tpublic override IEnumerable<CardKeyword> CanonicalKeywords => "
    "new List<CardKeyword>(CardKeyword.Unplayable);\n"
)
STRIKE = (
    "\tprotected override HashSet<CardTag> CanonicalTags => "
    "new HashSet<CardTag> { CardTag.Strike };\n"
)

ENCHANTMENTS = {
    "any": enchantment(),
    "attack_only": enchantment(TYPE_ATTACK),
    "attack_or_skill": enchantment(TYPE_ATTACK_OR_SKILL),
    "block": enchantment(GAINS_BLOCK),
    "starter": enchantment(BASIC_STRIKE_OR_DEFEND),
    "exhaust": enchantment(LOCAL_EXHAUST),
    "not_x": enchantment(PLAYABLE_NOT_X),
}


def enchantments_for(source):
    return parser.build({"thing": source}, ENCHANTMENTS)["thing"]


def test_a_plain_skill_takes_the_unrestricted_ones():
    assert enchantments_for(card()) == ["any", "attack_or_skill", "not_x"]


def test_card_type_rules():
    assert "attack_only" in enchantments_for(card("Attack"))
    assert "attack_only" not in enchantments_for(card("Power"))
    assert "attack_or_skill" not in enchantments_for(card("Power"))


def test_curses_statuses_and_unplayable_cards_take_none():
    assert enchantments_for(card("Curse")) == []
    assert enchantments_for(card("Status")) == []
    assert enchantments_for(card(extra=UNPLAYABLE)) == []


def test_card_property_rules():
    block = "\tpublic override bool GainsBlock => true;\n"
    x_cost = "\tprotected override bool HasEnergyCostX => true;\n"
    assert "block" in enchantments_for(card(extra=block))
    assert "exhaust" in enchantments_for(card(extra=EXHAUST))
    assert "not_x" not in enchantments_for(card(extra=x_cost))
    assert "starter" in enchantments_for(card("Attack", "Basic", STRIKE))
    assert "starter" not in enchantments_for(card("Attack", "Common", STRIKE))
    assert "starter" not in enchantments_for(card("Attack", "Basic"))


def test_an_unknown_rule_is_an_error():
    odd = enchantment(
        "\tpublic override bool CanEnchant(CardModel card)\n\t{\n"
        "\t\treturn base.CanEnchant(card) && card.IsUpgraded;\n\t}\n"
    )
    with pytest.raises(ValueError):
        parser.enchantment_rule(odd)


def test_cards_outside_this_build_keep_their_entry():
    merged = parser.merge(
        {"beta_card": ["any"], "changed": ["any"], "now_none": ["any"]},
        {"changed": ["block"], "now_none": [], "new": ["any"]},
    )
    assert merged == {"beta_card": ["any"], "changed": ["block"], "new": ["any"]}


def test_the_file_is_written_the_way_prettier_wants_it():
    long = [f"enchantment_{n}" for n in range(6)]
    assert parser.render({"a": ["x"], "b": long}) == (
        '{\n  "a": ["x"],\n  "b": [\n'
        + ",\n".join(f'    "{name}"' for name in long)
        + "\n  ]\n}\n"
    )
