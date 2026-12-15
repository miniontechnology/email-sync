"""Neutral filter rules and Gmail/Sieve translations."""

import json
import logging
import re
import threading
from dataclasses import dataclass, field, replace
from typing import TypeAlias

from sievelib.parser import Parser

from emailsync.mail.folders import DEFAULT_ROLE_NAMES

logger = logging.getLogger(__name__)
_SIEVE_PARSE_LOCK = threading.Lock()
_SIEVE_SIZE_RE = re.compile(r"^\d+$")
_QUERY_SIZE_RE = re.compile(r"^(\d+)([km]?)$", re.IGNORECASE)
_UNSUPPORTED_QUERY_WORDS = {
    "around",
    "after",
    "before",
    "category",
    "deliveredto",
    "filename",
    "in",
    "is",
    "label",
    "older_than",
}
_QUERY_FIELD_WRAPPER_RE = re.compile(r"-?(?:from|to|cc|subject|list):\(", re.IGNORECASE)
_SIEVE_MIME_ATTACHMENT_TEST_RE = re.compile(
    r'\bheader\s+:mime\s+:anychild\s+:contains\s+"Content-Disposition"\s+"attachment"',
    re.IGNORECASE,
)
_SIEVE_MIME_ATTACHMENT_HEADER = "X-Email-Sync-Internal-Attachment"


@dataclass(frozen=True)
class Leaf:
    field: str
    value: str | int | bool
    exact: bool = False


@dataclass(frozen=True)
class All:
    tests: tuple["Test", ...]


@dataclass(frozen=True)
class Any:
    tests: tuple["Test", ...]


@dataclass(frozen=True)
class Not:
    test: "Test"


Test: TypeAlias = Leaf | All | Any | Not


@dataclass(frozen=True)
class Actions:
    folders: tuple[str, ...] = ()
    archive: bool = False
    mark_read: bool = False
    star: bool = False
    trash: bool = False
    important: bool = False
    stop: bool = False


@dataclass(frozen=True)
class Rule:
    key: str
    name: str
    test: Test | None
    actions: Actions
    order: int | None = field(default=None, compare=False, repr=False)


class RuleTranslationError(ValueError):
    pass


def _combine(cls, tests):
    flattened = []
    for test in tests:
        if isinstance(test, cls):
            flattened.extend(test.tests)
        else:
            flattened.append(test)
    if not flattened:
        return None
    if len(flattened) == 1:
        return flattened[0]
    return cls(tuple(flattened))


def _emit(log, level, message):
    target = log or logger
    method = getattr(target, level, None)
    if method:
        method(message)
    elif callable(target):
        target(level, message)


class _SkippedRule(tuple):
    def __new__(
        cls,
        key,
        name,
        reason,
        *,
        test=None,
        test_known=False,
        test_error=None,
        stop=False,
        order=None,
        logged=False,
    ):
        item = super().__new__(cls, (str(key), str(name), str(reason)))
        item.test = test
        item.test_known = test_known
        item.test_error = test_error
        item.stop = stop
        item.order = order
        item.logged = logged
        return item


def _skip(skipped, key, name, reason, **metadata):
    if metadata:
        skipped.append(_SkippedRule(key, name, reason, **metadata))
    else:
        skipped.append((str(key), str(name), str(reason)))


def expand_stop(rules, skipped_tests=None):
    events = []
    for index, rule in enumerate(rules or []):
        order = rule.order if rule.order is not None else index
        events.append((order, 0, index, rule))
    for index, skipped in enumerate(skipped_tests or []):
        if not getattr(skipped, "stop", False):
            continue
        order = getattr(skipped, "order", None)
        if order is None:
            order = len(events) + index
        events.append((order, 1, index, skipped))
    events.sort(key=lambda event: event[:3])

    expanded = []
    unreachable = []
    stop_tests = []
    blocked_by_unknown_stop = False
    blocked_by_match_all_stop = False
    for _order, is_skipped, _index, item in events:
        if is_skipped:
            if blocked_by_match_all_stop or blocked_by_unknown_stop:
                continue
            if not item.test_known:
                blocked_by_unknown_stop = True
            elif item.test is None:
                blocked_by_match_all_stop = True
            else:
                stop_tests.append(item.test)
            continue

        if blocked_by_match_all_stop:
            _skip(unreachable, item.key, item.name, "unreachable after a stop rule")
            continue
        if blocked_by_unknown_stop:
            _skip(
                unreachable,
                item.key,
                item.name,
                "follows a stop rule that could not be translated",
            )
            continue

        tests = [item.test] if item.test is not None else []
        tests.extend(Not(test) for test in stop_tests)
        expanded_test = _combine(All, tests)
        expanded_rule = replace(
            item,
            test=expanded_test,
            actions=replace(item.actions, stop=False),
        )
        expanded.append(expanded_rule)
        if item.actions.stop:
            if item.test is None:
                blocked_by_match_all_stop = True
            else:
                stop_tests.append(item.test)
    return expanded, unreachable


def _query_tokens(query):
    tokens = []
    pos = 0
    while pos < len(query):
        if query[pos].isspace():
            pos += 1
            continue
        wrapper = _QUERY_FIELD_WRAPPER_RE.match(query, pos)
        if wrapper:
            start = pos
            pos = wrapper.end()
            quoted = False
            escaped = False
            while pos < len(query):
                char = query[pos]
                if escaped:
                    escaped = False
                elif char == "\\" and quoted:
                    escaped = True
                elif char == '"':
                    quoted = not quoted
                elif not quoted and char == ")":
                    pos += 1
                    break
                elif not quoted and char == "(":
                    raise RuleTranslationError("nested parentheses are not supported")
                pos += 1
            else:
                raise RuleTranslationError("unclosed field search wrapper")
            if quoted:
                raise RuleTranslationError("unclosed quoted phrase")
            tokens.append(query[start:pos])
            continue
        if query[pos] in "{}()":
            tokens.append(query[pos])
            pos += 1
            continue
        start = pos
        quoted = False
        escaped = False
        while pos < len(query):
            char = query[pos]
            if escaped:
                escaped = False
            elif char == "\\" and quoted:
                escaped = True
            elif char == '"':
                quoted = not quoted
            elif not quoted and (char.isspace() or char in "{}()"):
                break
            pos += 1
        if quoted:
            raise RuleTranslationError("unclosed quoted phrase")
        tokens.append(query[start:pos])
    return tokens


def _quoted_value(value):
    if not value.startswith('"'):
        if '"' in value:
            raise RuleTranslationError("malformed quoted phrase")
        return value
    if len(value) < 2 or not value.endswith('"'):
        raise RuleTranslationError("malformed quoted phrase")
    try:
        decoded = json.loads(value)
    except ValueError:
        decoded = value[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    if not isinstance(decoded, str):
        raise RuleTranslationError("invalid quoted phrase")
    return decoded


def _query_size(value):
    match = _QUERY_SIZE_RE.fullmatch(value)
    if not match:
        raise RuleTranslationError(f"unsupported size expression {value!r}")
    multiplier = {"": 1, "k": 1024, "m": 1024 * 1024}[match.group(2).lower()]
    return int(match.group(1)) * multiplier


def _leaf_for_query(token, default_field=None):
    if not token or token in ("{", "}", "(", ")"):
        raise RuleTranslationError(f"unsupported search token {token!r}")
    if "*" in token:
        raise RuleTranslationError("wildcard search terms are not supported")
    if token.upper() == "AROUND":
        raise RuleTranslationError("AROUND search terms are not supported")
    if token.startswith("-"):
        if len(token) == 1:
            raise RuleTranslationError("empty negated search term")
        return Not(_leaf_for_query(token[1:], default_field))

    if ":" in token:
        field, value = token.split(":", 1)
        field = field.casefold()
        if field in _UNSUPPORTED_QUERY_WORDS:
            raise RuleTranslationError(f"{field}: search terms are not supported")
        if field == "has":
            if value.casefold() != "attachment":
                raise RuleTranslationError(f"has:{value} search terms are not supported")
            return Leaf("has_attachment", True)
        if field in ("larger", "smaller"):
            return Leaf("size_over" if field == "larger" else "size_under", _query_size(value))
        mapped = {"from": "from", "to": "to", "cc": "cc", "subject": "subject", "list": "list"}
        if field not in mapped:
            raise RuleTranslationError(f"unsupported search field {field!r}")
        if value.startswith("("):
            if not value.endswith(")") or "(" in value[1:-1] or ")" in value[1:-1]:
                raise RuleTranslationError("parenthesized search terms are not supported")
            parsed = parse_gmail_query(value[1:-1], mapped[field])
            if parsed is None:
                raise RuleTranslationError(f"{field}: needs a search value")
            return parsed
        if "(" in value or ")" in value:
            raise RuleTranslationError("parenthesized search terms are not supported")
        if not value:
            raise RuleTranslationError(f"{field}: needs a search value")
        value = _quoted_value(value)
        if not value:
            raise RuleTranslationError(f"{field}: needs a search value")
        return Leaf(mapped[field], value)

    if "(" in token or ")" in token:
        raise RuleTranslationError("parenthesized search terms are not supported")
    if token.startswith('"') and token.endswith('"'):
        value = _quoted_value(token)
        if not value:
            raise RuleTranslationError("empty quoted phrase")
        return Leaf(default_field or "body", value)
    return Leaf(default_field or "body", token)


def parse_gmail_query(query, default_field=None):
    tokens = _query_tokens(str(query or ""))
    if not tokens:
        return None
    pos = 0

    def parse_primary():
        nonlocal pos
        if pos >= len(tokens):
            raise RuleTranslationError("expected a search term")
        token = tokens[pos]
        if token == "(" or token == ")":
            raise RuleTranslationError("parenthesized search terms are not supported")
        if token == "{":
            pos += 1
            tests = []
            need_term = True
            while pos < len(tokens) and tokens[pos] != "}":
                if tokens[pos].upper() == "OR":
                    if need_term:
                        raise RuleTranslationError("OR needs a search term on both sides")
                    need_term = True
                    pos += 1
                    continue
                tests.append(parse_primary())
                need_term = False
            if pos >= len(tokens) or tokens[pos] != "}":
                raise RuleTranslationError("unclosed OR group")
            if need_term or not tests:
                raise RuleTranslationError("empty or incomplete OR group")
            pos += 1
            return _combine(Any, tests)
        if token == "}":
            raise RuleTranslationError("unexpected closing OR group")
        if token.upper() == "OR":
            raise RuleTranslationError("OR needs a search term on both sides")
        pos += 1
        return _leaf_for_query(token, default_field)

    def parse_and():
        nonlocal pos
        tests = []
        while pos < len(tokens) and tokens[pos] not in ("}",) and tokens[pos].upper() != "OR":
            tests.append(parse_primary())
        return _combine(All, tests)

    def parse_or():
        nonlocal pos
        first = parse_and()
        if first is None:
            raise RuleTranslationError("OR needs a search term on both sides")
        tests = [first]
        while pos < len(tokens) and tokens[pos].upper() == "OR":
            pos += 1
            tests.append(parse_and())
            if tests[-1] is None:
                raise RuleTranslationError("OR needs a search term on both sides")
        return _combine(Any, tests)

    result = parse_or()
    if pos != len(tokens):
        raise RuleTranslationError(f"unexpected search token {tokens[pos]!r}")
    return result


def _parse_gmail_criteria(criteria):
    if not isinstance(criteria, dict):
        raise RuleTranslationError("filter criteria are not an object")
    supported = {
        "from",
        "to",
        "subject",
        "query",
        "negatedQuery",
        "hasAttachment",
        "excludeChats",
        "size",
        "sizeComparison",
    }
    for key, value in criteria.items():
        if key not in supported and value not in (None, "", False):
            raise RuleTranslationError(f"unsupported Gmail filter criterion {key!r}")
    tests = []
    for criteria_field in ("from", "to", "subject"):
        value = criteria.get(criteria_field)
        if value not in (None, ""):
            if not isinstance(value, str):
                raise RuleTranslationError(f"{criteria_field} criterion must be text")
            test = parse_gmail_query(value, criteria_field)
            if test is not None:
                tests.append(test)
    for criteria_field in ("query", "negatedQuery"):
        value = criteria.get(criteria_field)
        if value not in (None, ""):
            if not isinstance(value, str):
                raise RuleTranslationError(f"{criteria_field} criterion must be text")
            test = parse_gmail_query(value)
            if test is not None:
                tests.append(Not(test) if criteria_field == "negatedQuery" else test)
    if criteria.get("hasAttachment") is not None and not isinstance(criteria["hasAttachment"], bool):
        raise RuleTranslationError("hasAttachment criterion must be boolean")
    if criteria.get("hasAttachment") is True:
        tests.append(Leaf("has_attachment", True))
    elif criteria.get("hasAttachment") is False:
        tests.append(Not(Leaf("has_attachment", True)))
    if criteria.get("size") is not None:
        if isinstance(criteria["size"], bool):
            raise RuleTranslationError("invalid Gmail filter size")
        raw_size = str(criteria["size"])
        if not _SIEVE_SIZE_RE.fullmatch(raw_size):
            raise RuleTranslationError("invalid Gmail filter size") from None
        size = int(raw_size)
        if size < 0:
            raise RuleTranslationError("invalid Gmail filter size")
        comparison = str(criteria.get("sizeComparison") or "").casefold()
        if comparison not in ("larger", "smaller"):
            raise RuleTranslationError("sizeComparison must be larger or smaller")
        tests.append(Leaf("size_over" if comparison == "larger" else "size_under", size))
    elif criteria.get("sizeComparison") not in (None, ""):
        raise RuleTranslationError("sizeComparison requires a size")
    return _combine(All, tests)


def _label_index(labels):
    if isinstance(labels, dict):
        values = labels.values()
    else:
        values = labels or []
    return {str(label.get("id")): label for label in values if isinstance(label, dict) and label.get("id")}


def _gmail_actions(action, labels, options, log=None):
    if not isinstance(action, dict):
        raise RuleTranslationError("filter actions are not an object")
    if action.get("forward"):
        raise RuleTranslationError("forwarding actions are not copied")
    if set(action) - {"addLabelIds", "removeLabelIds", "forward"}:
        fields = ", ".join(sorted(set(action) - {"addLabelIds", "removeLabelIds", "forward"}))
        raise RuleTranslationError(f"unsupported Gmail filter action(s): {fields}")
    folders = []
    archive = mark_read = star = trash = important = False
    for direction, key in (("add", "addLabelIds"), ("remove", "removeLabelIds")):
        ids = action.get(key, [])
        if not isinstance(ids, list):
            raise RuleTranslationError(f"{key} must be a list")
        for raw_id in ids:
            label_id = str(raw_id)
            if label_id.startswith("CATEGORY_"):
                _emit(log, "info", f"Ignoring Gmail category label {label_id}.")
                continue
            label = labels.get(label_id)
            if label and label.get("type") == "user":
                if direction == "remove":
                    raise RuleTranslationError("removing Gmail user labels is not supported")
                if not label.get("name"):
                    raise RuleTranslationError(f"Gmail label {label_id!r} has no name")
                name = str(label["name"])
                mapped = (getattr(options, "folder_map", {}) or {}).get(name, name)
                if mapped:
                    folders.append(str(mapped))
                continue
            if direction == "remove":
                if label_id == "INBOX":
                    archive = True
                elif label_id == "UNREAD":
                    mark_read = True
                elif label_id == "SPAM":
                    _emit(log, "info", "Ignoring Gmail filter action to never send matching mail to spam.")
                elif label_id in ("STARRED", "TRASH", "IMPORTANT"):
                    raise RuleTranslationError(f"removing Gmail system label {label_id} is not supported")
                elif label_id not in ("INBOX", "UNREAD"):
                    raise RuleTranslationError(f"unsupported Gmail system label {label_id}")
                continue
            if label_id == "STARRED":
                star = True
            elif label_id == "TRASH":
                trash = True
            elif label_id == "IMPORTANT":
                if getattr(options, "gmail_important_as_folder", False):
                    important = True
                else:
                    _emit(log, "info", "Ignoring Gmail IMPORTANT filter action.")
            elif label_id == "INBOX":
                raise RuleTranslationError("adding the Gmail INBOX system label is not supported")
            elif label_id in ("UNREAD", "SPAM"):
                raise RuleTranslationError(f"unsupported Gmail system label {label_id}")
            else:
                if label and label.get("type") == "system":
                    raise RuleTranslationError(f"unsupported Gmail system label {label_id}")
                raise RuleTranslationError(f"Gmail label {label_id!r} was not found")
    return Actions(tuple(folders), archive, mark_read, star, trash, important)


def gmail_filters_to_rules(filters, labels, options=None, log=None):
    options = options or object()
    labels_by_id = _label_index(labels)
    rules = []
    skipped = []
    for index, gmail_filter in enumerate(filters or [], 1):
        filter_id = str(gmail_filter.get("id") or f"unknown-{index}")
        name = str(gmail_filter.get("name") or f"Gmail filter {filter_id}")
        key = f"gmail-filter:{filter_id}"
        try:
            test = _parse_gmail_criteria(gmail_filter.get("criteria", {}))
            if test is None:
                raise RuleTranslationError("filter has no supported criteria")
            actions = _gmail_actions(gmail_filter.get("action", {}), labels_by_id, options, log)
            rules.append(Rule(key, name, test, actions))
        except RuleTranslationError as exc:
            _skip(skipped, key, name, str(exc))
    return rules, skipped


def _sieve_unquote(value):
    if not isinstance(value, str):
        raise RuleTranslationError("Sieve string is not text")
    if value.startswith('"') and value.endswith('"'):
        try:
            decoded = json.loads(value)
        except ValueError:
            decoded = value[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        if isinstance(decoded, str):
            return decoded
    raise RuleTranslationError(f"unsupported Sieve string {value!r}")


def _sieve_values(value):
    values = value if isinstance(value, list) else [value]
    return [_sieve_unquote(item) for item in values]


def _sieve_test(command):
    name = command.name
    args = command.arguments
    if name in ("allof", "anyof"):
        values = [_sieve_test(test) for test in args.get("tests", [])]
        return _combine(All if name == "allof" else Any, values)
    if name == "not":
        return Not(_sieve_test(args["test"]))
    if name == "true":
        raise RuleTranslationError("true is an always-match test and Gmail needs criteria")
    if name == "size":
        comparator = args.get("comparator")
        if comparator not in (":over", ":under"):
            raise RuleTranslationError("unsupported Sieve size comparator")
        raw_size = str(args.get("limit", ""))
        if not _SIEVE_SIZE_RE.fullmatch(raw_size):
            raise RuleTranslationError(f"unsupported Sieve size {raw_size!r}")
        return Leaf("size_over" if comparator == ":over" else "size_under", int(raw_size))
    if name == "body":
        if args.get("match-type", ":is") != ":contains" or args.get("body-transform") not in (
            None,
            ":text",
        ):
            raise RuleTranslationError("only body :text :contains tests are supported")
        if args.get("comparator"):
            raise RuleTranslationError("custom Sieve comparators are not supported")
        values = _sieve_values(args.get("key-list"))
        return _combine(Any, [Leaf("body", value) for value in values])
    if name not in ("header", "address"):
        raise RuleTranslationError(f"unsupported Sieve test {name!r}")
    match_type = args.get("match-type", ":is")
    if match_type not in (":contains", ":is"):
        raise RuleTranslationError(f"unsupported Sieve {name} match type {match_type!r}")
    if args.get("comparator"):
        raise RuleTranslationError("custom Sieve comparators are not supported")
    if name == "address" and args.get("address-part") not in (None, ":all"):
        raise RuleTranslationError("Sieve address-part matching is not supported")
    headers = [
        value.casefold()
        for value in _sieve_values(args.get("header-list") if name == "address" else args.get("header-names"))
    ]
    values = _sieve_values(args.get("key-list"))
    if (
        name == "header"
        and headers == [_SIEVE_MIME_ATTACHMENT_HEADER.casefold()]
        and match_type == ":contains"
        and values == ["true"]
    ):
        return Leaf("has_attachment", True)
    has_to = "to" in headers
    leaves = []
    for header in headers:
        if name == "address":
            if header not in ("from", "to", "cc"):
                raise RuleTranslationError(f"unsupported Sieve address header {header!r}")
            field = "from" if header == "from" else "to" if header == "to" or has_to else "cc"
        elif header == "list-id" and match_type == ":contains":
            field = "list"
        elif header in ("from", "to", "cc", "subject") and match_type == ":contains":
            field = "to" if header == "cc" and has_to else header
        elif header in ("from", "to", "cc") and match_type == ":is":
            field = "to" if header == "cc" and has_to else header
        else:
            raise RuleTranslationError(f"unsupported Sieve header {header!r} with match type {match_type!r}")
        leaves.extend(Leaf(field, value, match_type == ":is") for value in values)
    return _combine(Any, dict.fromkeys(leaves))


def _sieve_actions(commands, log):
    folders = []
    archive = mark_read = star = trash = False
    stop = False
    keep = False
    supported = {"fileinto", "keep", "addflag", "setflag", "discard", "stop"}
    for command in commands:
        name = command.name
        args = command.arguments
        if name not in supported:
            raise RuleTranslationError(f"unsupported Sieve action {name!r}")
        if name == "fileinto":
            mailbox = _sieve_unquote(args.get("mailbox"))
            if not mailbox:
                raise RuleTranslationError("Sieve fileinto mailbox is empty")
            if mailbox.casefold() == "inbox":
                continue
            if mailbox.casefold() == "@trash":
                trash = True
            else:
                folders.append(mailbox)
            if not args.get("copy") and mailbox.casefold() != "@trash":
                archive = True
            if set(args) - {"copy", "mailbox"}:
                raise RuleTranslationError("unsupported Sieve fileinto modifier")
        elif name == "keep":
            keep = True
        elif name in ("addflag", "setflag"):
            if set(args) - {"list-of-flags"}:
                raise RuleTranslationError(f"unsupported Sieve {name} modifier")
            for flag in _sieve_values(args.get("list-of-flags")):
                if flag.casefold() == r"\seen":
                    mark_read = True
                elif flag.casefold() == r"\flagged":
                    star = True
                else:
                    raise RuleTranslationError(f"unsupported Sieve flag {flag!r}")
        elif name == "discard":
            trash = True
        elif name == "stop":
            stop = True
            break
    if keep:
        archive = False
    return Actions(tuple(folders), archive, mark_read, star, trash, stop=stop)


def _sieve_subtree_has_stop(command):
    if command.name == "stop":
        return True
    return any(_sieve_subtree_has_stop(child) for child in (getattr(command, "children", None) or []))


_SPECIALUSE_FILEINTO_RE = re.compile(
    r"fileinto(?P<copy>\s+:copy)?\s+:specialuse\s+"
    r'(?P<special>"(?:\\.|[^"\\])*")\s+(?P<mailbox>"(?:\\.|[^"\\])*")\s*;',
    re.IGNORECASE,
)


def _rewrite_specialuse_fileinto(content):
    special_folders = {r"\Trash": "@trash", r"\Junk": "@junk", r"\Archive": "@archive"}

    def replace(match):
        try:
            special = json.loads(match.group("special"))
        except ValueError:
            return match.group(0)
        folder = special_folders.get(special)
        if folder is None:
            return match.group(0)
        copy = match.group("copy") or ""
        return f"fileinto{copy} {json.dumps(folder)};"

    return _SPECIALUSE_FILEINTO_RE.sub(replace, content)


def _rewrite_sieve_for_parser(content):
    content = _rewrite_specialuse_fileinto(content)
    return _SIEVE_MIME_ATTACHMENT_TEST_RE.sub(
        f'header :contains "{_SIEVE_MIME_ATTACHMENT_HEADER}" "true"',
        content,
    )


def sieve_scripts_to_rules(scripts, *, skip_managed=False, log=None):
    rules = []
    skipped = []
    source_order = 0
    for script in scripts or []:
        if isinstance(script, dict):
            name = str(script.get("name") or "")
            content = script.get("content") or ""
            active = bool(script.get("active"))
        else:
            name = str(getattr(script, "name", ""))
            content = getattr(script, "content", "")
            active = bool(getattr(script, "active", False))
        if skip_managed and name.casefold() == "managed":
            _emit(log, "info", "Skipping Stalwart's managed vacation script; vacation is copied separately.")
            _skip(skipped, f"sieve:{name}", name, "Stalwart generated vacation script")
            continue
        if not active:
            _skip(skipped, f"sieve:{name}", name, "inactive on source")
            continue
        if not isinstance(content, str) or not content:
            _skip(skipped, f"sieve:{name}", name, "active Sieve script has no readable content")
            continue
        parser = Parser()
        try:
            with _SIEVE_PARSE_LOCK:
                parsed = parser.parse(_rewrite_sieve_for_parser(content))
                parsed_commands = list(parser.result)
                parse_error = getattr(parser, "error", "")
        except Exception as exc:
            _skip(skipped, f"sieve:{name}", name, f"unable to parse Sieve script: {exc}")
            continue
        if not parsed:
            _skip(skipped, f"sieve:{name}", name, f"unable to parse Sieve script: {parse_error}")
            continue
        rule_number = 0
        action_number = 0
        index = 0
        while index < len(parsed_commands):
            command = parsed_commands[index]
            event_order = source_order
            source_order += 1
            if command.name == "require":
                index += 1
                continue
            if command.name != "if":
                action_number += 1
                key = f"sieve-script:{name}:action#{action_number}"
                display_name = f"{name} action #{action_number}"
                if command.name == "stop":
                    _skip(
                        skipped,
                        key,
                        display_name,
                        "top-level actions outside if are not translated",
                        test=None,
                        test_known=True,
                        stop=True,
                        order=event_order,
                    )
                else:
                    _skip(
                        skipped,
                        key,
                        display_name,
                        "top-level actions outside if are not translated",
                        order=event_order,
                    )
                index += 1
                continue
            rule_number += 1
            key = f"sieve-rule:{name}#{rule_number}"
            display_name = f"{name} #{rule_number}"
            if index + 1 < len(parsed_commands) and parsed_commands[index + 1].name in ("elsif", "else"):
                branches = [command]
                branch_index = index + 1
                while branch_index < len(parsed_commands) and parsed_commands[branch_index].name in (
                    "elsif",
                    "else",
                ):
                    branches.append(parsed_commands[branch_index])
                    branch_index += 1
                has_stop = any(_sieve_subtree_has_stop(branch) for branch in branches)
                if has_stop:
                    _skip(
                        skipped,
                        key,
                        display_name,
                        "elsif/else chains are not supported",
                        test_known=False,
                        test_error="elsif/else chains are not supported",
                        stop=True,
                        order=event_order,
                    )
                else:
                    _skip(
                        skipped,
                        key,
                        display_name,
                        "elsif/else chains are not supported",
                        order=event_order,
                    )
                index = branch_index
                continue
            test_command = command.arguments.get("test")
            has_stop = _sieve_subtree_has_stop(command)
            test = None
            test_known = False
            try:
                if any(child.name in ("if", "elsif", "else") for child in command.children):
                    raise RuleTranslationError("nested if statements are not supported")
                test = _sieve_test(test_command)
                test_known = True
                actions = _sieve_actions(command.children, log)
                rules.append(Rule(key, display_name, test, actions, event_order))
            except (AttributeError, KeyError, TypeError, ValueError) as exc:
                if has_stop:
                    _skip(
                        skipped,
                        key,
                        display_name,
                        str(exc),
                        test=test,
                        test_known=test_known,
                        test_error=None if test_known else str(exc),
                        stop=True,
                        order=event_order,
                    )
                else:
                    _skip(skipped, key, display_name, str(exc), order=event_order)
            index += 1
    return rules, skipped


def _sieve_quote(value):
    return json.dumps(str(value), ensure_ascii=False)


def _render_sieve_test(test):
    if isinstance(test, Leaf):
        value = str(test.value)
        if test.field == "from":
            if test.exact:
                return f'address :is "from" {_sieve_quote(value)}', set()
            return f'header :contains "from" {_sieve_quote(value)}', set()
        if test.field == "subject":
            return f"header :contains {_sieve_quote(test.field)} {_sieve_quote(value)}", set()
        if test.field == "cc":
            return f'header :contains "cc" {_sieve_quote(value)}', set()
        if test.field == "to":
            if test.exact:
                return f'address :is ["to", "cc"] {_sieve_quote(value)}', set()
            return f'header :contains ["to", "cc"] {_sieve_quote(value)}', set()
        if test.field == "list":
            return f'header :contains "list-id" {_sieve_quote(value)}', set()
        if test.field == "body":
            return f"body :text :contains {_sieve_quote(value)}", {"body"}
        if test.field == "has_attachment":
            return (
                'header :mime :anychild :contains "Content-Disposition" "attachment"',
                {"mime"},
            )
        if test.field == "size_over":
            return f"size :over {int(test.value)}", set()
        if test.field == "size_under":
            return f"size :under {int(test.value)}", set()
        raise RuleTranslationError(f"unsupported rule field {test.field!r}")
    if isinstance(test, Not):
        nested, extensions = _render_sieve_test(test.test)
        return f"not {nested}", extensions
    if isinstance(test, (All, Any)):
        if not test.tests:
            raise RuleTranslationError("empty Sieve test group")
        if len(test.tests) == 1:
            return _render_sieve_test(test.tests[0])
        rendered = []
        extensions = set()
        for child in test.tests:
            child_text, child_extensions = _render_sieve_test(child)
            rendered.append(child_text)
            extensions.update(child_extensions)
        operator = "allof" if isinstance(test, All) else "anyof"
        return f"{operator} ({', '.join(rendered)})", extensions
    raise RuleTranslationError("unsupported neutral rule test")


def _special_target(role, capabilities):
    role_key = role.removeprefix("@")
    if role_key == "inbox":
        return None, set()
    if role_key not in ("trash", "junk", "archive"):
        raise RuleTranslationError(f"unsupported Sieve special folder {role!r}")
    if "special-use" in capabilities:
        special = {"trash": r"\Trash", "junk": r"\Junk", "archive": r"\Archive"}[role_key]
        mailbox = DEFAULT_ROLE_NAMES[role_key]
        return (
            f"fileinto :specialuse {_sieve_quote(special)} {_sieve_quote(mailbox)};",
            {"fileinto", "special-use"},
        )
    return f"fileinto {_sieve_quote(DEFAULT_ROLE_NAMES[role_key])};", {"fileinto"}


def _folder_action(folder, capabilities, *, copy):
    if folder.startswith("@"):
        action, extensions = _special_target(folder, capabilities)
        if action is None:
            return None, set()
        if copy:
            action = action.replace("fileinto ", "fileinto :copy ", 1)
            extensions.add("copy")
        return action, extensions
    if copy:
        return f"fileinto :copy {_sieve_quote(folder)};", {"fileinto", "copy"}
    return f"fileinto {_sieve_quote(folder)};", {"fileinto"}


def rules_to_sieve(rules, capabilities, options):
    if isinstance(capabilities, str):
        capabilities = capabilities.split()
    capabilities = {
        str(capability).casefold() for capability in (capabilities or []) if str(capability).strip()
    }
    variable_archive = "variables" in capabilities
    translated = []
    skipped = []
    required = set()
    for rule in rules:
        key, name = rule.key, rule.name
        if rule.actions.stop:
            raise AssertionError("expand_stop must run before Sieve conversion")
        try:
            test, test_extensions = _render_sieve_test(rule.test)
            actions = rule.actions
            extensions = set(test_extensions)
            flag_actions = []
            if actions.mark_read:
                flag_actions.append(r"\Seen")
            if actions.star:
                flag_actions.append(r"\Flagged")
            if flag_actions:
                extensions.add("imap4flags")
            copies = []
            for folder in actions.folders:
                action, needed = _folder_action(folder, capabilities, copy=True)
                if action:
                    copies.append((folder, action))
                    extensions.update(needed)
            important_folder = bool(
                actions.important and getattr(options, "gmail_important_as_folder", False)
            )
            if actions.important:
                if important_folder:
                    action, needed = _folder_action("Important", capabilities, copy=True)
                    copies.append(("Important", action))
                    extensions.update(needed)
                else:
                    _emit(logger, "info", "Ignoring Gmail IMPORTANT action for Sieve destination.")
            trash_action = None
            if actions.trash:
                trash_action, needed = _folder_action("@trash", capabilities, copy=False)
                if trash_action:
                    extensions.update(needed)
                    if variable_archive:
                        extensions.add("variables")
            if variable_archive and copies:
                extensions.add("variables")
            archive_target = str(getattr(options, "archive_target", "@archive") or "@archive")
            archive_action = None
            if actions.archive and (variable_archive or (not copies and not trash_action)):
                archive_action, needed = _folder_action(archive_target, capabilities, copy=False)
                if archive_action is None:
                    raise RuleTranslationError(f"unsupported Sieve archive target {archive_target!r}")
                extensions.update(needed)
                if variable_archive:
                    extensions.add("variables")
                elif not (copies or flag_actions or trash_action or important_folder):
                    raise RuleTranslationError(
                        "archive-only rule skipped because the Sieve server does not advertise variables"
                    )
            if not (copies or flag_actions or trash_action or actions.archive or important_folder):
                raise RuleTranslationError("rule has no supported actions")
            missing = extensions - capabilities
            if missing:
                raise RuleTranslationError(
                    f"server is missing required Sieve extension(s): {', '.join(sorted(missing))}"
                )
            translated.append(
                {
                    "key": key,
                    "name": name,
                    "test": test,
                    "flags": flag_actions,
                    "copies": copies,
                    "trash": trash_action,
                    "archive": bool(actions.archive),
                    "archive_action": archive_action,
                    "extensions": extensions,
                }
            )
            required.update(extensions)
        except (AttributeError, TypeError, ValueError, RuleTranslationError) as exc:
            _skip(skipped, key, name, str(exc))

    if not translated:
        return "", skipped

    lines = []
    if required:
        lines.append("require [" + ", ".join(_sieve_quote(value) for value in sorted(required)) + "];")
    for item in translated:
        if not item["flags"]:
            continue
        flags = ", ".join(_sieve_quote(flag) for flag in item["flags"])
        lines.append(f"if {item['test']} {{ addflag [{flags}]; }}")
    for item in translated:
        actions = []
        for index, (folder, copy_action) in enumerate(item["copies"]):
            if item["archive"] and not variable_archive and index == 0:
                copy_action = copy_action.replace("fileinto :copy ", "fileinto ", 1)
            actions.append(copy_action)
            if variable_archive and not folder.startswith("@"):
                actions.append(f'set "email_sync_filed" {_sieve_quote(folder)};')
        if item["trash"]:
            actions.append(item["trash"])
            if variable_archive:
                actions.append('set "email_sync_trashed" "1";')
        if item["archive"]:
            if variable_archive:
                actions.append('set "email_sync_archive" "1";')
            elif not item["copies"] and not item["trash"]:
                actions.append(item["archive_action"])
        if actions:
            lines.append(f"if {item['test']} {{ {' '.join(actions)} }}")
    if variable_archive and any(item["archive"] for item in translated):
        archive_target = str(getattr(options, "archive_target", "@archive") or "@archive")
        archive_action, _needed = _folder_action(archive_target, capabilities, copy=False)
        if archive_action:
            lines.extend(
                (
                    'if string :is "${email_sync_archive}" "1" {',
                    '  if string :is "${email_sync_trashed}" "1" { stop; }',
                    '  elsif not string :is "${email_sync_filed}" "" { fileinto "${email_sync_filed}"; }',
                    f"  else {{ {archive_action} }}",
                    "}",
                )
            )
    return "\n".join(lines) + "\n", skipped


def _render_gmail_query(test, *, nested=False):
    if isinstance(test, Leaf):
        value = str(test.value)
        if any(char in value for char in '"(){}'):
            raise RuleTranslationError(f"search value {value!r} contains unsupported characters")
        if test.field in ("from", "to", "cc", "subject", "list"):
            field = "list" if test.field == "list" else test.field
            if any(char.isspace() for char in value):
                value = json.dumps(value, ensure_ascii=False)
            return f"{field}:({value})"
        if test.field == "body":
            return f'"{value}"'
        if test.field == "has_attachment":
            return "has:attachment"
        if test.field == "size_over":
            return f"larger:{int(test.value)}"
        if test.field == "size_under":
            return f"smaller:{int(test.value)}"
        raise RuleTranslationError(f"unsupported rule field {test.field!r}")
    if isinstance(test, Not):
        return "-" + _render_gmail_query(test.test, nested=isinstance(test.test, All))
    if isinstance(test, All):
        if not test.tests:
            raise RuleTranslationError("empty Gmail query group")
        if len(test.tests) == 1:
            rendered = _render_gmail_query(test.tests[0])
            return f"({rendered})" if nested else rendered
        rendered = " ".join(_render_gmail_query(child) for child in test.tests)
        return f"({rendered})" if nested else rendered
    if isinstance(test, Any):
        if not test.tests:
            raise RuleTranslationError("empty Gmail query group")
        if len(test.tests) == 1:
            return _render_gmail_query(test.tests[0])
        children = (_render_gmail_query(child, nested=isinstance(child, All)) for child in test.tests)
        return "{" + " ".join(children) + "}"
    raise RuleTranslationError("rule has no search criteria")


def rule_to_gmail_filter(rule, labels, options, create_label=None):
    if rule.actions.stop:
        raise AssertionError("expand_stop must run before Gmail filter conversion")
    if rule.test is None:
        raise RuleTranslationError("rule has no search criteria")
    query = _render_gmail_query(rule.test)
    if not query:
        raise RuleTranslationError("rule has no search criteria")
    actions = rule.actions
    add_labels = []
    remove_labels = []
    if isinstance(labels, dict):
        label_ids = labels
    else:
        label_ids = {
            str(label.get("name")): str(label.get("id"))
            for label in (labels or [])
            if isinstance(label, dict)
            and label.get("type") == "user"
            and label.get("name")
            and label.get("id")
        }
    archive = actions.archive
    archive_target = getattr(options, "archive_target", "@archive")
    user_labels = {
        folder
        for folder in actions.folders
        if folder and not folder.startswith("@") and folder not in (archive_target, "@archive")
    }
    if len(user_labels) > 1:
        raise RuleTranslationError("Gmail filters can apply only one user label")
    for folder in actions.folders:
        if folder == "@inbox":
            continue
        if folder == "@junk":
            raise RuleTranslationError("Gmail cannot reproduce rules that file into junk")
        if folder == "@trash":
            add_labels.append("TRASH")
        elif folder == "@archive" or folder == archive_target:
            archive = True
        elif folder.startswith("@"):
            raise RuleTranslationError(f"unsupported Gmail destination folder {folder!r}")
        else:
            if not folder:
                raise RuleTranslationError("Gmail destination label name is empty")
            label_id = label_ids.get(folder)
            if not label_id:
                if create_label is None:
                    raise RuleTranslationError(f"destination Gmail label {folder!r} does not exist")
                add_labels.append(("folder", folder))
            else:
                add_labels.append(str(label_id))
    if actions.mark_read:
        remove_labels.append("UNREAD")
    if actions.star:
        add_labels.append("STARRED")
    if actions.trash:
        add_labels.append("TRASH")
    if actions.important:
        add_labels.append("IMPORTANT")
    if archive:
        remove_labels.append("INBOX")
    if not add_labels and not remove_labels:
        raise RuleTranslationError("rule has no supported actions")
    resolved_labels = []
    created_labels = {}
    for label_id in add_labels:
        if isinstance(label_id, tuple):
            folder = label_id[1]
            if folder not in created_labels:
                created_id = create_label(folder)
                if not created_id:
                    raise RuleTranslationError(f"destination Gmail label {folder!r} was not created")
                created_labels[folder] = str(created_id)
                label_ids[folder] = str(created_id)
            resolved_labels.append(created_labels[folder])
        else:
            resolved_labels.append(label_id)
    add_labels = resolved_labels
    add_labels = list(dict.fromkeys(add_labels))
    remove_labels = list(dict.fromkeys(remove_labels))
    if add_labels:
        action = {"addLabelIds": add_labels}
    else:
        action = {}
    if remove_labels:
        action["removeLabelIds"] = remove_labels
    return {"query": query}, action


def rules_to_gmail_filters(rules, labels, options, create_label=None):
    translated = []
    skipped = []
    label_cache = (
        dict(labels)
        if isinstance(labels, dict)
        else {
            str(label.get("name")): str(label.get("id"))
            for label in (labels or [])
            if isinstance(label, dict)
            and label.get("type") == "user"
            and label.get("name")
            and label.get("id")
        }
    )
    for rule in rules:
        try:
            criteria, action = rule_to_gmail_filter(rule, label_cache, options, create_label)
            translated.append((rule, criteria, action))
        except RuleTranslationError as exc:
            _skip(skipped, rule.key, rule.name, str(exc))
    return translated, skipped
