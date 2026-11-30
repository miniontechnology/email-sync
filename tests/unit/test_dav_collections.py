from emailsync.dav.collections import collection_rows, collection_target
from emailsync.options import Options


def test_collection_target_exclusions_precede_mappings():
    options = Options(
        exclude_address_books=["Work"],
        address_book_map={"Work": "Mapped", "Empty": "  "},
    )

    assert collection_target("contacts", "Work", options) is None
    assert collection_target("contacts", "Empty", options) is None
    assert collection_target("contacts", "Mapped", options) == "Mapped"


def test_collection_targets_default_to_same_name_for_both_kinds():
    options = Options()

    assert collection_target("contacts", " Work ", options) == "Work"
    assert collection_target("calendars", " Team ", options) == "Team"
    assert collection_target("contacts", "", options) == "Contacts"
    assert collection_target("calendars", "", options) == "Calendar"


def test_collection_rows_include_saved_missing_exclusions_and_mappings():
    options = Options(
        exclude_calendars=["Old calendar"],
        calendar_map={"Team": " Shared ", "Empty": ""},
    )

    rows = collection_rows("calendars", ["Team", "Projects"], options)

    assert [row["name"] for row in rows] == ["Projects", "Team", "Empty", "Old calendar"]
    assert rows[0] == {
        "key": "Projects",
        "name": "Projects",
        "default_target": "Projects",
        "included": True,
        "dest": "",
        "missing": False,
    }
    assert rows[1]["dest"] == " Shared "
    assert rows[1]["included"] is True
    assert rows[2]["included"] is False
    assert rows[2]["missing"] is True
    assert rows[3]["included"] is False
    assert rows[3]["missing"] is True
