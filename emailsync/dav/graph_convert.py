"""Deterministic Microsoft Graph contacts and event conversion."""

import datetime as dt
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from icalendar import Alarm, Calendar, Event, vCalAddress
from icalendar.timezone.windows_to_olson import WINDOWS_TO_OLSON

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
        days = [DAY_CODES[_text(day).casefold()] for day in pattern.get("daysOfWeek") or []]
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
        days = [DAY_CODES[_text(day).casefold()] for day in pattern.get("daysOfWeek") or []]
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


def event_to_ics(master: dict, exceptions=(), cancelled=()) -> bytes:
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
    calendar.add_component(main_event)

    for recurrence_id, exception in sorted(detached, key=lambda pair: pair[0]):
        event, _event_start, _event_zone = _build_event(exception, uid=uid, recurrence_id=recurrence_id)
        calendar.add_component(event)

    calendar.add_missing_timezones()
    return calendar.to_ical()
