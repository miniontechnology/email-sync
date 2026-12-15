import pytest

from emailsync.settings.model import SieveScript
from emailsync.settings.outlook import (
    outlook_rule_to_ids,
    outlook_rule_to_paths,
    outlook_rules_to_rules,
    rule_to_outlook_rule,
)
from emailsync.settings.rules import (
    Actions,
    All,
    Any,
    Leaf,
    Not,
    Rule,
    RuleTranslationError,
    expand_stop,
    sieve_scripts_to_rules,
)


@pytest.mark.parametrize(
    ("predicate", "value", "expected"),
    [
        ("senderContains", ["Alice", "Bob"], Any((Leaf("from", "Alice"), Leaf("from", "Bob")))),
        (
            "fromAddresses",
            [{"emailAddress": {"address": "alice@example.test"}}],
            Leaf("from", "alice@example.test", exact=True),
        ),
        ("recipientContains", ["Team"], Leaf("to", "Team")),
        (
            "sentToAddresses",
            [{"emailAddress": {"address": "team@example.test"}}],
            Leaf("to", "team@example.test", exact=True),
        ),
        ("subjectContains", ["invoice"], Leaf("subject", "invoice")),
        ("bodyContains", ["receipt"], Leaf("body", "receipt")),
        (
            "bodyOrSubjectContains",
            ["quarterly"],
            Any((Leaf("subject", "quarterly"), Leaf("body", "quarterly"))),
        ),
        ("hasAttachments", True, Leaf("has_attachment", True)),
        (
            "withinSizeRange",
            {"minimumSize": 2, "maximumSize": 9},
            All((Leaf("size_over", 2048), Leaf("size_under", 9 * 1024))),
        ),
        ("withinSizeRange", {"minimumSize": 2}, Leaf("size_over", 2048)),
        ("withinSizeRange", {"maximumSize": 9}, Leaf("size_under", 9 * 1024)),
    ],
)
def test_outlook_predicates_translate_to_neutral_tests(predicate, value, expected):
    rules, skipped = outlook_rules_to_rules(
        [
            {
                "id": "rule-1",
                "sequence": 1,
                "isEnabled": True,
                "conditions": {predicate: value},
                "actions": {"markAsRead": True},
            }
        ]
    )

    assert skipped == []
    assert rules[0].test == expected
    assert rules[0].actions == Actions(mark_read=True)
    assert rules[0].key == "outlook-rule:rule-1"


def test_outlook_predicate_lists_or_and_distinct_predicates_and_exceptions_and():
    rules, skipped = outlook_rules_to_rules(
        [
            {
                "id": "multi",
                "sequence": 4,
                "isEnabled": True,
                "conditions": {
                    "senderContains": ["one", "two"],
                    "subjectContains": ["report"],
                    "hasAttachments": True,
                },
                "exceptions": {"bodyContains": ["draft", "template"]},
            }
        ]
    )

    assert skipped == []
    assert rules[0].test == All(
        (
            Any((Leaf("from", "one"), Leaf("from", "two"))),
            Leaf("subject", "report"),
            Leaf("has_attachment", True),
            Not(Any((Leaf("body", "draft"), Leaf("body", "template")))),
        )
    )


def test_outlook_predicates_ignore_empty_graph_properties():
    rules, skipped = outlook_rules_to_rules(
        [
            {
                "id": "empty-properties",
                "sequence": 1,
                "isEnabled": True,
                "conditions": {
                    "subjectContains": ["invoice"],
                    "isAutomaticReply": False,
                    "hasAttachments": False,
                    "categories": [],
                    "bodyContains": "",
                    "notSentToMe": None,
                    "importance": {},
                    "@odata.type": "#microsoft.graph.messageRulePredicates",
                },
                "exceptions": {
                    "fromAddresses": [{"emailAddress": {"address": "vip@example.test"}}],
                    "categories": [],
                    "isAutomaticReply": False,
                    "@odata.type": "#microsoft.graph.messageRulePredicates",
                },
                "actions": {"markAsRead": True},
            }
        ]
    )

    assert skipped == []
    assert rules[0].test == All(
        (
            Leaf("subject", "invoice"),
            Not(Leaf("from", "vip@example.test", exact=True)),
        )
    )


@pytest.mark.parametrize(
    ("predicate", "value"),
    [
        ("categories", ["Important"]),
        ("headerContains", ["X-Test"]),
        ("importance", "high"),
        ("isAutomaticForward", True),
        ("isAutomaticReply", True),
        ("isEncrypted", True),
        ("isMeetingRequest", True),
        ("isMeetingResponse", True),
        ("isNonDeliveryReport", True),
        ("isReadReceipt", True),
        ("isSigned", True),
        ("messageActionFlag", "any"),
        ("notSentToMe", True),
        ("sensitivity", "personal"),
        ("sentCcMe", True),
        ("sentOnlyToMe", True),
        ("sentToMe", True),
        ("sentToOrCcMe", True),
    ],
)
def test_unsupported_outlook_predicates_skip_the_whole_rule(predicate, value):
    rules, skipped = outlook_rules_to_rules(
        [
            {
                "id": "unsupported",
                "sequence": 1,
                "isEnabled": True,
                "conditions": {predicate: value},
                "actions": {"markAsRead": True},
            }
        ]
    )

    assert rules == []
    assert skipped[0][0] == "outlook-rule:unsupported"
    assert f"unsupported Outlook predicate '{predicate}'" in skipped[0][2]


def test_outlook_rules_without_conditions_match_all_and_unknown_predicates_are_unsupported():
    rules, skipped = outlook_rules_to_rules(
        [
            {"id": "match-all", "sequence": 1, "isEnabled": True, "actions": {}},
            {
                "id": "empty-unknown",
                "sequence": 2,
                "isEnabled": True,
                "conditions": {"categories": ["finance"]},
                "actions": {},
            },
        ]
    )

    assert len(rules) == 1
    assert rules[0].test is None
    assert skipped[0][0] == "outlook-rule:empty-unknown"


@pytest.mark.parametrize(
    "action",
    (
        "assignCategories",
        "forwardAsAttachmentTo",
        "forwardTo",
        "markImportance",
        "permanentDelete",
        "redirectTo",
    ),
)
def test_unsupported_outlook_actions_skip_the_whole_rule(action):
    rules, skipped = outlook_rules_to_rules(
        [
            {
                "id": "unsupported-action",
                "sequence": 1,
                "isEnabled": True,
                "actions": {action: True},
            }
        ]
    )

    assert rules == []
    assert skipped[0][0] == "outlook-rule:unsupported-action"
    assert f"unsupported Outlook action '{action}'" in skipped[0][2]


def test_outlook_exceptions_require_one_supported_predicate():
    rules, skipped = outlook_rules_to_rules(
        [
            {
                "id": "multiple-exceptions",
                "sequence": 1,
                "isEnabled": True,
                "exceptions": {
                    "subjectContains": ["draft"],
                    "bodyContains": ["internal"],
                },
                "actions": {},
            }
        ]
    )

    assert rules == []
    assert skipped[0][2] == "Outlook rules support only one exception predicate"


def test_outlook_exceptions_skip_unsupported_predicates():
    rules, skipped = outlook_rules_to_rules(
        [
            {
                "id": "unsupported-exception",
                "sequence": 1,
                "isEnabled": True,
                "exceptions": {"categories": ["Important"]},
                "actions": {},
            }
        ]
    )

    assert rules == []
    assert skipped[0][2] == "unsupported Outlook predicate 'categories'"


def test_outlook_rules_treat_has_attachments_false_as_absent():
    rules, skipped = outlook_rules_to_rules(
        [
            {
                "id": "no-attachment",
                "sequence": 1,
                "isEnabled": True,
                "conditions": {"hasAttachments": False},
                "actions": {},
            }
        ]
    )

    assert len(rules) == 1
    assert rules[0].test is None
    assert skipped == []


@pytest.mark.parametrize("target", ("@inbox", "@junk"))
def test_outlook_rules_reject_unsupported_special_folder_targets(target):
    rules, skipped = outlook_rules_to_rules(
        [
            {
                "id": "special-folder",
                "sequence": 1,
                "isEnabled": True,
                "actions": {"moveToFolder": target},
            }
        ]
    )

    assert rules == []
    assert skipped[0][2] == f"unsupported Outlook move target '{target}'"


def test_outlook_rules_map_archive_trash_copy_read_and_stop_actions():
    rules, skipped = outlook_rules_to_rules(
        [
            {
                "id": "archive",
                "sequence": 1,
                "isEnabled": True,
                "actions": {"moveToFolder": "@archive"},
            },
            {
                "id": "trash",
                "sequence": 2,
                "isEnabled": True,
                "actions": {"moveToFolder": "@trash"},
            },
            {
                "id": "combined",
                "sequence": 3,
                "isEnabled": True,
                "actions": {
                    "copyToFolder": "Projects",
                    "delete": True,
                    "markAsRead": True,
                    "stopProcessingRules": True,
                },
            },
        ]
    )

    assert skipped == []
    assert rules[0].actions == Actions(archive=True)
    assert rules[1].actions == Actions(trash=True)
    assert rules[2].actions == Actions(
        folders=("Projects",),
        mark_read=True,
        trash=True,
        stop=True,
    )


def test_outlook_rules_reject_special_folder_copy_targets():
    rules, skipped = outlook_rules_to_rules(
        [
            {
                "id": "copy-special",
                "sequence": 1,
                "isEnabled": True,
                "actions": {"copyToFolder": "@archive"},
            }
        ]
    )

    assert rules == []
    assert skipped[0][2] == "unsupported Outlook copy target '@archive'"


def test_outlook_rules_sort_and_skip_disabled_read_only_and_error_rules_with_names():
    logged = []
    rules, skipped = outlook_rules_to_rules(
        [
            {"id": "late", "sequence": 20, "displayName": "Later", "isEnabled": True, "actions": {}},
            {
                "id": "disabled",
                "sequence": 2,
                "displayName": "Disabled",
                "isEnabled": False,
                "actions": {},
            },
            {
                "id": "readonly",
                "sequence": 3,
                "displayName": "Read only",
                "isEnabled": True,
                "isReadOnly": True,
                "actions": {},
            },
            {
                "id": "error",
                "sequence": 4,
                "displayName": "Broken",
                "isEnabled": True,
                "hasError": True,
                "actions": {},
            },
            {"id": "early", "sequence": 1, "displayName": "Earlier", "isEnabled": True, "actions": {}},
        ],
        lambda level, message: logged.append((level, message)),
    )

    assert [rule.key for rule in rules] == ["outlook-rule:early", "outlook-rule:late"]
    assert [rule.order for rule in rules] == [0, 4]
    assert [item[0] for item in skipped] == [
        "outlook-rule:disabled",
        "outlook-rule:readonly",
        "outlook-rule:error",
    ]
    assert len(logged) == 3
    assert all(level == "info" for level, _message in logged)
    assert all(
        any(name in message for name in ("Disabled", "Read only", "Broken")) for _level, message in logged
    )


def test_outlook_rules_keep_test_metadata_for_unsupported_actions_and_failed_tests():
    rules, skipped = outlook_rules_to_rules(
        [
            {
                "id": "unsupported-action",
                "sequence": 1,
                "displayName": "Forward and stop",
                "isEnabled": True,
                "conditions": {"senderContains": ["alice"]},
                "actions": {
                    "forwardTo": [{"emailAddress": {"address": "target"}}],
                    "stopProcessingRules": True,
                },
            },
            {
                "id": "unsupported-test",
                "sequence": 2,
                "isEnabled": True,
                "conditions": {"categories": ["Important"]},
                "actions": {"stopProcessingRules": True},
            },
        ]
    )

    assert rules == []
    assert skipped[0] == (
        "outlook-rule:unsupported-action",
        "Forward and stop",
        "unsupported Outlook action 'forwardTo'",
    )
    assert skipped[0].stop is True
    assert skipped[0].test_known is True
    assert skipped[0].test == Leaf("from", "alice")
    assert skipped[1].stop is True
    assert skipped[1].test_known is False
    assert skipped[1].test_error == "unsupported Outlook predicate 'categories'"


def test_outlook_rule_folder_id_path_mapping_and_unknown_folder_rejection():
    source = {
        "id": "rule",
        "actions": {"moveToFolder": "folder-id", "copyToFolder": "another-id"},
    }

    canonical = outlook_rule_to_paths(source, {"folder-id": "INBOX/Work", "another-id": "Projects"})
    assert canonical["actions"] == {"moveToFolder": "INBOX/Work", "copyToFolder": "Projects"}
    assert outlook_rule_to_ids(canonical, {"inbox/work": "folder-id", "projects": "another-id"}) == source
    with pytest.raises(RuleTranslationError, match="unknown Outlook folder ID"):
        outlook_rule_to_paths(source, {"folder-id": "INBOX/Work"})
    with pytest.raises(RuleTranslationError, match="unknown Outlook folder path"):
        outlook_rule_to_ids(canonical, {"inbox/work": "folder-id"})


@pytest.mark.parametrize(
    ("test", "conditions", "exceptions"),
    [
        (Leaf("from", "alice"), {"senderContains": ["alice"]}, {}),
        (
            Any((Leaf("from", "one"), Leaf("from", "two"))),
            {"senderContains": ["one", "two"]},
            {},
        ),
        (
            Leaf("from", "alice@example.test", exact=True),
            {"fromAddresses": [{"emailAddress": {"address": "alice@example.test"}}]},
            {},
        ),
        (
            Leaf("to", "team@example.test", exact=True),
            {"sentToAddresses": [{"emailAddress": {"address": "team@example.test"}}]},
            {},
        ),
        (
            Any((Leaf("subject", "term"), Leaf("body", "term"))),
            {"bodyOrSubjectContains": ["term"]},
            {},
        ),
        (
            All((Leaf("subject", "invoice"), Leaf("has_attachment", True))),
            {"subjectContains": ["invoice"], "hasAttachments": True},
            {},
        ),
        (
            All((Leaf("size_over", 2048), Leaf("size_under", 9 * 1024))),
            {"withinSizeRange": {"minimumSize": 2, "maximumSize": 9}},
            {},
        ),
        (
            Not(Any((Leaf("subject", "one"), Leaf("subject", "two")))),
            {},
            {"subjectContains": ["one", "two"]},
        ),
    ],
)
def test_neutral_tests_translate_to_outlook_predicates(test, conditions, exceptions):
    result = rule_to_outlook_rule(Rule("key", "Rule name", test, Actions()))

    assert result["conditions"] == conditions
    assert result["exceptions"] == exceptions
    assert result["displayName"] == "Rule name"
    assert result["isEnabled"] is True


def test_neutral_outlook_translation_maps_actions_and_truncates_name():
    result = rule_to_outlook_rule(
        Rule(
            "key",
            "x" * 300,
            Leaf("from", "alice"),
            Actions(
                folders=("INBOX/Work", "Projects"),
                archive=True,
                mark_read=True,
                trash=True,
                stop=True,
            ),
        )
    )

    assert len(result["displayName"]) == 256
    assert result["actions"] == {
        "moveToFolder": "INBOX/Work",
        "copyToFolder": "Projects",
        "delete": True,
        "markAsRead": True,
        "stopProcessingRules": True,
    }
    assert rule_to_outlook_rule(Rule("key", "Archive", None, Actions(archive=True)))["actions"] == {
        "moveToFolder": "@archive"
    }
    assert rule_to_outlook_rule(Rule("key", "Copy", None, Actions(folders=("Projects",))))["actions"] == {
        "copyToFolder": "Projects"
    }
    assert rule_to_outlook_rule(Rule("key", "Attachment", Leaf("has_attachment", True), Actions()))[
        "conditions"
    ] == {"hasAttachments": True}
    assert rule_to_outlook_rule(Rule("key", "Minimum", Leaf("size_over", 2 * 1024), Actions()))[
        "conditions"
    ] == {"withinSizeRange": {"minimumSize": 2, "maximumSize": 2147483647}}
    assert rule_to_outlook_rule(Rule("key", "Maximum", Leaf("size_under", 9 * 1024), Actions()))[
        "conditions"
    ] == {"withinSizeRange": {"minimumSize": 0, "maximumSize": 9}}


@pytest.mark.parametrize(
    ("test", "actions", "reason"),
    [
        (Leaf("cc", "copy"), Actions(), "cc"),
        (Leaf("list", "list-id"), Actions(), "list"),
        (Any((Leaf("from", "a"), Leaf("subject", "b"))), Actions(), "same field"),
        (Not(All((Leaf("from", "a"), Leaf("subject", "b")))), Actions(), "test expression"),
        (
            All((Not(Leaf("subject", "one")), Not(Leaf("body", "two")))),
            Actions(),
            "only one exception",
        ),
        (None, Actions(star=True), "cannot flag"),
        (None, Actions(important=True), "cannot flag"),
        (None, Actions(folders=("A", "B", "C"), archive=True), "one folder"),
        (None, Actions(folders=("A", "B")), "only one folder"),
        (Leaf("size_over", 1025), Actions(), "multiples of 1024"),
    ],
)
def test_neutral_outlook_translation_rejects_unsupported_tests_and_actions(test, actions, reason):
    with pytest.raises(RuleTranslationError, match=reason):
        rule_to_outlook_rule(Rule("key", "Unsupported", test, actions))


def test_expand_stop_subtracts_prior_stop_rule_tests_and_removes_stop_action():
    rules, skipped = expand_stop(
        [
            Rule("first", "first", Leaf("from", "alice"), Actions(star=True, stop=True), 0),
            Rule("second", "second", Leaf("subject", "invoice"), Actions(trash=True), 1),
        ]
    )

    assert skipped == []
    assert rules[0].actions == Actions(star=True)
    assert rules[1].test == All((Leaf("subject", "invoice"), Not(Leaf("from", "alice"))))
    assert rules[1].actions == Actions(trash=True)


def test_expand_stop_with_match_all_stop_marks_later_rules_unreachable():
    rules, skipped = expand_stop(
        [
            Rule("stop-all", "stop all", None, Actions(stop=True), 0),
            Rule("later", "later", Leaf("subject", "x"), Actions(trash=True), 1),
        ]
    )

    assert rules == [Rule("stop-all", "stop all", None, Actions())]
    assert skipped == [("later", "later", "unreachable after a stop rule")]


def test_expand_stop_uses_test_from_stop_rule_skipped_for_unsupported_action():
    rules, skipped_tests = outlook_rules_to_rules(
        [
            {
                "id": "stop-forward",
                "sequence": 1,
                "isEnabled": True,
                "conditions": {"senderContains": ["alice"]},
                "actions": {"forwardTo": ["target"], "stopProcessingRules": True},
            }
        ]
    )
    expanded, skipped = expand_stop(
        [Rule("later", "later", Leaf("subject", "x"), Actions(), 1)],
        skipped_tests,
    )

    assert rules == []
    assert expanded[0].test == All((Leaf("subject", "x"), Not(Leaf("from", "alice"))))
    assert skipped == []


def test_expand_stop_skips_later_rules_after_untranslated_stop_test():
    _rules, skipped_tests = outlook_rules_to_rules(
        [
            {
                "id": "unknown-stop",
                "sequence": 1,
                "isEnabled": True,
                "conditions": {"categories": ["Important"]},
                "actions": {"stopProcessingRules": True},
            }
        ]
    )
    expanded, skipped = expand_stop(
        [Rule("later", "later", Leaf("subject", "x"), Actions(), 1)],
        skipped_tests,
    )

    assert expanded == []
    assert skipped == [("later", "later", "follows a stop rule that could not be translated")]


def test_sieve_rule_stop_is_preserved_for_expansion_and_top_level_stop_blocks_following_rules():
    rules, skipped_tests = sieve_scripts_to_rules(
        [
            SieveScript(
                "conditional",
                'if header :contains "from" "alice" { keep; stop; } '
                'if header :contains "subject" "later" { discard; }',
                True,
            )
        ]
    )
    expanded, skipped = expand_stop(rules, skipped_tests)

    assert skipped == []
    assert expanded[0].actions.stop is False
    assert expanded[1].test == All((Leaf("subject", "later"), Not(Leaf("from", "alice"))))

    top_level, top_level_skipped = sieve_scripts_to_rules(
        [
            SieveScript(
                "top-level",
                'if header :contains "from" "alice" { keep; } stop; '
                'if header :contains "subject" "later" { discard; }',
                True,
            )
        ]
    )
    expanded, skipped = expand_stop(top_level, top_level_skipped)
    assert len(expanded) == 1
    assert skipped == [("sieve-rule:top-level#2", "top-level #2", "unreachable after a stop rule")]


@pytest.mark.parametrize(
    ("predicate", "value"),
    [
        ("itemClasses", ["IPM.Note"]),
        ("messageClassifications", ["classification"]),
        ("fromConnectedAccounts", ["connected@example.test"]),
        ("withinDateRange", {"startDateTime": "2025-01-01T00:00:00Z"}),
    ],
)
def test_ews_only_predicates_are_unsupported_by_neutral_translation(predicate, value):
    rules, skipped = outlook_rules_to_rules(
        [
            {
                "id": "exchange-only",
                "sequence": 1,
                "isEnabled": True,
                "conditions": {predicate: value},
                "actions": {"markAsRead": True},
            }
        ]
    )

    assert rules == []
    assert skipped[0][2].startswith("unsupported Outlook predicate")


@pytest.mark.parametrize(
    ("predicate", "value"),
    [
        ("isApprovalRequest", True),
        ("isPermissionControlled", True),
        ("isReadReceipt", True),
        ("isSigned", True),
        ("isVoicemail", True),
    ],
)
def test_graph_supported_complex_predicates_remain_unsupported_by_neutral_translation(predicate, value):
    rules, skipped = outlook_rules_to_rules(
        [
            {
                "id": "exchange-only",
                "sequence": 1,
                "isEnabled": True,
                "conditions": {predicate: value},
                "actions": {"markAsRead": True},
            }
        ]
    )

    assert rules == []
    assert skipped[0][2].startswith("unsupported Outlook predicate")


@pytest.mark.parametrize("action", ("sendSmsAlertTo", "serverReplyWithMessage"))
def test_exchange_only_actions_are_unsupported_by_neutral_translation(action):
    rules, skipped = outlook_rules_to_rules(
        [
            {
                "id": "exchange-only",
                "sequence": 1,
                "isEnabled": True,
                "conditions": {"subjectContains": ["notice"]},
                "actions": {action: "template or address"},
            }
        ]
    )

    assert rules == []
    assert skipped[0][2] == f"unsupported Outlook action {action!r}"
