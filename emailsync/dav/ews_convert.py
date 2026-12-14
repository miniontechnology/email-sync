"""Map Exchange Web Services items into the Graph shapes used by DAV conversion."""

import datetime as dt
from html.parser import HTMLParser

from exchangelib import Body, EWSDate, EWSDateTime, EWSTimeZone, HTMLBody
from exchangelib.indexed_properties import (
    EmailAddress as EwsEmailAddress,
)
from exchangelib.indexed_properties import (
    ImAddress as EwsImAddress,
)
from exchangelib.indexed_properties import (
    PhoneNumber as EwsPhoneNumber,
)
from exchangelib.indexed_properties import (
    PhysicalAddress as EwsPhysicalAddress,
)
from exchangelib.recurrence import (
    AbsoluteMonthlyPattern,
    AbsoluteYearlyPattern,
    DailyPattern,
    EndDatePattern,
    NoEndPattern,
    NumberedPattern,
    Recurrence,
    RelativeMonthlyPattern,
    RelativeYearlyPattern,
    WeeklyPattern,
)

from emailsync.dav.graph_convert import tz_for
from emailsync.errors import PermanentError

_UTC = EWSTimeZone.from_ms_id("UTC")


def _text(value):
    return "" if value is None else str(value)


def _entries(value):
    if value is None:
        return []
    if isinstance(value, dict):
        return list(value.items())
    if isinstance(value, (list, tuple)):
        return [(getattr(item, "label", ""), item) for item in value]
    items = getattr(value, "items", None)
    return list(items()) if callable(items) else []


def _entry_value(value, *names):
    if isinstance(value, str):
        return value
    for name in names:
        result = value.get(name) if isinstance(value, dict) else getattr(value, name, None)
        if result is not None:
            return result
    return ""


def _ordered_entries(value, labels):
    order = {label.casefold(): index for index, label in enumerate(labels)}
    entries = _entries(value)
    return sorted(
        entries,
        key=lambda pair: (
            order.get(_text(pair[0]).casefold(), len(order)),
            _text(pair[0]).casefold(),
        ),
    )


def _plain_text_html(value):
    class TextParser(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.parts = []

        def handle_starttag(self, tag, _attrs):
            self.parts.append("\n" if tag in {"br", "div", "li", "p", "tr"} else " ")

        def handle_endtag(self, tag):
            if tag in {"div", "li", "p", "tr"}:
                self.parts.append("\n")
            else:
                self.parts.append(" ")

        def handle_data(self, data):
            self.parts.append(data)

    parser = TextParser()
    parser.feed(_text(value))
    lines = [" ".join(line.split()) for line in "".join(parser.parts).splitlines()]
    return "\n".join(line for line in lines if line).strip()


def _body_text(item):
    text_body = getattr(item, "text_body", None)
    if text_body is not None and _text(text_body).strip():
        return _text(text_body)
    body = getattr(item, "body", None)
    if body is None:
        return ""
    if _text(getattr(body, "body_type", "")).casefold() == "html":
        return _plain_text_html(body)
    return _text(body)


def _date_text(value):
    if isinstance(value, dt.datetime):
        value = value.date()
    if isinstance(value, dt.date):
        return value.isoformat()
    return _text(value)


def _mailbox(value):
    if value is None:
        return {}
    if isinstance(value, str):
        return {"name": value, "address": value}
    address = _text(getattr(value, "email_address", None) or getattr(value, "address", None)).strip()
    name = _text(getattr(value, "name", None) or address).strip()
    return {"name": name, "address": address} if address else {}


def ews_contact_to_graph(contact, photo=None):
    display_name = getattr(contact, "display_name", None) or ""
    complete_name = getattr(contact, "complete_name", None)
    emails = []
    for _label, value in _ordered_entries(
        getattr(contact, "email_addresses", None),
        ("EmailAddress1", "EmailAddress2", "EmailAddress3"),
    ):
        address = _text(_entry_value(value, "email", "email_address", "address")).strip()
        if address:
            emails.append(
                {
                    "address": address,
                    "name": _text(getattr(value, "name", None) or display_name or address),
                }
            )

    business_phones = []
    home_phones = []
    mobile_phone = ""
    overflow = []
    for label, value in _ordered_entries(
        getattr(contact, "phone_numbers", None),
        (
            "BusinessPhone",
            "BusinessPhone2",
            "CompanyMainPhone",
            "HomePhone",
            "HomePhone2",
            "MobilePhone",
            "AssistantPhone",
            "Callback",
            "CarPhone",
            "BusinessFax",
            "HomeFax",
            "Isdn",
            "OtherFax",
            "OtherTelephone",
            "Pager",
            "PrimaryPhone",
            "RadioPhone",
            "Telex",
            "TtyTddPhone",
        ),
    ):
        number = _text(_entry_value(value, "phone_number", "number")).strip()
        if not number:
            continue
        normalized = _text(label).casefold()
        if normalized.startswith("businessphone") or normalized in (
            "companymainphone",
            "primaryphone",
        ):
            business_phones.append(number)
        elif normalized.startswith("homephone"):
            home_phones.append(number)
        elif normalized == "mobilephone" and not mobile_phone:
            mobile_phone = number
        else:
            overflow.append(f"{label}: {number}")

    addresses = {
        "Business": "businessAddress",
        "Home": "homeAddress",
        "Other": "otherAddress",
    }
    graph_addresses = {
        "businessAddress": {},
        "homeAddress": {},
        "otherAddress": {},
    }
    for label, value in _entries(getattr(contact, "physical_addresses", None)):
        target = addresses.get(_text(label).casefold().title())
        if target is None:
            continue
        graph_addresses[target] = {
            "street": _text(getattr(value, "street", None)),
            "city": _text(getattr(value, "city", None)),
            "state": _text(getattr(value, "state", None)),
            "postalCode": _text(getattr(value, "zipcode", None)),
            "countryOrRegion": _text(getattr(value, "country", None)),
        }

    im_addresses = [
        _text(_entry_value(value, "im_address", "address")).strip()
        for _label, value in _ordered_entries(
            getattr(contact, "im_addresses", None),
            ("ImAddress1", "ImAddress2", "ImAddress3"),
        )
    ]
    im_addresses = [address for address in im_addresses if address]
    children = list(getattr(contact, "children", None) or [])
    extras = list(overflow)
    for label, value in (
        ("Initials", getattr(contact, "initials", None)),
        ("Manager", getattr(contact, "manager", None)),
        ("Assistant", getattr(contact, "assistant_name", None)),
        ("Office", getattr(contact, "office", None)),
        ("Spouse", getattr(contact, "spouse_name", None)),
    ):
        if value:
            extras.append(f"{label}: {_text(value)}")
    if children:
        extras.append(f"Children: {', '.join(_text(child) for child in children)}")
    notes = _body_text(contact)
    if extras:
        notes = "\n\n".join(
            part
            for part in (
                notes,
                "Additional details (imported):\n" + "\n".join(extras),
            )
            if part
        )

    graph_contact = {
        "id": _text(getattr(contact, "id", None)),
        "changeKey": getattr(contact, "changekey", None),
        "displayName": _text(display_name),
        "givenName": _text(getattr(contact, "given_name", None)),
        "surname": _text(getattr(contact, "surname", None)),
        "middleName": _text(getattr(contact, "middle_name", None)),
        "title": _text(getattr(complete_name, "title", None)),
        "generation": _text(getattr(contact, "generation", None)),
        "nickName": _text(getattr(contact, "nickname", None)),
        "initials": _text(getattr(contact, "initials", None)),
        "companyName": _text(getattr(contact, "company_name", None)),
        "department": _text(getattr(contact, "department", None)),
        "jobTitle": _text(getattr(contact, "job_title", None)),
        "profession": _text(getattr(contact, "profession", None)),
        "manager": _text(getattr(contact, "manager", None)),
        "assistantName": _text(getattr(contact, "assistant_name", None)),
        "officeLocation": _text(getattr(contact, "office", None)),
        "emailAddresses": emails,
        "businessPhones": business_phones,
        "homePhones": home_phones,
        "mobilePhone": mobile_phone,
        "businessAddress": graph_addresses["businessAddress"],
        "homeAddress": graph_addresses["homeAddress"],
        "otherAddress": graph_addresses["otherAddress"],
        "imAddresses": im_addresses,
        "businessHomePage": _text(getattr(contact, "business_homepage", None)),
        "birthday": _date_text(getattr(contact, "birthday", None)),
        "spouseName": _text(getattr(contact, "spouse_name", None)),
        "children": [_text(child) for child in children],
        "personalNotes": notes,
        "categories": list(getattr(contact, "categories", None) or []),
    }
    last_modified = getattr(contact, "last_modified_time", None)
    if last_modified is not None:
        graph_contact["lastModifiedDateTime"] = _original_start(last_modified)
    if photo is not None:
        graph_contact["photo"] = photo
    return graph_contact


def _zone_info(item, field, value=None):
    zone = getattr(item, f"_{field}_timezone", None)
    if isinstance(zone, str):
        return tz_for(zone)
    if zone is not None and hasattr(zone, "utcoffset"):
        return zone
    value_zone = getattr(value, "tzinfo", None)
    if value_zone is not None:
        return value_zone
    if isinstance(value, dt.date) and not isinstance(value, dt.datetime):
        return None
    return dt.UTC


def _timezone_id(item, field, value=None):
    zone = getattr(item, f"_{field}_timezone", None) or getattr(value, "tzinfo", None)
    if zone is None:
        return "UTC"
    windows_id = getattr(zone, "ms_id", None)
    if windows_id:
        return str(windows_id)
    if isinstance(zone, str):
        try:
            return EWSTimeZone.from_ms_id(zone).ms_id
        except Exception:
            try:
                return EWSTimeZone(zone).ms_id
            except Exception:
                return "UTC"
    try:
        return EWSTimeZone.from_timezone(zone).ms_id
    except Exception:
        return "UTC"


def _as_utc(value, zone):
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=zone or dt.UTC)
        return value.astimezone(_UTC)
    if isinstance(value, dt.date):
        return dt.datetime.combine(value, dt.time.min, tzinfo=dt.UTC)
    raise PermanentError("EWS event is missing a valid date or time.")


def _graph_datetime(value, zone):
    utc_value = _as_utc(value, zone)
    return {
        "dateTime": utc_value.strftime("%Y-%m-%dT%H:%M:%S.%f") + "0",
        "timeZone": "UTC",
    }


def _local_date(value, zone):
    if isinstance(value, dt.datetime):
        target_zone = zone or dt.UTC
        if isinstance(value, EWSDateTime):
            if not isinstance(target_zone, EWSTimeZone):
                target_zone = EWSTimeZone.from_timezone(target_zone)
        if value.tzinfo is None:
            value = value.replace(tzinfo=target_zone)
        return value.astimezone(target_zone).date()
    if isinstance(value, dt.date):
        return value
    raise PermanentError("EWS event is missing a valid date or time.")


def _event_times(item):
    start = getattr(item, "start", None)
    end = getattr(item, "end", None)
    if start is None or end is None:
        raise PermanentError("EWS calendar items need a start and end time.")
    start_zone = _zone_info(item, "start", start)
    end_zone = _zone_info(item, "end", end)
    start_is_date = isinstance(start, dt.date) and not isinstance(start, dt.datetime)
    end_is_date = isinstance(end, dt.date) and not isinstance(end, dt.datetime)
    all_day = bool(getattr(item, "is_all_day", False)) or start_is_date or end_is_date
    if all_day:
        raw_start = getattr(item, "ews_appointment_start_whole", None)
        raw_end = getattr(item, "ews_appointment_end_whole", None)
        use_raw_start = raw_start is not None and start_zone is not None
        use_raw_end = raw_end is not None and end_zone is not None
        start_date = _local_date(raw_start if use_raw_start else start, start_zone)
        end_date = _local_date(raw_end if use_raw_end else end, end_zone)
        if not use_raw_end:
            end_date += dt.timedelta(days=1)
        return (
            {
                "dateTime": f"{start_date.isoformat()}T00:00:00.0000000",
                "timeZone": "UTC",
            },
            {
                "dateTime": f"{end_date.isoformat()}T00:00:00.0000000",
                "timeZone": "UTC",
            },
            True,
            start_zone,
            end_zone,
        )
    return (
        _graph_datetime(start, start_zone),
        _graph_datetime(end, end_zone),
        False,
        start_zone,
        end_zone,
    )


def _map_attendees(item):
    response_names = {
        "accept": "accepted",
        "decline": "declined",
        "tentative": "tentativelyAccepted",
        "noresponsereceived": "notResponded",
        "unknown": "notResponded",
        "organizer": "accepted",
    }
    attendees = []
    for field, attendee_type in (
        ("required_attendees", "required"),
        ("optional_attendees", "optional"),
        ("resources", "resource"),
    ):
        for attendee in getattr(item, field, None) or []:
            mailbox = _mailbox(getattr(attendee, "mailbox", None))
            if not mailbox:
                continue
            response = _text(getattr(attendee, "response_type", None)).casefold()
            attendees.append(
                {
                    "type": attendee_type,
                    "emailAddress": mailbox,
                    "status": {"response": response_names.get(response, "notResponded")},
                }
            )
    return attendees


def _month_number(value):
    try:
        month = int(value)
    except (TypeError, ValueError):
        try:
            month = dt.datetime.strptime(_text(value), "%B").month
        except ValueError as exc:
            raise PermanentError(f"Unsupported EWS recurrence month {value!r}.") from exc
    if not 1 <= month <= 12:
        raise PermanentError(f"Unsupported EWS recurrence month {value!r}.")
    return month


def _weekday(value):
    if isinstance(value, int):
        values = (
            "monday",
            "tuesday",
            "wednesday",
            "thursday",
            "friday",
            "saturday",
            "sunday",
            "day",
            "weekday",
            "weekend",
        )
        if 1 <= value <= len(values):
            value = values[value - 1]
    value = _text(value).strip().casefold()
    if value in ("day", "weekday", "weekendday", "weekend"):
        return "weekend" if value == "weekendday" else value
    weekdays = {
        name.casefold(): name.casefold()
        for name in ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")
    }
    try:
        return weekdays[value]
    except KeyError as exc:
        raise PermanentError(f"Unsupported EWS recurrence weekday {value!r}.") from exc


def _recurrence_index(value):
    indexes = {1: "first", 2: "second", 3: "third", 4: "fourth", 5: "last"}
    try:
        index = indexes.get(int(value))
    except (TypeError, ValueError):
        index = None
    index = index or _text(value).casefold()
    if index not in {"first", "second", "third", "fourth", "last"}:
        raise PermanentError(f"Unsupported EWS recurrence index {value!r}.")
    return index


def _recurrence(item):
    try:
        return _map_recurrence(item)
    except PermanentError:
        raise
    except (AttributeError, OverflowError, TypeError, ValueError) as exc:
        raise PermanentError("Unsupported or incomplete EWS recurrence pattern or boundary.") from exc


def _map_recurrence(item):
    recurrence = getattr(item, "recurrence", None)
    if recurrence is None:
        raise PermanentError("EWS recurring master has no recurrence pattern.")
    pattern = getattr(recurrence, "pattern", None)
    boundary = getattr(recurrence, "boundary", None)
    if isinstance(pattern, DailyPattern):
        graph_pattern = {"type": "daily", "interval": int(pattern.interval)}
    elif isinstance(pattern, WeeklyPattern):
        graph_pattern = {
            "type": "weekly",
            "interval": int(pattern.interval),
            "daysOfWeek": [_weekday(day) for day in pattern.weekdays or []],
            "firstDayOfWeek": _weekday(pattern.first_day_of_week or "Monday"),
        }
    elif isinstance(pattern, AbsoluteMonthlyPattern):
        graph_pattern = {
            "type": "absoluteMonthly",
            "interval": int(pattern.interval),
            "dayOfMonth": int(pattern.day_of_month),
        }
    elif isinstance(pattern, RelativeMonthlyPattern):
        graph_pattern = {
            "type": "relativeMonthly",
            "interval": int(pattern.interval),
            "daysOfWeek": [_weekday(pattern.weekday)],
            "index": _recurrence_index(pattern.week_number),
        }
    elif isinstance(pattern, AbsoluteYearlyPattern):
        graph_pattern = {
            "type": "absoluteYearly",
            "interval": 1,
            "dayOfMonth": int(pattern.day_of_month),
            "month": _month_number(pattern.month),
        }
    elif isinstance(pattern, RelativeYearlyPattern):
        graph_pattern = {
            "type": "relativeYearly",
            "interval": 1,
            "daysOfWeek": [_weekday(pattern.weekday)],
            "index": _recurrence_index(pattern.week_number),
            "month": _month_number(pattern.month),
        }
    else:
        pattern_name = type(pattern).__name__ if pattern is not None else "missing"
        raise PermanentError(f"Unsupported EWS recurrence pattern {pattern_name}.")

    start_value = getattr(boundary, "start", None)
    if start_value is None:
        raise PermanentError("EWS recurrence has no start date.")
    date_range = {
        "startDate": _date_text(start_value),
        "recurrenceTimeZone": _timezone_id(item, "start", getattr(item, "start", None)),
    }
    if isinstance(boundary, NoEndPattern):
        date_range["type"] = "noEnd"
    elif isinstance(boundary, EndDatePattern):
        end_value = getattr(boundary, "end", None)
        if end_value is None:
            raise PermanentError("EWS end-date recurrence has no end date.")
        date_range.update(type="endDate", endDate=_date_text(end_value))
    elif isinstance(boundary, NumberedPattern):
        date_range.update(type="numbered", numberOfOccurrences=int(boundary.number))
    else:
        boundary_name = type(boundary).__name__ if boundary is not None else "missing"
        raise PermanentError(f"Unsupported EWS recurrence boundary {boundary_name}.")
    return {"pattern": graph_pattern, "range": date_range}


def _original_start(value):
    if value is None:
        return ""
    utc_value = _as_utc(value, getattr(value, "tzinfo", None) or dt.UTC)
    return utc_value.strftime("%Y-%m-%dT%H:%M:%S.%f") + "0Z"


def _recurrence_timezone(item, graph_item):
    try:
        return graph_item["recurrence"]["range"]["recurrenceTimeZone"]
    except (KeyError, TypeError):
        return _timezone_id(item, "start", getattr(item, "start", None))


def _cancelled_identifier(value, timezone_name):
    value = getattr(value, "start", value)
    zone = tz_for(timezone_name)
    occurrence_date = _local_date(value, zone)
    return f"ews-occurrence.{occurrence_date.isoformat()}"


def _event_graph(item, *, exception=False, original_start=None):
    start, end, all_day, _start_zone, _end_zone = _event_times(item)
    uid = getattr(item, "uid", None)
    event_type = _text(getattr(item, "type", None))
    mapped = {
        "id": _text(getattr(item, "id", None)),
        "changeKey": getattr(item, "changekey", None),
        "type": "exception"
        if exception
        else ("singleInstance" if event_type == "Single" else "seriesMaster"),
        "iCalUId": _text(uid),
        "subject": _text(getattr(item, "subject", None)),
        "body": {"content": _body_text(item), "contentType": "text"},
        "start": start,
        "end": end,
        "originalStartTimeZone": _timezone_id(item, "start", getattr(item, "start", None)),
        "originalEndTimeZone": _timezone_id(item, "end", getattr(item, "end", None)),
        "isAllDay": all_day,
        "location": {"displayName": _text(getattr(item, "location", None))},
        "attendees": _map_attendees(item),
        "organizer": {"emailAddress": _mailbox(getattr(item, "organizer", None))},
        "isCancelled": bool(getattr(item, "is_cancelled", False)),
        "showAs": _text(getattr(item, "legacy_free_busy_status", None) or "Busy"),
        "sensitivity": _text(getattr(item, "sensitivity", None) or "Normal"),
        "categories": list(getattr(item, "categories", None) or []),
        "isReminderOn": bool(getattr(item, "reminder_is_set", False)),
        "reminderMinutesBeforeStart": int(getattr(item, "reminder_minutes_before_start", 0) or 0),
    }
    for field, graph_field in (
        ("datetime_created", "createdDateTime"),
        ("last_modified_time", "lastModifiedDateTime"),
    ):
        value = getattr(item, field, None)
        if value is not None:
            mapped[graph_field] = _original_start(value)
    if exception:
        original_start = original_start or getattr(item, "original_start", None)
        mapped["originalStart"] = _original_start(original_start)
        mapped["originalStartTimeZone"] = "UTC"
    return mapped


def ews_event_to_graph(item, *, exceptions, cancelled_dates):
    graph_item = _event_graph(item)
    event_type = _text(getattr(item, "type", None))
    if event_type == "RecurringMaster":
        graph_item["recurrence"] = _recurrence(item)

    graph_exceptions = []
    for exception in exceptions or ():
        original_start = None
        if isinstance(exception, tuple) and len(exception) == 2:
            exception, original_start = exception
        if isinstance(exception, Exception):
            raise PermanentError(f"Unable to fetch EWS modified occurrence: {exception}")
        original_start = original_start or getattr(exception, "original_start", None)
        if original_start is None:
            raise PermanentError("EWS modified occurrence is missing its original start time.")
        mapped_exception = _event_graph(exception, exception=True, original_start=original_start)
        graph_exceptions.append(mapped_exception)
    graph_item["exceptionOccurrences"] = graph_exceptions
    timezone_name = _recurrence_timezone(item, graph_item)
    graph_item["cancelledOccurrences"] = [
        _cancelled_identifier(value, timezone_name) for value in cancelled_dates or ()
    ]
    return graph_item


def _ews_timezone(value):
    name = _text(value).strip()
    if not name:
        return _UTC
    try:
        return EWSTimeZone.from_ms_id(name)
    except Exception:
        try:
            return EWSTimeZone(name)
        except Exception:
            return _UTC


def _graph_ews_datetime(value):
    if not isinstance(value, dict) or not value.get("dateTime"):
        raise PermanentError("EWS calendar items need a start and end time.")
    zone = _ews_timezone(value.get("timeZone"))
    text = _text(value["dateTime"]).strip()
    try:
        parsed = dt.datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    except ValueError as exc:
        raise PermanentError(f"Unsupported calendar date/time {text!r}.") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=zone)
    else:
        parsed = parsed.astimezone(zone)
    return EWSDateTime.from_datetime(parsed), zone


def _graph_ews_date(value):
    if isinstance(value, dict):
        value = value.get("dateTime")
    text = _text(value).strip()
    try:
        return dt.date.fromisoformat(text[:10])
    except ValueError as exc:
        raise PermanentError(f"Unsupported all-day calendar date {text!r}.") from exc


def _contact_body(body):
    emails = [
        _text(value.get("address")).strip()
        for value in body.get("emailAddresses") or ()
        if isinstance(value, dict) and _text(value.get("address")).strip()
    ]
    display_name = _text(body.get("displayName")).strip()
    name = " ".join(
        _text(body.get(field)).strip()
        for field in ("givenName", "middleName", "surname")
        if _text(body.get(field)).strip()
    )
    display_name = display_name or name or (emails[0] if emails else "")
    if not display_name:
        raise PermanentError("EWS contacts need a display name or email address.")

    email_addresses = [
        EwsEmailAddress(label=f"EmailAddress{index}", email=address)
        for index, address in enumerate(emails[:3], 1)
    ]
    phone_numbers = []
    for field, labels in (
        ("businessPhones", ("BusinessPhone", "BusinessPhone2", "CompanyMainPhone", "PrimaryPhone")),
        ("homePhones", ("HomePhone", "HomePhone2")),
        ("mobilePhone", ("MobilePhone",)),
    ):
        values = body.get(field) or ()
        if isinstance(values, str):
            values = (values,)
        elif field == "mobilePhone":
            values = (values,) if values else ()
        for label, value in zip(labels, values, strict=False):
            if _text(value).strip():
                phone_numbers.append(EwsPhoneNumber(label=label, phone_number=_text(value).strip()))

    physical_addresses = []
    for label, field in (
        ("Business", "businessAddress"),
        ("Home", "homeAddress"),
        ("Other", "otherAddress"),
    ):
        address = body.get(field) or {}
        values = {
            "street": _text(address.get("street")).strip(),
            "city": _text(address.get("city")).strip(),
            "state": _text(address.get("state")).strip(),
            "zipcode": _text(address.get("postalCode")).strip(),
            "country": _text(address.get("countryOrRegion")).strip(),
        }
        if any(values.values()):
            physical_addresses.append(EwsPhysicalAddress(label=label, **values))

    im_addresses = [
        EwsImAddress(label=f"ImAddress{index}", im_address=_text(value).strip())
        for index, value in enumerate(body.get("imAddresses") or (), 1)
        if _text(value).strip() and index <= 3
    ]
    birthday = None
    if body.get("birthday"):
        birthday = _graph_ews_date(body["birthday"])
    notes = body.get("personalNotes")
    body_type = _text((notes or {}).get("contentType")).casefold() if isinstance(notes, dict) else ""
    body_value = notes.get("content") if isinstance(notes, dict) else notes
    contact_body = HTMLBody(_text(body_value)) if body_type == "html" else Body(_text(body_value))

    return {
        "display_name": display_name,
        "given_name": _text(body.get("givenName")).strip() or None,
        "surname": _text(body.get("surname")).strip() or None,
        "middle_name": _text(body.get("middleName")).strip() or None,
        "initials": _text(body.get("initials")).strip() or None,
        "generation": _text(body.get("generation")).strip() or None,
        "nickname": _text(body.get("nickName")).strip() or None,
        "company_name": _text(body.get("companyName")).strip() or None,
        "department": _text(body.get("department")).strip() or None,
        "job_title": _text(body.get("jobTitle")).strip() or None,
        "profession": _text(body.get("profession")).strip() or None,
        "manager": _text(body.get("manager")).strip() or None,
        "assistant_name": _text(body.get("assistantName")).strip() or None,
        "office": _text(body.get("officeLocation")).strip() or None,
        "email_addresses": email_addresses,
        "phone_numbers": phone_numbers,
        "physical_addresses": physical_addresses,
        "im_addresses": im_addresses,
        "business_homepage": _text(body.get("businessHomePage")).strip() or None,
        "birthday": birthday,
        "spouse_name": _text(body.get("spouseName")).strip() or None,
        "children": [_text(value) for value in body.get("children") or () if _text(value).strip()],
        "body": contact_body,
        "categories": list(body.get("categories") or ()),
    }


def graph_contact_to_ews(body):
    return _contact_body(body)


def _recurrence_weekday(value):
    day = _text(value).strip().casefold()
    values = {
        "day": "Day",
        "weekday": "Weekday",
        "weekend": "WeekendDay",
        "weekendday": "WeekendDay",
    }
    if day in values:
        return values[day]
    if day in {
        name.casefold()
        for name in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
    }:
        return day.title()
    raise PermanentError(f"Unsupported recurrence weekday {value!r}.")


def _relative_recurrence_weekday(values):
    days = {_text(value).strip().casefold() for value in values or ()}
    if days in (
        {"day"},
        {"weekday"},
        {"weekend"},
        {"weekendday"},
    ):
        return _recurrence_weekday(next(iter(days)))
    weekdays = {"monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"}
    if days == weekdays:
        return "Day"
    if days == {"monday", "tuesday", "wednesday", "thursday", "friday"}:
        return "Weekday"
    if days == {"saturday", "sunday"}:
        return "WeekendDay"
    if len(days) == 1:
        return _recurrence_weekday(next(iter(days)))
    raise PermanentError(f"Unsupported relative recurrence weekdays {sorted(days)!r}.")


def _graph_recurrence_to_ews(value):
    if not isinstance(value, dict):
        raise PermanentError("EWS recurring events need a supported recurrence pattern.")
    pattern = value.get("pattern")
    date_range = value.get("range")
    if not isinstance(pattern, dict) or not isinstance(date_range, dict):
        raise PermanentError("EWS recurring events need a supported recurrence pattern and range.")
    pattern_type = _text(pattern.get("type")).casefold()
    try:
        interval = int(pattern.get("interval") or 1)
        start = EWSDate.from_date(_graph_ews_date(date_range.get("startDate")))
        if pattern_type == "daily":
            ews_pattern = DailyPattern(interval=interval)
        elif pattern_type == "weekly":
            days = [_recurrence_weekday(day) for day in pattern.get("daysOfWeek") or ()]
            if not days:
                days = [_recurrence_weekday(start.strftime("%A"))]
            ews_pattern = WeeklyPattern(
                interval=interval,
                weekdays=days,
                first_day_of_week=_recurrence_weekday(pattern.get("firstDayOfWeek") or "Monday"),
            )
        elif pattern_type == "absolutemonthly":
            ews_pattern = AbsoluteMonthlyPattern(
                interval=interval,
                day_of_month=int(pattern["dayOfMonth"]),
            )
        elif pattern_type == "relativemonthly":
            ews_pattern = RelativeMonthlyPattern(
                interval=interval,
                weekday=_relative_recurrence_weekday(pattern.get("daysOfWeek")),
                week_number=_text(pattern["index"]).title(),
            )
        elif pattern_type == "absoluteyearly":
            if interval != 1:
                raise PermanentError("EWS yearly recurrence patterns only support an interval of one year.")
            ews_pattern = AbsoluteYearlyPattern(
                day_of_month=int(pattern["dayOfMonth"]),
                month=int(pattern["month"]),
            )
        elif pattern_type == "relativeyearly":
            if interval != 1:
                raise PermanentError("EWS yearly recurrence patterns only support an interval of one year.")
            ews_pattern = RelativeYearlyPattern(
                weekday=_relative_recurrence_weekday(pattern.get("daysOfWeek")),
                week_number=_text(pattern["index"]).title(),
                month=int(pattern["month"]),
            )
        else:
            raise PermanentError(f"Unsupported Graph recurrence pattern {pattern_type!r}.")

        range_type = _text(date_range.get("type")).casefold()
        if range_type == "noend":
            boundary = NoEndPattern(start=start)
        elif range_type == "enddate":
            boundary = EndDatePattern(
                start=start,
                end=EWSDate.from_date(_graph_ews_date(date_range["endDate"])),
            )
        elif range_type == "numbered":
            boundary = NumberedPattern(
                start=start,
                number=int(date_range["numberOfOccurrences"]),
            )
        else:
            raise PermanentError(f"Unsupported Graph recurrence range {range_type!r}.")
    except PermanentError:
        raise
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise PermanentError("Unsupported or incomplete Graph recurrence pattern or range.") from exc
    return Recurrence(pattern=ews_pattern, boundary=boundary)


def graph_event_to_ews(body):
    start, start_zone = _graph_ews_datetime(body.get("start"))
    end_value = body.get("end")
    is_all_day = bool(body.get("isAllDay"))
    if is_all_day:
        start_date = _graph_ews_date(body.get("start"))
        exclusive_end = _graph_ews_date(end_value)
        if exclusive_end <= start_date:
            raise PermanentError("All-day EWS events need an exclusive end date after the start date.")
        start = EWSDate.from_date(start_date)
        end = EWSDate.from_date(exclusive_end - dt.timedelta(days=1))
        end_zone = _ews_timezone((end_value or {}).get("timeZone"))
    else:
        end, end_zone = _graph_ews_datetime(end_value)

    event_body = body.get("body") or {}
    body_type = _text(event_body.get("contentType") if isinstance(event_body, dict) else "").casefold()
    body_content = event_body.get("content") if isinstance(event_body, dict) else event_body
    ews_body = HTMLBody(_text(body_content)) if body_type == "html" else Body(_text(body_content))

    show_as = {
        "free": "Free",
        "tentative": "Tentative",
        "busy": "Busy",
        "oof": "OOF",
        "outofoffice": "OOF",
        "workingelsewhere": "WorkingElsewhere",
        "nodata": "NoData",
    }.get(_text(body.get("showAs")).casefold(), "Busy")
    sensitivity = {
        "normal": "Normal",
        "personal": "Personal",
        "private": "Private",
        "confidential": "Confidential",
    }.get(_text(body.get("sensitivity")).casefold(), "Normal")

    result = {
        "start": start,
        "end": end,
        "is_all_day": is_all_day,
        "subject": _text(body.get("subject")),
        "body": ews_body,
        "location": _text((body.get("location") or {}).get("displayName")),
        "categories": list(body.get("categories") or ()),
        "sensitivity": sensitivity,
        "legacy_free_busy_status": show_as,
        "reminder_is_set": bool(body.get("isReminderOn")),
        "reminder_minutes_before_start": int(body.get("reminderMinutesBeforeStart") or 0),
        "_start_timezone": start_zone,
        "_end_timezone": end_zone,
        "is_response_requested": False,
    }
    uid = _text(body.get("iCalUId")).strip()
    if uid:
        result["uid"] = uid
    if body.get("recurrence"):
        result["recurrence"] = _graph_recurrence_to_ews(body["recurrence"])
    return result
