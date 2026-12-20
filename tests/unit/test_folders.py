from emailsync.mail.folders import Folder, folder_rows, gmail_real_targets, map_source_folder
from emailsync.options import Options


def test_folder_rows_for_generic_imap_roles_exclusions_and_mappings():
    folders = [
        Folder("INBOX"),
        Folder("Sent Items", flags=("\\Sent",)),
        Folder("Drafts", flags=("\\Drafts",)),
        Folder("INBOX.Work", delimiter="."),
        Folder("All Mail", flags=("\\All",)),
        Folder("Important", flags=("\\Important",)),
        Folder("Flagged", flags=("\\Flagged",)),
        Folder("Spam", flags=("\\Junk",)),
        Folder("Trash", flags=("\\Trash",)),
        Folder("Hidden", flags=("\\NoSelect",)),
    ]
    options = Options(
        include_spam=True,
        exclude_folders=["INBOX.Work", "Gone"],
        folder_map={"Sent Items": "Archive/Sent", "Missing": "Moved"},
    )

    rows = folder_rows(folders, options, gmail=False)
    by_key = {row["key"]: row for row in rows}

    assert [row["name"] for row in rows[:3]] == ["INBOX", "Sent Items", "Drafts"]
    assert by_key["INBOX"]["default_target"] == "@inbox"
    assert by_key["Sent Items"]["default_target"] == "@sent"
    assert by_key["Sent Items"]["dest"] == "Archive/Sent"
    assert by_key["INBOX.Work"]["default_target"] == "Work"
    assert by_key["INBOX.Work"]["included"] is False
    assert by_key["Spam"]["kind"] == "spam"
    assert by_key["Spam"]["included"] is True
    assert by_key["Trash"]["kind"] == "trash"
    assert by_key["Trash"]["included"] is False
    assert not {"All Mail", "Important", "Flagged", "Hidden"} & by_key.keys()
    assert by_key["Missing"]["missing"] is True
    assert by_key["Missing"]["dest"] == "Moved"
    assert by_key["Gone"]["missing"] is True
    assert [row["name"] for row in rows[-2:]] == ["Gone", "Missing"]


def test_proton_bridge_folder_mapping_and_option_off_behavior():
    options = Options(proton_bridge_layout=True)

    assert map_source_folder(Folder("Folders/Work"), options) == "Work"
    assert map_source_folder(Folder("Labels/Travel"), options) == "Travel"
    assert map_source_folder(Folder("all MAIL"), options) is None
    assert map_source_folder(Folder("sTaRrEd"), options) is None
    assert map_source_folder(Folder("All Mail view", flags=("\\All",)), options) is None
    assert map_source_folder(Folder("Starred view", flags=("\\Flagged",)), options) is None
    assert map_source_folder(Folder("INBOX"), options) == "@inbox"
    assert map_source_folder(Folder("Sent Items", flags=("\\Sent",)), options) == "@sent"
    assert map_source_folder(Folder("Projects"), options) == "Projects"

    assert map_source_folder(Folder("Folders/Work"), Options()) == "Folders/Work"
    assert map_source_folder(Folder("Labels/Travel"), Options()) == "Labels/Travel"


def test_proton_bridge_folder_exclusions_and_mappings_keep_precedence():
    options = Options(
        proton_bridge_layout=True,
        exclude_folders=["Folders/Work"],
        folder_map={"All Mail": "Archive", "Labels/Travel": "Trips"},
    )

    assert map_source_folder(Folder("Folders/Work"), options) is None
    assert map_source_folder(Folder("All Mail"), options) == "Archive"
    assert map_source_folder(Folder("Labels/Travel"), options) == "Trips"
    assert (
        map_source_folder(
            Folder("All Mail view", flags=("\\All",)),
            Options(proton_bridge_layout=True, folder_map={"All Mail view": "Archive"}),
        )
        == "Archive"
    )


def test_folder_rows_for_proton_bridge_layout_skip_duplicate_views():
    folders = [
        Folder("All Mail"),
        Folder("Starred"),
        Folder("Folders/Work"),
        Folder("Labels/Travel"),
        Folder("INBOX"),
    ]

    rows = folder_rows(folders, Options(proton_bridge_layout=True), gmail=False)
    by_name = {row["name"]: row for row in rows}

    assert set(by_name) == {"Folders/Work", "Labels/Travel", "INBOX"}
    assert by_name["Folders/Work"]["default_target"] == "Work"
    assert by_name["Labels/Travel"]["default_target"] == "Travel"


def test_folder_rows_generic_imap_special_folder_exclusion_overrides_include_flag():
    rows = folder_rows(
        [Folder("Spam", flags=("\\Junk",))],
        Options(include_spam=True, exclude_folders=["Spam"]),
        gmail=False,
    )

    assert rows[0]["kind"] == "spam"
    assert rows[0]["included"] is False


def test_folder_rows_for_imap_special_folder_mappings_override_include_flag():
    rows = folder_rows(
        [Folder("Spam", flags=("\\Junk",))],
        Options(include_spam=False, folder_map={"Spam": "MySpam"}),
        gmail=False,
    )

    assert rows[0]["included"] is True


def test_folder_rows_for_imap_empty_special_mapping_skips_folder():
    rows = folder_rows(
        [Folder("Spam", flags=("\\Junk",))],
        Options(include_spam=True, folder_map={"Spam": ""}),
        gmail=False,
    )

    assert rows[0]["included"] is False


def test_folder_rows_for_imap_exclusion_overrides_special_mapping():
    rows = folder_rows(
        [Folder("Spam", flags=("\\Junk",))],
        Options(include_spam=True, folder_map={"Spam": "MySpam"}, exclude_folders=["Spam"]),
        gmail=False,
    )

    assert rows[0]["included"] is False


def test_folder_rows_for_gmail_special_folders_follow_engine_rules():
    folders = [
        Folder("[Gmail]/Important", flags=("\\Important",)),
        Folder("[Gmail]/Spam"),
        Folder("[Gmail]/Trash", flags=("\\Trash",)),
    ]
    options = Options(
        include_spam=True,
        include_trash=True,
        gmail_important_as_folder=True,
        exclude_folders=["\\Important", "[Gmail]/Spam", "[Gmail]/Trash"],
    )

    rows = folder_rows(folders, options, gmail=True)

    assert {row["key"]: row["included"] for row in rows} == {
        "\\Important": False,
        "[Gmail]/Spam": True,
        "[Gmail]/Trash": True,
    }


def test_folder_rows_for_gmail_important_mapping_overrides_include_flag():
    rows = folder_rows(
        [Folder("[Gmail]/Important", flags=("\\Important",))],
        Options(folder_map={"\\Important": "Imp"}),
        gmail=True,
    )

    assert rows[0]["included"] is True


def test_exclusions_override_special_folder_mappings():
    spam_options = Options(
        include_spam=False,
        folder_map={"Spam": "MySpam"},
        exclude_folders=["Spam"],
    )
    gmail_options = Options(
        gmail_important_as_folder=True,
        folder_map={"\\Important": "Imp"},
        exclude_folders=["\\Important"],
    )

    assert map_source_folder(Folder("Spam", flags=("\\Junk",)), spam_options) is None
    assert gmail_real_targets(["\\Important"], gmail_options)[0] == []


def test_folder_rows_for_gmail_labels_and_system_folders():
    folders = [
        Folder("[Gmail]/All Mail", flags=("\\All",)),
        Folder("[Gmail]/Starred", flags=("\\Flagged",)),
        Folder("INBOX"),
        Folder("[Gmail]/Sent Mail", flags=("\\Sent",)),
        Folder("[Gmail]/Drafts", flags=("\\Drafts",)),
        Folder("[Gmail]/Important", flags=("\\Important",)),
        Folder("[Gmail]/Spam"),
        Folder("[Gmail]/Trash", flags=("\\Trash",)),
        Folder("Projects"),
    ]
    options = Options(
        include_spam=True,
        gmail_important_as_folder=True,
        exclude_folders=["Projects", "Old Label"],
        folder_map={
            "\\Sent": "Sent Archive",
            "[Gmail]/Spam": "Bulk",
            "Missing Label": "Existing",
        },
    )

    rows = folder_rows(folders, options, gmail=True)
    by_key = {row["key"]: row for row in rows}

    assert [row["name"] for row in rows[:3]] == ["INBOX", "[Gmail]/Sent Mail", "[Gmail]/Drafts"]
    assert by_key["\\Inbox"]["default_target"] == "@inbox"
    assert by_key["\\Sent"]["default_target"] == "@sent"
    assert by_key["\\Sent"]["dest"] == "Sent Archive"
    assert by_key["\\Draft"]["default_target"] == "@drafts"
    assert by_key["\\Important"]["kind"] == "important"
    assert by_key["\\Important"]["default_target"] == "Important"
    assert by_key["\\Important"]["included"] is True
    assert by_key["[Gmail]/Spam"]["kind"] == "spam"
    assert by_key["[Gmail]/Spam"]["dest"] == "Bulk"
    assert by_key["[Gmail]/Spam"]["default_target"] == "@junk"
    assert by_key["[Gmail]/Trash"]["kind"] == "trash"
    assert by_key["[Gmail]/Trash"]["default_target"] == "@trash"
    assert by_key["[Gmail]/Trash"]["included"] is False
    assert by_key["Projects"]["included"] is False
    assert not {"[Gmail]/All Mail", "[Gmail]/Starred"} & by_key.keys()
    assert by_key["Missing Label"]["missing"] is True
    assert by_key["Missing Label"]["dest"] == "Existing"
    assert by_key["Old Label"]["missing"] is True
    assert [row["name"] for row in rows[-2:]] == ["Missing Label", "Old Label"]
