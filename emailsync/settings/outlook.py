"""Microsoft Outlook settings client and rule translations."""

from copy import deepcopy
from urllib.parse import quote

from emailsync.connectors.graph import GraphClient, GraphForbiddenError, GraphNotFoundError
from emailsync.errors import AuthError, PermanentError, TransientError
from emailsync.settings.rules import (
    Actions,
    All,
    Any,
    Leaf,
    Not,
    Rule,
    RuleTranslationError,
    _combine,
    _emit,
    _skip,
)

_MAX_OUTLOOK_SIZE_KB = 2147483647
_OUTLOOK_PREDICATE_FIELDS = {
    "senderContains": ("from", False),
    "fromAddresses": ("from", True),
    "recipientContains": ("to", False),
    "sentToAddresses": ("to", True),
    "subjectContains": ("subject", False),
    "bodyContains": ("body", False),
}
_OUTLOOK_UNSUPPORTED_ACTIONS = {
    "assignCategories",
    "forwardAsAttachmentTo",
    "forwardTo",
    "markImportance",
    "permanentDelete",
    "redirectTo",
}


def outlook_rule_to_paths(rule, ids_to_paths):
    canonical = deepcopy(rule)
    actions = canonical.get("actions") or {}
    for field in ("moveToFolder", "copyToFolder"):
        folder_id = actions.get(field)
        if not folder_id:
            continue
        path = ids_to_paths.get(str(folder_id))
        if not path:
            raise RuleTranslationError(f"unknown Outlook folder ID {folder_id!r}")
        actions[field] = path
    canonical["actions"] = actions
    return canonical


def outlook_rule_to_ids(rule, paths_to_ids):
    result = deepcopy(rule)
    actions = result.get("actions") or {}
    for field in ("moveToFolder", "copyToFolder"):
        path = actions.get(field)
        if not path:
            continue
        folder_id = paths_to_ids.get(str(path).casefold())
        if not folder_id:
            raise RuleTranslationError(f"unknown Outlook folder path {path!r}")
        actions[field] = folder_id
    result["actions"] = actions
    return result


def _outlook_values(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _outlook_populated_properties(value):
    if not isinstance(value, dict):
        return {}
    return {
        name: item
        for name, item in value.items()
        if not str(name).startswith("@odata.")
        and item is not None
        and item is not False
        and not (isinstance(item, (str, list, dict)) and not item)
    }


def _outlook_address(value):
    if isinstance(value, dict):
        address = value.get("emailAddress", value)
        if isinstance(address, dict):
            address = address.get("address")
    else:
        address = value
    if not isinstance(address, str) or not address:
        raise RuleTranslationError("Outlook address predicate has no email address")
    return address


def _outlook_predicate_terms(name, value):
    if name in _OUTLOOK_PREDICATE_FIELDS:
        field, exact = _OUTLOOK_PREDICATE_FIELDS[name]
        values = _outlook_values(value)
        if exact:
            values = [_outlook_address(item) for item in values]
        else:
            values = [str(item) for item in values if item is not None and str(item)]
        return [Leaf(field, item, exact) for item in values]
    if name == "bodyOrSubjectContains":
        terms = []
        for item in _outlook_values(value):
            if item is None or not str(item):
                continue
            text = str(item)
            terms.extend((Leaf("subject", text), Leaf("body", text)))
        return terms
    if name == "hasAttachments":
        if value is not True:
            raise RuleTranslationError("hasAttachments=false is not supported")
        return [Leaf("has_attachment", True)]
    if name == "withinSizeRange":
        if not isinstance(value, dict):
            raise RuleTranslationError("withinSizeRange is not an object")
        try:
            minimum_value = float(value.get("minimumSize", 0))
            maximum_value = float(value.get("maximumSize", _MAX_OUTLOOK_SIZE_KB))
            if not minimum_value.is_integer() or not maximum_value.is_integer():
                raise RuleTranslationError("withinSizeRange has a fractional kilobyte bound")
            minimum = int(value.get("minimumSize", 0))
            maximum = int(value.get("maximumSize", _MAX_OUTLOOK_SIZE_KB))
        except RuleTranslationError:
            raise
        except (TypeError, ValueError) as exc:
            raise RuleTranslationError("withinSizeRange contains an invalid size") from exc
        if minimum < 0 or maximum < 0 or minimum > maximum:
            raise RuleTranslationError("withinSizeRange contains an invalid size range")
        terms = []
        if minimum > 0:
            terms.append(Leaf("size_over", minimum * 1024))
        if maximum < _MAX_OUTLOOK_SIZE_KB:
            terms.append(Leaf("size_under", maximum * 1024))
        return terms
    raise RuleTranslationError(f"unsupported Outlook predicate {name!r}")


def _outlook_test(conditions, exceptions):
    if conditions is None:
        conditions = {}
    if not isinstance(conditions, dict):
        raise RuleTranslationError("Outlook conditions are not an object")
    tests = []
    for name, value in _outlook_populated_properties(conditions).items():
        terms = _outlook_predicate_terms(name, value)
        if terms:
            group = All if name == "withinSizeRange" else Any
            tests.append(_combine(group, terms))
    condition = _combine(All, tests)

    if exceptions is None:
        exceptions = {}
    if not isinstance(exceptions, dict):
        raise RuleTranslationError("Outlook exceptions are not an object")
    exceptions = _outlook_populated_properties(exceptions)
    if not exceptions:
        return condition
    if len(exceptions) != 1:
        raise RuleTranslationError("Outlook rules support only one exception predicate")
    exception_name, exception_value = next(iter(exceptions.items()))
    exception_terms = _outlook_predicate_terms(exception_name, exception_value)
    if not exception_terms:
        raise RuleTranslationError("Outlook exception has no supported predicate")
    exception_group = All if exception_name == "withinSizeRange" else Any
    excluded = Not(_combine(exception_group, exception_terms))
    return _combine(All, [condition, excluded])


def _outlook_actions(actions):
    if actions is None:
        actions = {}
    if not isinstance(actions, dict):
        raise RuleTranslationError("Outlook actions are not an object")
    for name in _OUTLOOK_UNSUPPORTED_ACTIONS:
        if actions.get(name):
            raise RuleTranslationError(f"unsupported Outlook action {name!r}")
    known = {
        "moveToFolder",
        "copyToFolder",
        "delete",
        "markAsRead",
        "stopProcessingRules",
        *_OUTLOOK_UNSUPPORTED_ACTIONS,
    }
    for name, value in actions.items():
        if name not in known and value not in (None, [], {}, "", False):
            raise RuleTranslationError(f"unsupported Outlook action {name!r}")

    folders = []
    archive = False
    trash = bool(actions.get("delete"))
    mark_read = bool(actions.get("markAsRead"))
    stop = bool(actions.get("stopProcessingRules"))
    move_to = actions.get("moveToFolder")
    if move_to:
        move_to = str(move_to)
        if move_to == "@archive":
            archive = True
        elif move_to == "@trash":
            trash = True
        elif move_to.startswith("@"):
            raise RuleTranslationError(f"unsupported Outlook move target {move_to!r}")
        else:
            folders.append(move_to)
            archive = True
    copy_to = actions.get("copyToFolder")
    if copy_to:
        copy_to = str(copy_to)
        if copy_to.startswith("@"):
            raise RuleTranslationError(f"unsupported Outlook copy target {copy_to!r}")
        folders.append(copy_to)
    return Actions(
        folders=tuple(folders),
        archive=archive,
        mark_read=mark_read,
        trash=trash,
        stop=stop,
    )


def outlook_rules_to_rules(rules, log=None, *, ids_to_paths=None, provider_label="Outlook"):
    indexed = list(enumerate(rules or []))

    def sequence_key(item):
        index, rule = item
        try:
            return 0, int(rule.get("sequence")), index
        except (TypeError, ValueError):
            return 1, index, index

    ordered = sorted(indexed, key=sequence_key)
    translated = []
    skipped = []
    for order, (_source_index, source_rule) in enumerate(ordered):
        rule = source_rule if isinstance(source_rule, dict) else {}
        rule_id = str(rule.get("id") or f"unknown-{order + 1}")
        key = f"outlook-rule:{rule_id}"
        name = str(rule.get("displayName") or f"{provider_label} rule {rule_id}")
        if rule.get("isReadOnly"):
            reason = "rule is read-only"
        elif rule.get("hasError"):
            reason = "rule has an error"
        elif not rule.get("isEnabled", True):
            reason = "rule is disabled"
        else:
            reason = None
        if reason:
            _emit(log, "info", f"Skipping {provider_label} rule {name!r}: {reason}.")
            _skip(
                skipped,
                key,
                name,
                reason,
                test_known=False,
                test_error=reason,
                stop=False,
                order=order,
                logged=True,
            )
            continue

        actions = rule.get("actions") or {}
        stop = bool(actions.get("stopProcessingRules")) if isinstance(actions, dict) else False
        try:
            test = _outlook_test(rule.get("conditions"), rule.get("exceptions"))
        except RuleTranslationError as exc:
            _emit(log, "info", f"Skipping {provider_label} rule {name!r}: {exc}.")
            _skip(
                skipped,
                key,
                name,
                str(exc),
                test_known=False,
                test_error=str(exc),
                stop=stop,
                order=order,
                logged=True,
            )
            continue
        canonical = rule
        if ids_to_paths is not None:
            try:
                canonical = outlook_rule_to_paths(rule, ids_to_paths)
            except RuleTranslationError as exc:
                _emit(log, "info", f"Skipping {provider_label} rule {name!r}: {exc}.")
                _skip(
                    skipped,
                    key,
                    name,
                    str(exc),
                    test=test,
                    test_known=True,
                    stop=stop,
                    order=order,
                    logged=True,
                )
                continue
        try:
            translated_actions = _outlook_actions(canonical.get("actions"))
        except RuleTranslationError as exc:
            _emit(log, "info", f"Skipping {provider_label} rule {name!r}: {exc}.")
            _skip(
                skipped,
                key,
                name,
                str(exc),
                test=test,
                test_known=True,
                stop=stop,
                order=order,
                logged=True,
            )
            continue
        translated.append(Rule(key, name, test, translated_actions, order))
    return translated, skipped


def _outlook_test_group(test):
    if isinstance(test, Leaf):
        leaves = [test]
    elif isinstance(test, Any):
        leaves = list(test.tests)
    else:
        raise RuleTranslationError("Outlook rules cannot represent this test expression")
    if not leaves or any(not isinstance(leaf, Leaf) for leaf in leaves):
        raise RuleTranslationError("Outlook rules cannot represent this test expression")

    if (
        len(leaves) == 2
        and {leaf.field for leaf in leaves} == {"subject", "body"}
        and leaves[0].value == leaves[1].value
        and not leaves[0].exact
        and not leaves[1].exact
    ):
        return {"bodyOrSubjectContains": [str(leaves[0].value)]}

    field = leaves[0].field
    exact = leaves[0].exact
    if any(leaf.field != field or leaf.exact != exact for leaf in leaves):
        raise RuleTranslationError("Outlook rules require OR predicates to use the same field")
    values = list(dict.fromkeys(leaf.value for leaf in leaves))
    if field in ("from", "to"):
        if exact:
            property_name = "fromAddresses" if field == "from" else "sentToAddresses"
            value_list = [{"emailAddress": {"address": str(value)}} for value in values]
        else:
            property_name = "senderContains" if field == "from" else "recipientContains"
            value_list = [str(value) for value in values]
        return {property_name: value_list}
    if exact:
        raise RuleTranslationError(f"Outlook rules cannot exactly match {field!r}")
    if field in ("subject", "body"):
        property_name = "subjectContains" if field == "subject" else "bodyContains"
        return {property_name: [str(value) for value in values]}
    if field == "has_attachment":
        if any(value is not True for value in values):
            raise RuleTranslationError("Outlook rules cannot match this attachment value")
        return {"hasAttachments": True}
    if field in ("size_over", "size_under"):
        if len(values) != 1:
            raise RuleTranslationError("Outlook size predicates cannot be OR'd")
        size = int(values[0])
        if size % 1024:
            raise RuleTranslationError("Outlook size bounds must be exact multiples of 1024")
        if field == "size_over":
            return {"withinSizeRange": {"minimumSize": size // 1024}}
        return {"withinSizeRange": {"maximumSize": size // 1024}}
    raise RuleTranslationError(f"Outlook rules cannot match {field!r}")


def _outlook_rule_tests(test):
    if test is None:
        return {}, {}

    def flatten(test_group):
        if isinstance(test_group, All):
            return [child for group in test_group.tests for child in flatten(group)]
        return [test_group]

    groups = flatten(test)
    conditions = {}
    exceptions = {}
    min_size = None
    max_size = None
    for group in groups:
        if isinstance(group, Not):
            if exceptions:
                raise RuleTranslationError("Outlook rules support only one exception")
            exceptions = _outlook_test_group(group.test)
            if "withinSizeRange" in exceptions:
                size = exceptions["withinSizeRange"]
                exceptions["withinSizeRange"] = {
                    "minimumSize": size.get("minimumSize", 0),
                    "maximumSize": size.get("maximumSize", _MAX_OUTLOOK_SIZE_KB),
                }
            continue
        predicate = _outlook_test_group(group)
        size = predicate.pop("withinSizeRange", None)
        if size is not None:
            if "minimumSize" in size:
                if min_size is not None:
                    raise RuleTranslationError("Outlook rules cannot combine multiple minimum-size tests")
                min_size = size["minimumSize"]
            if "maximumSize" in size:
                if max_size is not None:
                    raise RuleTranslationError("Outlook rules cannot combine multiple maximum-size tests")
                max_size = size["maximumSize"]
            continue
        key = next(iter(predicate))
        if key in conditions:
            raise RuleTranslationError(f"Outlook rules cannot combine multiple {key} predicates")
        conditions.update(predicate)
    if min_size is not None or max_size is not None:
        conditions["withinSizeRange"] = {
            "minimumSize": 0 if min_size is None else min_size,
            "maximumSize": _MAX_OUTLOOK_SIZE_KB if max_size is None else max_size,
        }
    return conditions, exceptions


def _outlook_rule_actions(actions):
    if actions.star or actions.important:
        raise RuleTranslationError("Outlook rules cannot flag messages")
    output = {}
    folders = tuple(actions.folders)
    if actions.archive:
        if len(folders) > 2:
            raise RuleTranslationError("Outlook rules can move to one folder and copy to one folder")
        if folders:
            output["moveToFolder"] = folders[0]
            if len(folders) == 2:
                output["copyToFolder"] = folders[1]
        else:
            output["moveToFolder"] = "@archive"
    elif folders:
        if len(folders) > 1:
            raise RuleTranslationError("Outlook rules can copy to only one folder")
        if folders[0].startswith("@"):
            raise RuleTranslationError("Outlook copy target must be a user folder")
        output["copyToFolder"] = folders[0]
    if actions.trash:
        output["delete"] = True
    if actions.mark_read:
        output["markAsRead"] = True
    if actions.stop:
        output["stopProcessingRules"] = True
    return output


def rule_to_outlook_rule(rule):
    conditions, exceptions = _outlook_rule_tests(rule.test)
    actions = _outlook_rule_actions(rule.actions)
    return {
        "displayName": str(rule.name)[:256],
        "isEnabled": True,
        "conditions": conditions,
        "exceptions": exceptions,
        "actions": actions,
    }


class GraphSettingsClient:
    def __init__(self, endpoint, transport=None):
        self.endpoint = endpoint
        self.transport = transport
        self.user_path = f"/users/{quote(endpoint.act_as, safe='@')}" if endpoint.act_as else "/me"
        self.graph = GraphClient(endpoint, transport=transport)
        self._folder_maps = None

    def close(self):
        if self.graph is not None:
            self.graph.close()
            self.graph = None

    def reconnect(self):
        self.close()
        self.graph = GraphClient(self.endpoint, transport=self.transport)
        self._folder_maps = None
        return self.connect()

    def _call(self, operation):
        try:
            return operation()
        except GraphForbiddenError as exc:
            if self.endpoint.microsoft_app_only:
                raise AuthError(
                    "Add the MailboxSettings.ReadWrite and Mail.ReadWrite application permissions "
                    "and grant admin consent."
                ) from exc
            raise AuthError(
                "Sign in again on the account page to grant mailbox settings access "
                "(MailboxSettings.ReadWrite and Mail.ReadWrite)."
            ) from exc

    def connect(self):
        self._call(
            lambda: self.graph.get(
                f"{self.user_path}/mailboxSettings/automaticRepliesSetting",
                params={"$select": "status"},
            )
        )
        return self

    def rules(self):
        return self._call(
            lambda: list(
                self.graph.iter_values(
                    f"{self.user_path}/mailFolders/inbox/messageRules",
                    {"$top": 100},
                )
            )
        )

    def create_rule(self, body):
        return self._call(lambda: self.graph.post(f"{self.user_path}/mailFolders/inbox/messageRules", body))

    def update_rule(self, rule_id, body):
        return self._call(
            lambda: self.graph.patch(
                f"{self.user_path}/mailFolders/inbox/messageRules/{quote(str(rule_id), safe='')}",
                body,
            )
        )

    def delete_rule(self, rule_id):
        self._call(
            lambda: self.graph.delete(
                f"{self.user_path}/mailFolders/inbox/messageRules/{quote(str(rule_id), safe='')}"
            )
        )
        return True

    def automatic_replies(self):
        payload = self._call(
            lambda: self.graph.get(f"{self.user_path}/mailboxSettings/automaticRepliesSetting")
        )
        setting = payload.get("automaticRepliesSetting")
        return setting if isinstance(setting, dict) else payload

    def set_automatic_replies(self, setting):
        payload = self._call(
            lambda: self.graph.patch(
                f"{self.user_path}/mailboxSettings",
                {"automaticRepliesSetting": setting},
            )
        )
        updated = payload.get("automaticRepliesSetting")
        if not isinstance(updated, dict):
            raise TransientError("Microsoft Graph PATCH response did not include automatic replies.")
        return updated

    def _folder_values(self, folder_id=None):
        path = f"{self.user_path}/mailFolders"
        if folder_id is not None:
            path += f"/{quote(str(folder_id), safe='')}/childFolders"
        return self._call(lambda: list(self.graph.iter_values(path, {"$top": 100})))

    def folders(self):
        if self._folder_maps is not None:
            return self._folder_maps
        ids_to_paths = {}
        paths_to_ids = {}
        well_known = {}
        for name, path in (
            ("inbox", "@inbox"),
            ("archive", "@archive"),
            ("deleteditems", "@trash"),
            ("junkemail", "@junk"),
        ):
            try:
                folder = self._call(lambda name=name: self.graph.get(f"{self.user_path}/mailFolders/{name}"))
            except GraphNotFoundError:
                continue
            folder_id = folder.get("id")
            if folder_id:
                folder_id = str(folder_id)
                well_known[folder_id] = path
                ids_to_paths[folder_id] = path
                paths_to_ids[path.casefold()] = folder_id

        def walk(entries, parent_path=None):
            for folder in entries:
                folder_id = folder.get("id")
                display_name = str(folder.get("displayName") or "").strip()
                if not folder_id or not display_name:
                    continue
                folder_id = str(folder_id)
                path = f"{parent_path}/{display_name}" if parent_path else display_name
                if folder_id not in well_known:
                    ids_to_paths[folder_id] = path
                paths_to_ids[path.casefold()] = folder_id
                if folder_id in well_known and well_known[folder_id] == "@inbox":
                    child_path = "INBOX"
                else:
                    child_path = path
                walk(self._folder_values(folder_id), child_path)

        walk(self._folder_values())
        self._folder_maps = ids_to_paths, paths_to_ids
        return self._folder_maps

    def ensure_folder(self, path):
        path = str(path or "").strip().strip("/")
        if not path:
            raise PermanentError("Outlook destination folder path is empty.")
        ids_to_paths, paths_to_ids = self.folders()
        path_key = path.casefold()
        if path_key.startswith("@"):
            folder_id = paths_to_ids.get(path_key)
            if folder_id:
                return folder_id
            raise PermanentError(f"Outlook special folder {path!r} is unavailable.")
        if path_key in paths_to_ids:
            return paths_to_ids[path_key]

        parts = [part.strip() for part in path.split("/") if part.strip()]
        if not parts:
            raise PermanentError("Outlook destination folder path is empty.")
        parent_id = None
        prefix = []
        if parts[0].casefold() == "inbox":
            parent_id = paths_to_ids.get("@inbox")
            if not parent_id:
                raise PermanentError("Outlook Inbox is unavailable.")
            prefix.append("INBOX")
            parts = parts[1:]
            if not parts:
                return parent_id
        for part in parts:
            prefix.append(part)
            current_path = "/".join(prefix)
            existing_id = paths_to_ids.get(current_path.casefold())
            if existing_id:
                parent_id = existing_id
                continue
            collection = (
                f"{self.user_path}/mailFolders"
                if parent_id is None
                else f"{self.user_path}/mailFolders/{quote(str(parent_id), safe='')}/childFolders"
            )
            created = self._call(
                lambda collection=collection, part=part: self.graph.post(
                    collection,
                    {"displayName": part},
                )
            )
            folder_id = created.get("id")
            if not folder_id:
                raise PermanentError("Microsoft Graph create folder response did not include an ID.")
            parent_id = str(folder_id)
            ids_to_paths[parent_id] = current_path
            paths_to_ids[current_path.casefold()] = parent_id
        return parent_id
