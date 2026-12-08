"""Work out which enchantments each card can take, from the game's own rules.

Reads every enchantment's CanEnchant and CanEnchantCardType and every card's
type, rarity, tags, keywords, X cost and GainsBlock from the decompiled C#,
then writes the card -> enchantments map the card pages use for the
enchantment switcher. Cards and enchantments are limited to the ids in the
parsed data, so orphans and deprecated classes stay out. Cards that are not
in this build keep the entry they already had, so parsing main does not drop
beta cards. A rule this parser does not recognise is an error, not a guess.
"""

import json
import re
from pathlib import Path

from parser_paths import BASE, DATA_DIR, DECOMPILED

CARDS_DIR = DECOMPILED / "MegaCrit.Sts2.Core.Models.Cards"
ENCHANTMENTS_DIR = DECOMPILED / "MegaCrit.Sts2.Core.Models.Enchantments"
MANIFEST = BASE / "frontend" / "lib" / "card-enchantments.json"

ENCHANTABLE_TYPES = {"Attack", "Skill", "Power"}


def class_name_to_id(name: str) -> str:
    s = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name)
    s = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", "_", s)
    return s.lower()


def _member(source: str, name: str) -> str:
    m = re.search(name + r"\s*=>\s*(.*?);", source, re.DOTALL)
    return m.group(1) if m else ""


def _method(source: str, signature: str) -> str | None:
    m = re.search(signature + r"\s*\{(.*?)\n\t\}", source, re.DOTALL)
    return m.group(1) if m else None


def card_facts(source: str) -> dict | None:
    m = re.search(r":\s*base\([^,]*,\s*CardType\.(\w+),\s*CardRarity\.(\w+)", source)
    if not m:
        return None
    return {
        "type": m.group(1),
        "rarity": m.group(2),
        "tags": set(re.findall(r"CardTag\.(\w+)", _member(source, "CanonicalTags"))),
        "keywords": set(
            re.findall(r"CardKeyword\.(\w+)", _member(source, "CanonicalKeywords"))
        ),
        "costs_x": bool(re.search(r"HasEnergyCostX\s*=>\s*true", source)),
        "gains_block": bool(re.search(r"GainsBlock\s*=>\s*true", source)),
    }


def enchantment_rule(source: str) -> dict:
    rule = {
        "types": None,
        "tags": set(),
        "rarity": None,
        "gains_block": False,
        "keyword": None,
        "not_x": False,
    }
    body = _method(source, r"bool CanEnchantCardType\(CardType \w+\)")
    if body is not None:
        if re.search(r"\(uint\)\(\w+ - 1\) <= 1u", body):
            rule["types"] = {"Attack", "Skill"}
        else:
            rule["types"] = set(re.findall(r"== CardType\.(\w+)", body))
        if not rule["types"]:
            raise ValueError(f"unrecognised card type rule: {body.strip()}")

    body = _method(source, r"bool CanEnchant\(CardModel \w+\)")
    if body is None:
        return rule
    rest = body

    def take(pattern: str) -> list[str]:
        nonlocal rest
        found = re.findall(pattern, rest)
        rest = re.sub(pattern, "", rest)
        return found

    take(r"base\.CanEnchant\(\w+\)")
    rule["tags"] = set(take(r"\w+\.Tags\.Contains\(CardTag\.(\w+)\)"))
    rarity = take(r"\w+\.Rarity == CardRarity\.(\w+)")
    rule["rarity"] = rarity[0] if rarity else None
    rule["gains_block"] = bool(take(r"\w+\.GainsBlock"))
    keyword = take(
        r"!\w+\.GetKeywordsWithSources\(KeywordSources\.Local\)"
        r"\.Contains\(CardKeyword\.(\w+)\)"
    )
    rule["keyword"] = keyword[0] if keyword else None
    take(r"!\w+\.Keywords\.Contains\(CardKeyword\.Unplayable\)")
    rule["not_x"] = bool(take(r"!\w+\.EnergyCost\.CostsX"))
    left = re.sub(r"\b(if|return|true|false)\b|[\s(){};!&|]", "", rest)
    if left:
        raise ValueError(f"unrecognised enchant rule: {left}")
    return rule


def can_enchant(rule: dict, card: dict) -> bool:
    if card["type"] not in ENCHANTABLE_TYPES or "Unplayable" in card["keywords"]:
        return False
    if rule["types"] is not None and card["type"] not in rule["types"]:
        return False
    if rule["rarity"] and card["rarity"] != rule["rarity"]:
        return False
    if rule["tags"] and not rule["tags"] & card["tags"]:
        return False
    if rule["gains_block"] and not card["gains_block"]:
        return False
    if rule["keyword"] and rule["keyword"] not in card["keywords"]:
        return False
    if rule["not_x"] and card["costs_x"]:
        return False
    return True


def _data_ids(name: str) -> set[str]:
    path = DATA_DIR / "eng" / name
    return {row["id"].lower() for row in json.loads(path.read_text(encoding="utf-8"))}


def _sources(directory: Path, ids: set[str]) -> dict[str, str]:
    out = {}
    for path in sorted(directory.glob("*.cs")):
        entity_id = class_name_to_id(path.stem)
        if entity_id in ids:
            out[entity_id] = path.read_text(encoding="utf-8-sig")
    return out


def build(card_sources: dict[str, str], enchantment_sources: dict[str, str]) -> dict:
    rules = {eid: enchantment_rule(src) for eid, src in enchantment_sources.items()}
    out: dict[str, list[str]] = {}
    for card_id, source in card_sources.items():
        facts = card_facts(source)
        if facts is None:
            continue
        out[card_id] = sorted(eid for eid, r in rules.items() if can_enchant(r, facts))
    return out


def merge(existing: dict, built: dict) -> dict:
    merged = {**existing, **built}
    return {card_id: merged[card_id] for card_id in sorted(merged) if merged[card_id]}


def render(manifest: dict) -> str:
    lines = []
    for card_id, ids in manifest.items():
        inline = f"  {json.dumps(card_id)}: {json.dumps(ids)}"
        if len(inline) + 1 <= 80:
            lines.append(inline)
        else:
            items = ",\n".join(f"    {json.dumps(i)}" for i in ids)
            lines.append(f"  {json.dumps(card_id)}: [\n{items}\n  ]")
    return "{\n" + ",\n".join(lines) + "\n}\n"


def main() -> None:
    built = build(
        _sources(CARDS_DIR, _data_ids("cards.json")),
        _sources(ENCHANTMENTS_DIR, _data_ids("enchantments.json")),
    )
    existing = (
        json.loads(MANIFEST.read_text(encoding="utf-8")) if MANIFEST.exists() else {}
    )
    merged = merge(existing, built)
    MANIFEST.write_text(render(merged), encoding="utf-8")
    print(f"Card enchantments: {len(built)} cards parsed, {len(merged)} in the map")


if __name__ == "__main__":
    main()
