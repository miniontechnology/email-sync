"""Address-book and calendar collection inclusion and destination rules."""

from dataclasses import replace

from emailsync.options import Options


def _fields_for_kind(kind):
    if kind == "contacts":
        return "exclude_address_books", "address_book_map", "Contacts"
    if kind == "calendars":
        return "exclude_calendars", "calendar_map", "Calendar"
    raise ValueError("kind must be contacts or calendars")


def collection_target(kind: str, name: str, options: Options) -> str | None:
    """Return the destination collection name, or None when the source is excluded."""
    exclude_field, map_field, fallback = _fields_for_kind(kind)
    if name in getattr(options, exclude_field):
        return None
    mapping = getattr(options, map_field)
    if name in mapping:
        return mapping[name].strip() or None
    return name.strip() or fallback


def collection_rows(kind: str, names: list[str], options: Options) -> list[dict]:
    """Build editable source-collection rows without changing migration options."""
    exclude_field, map_field, _fallback = _fields_for_kind(kind)
    excluded = set(getattr(options, exclude_field))
    mapping = getattr(options, map_field)
    neutral_options = replace(options, **{exclude_field: [], map_field: {}})
    rows = []
    keys = set()

    for name in names:
        target = collection_target(kind, name, neutral_options)
        rows.append(
            {
                "key": name,
                "name": name,
                "default_target": target,
                "included": collection_target(kind, name, options) is not None,
                "dest": mapping.get(name, ""),
                "missing": False,
            }
        )
        keys.add(name)

    for key in (excluded | set(mapping)) - keys:
        rows.append(
            {
                "key": key,
                "name": key,
                "default_target": collection_target(kind, key, neutral_options),
                "included": collection_target(kind, key, options) is not None,
                "dest": mapping.get(key, ""),
                "missing": True,
            }
        )

    rows.sort(key=lambda row: (row["missing"], row["name"].casefold()))
    return rows
