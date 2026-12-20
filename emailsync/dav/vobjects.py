"""Small helpers for splitting and identifying vCard and iCalendar data."""

import hashlib
import re
from collections import defaultdict
from urllib.parse import unquote

from icalendar import Calendar


def _unfold(text: str) -> str:
    return re.sub(r"\r?\n[ \t]", "", text)


def _find_unquoted(text: str, character: str) -> int | None:
    quoted = False
    escaped = False
    for index, current in enumerate(text):
        if quoted and escaped:
            escaped = False
        elif quoted and current == "\\":
            escaped = True
        elif current == '"':
            quoted = not quoted
        elif current == character and not quoted:
            return index
    return None


def _split_unquoted(text: str, character: str) -> list[str]:
    parts = []
    start = 0
    quoted = False
    escaped = False
    for index, current in enumerate(text):
        if quoted and escaped:
            escaped = False
        elif quoted and current == "\\":
            escaped = True
        elif current == '"':
            quoted = not quoted
        elif current == character and not quoted:
            parts.append(text[start:index])
            start = index + 1
    parts.append(text[start:])
    return parts


def _scheduling_property(line: str) -> tuple[tuple[str, str], list[str | None]] | None:
    separator = _find_unquoted(line, ":")
    if separator is None:
        return None
    parameters = _split_unquoted(line[:separator], ";")
    name = parameters[0].upper()
    if name not in {"ATTENDEE", "ORGANIZER"}:
        return None
    address = line[separator + 1 :]
    if address[:7].casefold() == "mailto:":
        address = address[7:]
    address = unquote(address)
    agents = []
    for parameter in parameters[1:]:
        parameter_name, equals, value = parameter.partition("=")
        if parameter_name.strip().upper() != "SCHEDULE-AGENT":
            continue
        if not equals:
            agents.append(None)
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1]
        agents.append(value.strip().casefold())
    return (name, address.strip().casefold()), agents


def _suppress_scheduling_property(line: str, keep: frozenset[tuple[str, str]]) -> str | None:
    scheduling_property = _scheduling_property(line)
    if scheduling_property is None:
        return None
    key, _agents = scheduling_property
    if key in keep:
        return line
    separator = _find_unquoted(line, ":")
    parameters = _split_unquoted(line[:separator], ";")
    kept = [parameters[0]]
    for parameter in parameters[1:]:
        name = parameter.split("=", 1)[0].strip().upper()
        if name not in {"SCHEDULE-AGENT", "SCHEDULE-FORCE-SEND"}:
            kept.append(parameter)
    return ";".join([*kept, "SCHEDULE-AGENT=CLIENT"]) + line[separator:]


def server_scheduled_properties(data: bytes | str) -> frozenset[tuple[str, str]]:
    text = data.decode("utf-8", "surrogateescape") if isinstance(data, bytes) else data
    properties = set()
    for line in _unfold(text).splitlines():
        scheduling_property = _scheduling_property(line)
        if scheduling_property is None:
            continue
        key, agents = scheduling_property
        if not agents or any(agent not in {"client", "none"} for agent in agents):
            properties.add(key)
    return frozenset(properties)


def _fold_content_line(line: str) -> list[str]:
    folded = []
    current = []
    octets = 0
    for character in line:
        size = len(character.encode("utf-8", "surrogateescape"))
        if octets + size > 75:
            folded.append("".join(current))
            current = [" "]
            octets = 1
        current.append(character)
        octets += size
    folded.append("".join(current))
    return folded


def suppress_scheduling(data: bytes | str, keep: frozenset[tuple[str, str]] = frozenset()) -> bytes | str:
    is_bytes = isinstance(data, bytes)
    text = data.decode("utf-8", "surrogateescape") if is_bytes else data
    parts = re.split(r"(\r\n|\n|\r)", text)
    physical_lines = [
        (parts[index], parts[index + 1] if index + 1 < len(parts) else "")
        for index in range(0, len(parts), 2)
    ]
    default_ending = next((ending for _line, ending in physical_lines if ending), "\r\n")
    groups = []
    for line, ending in physical_lines:
        if line.startswith((" ", "\t")) and groups:
            groups[-1].append((line, ending))
        else:
            groups.append([(line, ending)])

    output = []
    changed = False
    for group in groups:
        unfolded = group[0][0] + "".join(line[1:] for line, _ending in group[1:])
        updated = _suppress_scheduling_property(unfolded, keep)
        if updated is None or updated == unfolded:
            output.extend(line + ending for line, ending in group)
            continue
        changed = True
        line_ending = next((ending for _line, ending in group if ending), default_ending)
        final_ending = group[-1][1]
        output.append(line_ending.join(_fold_content_line(updated)) + final_ending)

    if not changed:
        return data
    result = "".join(output)
    return result.encode("utf-8", "surrogateescape") if is_bytes else result


def split_vcards(text: str) -> list[str]:
    lines = _unfold(text).splitlines()
    cards = []
    current = []
    active = False
    for line in lines:
        marker = line.strip().upper()
        if marker == "BEGIN:VCARD":
            current = [line]
            active = True
        elif active:
            current.append(line)
            if marker == "END:VCARD":
                cards.append("\r\n".join(current) + "\r\n")
                current = []
                active = False
    return cards


def _properties(card: str):
    for line in _unfold(card).splitlines():
        if ":" not in line:
            continue
        name, value = line.split(":", 1)
        yield name.split(";", 1)[0].upper(), value.strip()


def vcard_info(card: str) -> tuple[str | None, str, list[str]]:
    uid = None
    fn = ""
    emails = []
    for name, value in _properties(card):
        if name == "UID" and value:
            uid = value
        elif name == "FN" and not fn:
            fn = value
        elif name == "EMAIL" and value:
            emails.append(value.lower())
    return uid, fn, sorted(set(emails))


def ensure_vcard_uid(card: str) -> tuple[str, str]:
    uid, _fn, _emails = vcard_info(card)
    if uid:
        return uid, card
    normalized = "\n".join(line.strip() for line in _unfold(card).splitlines() if line.strip())
    uid = "email-sync-" + hashlib.sha1(normalized.encode("utf-8", "replace")).hexdigest()[:24]
    match = re.search(r"(?im)^END:VCARD\s*$", card)
    if not match:
        raise ValueError("Invalid vCard: missing END:VCARD")
    updated = card[: match.start()] + f"UID:{uid}\r\n" + card[match.start() :]
    return uid, updated


def contact_fingerprint(fn: str, emails: list[str]) -> str:
    material = "\x1f".join((fn.strip().casefold(), "\x1e".join(sorted(e.casefold() for e in emails))))
    return "contact:" + hashlib.sha256(material.encode("utf-8", "replace")).hexdigest()


def _component_uid(component) -> str | None:
    value = component.get("uid")
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def _timezone_ids(components) -> set[str]:
    ids = set()
    for component in components:
        for part in component.walk():
            for _name, prop in part.property_items():
                params = getattr(prop, "params", {})
                tzid = params.get("TZID")
                if tzid:
                    ids.add(str(tzid))
    return ids


def split_ics(text: str | bytes) -> list[tuple[str, bytes]]:
    calendar = Calendar.from_ical(text.encode() if isinstance(text, str) else text)
    groups = defaultdict(list)
    for component in calendar.subcomponents:
        if component.name not in ("VEVENT", "VTODO", "VJOURNAL"):
            continue
        uid = _component_uid(component)
        if not uid:
            material = component.to_ical()
            uid = "email-sync-" + hashlib.sha1(material).hexdigest()[:24]
            component.add("uid", uid)
        groups[uid].append(component)

    zones = {str(zone.get("tzid")): zone for zone in calendar.subcomponents if zone.name == "VTIMEZONE"}
    result = []
    for uid, components in groups.items():
        out = Calendar()
        out.add("version", calendar.get("version", "2.0"))
        out.add("prodid", calendar.get("prodid", "-//email-sync//v1//EN"))
        for tzid in sorted(_timezone_ids(components)):
            if tzid in zones:
                out.add_component(zones[tzid])
        for component in components:
            out.add_component(component)
        result.append((uid, out.to_ical()))
    return result


def event_fingerprint(summary: str, dtstart) -> str:
    value = (
        dtstart.to_ical().decode("utf-8", "replace") if hasattr(dtstart, "to_ical") else str(dtstart or "")
    )
    material = "\x1f".join((summary.strip().casefold(), value))
    return "event:" + hashlib.sha256(material.encode("utf-8", "replace")).hexdigest()


def content_hash(data: bytes | str) -> str:
    text = data.decode("utf-8", "replace") if isinstance(data, bytes) else data
    lines = []
    for line in _unfold(text).splitlines():
        line = line.strip()
        if not line:
            continue
        name = line.split(":", 1)[0].split(";", 1)[0]
        if name.upper() in {"DTSTAMP", "PRODID", "REV"}:
            continue
        lines.append(line)
    material = "\n".join(lines).encode("utf-8", "replace")
    return "sha256:" + hashlib.sha256(material).hexdigest()
