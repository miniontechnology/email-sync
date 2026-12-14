"""Deterministic Microsoft Graph contacts and event conversion."""

import base64
import binascii
import datetime as dt
import logging
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from icalendar import Alarm, Calendar, Event, vCalAddress, vUri
from icalendar.timezone.windows_to_olson import WINDOWS_TO_OLSON

from emailsync.errors import PermanentError

logger = logging.getLogger(__name__)

GRAPH_ATTACHMENT_PREFIX = "emailsync-graph-attachment:"
DAY_CODES = {
    "sunday": "SU",
    "monday": "MO",
    "tuesday": "TU",
    "wednesday": "WE",
    "thursday": "TH",
    "friday": "FR",
    "saturday": "SA",
}
RECURRENCE_INDEXES = {"first": 1, "second": 2, "third": 3, "fourth": 4, "last": -1}
UID_PROPERTY_ID = "String {6f0f4b7e-2f6b-4a8e-9d3c-5b1e7c2a9f41} Name EmailSyncUid"
RECUR_FREQS = {
    "daily": "DAILY",
    "weekly": "WEEKLY",
    "absolutemonthly": "MONTHLY",
    "relativemonthly": "MONTHLY",
    "absoluteyearly": "YEARLY",
    "relativeyearly": "YEARLY",
}
GRAPH_DAY_NAMES = {value: key for key, value in DAY_CODES.items()}
GRAPH_WEEKDAY_ORDER = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
GRAPH_RECURRENCE_INDEXES = {value: key for key, value in RECURRENCE_INDEXES.items()}
WINDOWS_TZIDS = {name.casefold(): name for name in WINDOWS_TO_OLSON}
WINDOWS_IANA_ZONES = {}
IANA_WINDOWS_TZIDS = {}
for _windows_name in sorted(WINDOWS_TO_OLSON):
    _iana_names = WINDOWS_TO_OLSON[_windows_name]
    _iana_names = _iana_names if isinstance(_iana_names, (list, tuple)) else [_iana_names]
    if _iana_names:
        WINDOWS_IANA_ZONES[_windows_name] = str(_iana_names[0])
    for _iana_name in _iana_names:
        IANA_WINDOWS_TZIDS.setdefault(str(_iana_name).casefold(), _windows_name)


def _text(value):
    if value is None:
        return ""
    return str(value).replace("\r\n", "\n").replace("\r", "\n")


def _escape_text(value):
    return _text(value).replace("\\", "\\\\").replace("\n", "\\n").replace(",", "\\,").replace(";", "\\;")


def _escape_parameter(value):
    return _text(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _fold_line(line):
    physical = []
    current = ""
    octets = 0
    for char in line:
        encoded_size = len(char.encode("utf-8"))
        if current and octets + encoded_size > 75:
            physical.append(current)
            current = " "
            octets = 1
        current += char
        octets += encoded_size
    physical.append(current)
    return "\r\n".join(physical)


def add_vcard_photo(vcard, photo_bytes, content_type):
    if not photo_bytes:
        return vcard
    media_type = _text(content_type or "image/jpeg").split(";", 1)[0].strip().lower()
    if not media_type or not (media_type.startswith("image/") or media_type == "application/octet-stream"):
        return vcard
    photo_type = media_type.split("/", 1)[-1].upper() if media_type.startswith("image/") else "JPEG"
    photo_line = f"PHOTO;ENCODING=b;TYPE={photo_type}:{base64.b64encode(photo_bytes).decode('ascii')}"
    return vcard.replace("END:VCARD\r\n", f"{_fold_line(photo_line)}\r\nEND:VCARD\r\n")


def contact_to_vcard(contact: dict) -> str:
    emails = contact.get("emailAddresses") or []
    first_email = next(
        (
            _text(item.get("address")).strip()
            for item in emails
            if isinstance(item, dict) and _text(item.get("address")).strip()
        ),
        "",
    )
    name = contact.get("displayName")
    if not _text(name).strip():
        name = f"{_text(contact.get('givenName'))} {_text(contact.get('surname'))}".strip()
    if not _text(name).strip():
        name = first_email or _text(contact.get("companyName")).strip() or "Unnamed contact"

    lines = [
        "BEGIN:VCARD",
        "VERSION:3.0",
        f"UID:{_escape_text(contact.get('id'))}",
        f"FN:{_escape_text(name)}",
        "N:"
        + ";".join(
            _escape_text(contact.get(field))
            for field in ("surname", "givenName", "middleName", "title", "generation")
        ),
    ]

    optional = _text(contact.get("nickName")).strip()
    if optional:
        lines.append(f"NICKNAME:{_escape_text(optional)}")

    company = _text(contact.get("companyName")).strip()
    department = _text(contact.get("department")).strip()
    if company or department:
        lines.append(f"ORG:{_escape_text(company)};{_escape_text(department)}")

    title = _text(contact.get("jobTitle")).strip()
    if title:
        lines.append(f"TITLE:{_escape_text(title)}")

    for email in emails:
        if isinstance(email, dict) and _text(email.get("address")).strip():
            email_name = f';X-EMAIL-NAME="{_escape_parameter(email.get("name"))}"' if "name" in email else ""
            lines.append(f"EMAIL;TYPE=INTERNET{email_name}:{_escape_text(_text(email['address']).strip())}")

    for number in contact.get("businessPhones") or []:
        if _text(number).strip():
            lines.append(f"TEL;TYPE=WORK,VOICE:{_escape_text(number)}")
    for number in contact.get("homePhones") or []:
        if _text(number).strip():
            lines.append(f"TEL;TYPE=HOME,VOICE:{_escape_text(number)}")
    mobile = _text(contact.get("mobilePhone")).strip()
    if mobile:
        lines.append(f"TEL;TYPE=CELL:{_escape_text(mobile)}")

    profession = _text(contact.get("profession")).strip()
    if profession:
        lines.append(f"ROLE:{_escape_text(profession)}")

    for address in contact.get("imAddresses") or []:
        if _text(address).strip():
            lines.append(f"IMPP:{_escape_text(address)}")

    for address_type, field in (("HOME", "homeAddress"), ("WORK", "businessAddress"), ("", "otherAddress")):
        address = contact.get(field) or {}
        components = [
            address.get("street"),
            address.get("city"),
            address.get("state"),
            address.get("postalCode"),
            address.get("countryOrRegion"),
        ]
        if any(_text(value).strip() for value in components):
            prop = "ADR" + (f";TYPE={address_type}" if address_type else "")
            lines.append(f"{prop}:;;" + ";".join(_escape_text(value) for value in components))

    birthday = _text(contact.get("birthday")).strip()
    if birthday:
        lines.append(f"BDAY:{_escape_text(birthday[:10])}")

    for field, prop in (
        ("businessHomePage", "URL"),
        ("personalNotes", "NOTE"),
    ):
        value = _text(contact.get(field)).strip()
        if value:
            lines.append(f"{prop}:{_escape_text(value)}")

    categories = [_escape_text(value) for value in contact.get("categories") or [] if _text(value).strip()]
    if categories:
        lines.append(f"CATEGORIES:{','.join(categories)}")

    revision = _text(contact.get("lastModifiedDateTime")).strip()
    if revision:
        lines.append(f"REV:{revision}")

    lines.append("END:VCARD")
    return "\r\n".join(_fold_line(line) for line in lines) + "\r\n"


def _split_vcard(value, delimiter, *, quote_aware=False, maxsplit=-1):
    parts = []
    current = []
    escaped = False
    quoted = False
    for char in value:
        if escaped:
            current.append(char)
            escaped = False
        elif char == "\\":
            current.append(char)
            escaped = True
        elif char == '"' and quote_aware:
            current.append(char)
            quoted = not quoted
        elif (
            char == delimiter and (not quote_aware or not quoted) and (maxsplit < 0 or len(parts) < maxsplit)
        ):
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    parts.append("".join(current))
    return parts


def _unescape_vcard(value):
    result = []
    escaped = False
    for char in value:
        if escaped:
            result.append("\n" if char in "nN" else char)
            escaped = False
        elif char == "\\":
            escaped = True
        else:
            result.append(char)
    if escaped:
        result.append("\\")
    return "".join(result)


def _vcard_properties(data):
    text = data.decode("utf-8", "replace") if isinstance(data, bytes) else str(data)
    unfolded = re.sub(r"\r?\n[ \t]", "", text)
    for line in unfolded.splitlines():
        name_value = _split_vcard(line, ":", quote_aware=True, maxsplit=1)
        if len(name_value) < 2:
            continue
        raw_name, value = name_value
        name_parts = _split_vcard(raw_name, ";", quote_aware=True)
        name = name_parts[0].rsplit(".", 1)[-1].upper()
        parameters = {}
        for parameter in name_parts[1:]:
            key, separator, raw_value = parameter.partition("=")
            if not separator:
                key, raw_value = "TYPE", parameter
            key = key.strip().upper()
            raw_value = raw_value.strip()
            if len(raw_value) >= 2 and raw_value[0] == raw_value[-1] == '"':
                raw_value = raw_value[1:-1]
            if key == "TYPE":
                values = _split_vcard(raw_value, ",", quote_aware=True)
                parameters.setdefault(key, []).extend(_unescape_vcard(item).strip() for item in values)
            else:
                parameters[key] = _unescape_vcard(raw_value)
        yield name, parameters, value


def vcard_photo(data):
    for name, parameters, raw_value in _vcard_properties(data):
        if name != "PHOTO":
            continue
        value = raw_value.strip()
        if value.casefold().startswith("data:"):
            header, separator, payload = value.partition(",")
            if not separator or ";base64" not in header.casefold():
                logger.warning("Ignoring undecodable vCard PHOTO data URI.")
                return None
            content_type = header[5:].split(";", 1)[0].strip().lower()
        else:
            encoding = parameters.get("ENCODING", "")
            if isinstance(encoding, list):
                encoding = ",".join(encoding)
            if str(encoding).casefold() not in ("b", "base64"):
                return None
            payload = value
            photo_type = next(iter(parameters.get("TYPE", [])), "JPEG")
            photo_type = str(photo_type).strip().lower()
            content_type = photo_type if photo_type.startswith("image/") else f"image/{photo_type}"

        try:
            image = base64.b64decode("".join(payload.split()), validate=True)
        except (binascii.Error, ValueError):
            logger.warning("Ignoring undecodable vCard PHOTO value.")
            return None

        content_type = content_type.split(";", 1)[0].strip().lower()
        if content_type not in ("image/jpeg", "image/png", "image/gif"):
            content_type = "image/jpeg"
        return image, content_type
    return None


def _empty_graph_address():
    return {"street": "", "city": "", "state": "", "postalCode": "", "countryOrRegion": ""}


def vcard_to_graph_contact(data: bytes) -> dict:
    contact = {
        "displayName": "",
        "surname": "",
        "givenName": "",
        "middleName": "",
        "title": "",
        "generation": "",
        "nickName": "",
        "emailAddresses": [],
        "businessPhones": [],
        "homePhones": [],
        "mobilePhone": "",
        "businessAddress": _empty_graph_address(),
        "homeAddress": _empty_graph_address(),
        "otherAddress": _empty_graph_address(),
        "companyName": "",
        "department": "",
        "jobTitle": "",
        "profession": "",
        "birthday": None,
        "personalNotes": "",
        "businessHomePage": "",
        "categories": [],
        "imAddresses": [],
    }
    extra = []
    notes = []
    properties = list(_vcard_properties(data))
    contact["displayName"] = next(
        (_unescape_vcard(value) for name, _parameters, value in properties if name == "FN"),
        "",
    )

    def preserve(label, value):
        if value:
            extra.append(f"{label}: {value}")

    im_properties = {"X-AIM", "X-ICQ", "X-JABBER", "X-MSN", "X-SKYPE", "X-YAHOO"}
    for name, parameters, raw_value in properties:
        if name in ("BEGIN", "END", "VERSION", "UID", "REV"):
            continue
        value = _unescape_vcard(raw_value)
        if name == "FN" and not contact["displayName"]:
            contact["displayName"] = value
        elif name == "N":
            components = [_unescape_vcard(part) for part in _split_vcard(raw_value, ";")]
            components += [""] * max(0, 5 - len(components))
            for field, component in zip(
                ("surname", "givenName", "middleName", "title", "generation"),
                components[:5],
                strict=True,
            ):
                if component:
                    contact[field] = component
            for component in components[5:]:
                preserve("N", component)
        elif name == "NICKNAME" and not contact["nickName"]:
            contact["nickName"] = value
        elif name == "EMAIL":
            address = value.strip()
            if not address:
                continue
            if len(contact["emailAddresses"]) >= 3:
                preserve("EMAIL", address)
                continue
            if "X-EMAIL-NAME" in parameters:
                email_name = parameters["X-EMAIL-NAME"]
            else:
                email_name = parameters.get("CN") or contact["displayName"] or address
            contact["emailAddresses"].append({"address": address, "name": email_name})
        elif name == "TEL":
            number = value.strip()
            if not number:
                continue
            types = {item.casefold() for item in parameters.get("TYPE", [])}
            if types & {"cell", "mobile"}:
                if not contact["mobilePhone"]:
                    contact["mobilePhone"] = number
                else:
                    contact["businessPhones"].append(number)
            elif "home" in types:
                contact["homePhones"].append(number)
            else:
                contact["businessPhones"].append(number)
        elif name == "ADR":
            components = [_unescape_vcard(part) for part in _split_vcard(raw_value, ";")]
            components += [""] * max(0, 7 - len(components))
            po_box, extended, street, city, state, postal_code, country = components[:7]
            types = {item.casefold() for item in parameters.get("TYPE", [])}
            target = (
                "homeAddress" if "home" in types else "businessAddress" if "work" in types else "otherAddress"
            )
            address = {
                "street": "\n".join(part for part in (street, extended) if part),
                "city": city,
                "state": state,
                "postalCode": postal_code,
                "countryOrRegion": country,
            }
            if any(address.values()):
                if any(contact[target].values()):
                    if target != "otherAddress" and not any(contact["otherAddress"].values()):
                        target = "otherAddress"
                    else:
                        preserve("ADR", value)
                        continue
                contact[target] = address
            preserve("ADR PO Box", po_box)
            for component in components[7:]:
                preserve("ADR", component)
        elif name == "ORG":
            components = [_unescape_vcard(part) for part in _split_vcard(raw_value, ";")]
            if components and not contact["companyName"]:
                contact["companyName"] = components[0]
            if len(components) > 1 and not contact["department"]:
                contact["department"] = components[1]
            for component in components[2:]:
                preserve("ORG", component)
        elif name == "TITLE" and not contact["jobTitle"]:
            contact["jobTitle"] = value
        elif name == "ROLE" and not contact["profession"]:
            contact["profession"] = value
        elif name == "BDAY":
            birthday = value.strip()
            if birthday.startswith("--"):
                preserve("BDAY", birthday)
                continue
            normalized = re.match(r"^(\d{4})-?(\d{2})-?(\d{2})", birthday)
            if not normalized:
                preserve("BDAY", birthday)
                continue
            try:
                date = dt.date(*(int(part) for part in normalized.groups()))
            except ValueError:
                preserve("BDAY", birthday)
                continue
            if contact["birthday"]:
                preserve("BDAY", birthday)
            else:
                contact["birthday"] = f"{date.isoformat()}T00:00:00Z"
        elif name == "NOTE":
            if value:
                notes.append(value)
        elif name == "URL":
            if not contact["businessHomePage"]:
                contact["businessHomePage"] = value
            else:
                preserve("URL", value)
        elif name == "CATEGORIES":
            contact["categories"].extend(
                item
                for item in (_unescape_vcard(part).strip() for part in _split_vcard(raw_value, ","))
                if item
            )
        elif name == "IMPP" or name in im_properties:
            address = value.strip()
            if not address:
                continue
            if len(contact["imAddresses"]) >= 3:
                preserve(name, address)
            else:
                contact["imAddresses"].append(address)

    contact["personalNotes"] = "\n\n".join(notes)
    if extra:
        imported = "Additional details (imported):\n" + "\n".join(extra)
        contact["personalNotes"] = "\n\n".join(note for note in (contact["personalNotes"], imported) if note)
    return contact


def tz_for(name):
    name = _text(name).strip()
    if not name or name.casefold() in ("utc", "etc/utc", "gmt", "etc/gmt"):
        return dt.UTC
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        mapped = WINDOWS_TO_OLSON.get(name)
        if mapped is None:
            mapped = next(
                (value for key, value in WINDOWS_TO_OLSON.items() if key.casefold() == name.casefold()),
                None,
            )
        if isinstance(mapped, (list, tuple)):
            mapped = mapped[0] if mapped else None
        try:
            return ZoneInfo(mapped) if mapped else dt.UTC
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            return dt.UTC


def _trim_fraction(value):
    return re.sub(r"(\.\d{6})\d+", r"\1", _text(value))


def _parse_datetime(value, default_zone="UTC"):
    if isinstance(value, dict):
        default_zone = value.get("timeZone") or default_zone
        value = value.get("dateTime")
    text = _trim_fraction(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz_for(default_zone))
    return parsed


def _event_datetimes(event):
    start_info = event.get("start") or {}
    end_info = event.get("end") or {}
    start_zone = tz_for(event.get("originalStartTimeZone") or start_info.get("timeZone") or "UTC")
    end_zone = tz_for(event.get("originalEndTimeZone") or end_info.get("timeZone") or "UTC")
    start = _parse_datetime(start_info).astimezone(start_zone)
    end = _parse_datetime(end_info).astimezone(end_zone)
    return start, end, start_zone


def _fold_safe_datetime(value):
    if value.fold == 1 and value.replace(fold=0).utcoffset() != value.utcoffset():
        return value.astimezone(dt.UTC)
    return value


def _add_datetime_property(event, name, value):
    if value:
        event.add(name, _parse_datetime(value))


def _categories(event, values):
    categories = [_text(value).strip() for value in values or [] if _text(value).strip()]
    if categories:
        event.add("categories", categories)


def _build_event(source, uid=None, recurrence_id=None, recurring=False):
    event = Event()
    event.add("uid", uid or source.get("iCalUId") or source.get("id") or "")
    event.add("summary", source.get("subject") or "")

    body = source.get("body") or {}
    description = _text(body.get("content")).rstrip()
    online_meeting = source.get("onlineMeeting") or {}
    join_url = _text(online_meeting.get("joinUrl")).strip()
    if join_url and join_url not in description:
        description = f"{description}\n\nJoin: {join_url}" if description else f"Join: {join_url}"
    if description:
        event.add("description", description)

    location = source.get("location") or {}
    if location.get("displayName"):
        event.add("location", location["displayName"])

    organizer = source.get("organizer") or {}
    organizer_address = organizer.get("emailAddress") or {}
    if organizer_address.get("address"):
        value = vCalAddress(f"mailto:{organizer_address['address']}")
        parameters = {}
        if organizer_address.get("name"):
            parameters["cn"] = organizer_address["name"]
        event.add("organizer", value, parameters=parameters)

    for attendee in source.get("attendees") or []:
        address_info = (attendee.get("emailAddress") or {}) if isinstance(attendee, dict) else {}
        address = _text(address_info.get("address")).strip()
        if not address:
            continue
        attendee_type = _text(attendee.get("type")).casefold()
        role = "OPT-PARTICIPANT" if attendee_type == "optional" else "REQ-PARTICIPANT"
        parameters = {"role": role}
        if attendee_type == "resource":
            parameters["cutype"] = "RESOURCE"
        response = _text((attendee.get("status") or {}).get("response")).casefold()
        parameters["partstat"] = {
            "accepted": "ACCEPTED",
            "declined": "DECLINED",
            "tentativelyaccepted": "TENTATIVE",
        }.get(response, "NEEDS-ACTION")
        if address_info.get("name"):
            parameters["cn"] = address_info["name"]
        event.add("attendee", vCalAddress(f"mailto:{address}"), parameters=parameters)

    event.add("status", "CANCELLED" if source.get("isCancelled") else "CONFIRMED")
    event.add("transp", "TRANSPARENT" if _text(source.get("showAs")).casefold() == "free" else "OPAQUE")
    sensitivity = _text(source.get("sensitivity")).casefold()
    if sensitivity in ("private", "personal"):
        event.add("class", "PRIVATE")
    elif sensitivity == "confidential":
        event.add("class", "CONFIDENTIAL")

    _categories(event, source.get("categories"))

    _add_datetime_property(event, "created", source.get("createdDateTime"))
    modified = source.get("lastModifiedDateTime")
    _add_datetime_property(event, "last-modified", modified)
    _add_datetime_property(event, "dtstamp", modified)

    all_day = bool(source.get("isAllDay"))
    start, end, start_zone = _event_datetimes(source)
    if all_day:
        event.add("dtstart", dt.date.fromisoformat(_text((source.get("start") or {}).get("dateTime"))[:10]))
        event.add("dtend", dt.date.fromisoformat(_text((source.get("end") or {}).get("dateTime"))[:10]))
    else:
        event.add("dtstart", start if recurring else _fold_safe_datetime(start))
        event.add("dtend", end if recurring else _fold_safe_datetime(end))

    if recurrence_id is not None:
        event.add("recurrence-id", recurrence_id)

    if source.get("isReminderOn"):
        minutes = int(source.get("reminderMinutesBeforeStart") or 0)
        alarm = Alarm()
        alarm.add("action", "DISPLAY")
        alarm.add("description", "Reminder")
        alarm.add("trigger", dt.timedelta(minutes=-minutes))
        event.add_component(alarm)

    return event, start, start_zone


def _recurrence_rule(master):
    recurrence = master.get("recurrence") or {}
    pattern = recurrence.get("pattern") or {}
    date_range = recurrence.get("range") or {}
    rec_zone = _recurrence_zone(master)
    pattern_type = _text(pattern.get("type")).casefold()
    frequency = RECUR_FREQS.get(pattern_type)
    if not frequency:
        return None
    rule = {"freq": frequency, "interval": int(pattern.get("interval") or 1)}
    if pattern_type == "weekly":
        days = [DAY_CODES[_text(day).casefold()] for day in pattern.get("daysOfWeek") or []]
        if days:
            rule["byday"] = days
        first_day = DAY_CODES.get(_text(pattern.get("firstDayOfWeek")).casefold())
        if first_day:
            rule["wkst"] = first_day
    elif pattern_type == "absolutemonthly":
        day = int(pattern.get("dayOfMonth"))
        rule["bymonthday"] = list(range(28, day + 1)) if day >= 29 else day
        if day >= 29:
            rule["bysetpos"] = -1
    elif pattern_type == "relativemonthly":
        days = _relative_days(pattern.get("daysOfWeek") or [])
        if days:
            rule["byday"] = days
        rule["bysetpos"] = RECURRENCE_INDEXES[_text(pattern.get("index")).casefold()]
    elif pattern_type == "absoluteyearly":
        rule["bymonth"] = int(pattern.get("month"))
        day = int(pattern.get("dayOfMonth"))
        rule["bymonthday"] = list(range(28, day + 1)) if day >= 29 else day
        if day >= 29:
            rule["bysetpos"] = -1
    elif pattern_type == "relativeyearly":
        rule["bymonth"] = int(pattern.get("month"))
        days = _relative_days(pattern.get("daysOfWeek") or [])
        if days:
            rule["byday"] = days
        rule["bysetpos"] = RECURRENCE_INDEXES[_text(pattern.get("index")).casefold()]

    range_type = _text(date_range.get("type")).casefold()
    if range_type == "numbered" and date_range.get("numberOfOccurrences") is not None:
        rule["count"] = int(date_range["numberOfOccurrences"])
    elif range_type == "enddate" and date_range.get("endDate"):
        end_date = dt.date.fromisoformat(_text(date_range["endDate"])[:10])
        if master.get("isAllDay"):
            rule["until"] = end_date
        else:
            end_local = dt.datetime.combine(end_date, dt.time(23, 59, 59), tzinfo=rec_zone)
            rule["until"] = end_local.astimezone(dt.UTC)
    return rule


def _relative_days(values):
    grouped = {
        "day": tuple(DAY_CODES[day] for day in DAY_CODES),
        "weekday": ("MO", "TU", "WE", "TH", "FR"),
        "weekend": ("SA", "SU"),
        "weekendday": ("SA", "SU"),
    }
    days = []
    for value in values:
        day = _text(value).casefold()
        if day in DAY_CODES:
            days.append(DAY_CODES[day])
        elif day in grouped:
            days.extend(grouped[day])
        else:
            raise PermanentError(f"Unsupported recurrence weekday {value!r}.")
    return days


def _recurrence_zone(master):
    recurrence = master.get("recurrence") or {}
    date_range = recurrence.get("range") or {}
    start_info = master.get("start") or {}
    return tz_for(
        date_range.get("recurrenceTimeZone")
        or master.get("originalStartTimeZone")
        or start_info.get("timeZone")
        or "UTC"
    )


def _occurrence_date(identifier):
    match = re.search(r"(\d{4}-\d{2}-\d{2})$", _text(identifier))
    return dt.date.fromisoformat(match.group(1)) if match else None


def _cancelled_dates(master, cancelled, start, start_zone):
    all_day = bool(master.get("isAllDay"))
    rec_zone = _recurrence_zone(master)
    local_start = start.astimezone(rec_zone)
    values = set()
    for item in cancelled or []:
        identifier = item.get("id") or item.get("occurrenceId") or "" if isinstance(item, dict) else item
        occurrence_date = _occurrence_date(identifier)
        if occurrence_date is None:
            continue
        if all_day:
            values.add(occurrence_date)
        else:
            values.add(
                dt.datetime.combine(occurrence_date, local_start.time(), tzinfo=rec_zone).astimezone(
                    start_zone
                )
            )
    return values


def _exception_recurrence_id(exception, all_day, master, master_start_zone):
    if all_day:
        occurrence_date = _occurrence_date(exception.get("occurrenceId"))
        if occurrence_date is not None:
            return occurrence_date
        original = _parse_datetime(
            {
                "dateTime": exception.get("originalStart"),
                "timeZone": exception.get("originalStartTimeZone") or "UTC",
            }
        ).astimezone(_recurrence_zone(master))
        return original.date()
    original = _parse_datetime(
        {
            "dateTime": exception.get("originalStart"),
            "timeZone": exception.get("originalStartTimeZone") or "UTC",
        }
    ).astimezone(master_start_zone)
    return original


def _add_binary_attachment(event, name, content_type, content):
    event.add(
        "attach",
        vUri(base64.b64encode(bytes(content)).decode("ascii")),
        parameters={
            "value": "BINARY",
            "encoding": "BASE64",
            "fmttype": content_type or "application/octet-stream",
            "x-filename": name or "attachment",
        },
    )


def event_to_ics(
    master: dict,
    exceptions=(),
    cancelled=(),
    attachments=(),
    attachment_placeholders=(),
) -> bytes:
    calendar = Calendar()
    calendar.add("version", "2.0")
    calendar.add("prodid", "-//email-sync//Microsoft Graph//EN")
    recurrence = _recurrence_rule(master)
    main_event, start, start_zone = _build_event(master, recurring=bool(recurrence))
    if recurrence:
        main_event.add("rrule", recurrence)

    all_day = bool(master.get("isAllDay"))
    exdates = _cancelled_dates(master, cancelled, start, start_zone)
    detached = []
    uid = master.get("iCalUId") or master.get("id") or ""
    for exception in exceptions or []:
        recurrence_id = _exception_recurrence_id(exception, all_day, master, start_zone)
        if exception.get("isCancelled"):
            exdates.add(recurrence_id)
        else:
            detached.append((recurrence_id, exception))
    for value in sorted(exdates):
        main_event.add("exdate", value)
    for name, content_type, content in attachments or ():
        _add_binary_attachment(
            main_event,
            name,
            content_type,
            content,
        )
    for name, content_type, size, uri in attachment_placeholders or ():
        main_event.add(
            "attach",
            vUri(uri),
            parameters={
                "value": "URI",
                "fmttype": content_type or "application/octet-stream",
                "x-filename": name or "attachment",
                "x-emailsync-size": str(size or 0),
            },
        )
    calendar.add_component(main_event)

    for recurrence_id, exception in sorted(detached, key=lambda pair: pair[0]):
        event, _event_start, _event_zone = _build_event(exception, uid=uid, recurrence_id=recurrence_id)
        calendar.add_component(event)

    calendar.add_missing_timezones()
    return calendar.to_ical()


def _component_values(component, name):
    return [value for key, value in component.property_items() if key.upper() == name.upper()]


def graph_attachment_placeholders(data):
    if GRAPH_ATTACHMENT_PREFIX.encode("ascii") not in re.sub(rb"\r?\n[ \t]", b"", data):
        return []
    calendar = Calendar.from_ical(data)
    placeholders = []
    for event in calendar.walk("VEVENT"):
        for value in _component_values(event, "attach"):
            uri = _text(value).strip()
            if not uri.startswith(GRAPH_ATTACHMENT_PREFIX):
                continue
            parameters = _attachment_parameters(value)
            try:
                size = int(parameters.get("X-EMAILSYNC-SIZE"))
            except (TypeError, ValueError):
                size = 0
            placeholders.append(
                (
                    uri,
                    _text(parameters.get("X-FILENAME")).strip() or "attachment",
                    _text(parameters.get("FMTTYPE")).strip() or "application/octet-stream",
                    size,
                )
            )
    return placeholders


def replace_graph_attachment_placeholders(data, replacements):
    if GRAPH_ATTACHMENT_PREFIX.encode("ascii") not in re.sub(rb"\r?\n[ \t]", b"", data):
        return data
    calendar = Calendar.from_ical(data)
    for event in calendar.walk("VEVENT"):
        values = _component_values(event, "attach")
        if not any(_text(value).strip().startswith(GRAPH_ATTACHMENT_PREFIX) for value in values):
            continue
        event.pop("attach", None)
        for value in values:
            uri = _text(value).strip()
            if uri.startswith(GRAPH_ATTACHMENT_PREFIX):
                replacement = replacements.get(uri)
                if replacement is not None:
                    _add_binary_attachment(event, *replacement)
            else:
                event.add("attach", value)
    return calendar.to_ical()


def _property_text(component, name):
    value = component.get(name)
    return _text(value).strip() if value is not None else ""


def _iana_zone(name):
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        return dt.UTC


def _graph_timezone(property_value, value, fallback_tzid=""):
    params = getattr(property_value, "params", {}) if property_value is not None else {}
    tzid = _text(params.get("TZID") or fallback_tzid).strip()
    folded_tzid = tzid.casefold()
    if folded_tzid in ("utc", "etc/utc", "gmt", "etc/gmt", "z"):
        return "UTC", dt.UTC
    windows_name = WINDOWS_TZIDS.get(folded_tzid)
    if windows_name:
        return windows_name, _iana_zone(WINDOWS_IANA_ZONES.get(windows_name, "UTC"))

    iana_name = tzid or _text(getattr(getattr(value, "tzinfo", None), "key", ""))
    windows_name = IANA_WINDOWS_TZIDS.get(iana_name.casefold())
    if windows_name:
        return windows_name, _iana_zone(iana_name)
    if not tzid and isinstance(value, dt.datetime) and value.tzinfo is not None:
        if value.utcoffset() == dt.timedelta(0):
            return "UTC", dt.UTC
    return "UTC", dt.UTC


def _graph_datetime(value, property_value=None, fallback_tzid=""):
    if isinstance(value, dt.date) and not isinstance(value, dt.datetime):
        return (
            {"dateTime": f"{value.isoformat()}T00:00:00", "timeZone": "UTC"},
            value,
            "UTC",
            dt.UTC,
        )

    timezone_name, timezone = _graph_timezone(property_value, value, fallback_tzid)
    if value.tzinfo is None:
        local = value
    elif timezone_name == "UTC":
        local = value.astimezone(dt.UTC)
    else:
        local = value.astimezone(timezone)
        if (
            value.tzinfo is not None
            and local.fold == 1
            and local.replace(fold=0).utcoffset() != local.replace(fold=1).utcoffset()
        ):
            timezone_name = "UTC"
            timezone = dt.UTC
            local = value.astimezone(dt.UTC)
    graph_value = {
        "dateTime": local.strftime("%Y-%m-%dT%H:%M:%S"),
        "timeZone": timezone_name,
    }
    return graph_value, local, timezone_name, timezone


def _event_times(event):
    start_property = event.get("dtstart")
    if start_property is None:
        raise PermanentError("Outlook events need a DTSTART value.")
    start_value = event.decoded("dtstart")
    is_all_day = isinstance(start_value, dt.date) and not isinstance(start_value, dt.datetime)

    end_property = event.get("dtend")
    end_value = event.decoded("dtend") if end_property is not None else None
    duration_property = event.get("duration")
    duration = event.decoded("duration") if duration_property is not None else None
    if end_value is None:
        if duration is not None:
            end_value = start_value + duration
        elif is_all_day:
            end_value = start_value + dt.timedelta(days=1)
        else:
            end_value = start_value

    if is_all_day:
        start_date = start_value if isinstance(start_value, dt.date) else start_value.date()
        end_date = end_value if isinstance(end_value, dt.date) else end_value.date()
        start_graph = {
            "dateTime": f"{start_date.isoformat()}T00:00:00",
            "timeZone": "UTC",
        }
        end_graph = {
            "dateTime": f"{end_date.isoformat()}T00:00:00",
            "timeZone": "UTC",
        }
        return start_graph, end_graph, True, start_date, "UTC", dt.UTC

    start_graph, local_start, timezone_name, timezone = _graph_datetime(start_value, start_property)
    start_params = getattr(start_property, "params", {})
    end_graph, _local_end, _end_timezone, _end_zone = _graph_datetime(
        end_value,
        end_property,
        _text(start_params.get("TZID")),
    )
    return start_graph, end_graph, False, local_start.date(), timezone_name, timezone


def _event_person(value):
    address = _text(value).strip()
    if address.casefold().startswith("mailto:"):
        address = address[7:]
    name = _text(getattr(value, "params", {}).get("CN")).strip()
    if not address:
        return ""
    return f"{name} <{address}>" if name else address


def _event_categories(event):
    categories = []
    for value in _component_values(event, "categories"):
        entries = getattr(value, "cats", None)
        if entries is None:
            entries = [value]
        categories.extend(_text(entry).strip() for entry in entries if _text(entry).strip())
    return categories


def _attachment_parameters(value):
    return {str(key).upper(): item for key, item in getattr(value, "params", {}).items()}


def _is_binary_attachment(value):
    parameters = _attachment_parameters(value)
    return _text(parameters.get("VALUE")).casefold() == "binary" or _text(
        parameters.get("ENCODING")
    ).casefold() in ("b", "base64")


def _event_binary_attachments(event):
    attachments = []
    for value in _component_values(event, "attach"):
        encoded = _text(value).strip()
        if encoded.startswith(GRAPH_ATTACHMENT_PREFIX):
            raise PermanentError("Graph attachment placeholders must be downloaded before upload.")
        if not _is_binary_attachment(value):
            continue
        parameters = _attachment_parameters(value)
        try:
            content = (
                bytes(value)
                if isinstance(value, (bytes, bytearray, memoryview))
                else base64.b64decode("".join(encoded.split()), validate=True)
            )
        except (binascii.Error, ValueError) as exc:
            raise PermanentError("Outlook can't import an undecodable calendar attachment.") from exc
        name = (
            _text(parameters.get("X-FILENAME")).strip()
            or _text(parameters.get("FILENAME")).strip()
            or "attachment"
        )
        content_type = _text(parameters.get("FMTTYPE")).strip() or "application/octet-stream"
        attachments.append((name, content_type, content))
    return attachments


def _reject_graph_attachment_placeholders(events):
    if any(
        _text(value).strip().startswith(GRAPH_ATTACHMENT_PREFIX)
        for event in events
        for value in _component_values(event, "attach")
    ):
        raise PermanentError("Graph attachment placeholders must be downloaded before upload.")


def _event_reminder(event):
    for alarm in event.subcomponents:
        if getattr(alarm, "name", "") != "VALARM":
            continue
        if alarm.get("trigger") is None:
            continue
        trigger = alarm.decoded("trigger")
        if isinstance(trigger, dt.timedelta) and trigger <= dt.timedelta(0):
            return True, int(abs(trigger.total_seconds()) // 60)
    return False, 0


def _event_body(event):
    start, end, all_day, start_date, timezone_name, timezone = _event_times(event)
    subject = _property_text(event, "summary")
    if _property_text(event, "status").casefold() == "cancelled":
        subject = f"Canceled: {subject}"

    description = _property_text(event, "description")
    organizer = next(iter(_component_values(event, "organizer")), None)
    organizer_text = _event_person(organizer) if organizer is not None else ""
    attendee_rows = []
    for attendee in _component_values(event, "attendee"):
        person = _event_person(attendee)
        if not person:
            continue
        response = _text(getattr(attendee, "params", {}).get("PARTSTAT") or "NEEDS-ACTION").casefold()
        attendee_rows.append(f"{person} ({response})")
    details = []
    if organizer_text:
        details.append(f"Organizer: {organizer_text}")
    if attendee_rows:
        details.append(f"Attendees: {', '.join(attendee_rows)}")
    attachment_uris = [
        _text(value).strip()
        for value in _component_values(event, "attach")
        if not _is_binary_attachment(value)
        and _text(value).strip()
        and not _text(value).strip().startswith(GRAPH_ATTACHMENT_PREFIX)
    ]
    if attachment_uris:
        details.append("Attachments:\n" + "\n".join(attachment_uris))
    if details:
        block = "\n".join(details)
        description = f"{description.rstrip()}\n\n{block}" if description.strip() else block

    trigger_on, reminder_minutes = _event_reminder(event)
    body = {
        "subject": subject,
        "body": {"contentType": "text", "content": description},
        "start": start,
        "end": end,
        "isAllDay": all_day,
        "location": {"displayName": _property_text(event, "location")},
        "categories": _event_categories(event),
        "showAs": ("free" if _property_text(event, "transp").casefold() == "transparent" else "busy"),
        "sensitivity": {
            "private": "private",
            "confidential": "confidential",
        }.get(_property_text(event, "class").casefold(), "normal"),
        "isReminderOn": trigger_on,
        "reminderMinutesBeforeStart": reminder_minutes,
    }
    return body, start_date, timezone_name, timezone


def _rrule_values(rule, key):
    value = rule.get(key)
    if value is None:
        return []
    return list(value) if isinstance(value, (list, tuple)) else [value]


def _rrule_text(rule):
    value = rule.to_ical()
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else _text(value)


def _unsupported_rrule(rule_text):
    raise PermanentError(f"Outlook can't represent this repeat rule: {rule_text}")


def _rrule_one(rule, key, rule_text):
    values = _rrule_values(rule, key)
    if len(values) > 1:
        _unsupported_rrule(rule_text)
    return values[0] if values else None


def _rrule_int(rule, key, rule_text, default=None):
    value = _rrule_one(rule, key, rule_text)
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        _unsupported_rrule(rule_text)


def _rule_weekdays(values, rule_text, allow_ordinals=False):
    parsed = []
    for value in values:
        match = re.fullmatch(r"([+-]?\d+)?(MO|TU|WE|TH|FR|SA|SU)", _text(value).upper())
        if not match:
            _unsupported_rrule(rule_text)
        ordinal = int(match.group(1)) if match.group(1) else None
        if ordinal is not None and (not allow_ordinals or ordinal not in (1, 2, 3, 4, -1)):
            _unsupported_rrule(rule_text)
        parsed.append((GRAPH_DAY_NAMES[match.group(2)], ordinal))
    return parsed


def _until_value(value):
    if isinstance(value, (dt.date, dt.datetime)):
        return value
    text = _text(value).strip()
    if re.fullmatch(r"\d{8}", text):
        return dt.datetime.strptime(text, "%Y%m%d").date()
    if re.fullmatch(r"\d{8}T\d{6}Z", text):
        return dt.datetime.strptime(text, "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.UTC)
    try:
        return dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def _local_until_date(value, timezone, start_value=None):
    value = _until_value(value)
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            until_local = value.replace(tzinfo=timezone)
        else:
            until_local = value.astimezone(timezone)
        end_date = until_local.date()
        if isinstance(start_value, dt.datetime):
            if start_value.tzinfo is None:
                local_start = start_value.replace(tzinfo=timezone)
            else:
                local_start = start_value.astimezone(timezone)
            occurrence_start = dt.datetime.combine(
                end_date,
                local_start.timetz().replace(tzinfo=None),
            ).replace(tzinfo=timezone)
            if occurrence_start.astimezone(dt.UTC) > until_local.astimezone(dt.UTC):
                end_date -= dt.timedelta(days=1)
        return end_date
    return value


def _relative_rule(days, bysetpos, rule_text):
    parsed = _rule_weekdays(days, rule_text, allow_ordinals=True)
    if not parsed:
        _unsupported_rrule(rule_text)
    if bysetpos is not None:
        if bysetpos not in RECURRENCE_INDEXES.values() or any(
            ordinal is not None for _day, ordinal in parsed
        ):
            _unsupported_rrule(rule_text)
        index = bysetpos
    elif len(parsed) == 1 and parsed[0][1] is not None:
        index = parsed[0][1]
    else:
        _unsupported_rrule(rule_text)
    return [day for day, _ordinal in parsed], index


def _graph_recurrence(event, start_date, timezone_name, timezone):
    rules = _component_values(event, "rrule")
    rdates = _component_values(event, "rdate")
    if _component_values(event, "exrule"):
        _unsupported_rrule("EXRULE")
    if len(rules) > 1:
        _unsupported_rrule(", ".join(_rrule_text(rule) for rule in rules))
    if rdates:
        _unsupported_rrule(_rrule_text(rules[0]) if rules else "RDATE")
    if not rules:
        return None

    rule = rules[0]
    rule_text = _rrule_text(rule)
    keys = {str(key).upper() for key in rule}
    allowed = {
        "FREQ",
        "INTERVAL",
        "COUNT",
        "UNTIL",
        "BYDAY",
        "BYMONTHDAY",
        "BYSETPOS",
        "BYMONTH",
        "WKST",
    }
    if keys - allowed or {"COUNT", "UNTIL"} <= keys:
        _unsupported_rrule(rule_text)

    frequency = _text(_rrule_one(rule, "FREQ", rule_text)).upper()
    interval = _rrule_int(rule, "INTERVAL", rule_text, 1)
    if interval < 1:
        _unsupported_rrule(rule_text)
    weekdays = [_text(value).upper() for value in _rrule_values(rule, "BYDAY")]
    monthdays = [
        _rrule_int({"BYMONTHDAY": [value]}, "BYMONTHDAY", rule_text)
        for value in _rrule_values(rule, "BYMONTHDAY")
    ]
    setpos = _rrule_int(rule, "BYSETPOS", rule_text)
    month = _rrule_int(rule, "BYMONTH", rule_text)
    if frequency == "YEARLY" and month is None and (weekdays or monthdays):
        _unsupported_rrule(rule_text)
    week_start = _text(_rrule_one(rule, "WKST", rule_text) or "MO").upper()
    if week_start not in GRAPH_DAY_NAMES:
        _unsupported_rrule(rule_text)

    pattern = {"interval": interval}
    if frequency == "DAILY":
        if monthdays or setpos is not None or month is not None:
            _unsupported_rrule(rule_text)
        if weekdays:
            if interval != 1:
                _unsupported_rrule(rule_text)
            parsed = _rule_weekdays(weekdays, rule_text)
            pattern.update(
                type="weekly",
                interval=1,
                daysOfWeek=[day for day, _ordinal in parsed],
                firstDayOfWeek=GRAPH_DAY_NAMES[week_start],
            )
        else:
            if "WKST" in keys:
                _unsupported_rrule(rule_text)
            pattern["type"] = "daily"
    elif frequency == "WEEKLY":
        if monthdays or setpos is not None or month is not None:
            _unsupported_rrule(rule_text)
        parsed = _rule_weekdays(weekdays, rule_text) if weekdays else []
        pattern.update(
            type="weekly",
            daysOfWeek=[day for day, _ordinal in parsed] or [GRAPH_WEEKDAY_ORDER[start_date.weekday()]],
            firstDayOfWeek=GRAPH_DAY_NAMES[week_start],
        )
    elif frequency in ("MONTHLY", "YEARLY"):
        if "WKST" in keys:
            _unsupported_rrule(rule_text)
        if frequency == "MONTHLY" and month is not None:
            _unsupported_rrule(rule_text)
        if frequency == "YEARLY" and month is not None and not 1 <= month <= 12:
            _unsupported_rrule(rule_text)
        month_value = month or start_date.month
        clamped_monthday = None
        if setpos == -1 and monthdays:
            candidate = max(monthdays)
            if 29 <= candidate <= 31 and sorted(monthdays) == list(range(28, candidate + 1)):
                clamped_monthday = candidate
        if weekdays:
            if monthdays:
                _unsupported_rrule(rule_text)
            days, index = _relative_rule(weekdays, setpos, rule_text)
            pattern.update(
                type="relativeMonthly" if frequency == "MONTHLY" else "relativeYearly",
                daysOfWeek=days,
                index=GRAPH_RECURRENCE_INDEXES[index],
            )
            if frequency == "YEARLY":
                pattern["month"] = month_value
        else:
            if setpos is not None and clamped_monthday is None:
                _unsupported_rrule(rule_text)
            if clamped_monthday is not None:
                day_of_month = clamped_monthday
            elif monthdays:
                if len(monthdays) != 1 or not 1 <= monthdays[0] <= 31:
                    _unsupported_rrule(rule_text)
                day_of_month = monthdays[0]
                if day_of_month >= 29:
                    uid = _text(event.get("uid")).strip() or "unknown"
                    logger.warning(
                        "Outlook may move the %s recurrence for UID %s to the last day of shorter months.",
                        day_of_month,
                        uid,
                    )
            else:
                day_of_month = start_date.day
            pattern.update(
                type="absoluteMonthly" if frequency == "MONTHLY" else "absoluteYearly",
                dayOfMonth=day_of_month,
            )
            if frequency == "YEARLY":
                pattern["month"] = month_value
    else:
        _unsupported_rrule(rule_text)

    date_range = {
        "type": "noEnd",
        "startDate": start_date.isoformat(),
        "recurrenceTimeZone": timezone_name,
    }
    count = _rrule_int(rule, "COUNT", rule_text)
    until = _rrule_one(rule, "UNTIL", rule_text)
    if count is not None:
        if count < 1:
            _unsupported_rrule(rule_text)
        date_range.update(type="numbered", numberOfOccurrences=count)
    elif until is not None:
        end_date = _local_until_date(until, timezone, event.decoded("dtstart"))
        if end_date is None:
            _unsupported_rrule(rule_text)
        date_range.update(type="endDate", endDate=end_date.isoformat())
    return {"pattern": pattern, "range": date_range}


def _normalise_recurrence_id(value):
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=dt.UTC)
        return value.astimezone(dt.UTC)
    return value


def _event_exdates(event):
    values = []
    for property_value in _component_values(event, "exdate"):
        dates = getattr(property_value, "dts", None) or [property_value]
        for value in dates:
            value = getattr(value, "dt", value)
            values.append(_normalise_recurrence_id(value))
    return values


def ics_to_graph_event(
    data: bytes,
) -> tuple[dict, list[tuple[dt.datetime | dt.date, dict]], list, list[tuple[str, str, bytes]]]:
    calendar = Calendar.from_ical(data)
    events = calendar.walk("VEVENT")
    if not events:
        if calendar.walk("VTODO") or calendar.walk("VJOURNAL"):
            raise PermanentError("Outlook calendars can't store tasks or journal entries.")
        raise PermanentError("Outlook calendars need at least one VEVENT.")

    _reject_graph_attachment_placeholders(events)
    master = next((event for event in events if event.get("recurrence-id") is None), events[0])
    body, start_date, timezone_name, timezone = _event_body(master)
    recurrence = _graph_recurrence(master, start_date, timezone_name, timezone)
    if recurrence:
        body["recurrence"] = recurrence
    attachments = _event_binary_attachments(master)

    overrides = []
    exdates = _event_exdates(master)
    for event in events:
        if event is master or event.get("recurrence-id") is None:
            continue
        recurrence_id = _normalise_recurrence_id(event.decoded("recurrence-id"))
        if _property_text(event, "status").casefold() == "cancelled":
            exdates.append(recurrence_id)
            continue
        override_body, _start_date, _timezone_name, _timezone = _event_body(event)
        overrides.append((recurrence_id, override_body))
    if not recurrence and (overrides or exdates):
        _unsupported_rrule("RECURRENCE-ID/EXDATE")

    return body, overrides, sorted(exdates), attachments
