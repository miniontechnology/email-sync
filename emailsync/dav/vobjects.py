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


def _vcard_property(line: str):
    separator = _find_unquoted(line, ":")
    if separator is None:
        return None
    parameters = _split_unquoted(line[:separator], ";")
    raw_name = parameters[0]
    return raw_name, raw_name.rsplit(".", 1)[-1].upper(), parameters[1:], separator, line[separator + 1 :]


def _parameter_value(parameter: str) -> tuple[str, str | None]:
    name, equals, value = parameter.partition("=")
    if not equals:
        return name.strip().upper(), None
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        value = value[1:-1]
    return name.strip().upper(), value


def _convert_vcard4_line(line: str, preferred: bool = False) -> str | None:
    parsed = _vcard_property(line)
    if parsed is None:
        return None
    raw_name, name, parameters, _separator, value = parsed
    group = raw_name.rpartition(".")[0]
    prefix = f"{group}." if group else ""

    def render(property_name, params, content):
        header = prefix + property_name
        if params:
            header += ";" + ";".join(params)
        return f"{header}:{content}"

    if name == "CLIENTPIDMAP":
        return ""
    if name == "VERSION" and value.strip() == "4.0":
        return "VERSION:3.0"

    cleaned_parameters = []
    has_type = False
    pref_type = False
    for parameter in parameters:
        parameter_name, parameter_value = _parameter_value(parameter)
        if parameter_name in {"PREF", "PID"}:
            continue
        if parameter_name == "TYPE":
            has_type = True
            if parameter_value is None:
                cleaned_parameters.append(parameter)
                continue
            type_values = parameter_value.split(",")
            pref_type |= any(item.strip().casefold() == "pref" for item in type_values)
            if preferred and not pref_type:
                type_values.append("pref")
                pref_type = True
            cleaned_parameters.append("TYPE=" + ",".join(type_values))
        else:
            cleaned_parameters.append(parameter)
    if preferred and not has_type:
        cleaned_parameters.append("TYPE=pref")
        pref_type = True

    if name == "KIND":
        kind = value.strip().casefold()
        if kind == "individual":
            return ""
        if kind == "group":
            return render("X-ADDRESSBOOKSERVER-KIND", cleaned_parameters, value)
        return render("X-KIND", cleaned_parameters, value)
    if name == "MEMBER":
        return render("X-ADDRESSBOOKSERVER-MEMBER", cleaned_parameters, value)
    if name in {"ANNIVERSARY", "GENDER"}:
        return render(f"X-{name}", cleaned_parameters, value)
    if name == "BDAY":
        match = re.fullmatch(r"--(\d{2})-?(\d{2})", value)
        if match:
            month, day = match.groups()
            return f"BDAY;X-APPLE-OMIT-YEAR=1604:1604-{month}-{day}"
    if name == "TEL":
        value_parameter = next(
            (
                parameter_value
                for parameter in cleaned_parameters
                for parameter_name, parameter_value in [_parameter_value(parameter)]
                if parameter_name == "VALUE"
            ),
            None,
        )
        if value_parameter and value_parameter.casefold() == "uri" and value[:4].casefold() == "tel:":
            remaining = [
                parameter for parameter in cleaned_parameters if _parameter_value(parameter)[0] != "VALUE"
            ]
            return render("TEL", remaining, value[4:])
    if name in {"PHOTO", "LOGO", "SOUND", "KEY"}:
        data_uri = re.fullmatch(r"data:([^;,]+);base64,(.*)", value, re.IGNORECASE | re.DOTALL)
        if data_uri:
            media_type, encoded = data_uri.groups()
            subtype = media_type.rsplit("/", 1)[-1].upper()
            remaining = [
                parameter
                for parameter in cleaned_parameters
                if _parameter_value(parameter)[0] not in {"ENCODING", "MEDIATYPE", "TYPE", "VALUE"}
            ]
            if pref_type:
                subtype += ",pref"
            return render(name, [*remaining, "ENCODING=b", f"TYPE={subtype}"], encoded)
        remaining = [
            parameter
            for parameter in cleaned_parameters
            if _parameter_value(parameter)[0] not in {"ENCODING", "MEDIATYPE", "VALUE"}
        ]
        return render(name, [*remaining, "VALUE=uri"], value)

    if cleaned_parameters != parameters:
        return render(raw_name.rsplit(".", 1)[-1], cleaned_parameters, value)
    return None


def vcard4_to_vcard3(data: bytes | str) -> bytes | str:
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

    unfolded = [group[0][0] + "".join(line[1:] for line, _ending in group[1:]) for group in groups]
    if not any(
        (parsed := _vcard_property(line)) is not None
        and parsed[1] == "VERSION"
        and parsed[4].strip() == "4.0"
        for line in unfolded
    ):
        return data

    preferred_properties = {}
    for index, line in enumerate(unfolded):
        parsed = _vcard_property(line)
        if parsed is None:
            continue
        property_name, _name, parameters, _separator, _value = parsed
        name = property_name.rsplit(".", 1)[-1].upper()
        for parameter in parameters:
            parameter_name, parameter_value = _parameter_value(parameter)
            if parameter_name != "PREF" or parameter_value is None:
                continue
            try:
                preference = int(parameter_value)
            except ValueError:
                continue
            current = preferred_properties.get(name)
            if current is None or preference < current[0]:
                preferred_properties[name] = (preference, index)
            break
    preferred_indexes = {index for _preference, index in preferred_properties.values()}

    has_name = any((parsed := _vcard_property(line)) is not None and parsed[1] == "N" for line in unfolded)
    output = []
    changed = False
    inserted_name = has_name
    for index, (group, line) in enumerate(zip(groups, unfolded, strict=True)):
        parsed = _vcard_property(line)
        if not has_name and not inserted_name and parsed is not None and parsed[1] == "END":
            ending = group[0][1] or default_ending
            output.append("N:;;;;" + ending)
            inserted_name = True
            changed = True

        updated = _convert_vcard4_line(line, preferred=index in preferred_indexes)
        if updated == "":
            changed = True
            continue
        if updated is None or updated == line:
            output.extend(physical_line + ending for physical_line, ending in group)
        else:
            changed = True
            line_ending = next((ending for _line, ending in group if ending), default_ending)
            final_ending = group[-1][1]
            output.append(line_ending.join(_fold_content_line(updated)) + final_ending)

        if not has_name and not inserted_name and parsed is not None and parsed[1] == "FN":
            line_ending = group[-1][1] or default_ending
            output.append("N:;;;;" + line_ending)
            inserted_name = True
            changed = True

    if not changed:
        return data
    result = "".join(output)
    return result.encode("utf-8", "surrogateescape") if is_bytes else result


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
