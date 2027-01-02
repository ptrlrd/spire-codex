"""Entity titles from the game's localization tables."""

import re


def readable_class_name(class_name: str) -> str:
    """Spell a PascalCase class name as words, for entities with no title."""
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", class_name)


def title_map(table: dict) -> dict[str, str]:
    """Titles by entity id. Most entities have `ID.title`; one whose name
    changes in play (Dingy Dagger) only has `ID.title.<form>` keys, and the
    form it starts as is the one named in its id."""
    titles: dict[str, str] = {}
    forms: dict[str, dict[str, str]] = {}
    for key, value in table.items():
        if key.endswith(".title"):
            titles[key.removesuffix(".title")] = value
            continue
        entity_id, marker, form = key.partition(".title.")
        if marker and "." not in entity_id and "." not in form:
            forms.setdefault(entity_id, {})[form] = value
    for entity_id, by_form in forms.items():
        words = entity_id.split("_")
        for form, value in by_form.items():
            if form.upper() in words:
                titles.setdefault(entity_id, value)
    return titles


def localized_title(table: dict, entity_id: str, class_name: str) -> str:
    """The entity's title, or its class name spelled as words."""
    title = table.get(f"{entity_id}.title")
    if title is None:
        title = title_map(
            {k: v for k, v in table.items() if k.startswith(f"{entity_id}.title.")}
        ).get(entity_id)
    return readable_class_name(class_name) if title is None else title
