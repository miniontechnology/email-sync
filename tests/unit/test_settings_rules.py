import logging

import pytest

from emailsync.options import Options
from emailsync.settings.model import SieveScript
from emailsync.settings.rules import (
    Actions,
    All,
    Any,
    Leaf,
    Not,
    Rule,
    RuleTranslationError,
    expand_stop,
    gmail_filters_to_rules,
    parse_gmail_query,
    rule_to_gmail_filter,
    rules_to_gmail_filters,
    rules_to_sieve,
    sieve_scripts_to_rules,
)


def test_gmail_query_parser_supports_fields_groups_negation_and_sizes():
    parsed = parse_gmail_query(
        'from:alice@example.test cc:bob@example.test subject:"quarterly report" '
        "list:weekly has:attachment larger:2K smaller:3M"
    )

    assert parsed == All(
        (
            Leaf("from", "alice@example.test"),
            Leaf("cc", "bob@example.test"),
            Leaf("subject", "quarterly report"),
            Leaf("list", "weekly"),
            Leaf("has_attachment", True),
            Leaf("size_over", 2048),
            Leaf("size_under", 3 * 1024 * 1024),
        )
    )
    assert parse_gmail_query("from:one OR {two three}", "from") == Any(
        (Leaf("from", "one"), Leaf("from", "two"), Leaf("from", "three"))
    )
    assert parse_gmail_query("one two", "from") == All((Leaf("from", "one"), Leaf("from", "two")))
    assert parse_gmail_query("-from:blocked", "from") == Not(Leaf("from", "blocked"))
    assert parse_gmail_query('subject:"-draft"') == Leaf("subject", "-draft")
    assert parse_gmail_query('from:(alice@example.test) subject:("quarterly report")') == All(
        (Leaf("from", "alice@example.test"), Leaf("subject", "quarterly report"))
    )


@pytest.mark.parametrize(
    ("expression", "field"),
    [
        ('header :contains "cc" "bob@example.test"', "cc"),
        ('address :contains "cc" "bob@example.test"', "cc"),
        ('header :contains ["to", "cc"] "bob@example.test"', "to"),
        ('address :contains ["to", "cc"] "bob@example.test"', "to"),
        ('header :contains "to" "bob@example.test"', "to"),
    ],
)
def test_sieve_recipient_headers_preserve_cc_only(expression, field):
    rules, skipped = sieve_scripts_to_rules([SieveScript("recipients", f"if {expression} {{ keep; }}", True)])

    assert skipped == []
    assert rules[0].test == Leaf(field, "bob@example.test")


def test_sieve_exact_addresses_render_with_address_is_and_round_trip():
    test = All(
        (
            Leaf("from", "alice@example.test", exact=True),
            Leaf("to", "bob@example.test", exact=True),
        )
    )
    rule = Rule("addresses", "addresses", test, Actions(mark_read=True))

    rendered, skipped = rules_to_sieve([rule], {"imap4flags"}, Options())
    parsed, parse_skipped = sieve_scripts_to_rules([SieveScript("addresses", rendered, True)])

    assert skipped == []
    assert parse_skipped == []
    assert 'address :is "from" "alice@example.test"' in rendered
    assert 'address :is ["to", "cc"] "bob@example.test"' in rendered
    assert parsed[0].test == test


@pytest.mark.parametrize(
    "query",
    [
        "subject:((invoice))",
        "(invoice)",
        "label:important",
        "in:inbox",
        "after:2025/01/01",
        "before:2025/01/01",
        "older_than:1d",
        "filename:report.pdf",
        "deliveredto:a@example.test",
        "is:unread",
        "category:promotions",
        "AROUND",
        "report*",
        "unknown:value",
        "has:calendar",
        "OR term",
    ],
)
def test_gmail_query_parser_rejects_unsupported_search_syntax(query):
    with pytest.raises(RuleTranslationError):
        parse_gmail_query(query)


def test_gmail_filter_criteria_and_actions_become_a_neutral_rule(caplog):
    options = Options(
        folder_map={"Projects": "Team/Projects"},
        gmail_important_as_folder=True,
    )
    rules, skipped = gmail_filters_to_rules(
        [
            {
                "id": "filter-1",
                "criteria": {
                    "from": "alice@example.test",
                    "query": 'subject:"invoice" OR has:attachment',
                    "hasAttachment": True,
                    "size": 1024,
                    "sizeComparison": "larger",
                    "excludeChats": True,
                },
                "action": {
                    "addLabelIds": [
                        "Label_Projects",
                        "STARRED",
                        "TRASH",
                        "IMPORTANT",
                        "CATEGORY_PERSONAL",
                    ],
                    "removeLabelIds": ["INBOX", "UNREAD", "SPAM"],
                },
            }
        ],
        [{"id": "Label_Projects", "name": "Projects", "type": "user"}],
        options,
        logging.getLogger("test.settings.rules"),
    )

    assert skipped == []
    assert rules == [
        Rule(
            "gmail-filter:filter-1",
            "Gmail filter filter-1",
            All(
                (
                    Leaf("from", "alice@example.test"),
                    Any((Leaf("subject", "invoice"), Leaf("has_attachment", True))),
                    Leaf("has_attachment", True),
                    Leaf("size_over", 1024),
                )
            ),
            Actions(
                folders=("Team/Projects",),
                archive=True,
                mark_read=True,
                star=True,
                trash=True,
                important=True,
            ),
        )
    ]


def test_gmail_filter_folder_exclusion_and_unsupported_actions_skip_whole_filter():
    rules, skipped = gmail_filters_to_rules(
        [
            {
                "id": "excluded",
                "criteria": {"from": "alice@example.test"},
                "action": {"addLabelIds": ["Label_1"]},
            },
            {
                "id": "forward",
                "criteria": {"subject": "invoice"},
                "action": {"forward": "other@example.test"},
            },
            {
                "id": "system",
                "criteria": {"subject": "invoice"},
                "action": {"addLabelIds": ["DRAFT"]},
            },
        ],
        [
            {"id": "Label_1", "name": "Skip", "type": "user"},
            {"id": "DRAFT", "name": "Draft", "type": "system"},
        ],
        Options(folder_map={"Skip": ""}),
    )

    assert rules[0].actions.folders == ()
    assert [entry[0] for entry in skipped] == ["gmail-filter:forward", "gmail-filter:system"]


def test_gmail_filter_query_unsupported_construct_skips_the_entire_filter():
    rules, skipped = gmail_filters_to_rules(
        [
            {
                "id": "unsupported",
                "criteria": {"from": "alice@example.test", "query": "label:important"},
                "action": {"addLabelIds": ["Label_1"]},
            }
        ],
        [{"id": "Label_1", "name": "Projects", "type": "user"}],
        Options(),
    )

    assert rules == []
    assert skipped == [
        (
            "gmail-filter:unsupported",
            "Gmail filter unsupported",
            "label: search terms are not supported",
        )
    ]


def test_gmail_filter_negation_and_size_criteria_are_composed():
    rules, skipped = gmail_filters_to_rules(
        [
            {
                "id": "negated",
                "criteria": {
                    "negatedQuery": "from:blocked@example.test",
                    "hasAttachment": False,
                    "size": 4096,
                    "sizeComparison": "smaller",
                },
                "action": {"addLabelIds": ["STARRED"]},
            }
        ],
        [],
        Options(),
    )

    assert skipped == []
    assert rules[0].test == All(
        (
            Not(Leaf("from", "blocked@example.test")),
            Not(Leaf("has_attachment", True)),
            Leaf("size_under", 4096),
        )
    )


def test_rules_to_sieve_uses_two_passes_variables_and_special_use_targets():
    rules = [
        Rule(
            "gmail-filter:one",
            "one",
            Leaf("from", "alice@example.test"),
            Actions(folders=("Projects/One",), archive=True, mark_read=True),
        ),
        Rule(
            "gmail-filter:two",
            "two",
            Leaf("body", "invoice"),
            Actions(star=True),
        ),
        Rule(
            "gmail-filter:three",
            "three",
            Leaf("has_attachment", True),
            Actions(trash=True),
        ),
    ]

    script, skipped = rules_to_sieve(
        rules,
        {"fileinto", "copy", "imap4flags", "body", "mime", "special-use", "variables"},
        Options(archive_target="@archive"),
    )

    assert skipped == []
    assert 'require ["body", "copy", "fileinto", "imap4flags", "mime", "special-use", "variables"];' in script
    assert script.index("addflag") < script.index('fileinto :copy "Projects/One"')
    assert 'fileinto :copy "Projects/One"; set "email_sync_filed" "Projects/One";' in script
    assert 'set "email_sync_archive" "1";' in script
    assert 'set "email_sync_trashed" "1";' in script
    assert (
        'if string :is "${email_sync_archive}" "1" {\n'
        '  if string :is "${email_sync_trashed}" "1" { stop; }\n'
        '  elsif not string :is "${email_sync_filed}" "" { fileinto "${email_sync_filed}"; }\n'
        '  else { fileinto :specialuse "\\\\Archive" "Archive"; }\n'
        "}" in script
    )
    assert 'fileinto :specialuse "\\\\Trash" "Trash";' in script


def test_specialuse_fileinto_round_trips_through_sieve_parser():
    source = Rule(
        "gmail-filter:trash",
        "trash",
        Leaf("from", "alice@example.test"),
        Actions(trash=True),
    )
    script, skipped = rules_to_sieve([source], {"fileinto", "special-use"}, Options())

    rules, parse_skipped = sieve_scripts_to_rules([SieveScript("gmail", script, True)])

    assert skipped == []
    assert parse_skipped == []
    assert rules == [
        Rule(
            "sieve-rule:gmail#1",
            "gmail #1",
            Leaf("from", "alice@example.test"),
            Actions(trash=True),
        )
    ]


def test_rules_to_sieve_skips_only_rules_missing_an_extension():
    script, skipped = rules_to_sieve(
        [
            Rule("body", "body", Leaf("body", "invoice"), Actions(star=True)),
            Rule("from", "from", Leaf("from", "alice@example.test"), Actions(star=True)),
            Rule(
                "flags",
                "flags",
                Leaf("from", "bob@example.test"),
                Actions(mark_read=True, star=True),
            ),
        ],
        {"imap4flags"},
        Options(),
    )

    assert skipped == [("body", "body", "server is missing required Sieve extension(s): body")]
    assert script == (
        'require ["imap4flags"];\n'
        'if header :contains "from" "alice@example.test" { addflag ["\\\\Flagged"]; }\n'
        'if header :contains "from" "bob@example.test" { addflag ["\\\\Seen", "\\\\Flagged"]; }\n'
    )


def test_rules_to_sieve_skips_archive_only_without_variables_and_uses_fallback_folders():
    script, skipped = rules_to_sieve(
        [
            Rule("archive", "archive", Leaf("from", "a@example.test"), Actions(archive=True)),
            Rule(
                "mixed",
                "mixed",
                Leaf("from", "b@example.test"),
                Actions(folders=("Work", "Projects"), archive=True),
            ),
            Rule(
                "roles",
                "roles",
                Leaf("from", "c@example.test"),
                Actions(folders=("@trash", "@junk")),
            ),
        ],
        {"fileinto", "copy"},
        Options(archive_target="@archive"),
    )

    assert skipped == [
        (
            "archive",
            "archive",
            "archive-only rule skipped because the Sieve server does not advertise variables",
        )
    ]
    assert 'fileinto "Work"; fileinto :copy "Projects";' in script
    assert 'fileinto "Archive";' not in script
    assert 'fileinto :copy "Trash"; fileinto :copy "Junk";' in script


def test_sieve_active_script_tests_and_actions_preserve_stop_for_expansion(caplog):
    script = SieveScript(
        "filters",
        'require ["fileinto", "copy", "imap4flags", "body"]; '
        'if allof (header :contains "from" "alice@example.test", '
        'address :contains ["to", "cc"] "copy@example.test", '
        'address :is ["to", "cc"] "bob@example.test", '
        'header :contains "list-id" "weekly", body :text :contains "invoice", '
        'size :over 2048) { fileinto :copy "Projects/Team"; '
        'addflag ["\\\\Seen", "\\\\Flagged"]; stop; } '
        'if anyof (not header :contains "subject" "spam", '
        'body :text :contains "later") { stop; discard; }',
        True,
    )

    with caplog.at_level(logging.WARNING):
        rules, skipped = sieve_scripts_to_rules([script])

    assert skipped == []
    assert [rule.key for rule in rules] == ["sieve-rule:filters#1", "sieve-rule:filters#2"]
    assert rules[0].test == All(
        (
            Leaf("from", "alice@example.test"),
            Leaf("to", "copy@example.test"),
            Leaf("to", "bob@example.test", exact=True),
            Leaf("list", "weekly"),
            Leaf("body", "invoice"),
            Leaf("size_over", 2048),
        )
    )
    assert rules[0].actions == Actions(
        folders=("Projects/Team",),
        mark_read=True,
        star=True,
        stop=True,
    )
    assert rules[1].actions.trash is False
    assert rules[1].actions.stop is True
    assert rules[1].test == Any((Not(Leaf("subject", "spam")), Leaf("body", "later")))
    expanded, expansion_skipped = expand_stop(rules, skipped)
    assert expansion_skipped == []
    assert expanded[0].actions.stop is False
    assert expanded[1].test == All(
        (
            Any((Not(Leaf("subject", "spam")), Leaf("body", "later"))),
            Not(rules[0].test),
        )
    )
    assert "Sieve stop is ignored" not in caplog.text


def test_sieve_stop_terminates_action_processing():
    rules, skipped = sieve_scripts_to_rules(
        [
            SieveScript(
                "stop",
                'if header :contains "subject" "x" { stop; discard; }',
                True,
            )
        ]
    )

    assert skipped == []
    assert rules[0].actions.stop is True
    assert rules[0].actions.trash is False


def test_sieve_translation_reports_inactive_managed_and_unsupported_rules():
    scripts = [
        SieveScript("inactive", "if true { keep; }", False),
        SieveScript("managed", "if true { keep; }", True),
        SieveScript(
            "active",
            'require ["fileinto"]; if header :contains "from" "a@example.test" '
            '{ fileinto "Work"; redirect "forward@example.test"; }',
            True,
        ),
    ]

    rules, skipped = sieve_scripts_to_rules(scripts, skip_managed=True)

    assert rules == []
    assert skipped[0] == ("sieve:inactive", "inactive", "inactive on source")
    assert skipped[1] == (
        "sieve:managed",
        "managed",
        "Stalwart generated vacation script",
    )
    assert skipped[2][0] == "sieve-rule:active#1"
    assert "redirect" in skipped[2][2]


@pytest.mark.parametrize(
    "content",
    [
        "if true { keep; }",
        'if header :matches "from" "a@example.test" { keep; }',
        'if header :is "subject" "invoice" { keep; }',
        'if exists "Subject" { keep; }',
        'if header :contains "from" "a@example.test" { if header :contains "subject" "invoice" { keep; } }',
        'require ["vacation"]; if header :contains "from" "a@example.test" { vacation "away"; }',
    ],
)
def test_sieve_translation_skips_unsupported_tests_and_actions(content):
    rules, skipped = sieve_scripts_to_rules([SieveScript("unsupported", content, True)])

    assert rules == []
    assert len(skipped) == 1


def test_sieve_fileinto_keep_and_inbox_actions_preserve_archive_semantics():
    rules, skipped = sieve_scripts_to_rules(
        [
            SieveScript(
                "filters",
                'require ["fileinto", "copy"]; '
                'if header :contains "from" "archive@example.test" { fileinto "Work"; } '
                'if header :contains "from" "copy@example.test" { '
                'fileinto :copy "Projects"; keep; } '
                'if header :contains "from" "inbox@example.test" { '
                'fileinto "INBOX"; keep; }',
                True,
            )
        ]
    )

    assert skipped == []
    assert rules[0].actions == Actions(folders=("Work",), archive=True)
    assert rules[1].actions == Actions(folders=("Projects",))
    assert rules[2].actions == Actions()


def test_sieve_else_chain_and_top_level_actions_are_reported_as_skipped():
    rules, skipped = sieve_scripts_to_rules(
        [
            SieveScript(
                "filters",
                'require ["fileinto"]; keep; '
                'if header :contains "from" "a@example.test" { keep; } '
                'elsif header :contains "from" "b@example.test" { discard; } '
                "else { keep; }",
                True,
            )
        ]
    )

    assert rules == []
    assert skipped[0][2] == "top-level actions outside if are not translated"
    assert skipped[1] == (
        "sieve-rule:filters#1",
        "filters #1",
        "elsif/else chains are not supported",
    )


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (
            'if header :contains "subject" "branch" { keep; } else { stop; } '
            'if header :contains "subject" "later" { keep; }',
            "elsif/else chains are not supported",
        ),
        (
            'if header :contains "subject" "outer" { '
            'if header :contains "subject" "inner" { stop; } } '
            'if header :contains "subject" "later" { keep; }',
            "nested if statements are not supported",
        ),
    ],
)
def test_sieve_stops_in_unsupported_branches_make_later_rules_untranslatable(content, reason):
    rules, skipped = sieve_scripts_to_rules([SieveScript("branches", content, True)])

    stop_skipped = next(item for item in skipped if getattr(item, "stop", False))
    assert stop_skipped[2] == reason
    assert stop_skipped.stop is True
    assert stop_skipped.test_known is False

    expanded, expansion_skipped = expand_stop(rules, skipped)
    assert expanded == []
    assert expansion_skipped[0][2] == "follows a stop rule that could not be translated"


def test_rule_writers_reject_unexpanded_stop_actions():
    rule = Rule("stop", "stop", Leaf("subject", "stop"), Actions(stop=True))

    with pytest.raises(AssertionError, match="expand_stop"):
        rules_to_sieve([rule], set(), Options(verify=False))
    with pytest.raises(AssertionError, match="expand_stop"):
        rule_to_gmail_filter(rule, [], Options(verify=False))


@pytest.mark.parametrize(
    "test",
    [
        All((Leaf("from", "a@example.test"), Any((Leaf("to", "b@example.test"), Leaf("body", "invoice"))))),
        Not(Leaf("subject", "spam")),
    ],
)
def test_rules_to_gmail_builds_query_and_system_label_actions(test):
    rule = Rule(
        "sieve-rule:source#1",
        "source #1",
        test,
        Actions(
            folders=("Projects/Team", "@inbox"),
            archive=True,
            mark_read=True,
            star=True,
            trash=True,
            important=True,
        ),
    )

    criteria, action = rule_to_gmail_filter(
        rule,
        [{"id": "Label_1", "name": "Projects/Team", "type": "user"}],
        Options(archive_target="@archive"),
    )

    assert criteria == {
        "query": (
            'from:(a@example.test) {to:(b@example.test) "invoice"}'
            if isinstance(test, All)
            else "-subject:(spam)"
        )
    }
    assert set(action["addLabelIds"]) == {"Label_1", "TRASH", "STARRED", "IMPORTANT"}
    assert action["removeLabelIds"] == ["UNREAD", "INBOX"]


@pytest.mark.parametrize(
    ("test", "query"),
    [
        (
            Any((All((Leaf("from", "a"), Leaf("subject", "b"))), Leaf("list", "c"))),
            "{(from:(a) subject:(b)) list:(c)}",
        ),
        (Not(All((Leaf("from", "a"), Leaf("subject", "b")))), "-(from:(a) subject:(b))"),
        (
            Not(Any((Leaf("from", "a"), Leaf("subject", "b")))),
            "-{from:(a) subject:(b)}",
        ),
        (All((Leaf("from", "a"), Leaf("subject", "b"))), "from:(a) subject:(b)"),
    ],
)
def test_rules_to_gmail_preserves_nested_boolean_query_grouping(test, query):
    criteria, _action = rule_to_gmail_filter(
        Rule("grouping", "grouping", test, Actions(star=True)),
        [],
        Options(),
    )

    assert criteria == {"query": query}


def test_rules_to_gmail_limits_user_labels_and_skips_invalid_rules():
    created = []

    def create_label(name):
        created.append(name)
        return f"Label_{len(created)}"

    rules, skipped = rules_to_gmail_filters(
        [
            Rule(
                "multiple",
                "multiple",
                Leaf("from", "alice@example.test"),
                Actions(folders=("A", "B")),
            ),
            Rule(
                "single",
                "single",
                Leaf("from", "alice@example.test"),
                Actions(folders=("A",), star=True, trash=True, important=True),
            ),
            Rule(
                "invalid",
                "invalid",
                Leaf("subject", 'contains "quotes"'),
                Actions(star=True),
            ),
            Rule("junk", "junk", Leaf("body", "x"), Actions(folders=("@junk",))),
            Rule(
                "partial",
                "partial",
                Leaf("body", "x"),
                Actions(folders=("ShouldNotCreate", "@junk")),
            ),
        ],
        [],
        Options(),
        create_label=create_label,
    )

    assert created == ["A"]
    assert rules[0][0].key == "single"
    assert set(rules[0][2]["addLabelIds"]) == {"Label_1", "STARRED", "TRASH", "IMPORTANT"}
    assert [item[0] for item in skipped] == ["multiple", "invalid", "junk", "partial"]
    assert skipped[0][2] == "Gmail filters can apply only one user label"


def test_rules_to_gmail_skips_empty_criteria_and_actions():
    rules, skipped = rules_to_gmail_filters(
        [
            Rule("no-test", "no-test", None, Actions(star=True)),
            Rule("no-action", "no-action", Leaf("from", "a@example.test"), Actions()),
        ],
        [],
        Options(),
    )

    assert rules == []
    assert [item[0] for item in skipped] == ["no-test", "no-action"]


def test_rules_to_sieve_and_gmail_render_to_list_attachment_and_size_fields():
    rule = Rule(
        "filter",
        "filter",
        All(
            (
                Leaf("to", "bob@example.test"),
                Leaf("subject", "quarterly report"),
                Leaf("list", "weekly"),
                Leaf("has_attachment", True),
                Leaf("size_over", 1024),
                Leaf("size_under", 2048),
            )
        ),
        Actions(folders=("Projects/Team",)),
    )

    sieve, sieve_skipped = rules_to_sieve([rule], {"fileinto", "copy", "mime"}, Options())
    gmail, gmail_skipped = rules_to_gmail_filters(
        [rule], [], Options(), create_label=lambda name: "Label_Projects"
    )

    assert sieve_skipped == []
    assert 'header :contains ["to", "cc"] "bob@example.test"' in sieve
    assert 'header :contains "list-id" "weekly"' in sieve
    assert 'header :mime :anychild :contains "Content-Disposition" "attachment"' in sieve
    assert "size :over 1024" in sieve
    assert "size :under 2048" in sieve
    parsed_rules, parse_skipped = sieve_scripts_to_rules([SieveScript("filter", sieve, True)])
    assert parse_skipped == []
    assert parsed_rules[0].test == rule.test
    assert parsed_rules[0].actions == rule.actions
    assert gmail_skipped == []
    assert gmail[0][1] == {
        "query": (
            'to:(bob@example.test) subject:("quarterly report") list:(weekly) '
            "has:attachment larger:1024 smaller:2048"
        )
    }
    assert gmail[0][2] == {"addLabelIds": ["Label_Projects"]}
    assert parse_gmail_query(gmail[0][1]["query"]) == rule.test


def test_cc_only_rule_stays_distinct_through_sieve_and_gmail():
    rule = Rule("cc", "cc", Leaf("cc", "bob@example.test"), Actions(star=True))

    sieve, sieve_skipped = rules_to_sieve([rule], {"imap4flags"}, Options())
    parsed, parse_skipped = sieve_scripts_to_rules([SieveScript("cc", sieve, True)])
    gmail, gmail_skipped = rules_to_gmail_filters([rule], [], Options())

    assert sieve_skipped == []
    assert 'header :contains "cc" "bob@example.test"' in sieve
    assert parse_skipped == []
    assert parsed[0].test == Leaf("cc", "bob@example.test")
    assert gmail_skipped == []
    assert gmail[0][1] == {"query": "cc:(bob@example.test)"}
    assert parse_gmail_query(gmail[0][1]["query"]) == Leaf("cc", "bob@example.test")
