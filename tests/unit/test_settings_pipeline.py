from copy import deepcopy
from dataclasses import dataclass, field

import pytest

from emailsync import db
from emailsync.connectors.jmap import SIEVE, VACATIONRESPONSE
from emailsync.errors import PermanentError
from emailsync.jobs.control import RunControl
from emailsync.options import Endpoint, JobConfig, Options
from emailsync.settings.model import SieveScript, Signature, Vacation
from emailsync.settings.pipeline import SettingsMigration


@dataclass
class State:
    capabilities: set[str] = field(default_factory=set)
    scripts: list[dict] = field(default_factory=list)
    filters: list[dict] = field(default_factory=list)
    labels: list[dict] = field(default_factory=list)
    vacation: dict = field(
        default_factory=lambda: {
            "isEnabled": False,
            "subject": None,
            "textBody": None,
            "htmlBody": None,
            "fromDate": None,
            "toDate": None,
        }
    )
    gmail_vacation: dict = field(
        default_factory=lambda: {
            "enableAutoReply": False,
            "responseSubject": "",
            "responseBodyPlainText": "",
            "responseBodyHtml": "",
            "startTime": None,
            "endTime": None,
            "restrictToContacts": False,
            "restrictToDomain": False,
        }
    )
    identities: list[dict] = field(default_factory=list)
    send_as: list[dict] = field(default_factory=list)
    operations: list[str] = field(default_factory=list)
    failures: dict = field(default_factory=dict)
    read_errors: dict = field(default_factory=dict)
    next_id: int = 1
    next_filter_id: int = 1
    next_label_id: int = 1
    on_put: object = None
    filter_write_normalizer: object = None
    gmail_vacation_write_normalizer: object = None
    gmail_signature_write_normalizer: object = None


class FakeSettingsClient:
    def __init__(self, state, endpoint):
        self.state = state
        self.endpoint = endpoint

    def connect(self, *_args):
        self.state.operations.append("connect")
        return self

    def reconnect(self):
        return self.connect()

    def close(self):
        pass

    def has_capability(self, capability):
        return capability.lower() in {value.lower() for value in self.state.capabilities}

    @property
    def sieve_capabilities(self):
        return set(self.state.capabilities)

    def sieve_extensions(self):
        return list(self.state.capabilities)

    def scripts(self):
        if error := self.state.read_errors.get("scripts"):
            raise error
        records = []
        for script in self.state.scripts:
            if error := self.state.read_errors.get(f"script:{script['name']}"):
                records.append({"name": script["name"], "error": str(error)})
                continue
            records.append(
                {
                    "name": script["name"],
                    "content": (
                        "\n".join(script["content"].splitlines())
                        if self.endpoint.type == "managesieve"
                        else script["content"]
                    ),
                    "active": bool(script.get("active")),
                }
            )
        return records

    def sieve_scripts(self):
        if error := self.state.read_errors.get("scripts"):
            raise error
        return [
            {
                **script,
                "isActive": bool(script.get("active")),
            }
            for script in self.state.scripts
        ]

    def _put(self, name, content, script_id=None):
        if failure := self.state.failures.get(name):
            raise failure
        existing = next(
            (
                script
                for script in self.state.scripts
                if script["name"] == name or (script_id and script.get("id") == script_id)
            ),
            None,
        )
        if existing is None:
            if any(script["name"] == name for script in self.state.scripts):
                raise PermanentError(f"script {name!r} already exists")
            existing = {"id": f"script-{self.state.next_id}", "name": name, "active": False}
            self.state.next_id += 1
            self.state.scripts.append(existing)
        existing["name"] = name
        existing["content"] = content
        self.state.operations.append(f"put:{name}")
        if self.state.on_put:
            self.state.on_put(name)
        return existing["id"]

    def put_script(self, name, content):
        self._put(name, content)
        return True

    def set_sieve_script(self, name, content, script_id=None, activate=False):
        new_id = self._put(name, content, script_id)
        if activate:
            self.set_active(name)
        return new_id

    def set_active(self, name):
        if failure := self.state.failures.get(f"active:{name}"):
            raise failure
        for script in self.state.scripts:
            script["active"] = bool(name and script["name"] == name)
        self.state.operations.append(f"active:{name}")
        return True

    def activate_sieve_script(self, script_id):
        script = next(script for script in self.state.scripts if script["id"] == script_id)
        self.set_active(script["name"])

    def deactivate_sieve_script(self):
        self.set_active("")

    def filters(self):
        if error := self.state.read_errors.get("filters"):
            raise error
        return deepcopy(self.state.filters)

    def create_filter(self, criteria, action):
        if failure := self.state.failures.get("filter:create"):
            raise failure
        filter_id = f"filter-{self.state.next_filter_id}"
        self.state.next_filter_id += 1
        created = {"id": filter_id, "criteria": deepcopy(criteria), "action": deepcopy(action)}
        if self.state.filter_write_normalizer:
            created = self.state.filter_write_normalizer(created)
        self.state.filters.append(deepcopy(created))
        self.state.operations.append(f"filter:create:{filter_id}")
        return deepcopy(created)

    def delete_filter(self, filter_id):
        if failure := self.state.failures.get(f"filter:delete:{filter_id}"):
            raise failure
        self.state.filters = [item for item in self.state.filters if str(item.get("id")) != str(filter_id)]
        self.state.operations.append(f"filter:delete:{filter_id}")
        return True

    def labels(self):
        if error := self.state.read_errors.get("labels"):
            raise error
        return deepcopy(self.state.labels)

    def create_label(self, name):
        if failure := self.state.failures.get("label:create"):
            raise failure
        label_id = f"Label_{self.state.next_label_id}"
        self.state.next_label_id += 1
        self.state.labels.append({"id": label_id, "name": name, "type": "user"})
        self.state.operations.append(f"label:create:{name}")
        return label_id

    def vacation(self):
        if error := self.state.read_errors.get("vacation"):
            raise error
        return deepcopy(self.state.gmail_vacation)

    def set_vacation(self, values):
        if failure := self.state.failures.get("gmail-vacation"):
            raise failure
        self.state.gmail_vacation = deepcopy(values)
        if self.state.gmail_vacation_write_normalizer:
            self.state.gmail_vacation = self.state.gmail_vacation_write_normalizer(self.state.gmail_vacation)
        self.state.operations.append("gmail-vacation:set")
        return True

    def send_as(self):
        if error := self.state.read_errors.get("send_as"):
            raise error
        return deepcopy(self.state.send_as)

    def set_signature(self, send_as_email, html):
        if failure := self.state.failures.get(f"signature:{send_as_email}"):
            raise failure
        item = next(entry for entry in self.state.send_as if entry["sendAsEmail"] == send_as_email)
        item["signature"] = (
            self.state.gmail_signature_write_normalizer(html)
            if self.state.gmail_signature_write_normalizer
            else html
        )
        self.state.operations.append(f"gmail-signature:{send_as_email}")
        return deepcopy(item)

    def vacation_response(self):
        if error := self.state.read_errors.get("vacation"):
            raise error
        return deepcopy(self.state.vacation)

    def set_vacation_response(self, values):
        self.state.vacation = deepcopy(values)
        self.state.operations.append("vacation:set")
        return True

    def identities(self):
        if error := self.state.read_errors.get("identities"):
            raise error
        return deepcopy(self.state.identities)

    def set_identity_signatures(self, identity_id, text, html):
        if failure := self.state.failures.get(f"identity:{identity_id}"):
            raise failure
        identity = next(item for item in self.state.identities if item["id"] == identity_id)
        identity["textSignature"] = text
        identity["htmlSignature"] = html
        self.state.operations.append(f"signature:{identity_id}")
        return True


def endpoint(endpoint_type, username):
    if endpoint_type == "gmail_api":
        return Endpoint("gmail_api", account_id=1, username=username)
    if endpoint_type == "jmap":
        return Endpoint(
            "jmap",
            url=f"https://{username}.jmap.example.test",
            username=username,
            password="secret",
        )
    return Endpoint(
        "managesieve",
        host=f"{username}.sieve.example.test",
        username=username,
        password="secret",
    )


class Harness:
    def __init__(
        self,
        tmp_path,
        source_type="managesieve",
        dest_type="managesieve",
        source_state=None,
        dest_state=None,
        options=None,
        control=None,
    ):
        self.store = db.Store(tmp_path / "settings.db")
        self.job_id = self.store.create_job("settings test", {}, None)
        self.source_state = source_state or State()
        self.dest_state = dest_state or State()
        self.options = options or Options(
            verify=False,
            settings_filters=True,
            settings_vacation=True,
            settings_signatures=True,
        )
        self.control = control or RunControl()
        self.config = JobConfig(
            "settings test",
            {
                "settings": {
                    "source": endpoint(source_type, "source"),
                    "dest": endpoint(dest_type, "dest"),
                }
            },
            self.options,
        )
        self.logs = []

    def run(self):
        return SettingsMigration(
            self.store,
            self.job_id,
            self.config,
            self.control,
            log=lambda level, message: self.logs.append((level, message)),
            source_factory=lambda ep, _kind: FakeSettingsClient(self.source_state, ep),
            dest_factory=lambda ep, _kind: FakeSettingsClient(self.dest_state, ep),
        ).run()

    @property
    def task(self):
        return self.store.get_tasks(self.job_id)[0]


def test_settings_models_have_expected_fields():
    assert SieveScript("Rules", "keep;", True) == SieveScript(name="Rules", content="keep;", active=True)
    assert Vacation(True, "Away", "Text", "<p>HTML</p>", "start", "end").enabled
    assert Signature("a@example.test", "Alice", "Text", "<p>HTML</p>").email == "a@example.test"


def test_scripts_copy_inactive_first_activate_last_and_rerun_already(tmp_path):
    source = State(
        scripts=[
            {"name": "active", "content": "keep;\n", "active": True},
            {"name": "inactive", "content": "discard;\n", "active": False},
        ]
    )
    destination = State()
    h = Harness(
        tmp_path,
        source_state=source,
        dest_state=destination,
        options=Options(
            verify=False,
            settings_filters=True,
            settings_vacation=False,
            settings_signatures=False,
        ),
    )

    assert h.run().status == "completed"
    assert destination.operations == [
        "connect",
        "put:inactive",
        "put:active",
        "active:active",
    ]
    assert h.task["copied"] == 2
    assert h.run().status == "completed"
    assert h.task["copied"] == 0
    assert h.task["already"] == 2


def test_unreadable_source_script_fails_without_blocking_remaining_scripts(tmp_path):
    source = State(
        scripts=[
            {"name": "unreadable", "content": "broken;", "active": False},
            {"name": "readable", "content": "keep;", "active": False},
        ],
        read_errors={"script:unreadable": PermanentError("corrupt script")},
    )
    destination = State()
    h = Harness(
        tmp_path,
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_vacation=False, settings_signatures=False),
    )

    assert h.run().status == "completed_with_errors"
    assert [script["name"] for script in destination.scripts] == ["readable"]
    assert h.task["failed"] == 1
    assert h.task["copied"] == 1
    row = next(
        row
        for row in h.store.ledger_items(h.job_id, "settings", limit=None)
        if row["source_key"] == "sieve:unreadable"
    )
    assert row["status"] == db.FAILED
    assert "corrupt script" in row["error"]


def test_unreadable_source_script_preserves_ledger_destination_reference(tmp_path):
    source = State(scripts=[{"name": "rules", "content": "keep;", "active": False}])
    destination = State(scripts=[{"name": "rules", "content": "discard;", "active": False}])
    h = Harness(
        tmp_path,
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_vacation=False, settings_signatures=False),
    )

    assert h.run().status == "completed"
    source_key = "sieve:rules"
    row = next(
        row
        for row in h.store.ledger_items(h.job_id, "settings", limit=None)
        if row["source_key"] == source_key
    )
    assert row["dest_ref"] == "rules (migrated)"

    source.read_errors["script:rules"] = PermanentError("source script unreadable")
    assert h.run().status == "completed_with_errors"

    row = next(
        row
        for row in h.store.ledger_items(h.job_id, "settings", limit=None)
        if row["source_key"] == source_key
    )
    assert row["status"] == db.FAILED
    assert row["dest_ref"] == "rules (migrated)"


def test_manage_sieve_script_with_trailing_newline_is_already_on_rerun(tmp_path):
    source = State(scripts=[{"name": "rules", "content": "keep;\n", "active": False}])
    destination = State()
    h = Harness(
        tmp_path,
        source_type="jmap",
        dest_type="managesieve",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_vacation=False, settings_signatures=False),
    )

    assert h.run().status == "completed"
    assert destination.operations.count("put:rules") == 1

    assert h.run().status == "completed"
    assert h.task["already"] == 1
    assert h.task["copied"] == 0
    assert destination.operations.count("put:rules") == 1


def test_generated_managed_script_is_skipped_for_jmap_vacation_sources(tmp_path):
    source = State(
        capabilities={VACATIONRESPONSE},
        scripts=[
            {"id": "source-managed", "name": "managed", "content": "vacation;", "active": True},
            {"id": "source-rules", "name": "rules", "content": "keep;", "active": False},
        ],
    )
    destination = State(
        capabilities={VACATIONRESPONSE},
        scripts=[
            {"id": "destination-managed", "name": "managed", "content": "server-owned;", "active": True}
        ],
    )
    h = Harness(
        tmp_path,
        source_type="jmap",
        dest_type="jmap",
        source_state=source,
        dest_state=destination,
    )

    assert h.run().status == "completed"
    assert [script["name"] for script in destination.scripts] == ["managed", "rules"]
    assert destination.scripts[0]["content"] == "server-owned;"
    assert h.task["skipped"] == 2
    assert any("generated 'managed' vacation script" in message for _level, message in h.logs)


def test_equal_preexisting_script_is_already_without_claiming_ownership(tmp_path):
    source = State(scripts=[{"name": "rules", "content": "keep;", "active": False}])
    destination = State(scripts=[{"name": "rules", "content": "keep;", "active": False}])
    h = Harness(
        tmp_path,
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_vacation=False, settings_signatures=False),
    )
    h.store.ledger_mark(
        h.job_id,
        "settings",
        "sieve:rules",
        db.SKIPPED,
        dest_ref="existing-script-reference",
    )

    assert h.run().status == "completed"
    row = h.store.ledger_items(h.job_id, "settings", limit=None)[0]
    assert h.task["already"] == 1
    assert row["status"] == db.SKIPPED
    assert row["match_key"] is None
    assert row["dest_ref"] == "existing-script-reference"
    assert destination.operations.count("put:rules") == 0


def test_unowned_script_collision_uses_migrated_suffix(tmp_path):
    source = State(scripts=[{"name": "rules", "content": "keep;", "active": False}])
    destination = State(scripts=[{"name": "rules", "content": "discard;", "active": False}])
    h = Harness(
        tmp_path,
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_vacation=False, settings_signatures=False),
    )

    assert h.run().status == "completed"
    assert [script["name"] for script in destination.scripts] == ["rules", "rules (migrated)"]
    assert destination.scripts[0]["content"] == "discard;"
    assert destination.scripts[1]["content"] == "keep;"
    assert any("copying this script as 'rules (migrated)'" in message for _level, message in h.logs)


def test_unreadable_migrated_fallback_is_not_overwritten(tmp_path):
    source = State(scripts=[{"name": "rules", "content": "keep;", "active": False}])
    destination = State(
        scripts=[
            {"name": "rules", "content": "discard;", "active": False},
            {"name": "rules (migrated)", "content": "existing;", "active": False},
        ],
        read_errors={"script:rules (migrated)": PermanentError("corrupt fallback")},
    )
    h = Harness(
        tmp_path,
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_vacation=False, settings_signatures=False),
    )

    assert h.run().status == "completed_with_errors"
    assert destination.scripts[1]["content"] == "existing;"
    assert destination.operations.count("put:rules (migrated)") == 0
    assert h.task["failed"] == 1
    assert any("rules (migrated)" in message for _, message in h.logs)


def test_jmap_vacation_destination_never_receives_managed_script_name(tmp_path):
    source = State(scripts=[{"name": "managed", "content": "keep;", "active": False}])
    destination = State(capabilities={VACATIONRESPONSE})
    h = Harness(
        tmp_path,
        dest_type="jmap",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_vacation=False, settings_signatures=False),
    )

    assert h.run().status == "completed"
    assert [script["name"] for script in destination.scripts] == ["managed (migrated)"]


def test_ledger_owned_script_updates_in_place_when_source_changes(tmp_path):
    source = State(scripts=[{"name": "rules", "content": "keep;", "active": False}])
    destination = State()
    h = Harness(
        tmp_path,
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_vacation=False, settings_signatures=False),
    )

    assert h.run().status == "completed"
    destination.operations.clear()
    source.scripts[0]["content"] = "discard;\n"

    assert h.run().status == "completed"
    assert len(destination.scripts) == 1
    assert destination.scripts[0]["name"] == "rules"
    assert destination.scripts[0]["content"] == "discard;"
    assert destination.operations.count("put:rules") == 1
    assert h.task["copied"] == 1


def test_recovers_script_written_before_ledger_mark_and_updates_later(tmp_path):
    source = State(scripts=[{"name": "rules", "content": "old;", "active": False}])
    destination = State()
    h = Harness(
        tmp_path,
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_vacation=False, settings_signatures=False),
    )

    assert h.run().status == "completed"
    destination.operations.clear()
    destination.scripts[0]["content"] = "new;"
    source.scripts[0]["content"] = "new;"

    assert h.run().status == "completed"
    row = h.store.ledger_items(h.job_id, "settings", limit=None)[0]
    assert row["status"] == db.DONE
    assert row["match_key"] == SettingsMigration._digest("new;")
    assert h.task["already"] == 1
    assert destination.operations.count("put:rules") == 0

    source.scripts[0]["content"] = "third;"
    assert h.run().status == "completed"
    assert len(destination.scripts) == 1
    assert destination.scripts[0]["content"] == "third;"
    assert destination.operations.count("put:rules") == 1
    assert h.task["copied"] == 1


def test_edited_ledger_owned_script_is_not_overwritten(tmp_path):
    source = State(scripts=[{"name": "rules", "content": "keep;", "active": False}])
    destination = State()
    h = Harness(
        tmp_path,
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_vacation=False, settings_signatures=False),
    )

    h.run()
    destination.scripts[0]["content"] = "user-edit;"
    source.scripts[0]["content"] = "new-source;"

    assert h.run().status == "completed"
    assert destination.scripts[0]["content"] == "user-edit;"
    assert h.task["skipped"] == 1
    assert any("edited after this job copied it" in message for _level, message in h.logs)


def test_active_unowned_destination_script_is_preserved(tmp_path):
    source = State(scripts=[{"name": "rules", "content": "keep;", "active": True}])
    destination = State(scripts=[{"name": "user-active", "content": "fileinto;", "active": True}])
    h = Harness(
        tmp_path,
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_vacation=False, settings_signatures=False),
    )

    assert h.run().status == "completed"
    assert next(script for script in destination.scripts if script["name"] == "user-active")["active"]
    assert not next(script for script in destination.scripts if script["name"] == "rules")["active"]
    assert any("user-active" in message for _level, message in h.logs)


def test_script_server_rejection_fails_only_that_item(tmp_path):
    source = State(
        scripts=[
            {"name": "bad", "content": "bad;", "active": False},
            {"name": "good", "content": "keep;", "active": False},
        ]
    )
    destination = State(failures={"bad": PermanentError("unsupported extension")})
    h = Harness(
        tmp_path,
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_vacation=False, settings_signatures=False),
    )

    assert h.run().status == "completed_with_errors"
    assert h.task["failed"] == 1
    assert h.task["copied"] == 1
    assert [script["name"] for script in destination.scripts] == ["good"]
    assert any("unsupported extension" in message for _level, message in h.logs)


def test_dry_run_logs_would_copy_without_writing_scripts_or_ledger(tmp_path):
    source = State(scripts=[{"name": "rules", "content": "keep;", "active": True}])
    destination = State()
    h = Harness(
        tmp_path,
        source_state=source,
        dest_state=destination,
        options=Options(
            verify=False,
            dry_run=True,
            settings_filters=True,
            settings_vacation=False,
            settings_signatures=False,
        ),
    )

    assert h.run().status == "completed"
    assert destination.scripts == []
    assert h.store.ledger_items(h.job_id, "settings", limit=None) == []
    assert h.task["copied"] == 1
    assert any(message.startswith("Would copy") for _level, message in h.logs)
    assert any(message.startswith("Would activate") for _level, message in h.logs)


def test_dry_run_does_not_write_vacation_or_signature_settings(tmp_path):
    source = State(
        capabilities={VACATIONRESPONSE},
        scripts=[{"name": "rules", "content": "keep;", "active": False}],
        vacation={"isEnabled": True, "subject": "Away", "textBody": "Back soon"},
        identities=[
            {
                "id": "source-id",
                "email": "alice@example.org",
                "textSignature": "Regards",
            }
        ],
    )
    destination = State(
        capabilities={VACATIONRESPONSE},
        identities=[
            {
                "id": "destination-id",
                "email": "alice@example.org",
                "textSignature": "",
            }
        ],
    )
    h = Harness(
        tmp_path,
        source_type="jmap",
        dest_type="jmap",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, dry_run=True),
    )

    assert h.run().status == "completed"
    assert destination.scripts == []
    assert destination.vacation["isEnabled"] is False
    assert destination.identities[0]["textSignature"] == ""
    assert h.store.ledger_items(h.job_id, "settings", limit=None) == []
    assert h.task["copied"] == 3
    assert sum(message.startswith("Would") for _level, message in h.logs) == 3


@pytest.mark.parametrize(("reason", "status"), [("pause", "paused"), ("cancel", "cancelled")])
def test_pause_or_cancel_is_checked_between_script_items(tmp_path, reason, status):
    source = State(
        scripts=[
            {"name": "first", "content": "keep;", "active": False},
            {"name": "second", "content": "discard;", "active": False},
        ]
    )
    destination = State()
    control = RunControl()
    h = Harness(
        tmp_path,
        source_state=source,
        dest_state=destination,
        control=control,
        options=Options(verify=False, settings_vacation=False, settings_signatures=False),
    )
    destination.on_put = lambda _name: control.stop(reason)

    assert h.run().status == status
    assert [script["name"] for script in destination.scripts] == ["first"]
    assert h.task["copied"] == 1


def test_managesieve_source_vacation_is_copied_as_a_script_only(tmp_path):
    source = State(scripts=[{"name": "vacation-rule", "content": "keep;", "active": True}])
    destination = State()
    h = Harness(
        tmp_path,
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_filters=True, settings_signatures=False),
    )

    assert h.run().status == "completed"
    assert [script["name"] for script in destination.scripts] == ["vacation-rule"]
    assert h.task["total"] == 1


def test_vacation_read_failure_does_not_stop_script_or_signature_copy(tmp_path):
    source = State(
        capabilities={SIEVE, VACATIONRESPONSE},
        scripts=[{"name": "rules", "content": "keep;", "active": False}],
        identities=[
            {
                "id": "source-id",
                "email": "alice@example.org",
                "textSignature": "Regards",
            }
        ],
        read_errors={"vacation": PermanentError("vacation read rejected")},
    )
    destination = State(
        capabilities={SIEVE, VACATIONRESPONSE},
        identities=[
            {
                "id": "destination-id",
                "email": "alice@example.org",
                "textSignature": "",
            }
        ],
    )
    h = Harness(
        tmp_path,
        source_type="jmap",
        dest_type="jmap",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False),
    )

    assert h.run().status == "completed_with_errors"
    assert [script["name"] for script in destination.scripts] == ["rules"]
    assert destination.identities[0]["textSignature"] == "Regards"
    assert h.task["failed"] == 1
    assert h.task["copied"] == 2
    assert any("vacation read rejected" in message for _level, message in h.logs)


def test_jmap_vacation_copies_and_rerun_is_already(tmp_path):
    source = State(
        capabilities={VACATIONRESPONSE},
        vacation={
            "isEnabled": True,
            "subject": "Away",
            "textBody": "Back soon",
            "htmlBody": "<p>Back soon</p>",
            "fromDate": "2025-02-01T00:00:00Z",
            "toDate": "2025-02-05T00:00:00Z",
        },
    )
    destination = State(capabilities={VACATIONRESPONSE})
    h = Harness(
        tmp_path,
        source_type="jmap",
        dest_type="jmap",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_filters=False, settings_signatures=False),
    )

    assert h.run().status == "completed"
    assert destination.vacation == source.vacation
    assert h.task["copied"] == 1
    assert h.run().status == "completed"
    assert h.task["copied"] == 0
    assert h.task["already"] == 1
    assert destination.operations.count("vacation:set") == 1


def test_jmap_vacation_does_not_replace_an_active_sieve_filter(tmp_path):
    source = State(
        capabilities={VACATIONRESPONSE},
        vacation={"isEnabled": True, "subject": "Away"},
    )
    destination = State(
        capabilities={SIEVE, VACATIONRESPONSE},
        scripts=[{"name": "active-filter", "content": "keep;", "active": True}],
    )
    h = Harness(
        tmp_path,
        source_type="jmap",
        dest_type="jmap",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_filters=False, settings_signatures=False),
    )

    assert h.run().status == "completed"
    assert destination.operations.count("vacation:set") == 0
    assert h.task["skipped"] == 1
    assert any(
        "active-filter" in message and "Skipping vacation reply" in message for _level, message in h.logs
    )


def test_empty_disabled_vacation_is_skipped_without_prior_ownership(tmp_path):
    source = State(capabilities={VACATIONRESPONSE})
    destination = State(
        capabilities={VACATIONRESPONSE},
        vacation={"isEnabled": True, "subject": "User vacation"},
    )
    h = Harness(
        tmp_path,
        source_type="jmap",
        dest_type="jmap",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_filters=False, settings_signatures=False),
    )

    assert h.run().status == "completed"
    assert destination.vacation["subject"] == "User vacation"
    assert destination.operations.count("vacation:set") == 0
    assert h.task["skipped"] == 1


def test_disabling_previously_copied_jmap_vacation_propagates(tmp_path):
    source = State(
        capabilities={VACATIONRESPONSE},
        vacation={"isEnabled": True, "subject": "Away", "textBody": "Back soon"},
    )
    destination = State(capabilities={VACATIONRESPONSE})
    h = Harness(
        tmp_path,
        source_type="jmap",
        dest_type="jmap",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_filters=False, settings_signatures=False),
    )

    h.run()
    source.vacation = {
        "isEnabled": False,
        "subject": None,
        "textBody": None,
        "htmlBody": None,
        "fromDate": None,
        "toDate": None,
    }

    assert h.run().status == "completed"
    assert destination.vacation["isEnabled"] is False
    assert destination.vacation["subject"] is None
    assert destination.operations.count("vacation:set") == 2
    assert h.task["copied"] == 1


def test_managesieve_vacation_uses_mime_and_date_window_guards(tmp_path):
    source = State(
        capabilities={VACATIONRESPONSE},
        vacation={
            "isEnabled": True,
            "subject": "I'm away",
            "textBody": None,
            "htmlBody": "<p>Back soon</p>",
            "fromDate": "2025-02-01T00:00:00Z",
            "toDate": "2025-02-05T00:00:00Z",
        },
    )
    destination = State(capabilities={"vacation", "date", "relational"})
    h = Harness(
        tmp_path,
        source_type="jmap",
        dest_type="managesieve",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_filters=False, settings_signatures=False),
    )

    assert h.run().status == "completed"
    script = destination.scripts[0]
    assert script["name"] == "email-sync vacation"
    assert script["active"] is True
    assert '"date", "relational", "vacation"' in script["content"]
    from_guard = (
        'anyof(currentdate :zone "+0000" :value "gt" "date" "2025-02-01", '
        'allof(currentdate :zone "+0000" :is "date" "2025-02-01", '
        'currentdate :zone "+0000" :value "ge" "time" "00:00:00"))'
    )
    to_guard = (
        'anyof(currentdate :zone "+0000" :value "lt" "date" "2025-02-05", '
        'allof(currentdate :zone "+0000" :is "date" "2025-02-05", '
        'currentdate :zone "+0000" :value "le" "time" "00:00:00"))'
    )
    assert f"if allof({from_guard}, {to_guard})" in script["content"]
    assert ':subject "I\'m away" :days 7 :mime text:' in script["content"]
    assert "Content-Type: text/html" in script["content"]
    assert "\r\n.\r\n;" in script["content"]


def test_managesieve_vacation_omits_empty_subject_and_defaults_empty_body(tmp_path):
    source = State(
        capabilities={VACATIONRESPONSE},
        vacation={"isEnabled": True, "subject": "", "textBody": "", "htmlBody": ""},
    )
    destination = State(capabilities={"vacation"})
    h = Harness(
        tmp_path,
        source_type="jmap",
        dest_type="managesieve",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_filters=False, settings_signatures=False),
    )

    assert h.run().status == "completed"
    script = destination.scripts[0]["content"]
    assert "vacation :days 7" in script
    assert ":subject" not in script
    assert "I am away and will reply when I return." in script
    assert any(
        "Using default text for vacation reply" in message for level, message in h.logs if level == "info"
    )


@pytest.mark.parametrize(
    ("from_date", "to_date", "expected"),
    [
        (
            "2025-02-01T00:00:00Z",
            None,
            'if anyof(currentdate :zone "+0000" :value "gt" "date" "2025-02-01", '
            'allof(currentdate :zone "+0000" :is "date" "2025-02-01", '
            'currentdate :zone "+0000" :value "ge" "time" "00:00:00"))',
        ),
        (
            None,
            "2025-02-05T00:00:00Z",
            'if anyof(currentdate :zone "+0000" :value "lt" "date" "2025-02-05", '
            'allof(currentdate :zone "+0000" :is "date" "2025-02-05", '
            'currentdate :zone "+0000" :value "le" "time" "00:00:00"))',
        ),
        (
            "2025-02-01T23:30:15-05:00",
            "2025-02-05T20:15:10+02:00",
            'if allof(anyof(currentdate :zone "+0000" :value "gt" "date" "2025-02-02", '
            'allof(currentdate :zone "+0000" :is "date" "2025-02-02", '
            'currentdate :zone "+0000" :value "ge" "time" "04:30:15")), '
            'anyof(currentdate :zone "+0000" :value "lt" "date" "2025-02-05", '
            'allof(currentdate :zone "+0000" :is "date" "2025-02-05", '
            'currentdate :zone "+0000" :value "le" "time" "18:15:10")))',
        ),
    ],
)
def test_managesieve_vacation_date_guards_use_utc_fields(from_date, to_date, expected):
    script = SettingsMigration._generate_vacation_script(Vacation(True, from_date=from_date, to_date=to_date))

    assert expected in script


@pytest.mark.parametrize(
    "capabilities",
    [set(), {"vacation", "relational"}, {"vacation", "date"}],
)
def test_missing_managesieve_extensions_skip_vacation_safely(tmp_path, capabilities):
    source = State(
        capabilities={VACATIONRESPONSE},
        vacation={"isEnabled": True, "fromDate": "2025-02-01T00:00:00Z"},
    )
    destination = State(capabilities=capabilities)
    h = Harness(
        tmp_path,
        source_type="jmap",
        dest_type="managesieve",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_filters=False, settings_signatures=False),
    )

    assert h.run().status == "completed"
    assert destination.scripts == []
    assert h.task["skipped"] == 1
    assert any("Skipping vacation reply" in message for _level, message in h.logs)


def test_disabling_managesieve_vacation_deactivates_but_does_not_delete_script(tmp_path):
    source = State(
        capabilities={VACATIONRESPONSE},
        vacation={"isEnabled": True, "subject": "Away", "textBody": "Back soon"},
    )
    destination = State(capabilities={"vacation"})
    h = Harness(
        tmp_path,
        source_type="jmap",
        dest_type="managesieve",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_filters=False, settings_signatures=False),
    )

    h.run()
    source.vacation = {"isEnabled": False}

    assert h.run().status == "completed"
    assert len(destination.scripts) == 1
    assert destination.scripts[0]["active"] is False
    assert "active:" in destination.operations[-1]
    assert h.task["skipped"] == 0
    assert not any("edited after this job copied it" in message for _, message in h.logs)


def test_managesieve_vacation_does_not_displace_job_owned_active_filter(tmp_path):
    source = State(
        capabilities={SIEVE, VACATIONRESPONSE},
        scripts=[{"name": "filter", "content": "keep;", "active": True}],
        vacation={"isEnabled": True, "subject": "Away"},
    )
    destination = State(capabilities={"vacation"})
    h = Harness(
        tmp_path,
        source_type="jmap",
        dest_type="managesieve",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_signatures=False),
    )

    assert h.run().status == "completed"
    filter_script = next(script for script in destination.scripts if script["name"] == "filter")
    vacation_script = next(
        script for script in destination.scripts if script["name"] == "email-sync vacation"
    )
    assert filter_script["active"] is True
    assert vacation_script["active"] is False
    assert any("filter" in message and "remains inactive" in message for _, message in h.logs)


def test_managesieve_vacation_with_unsupported_date_extensions_is_deactivated(tmp_path):
    source = State(
        capabilities={VACATIONRESPONSE},
        vacation={"isEnabled": True, "fromDate": "2025-02-01T00:00:00Z"},
    )
    destination = State(capabilities={"vacation", "date", "relational"})
    h = Harness(
        tmp_path,
        source_type="jmap",
        dest_type="managesieve",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_filters=False, settings_signatures=False),
    )

    h.run()
    destination.capabilities.remove("date")

    assert h.run().status == "completed"
    assert destination.scripts[0]["active"] is False


def test_signatures_match_email_case_insensitively_and_update_only_signature_fields(tmp_path):
    source = State(
        identities=[
            {
                "id": "source-id",
                "email": "Alice@Example.org",
                "name": "Alice Source",
                "textSignature": "Plain",
                "htmlSignature": "<b>HTML</b>",
            }
        ]
    )
    destination = State(
        identities=[
            {
                "id": "dest-id",
                "email": "alice@example.org",
                "name": "Destination Name",
                "textSignature": "",
                "htmlSignature": None,
            }
        ]
    )
    h = Harness(
        tmp_path,
        source_type="jmap",
        dest_type="jmap",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_filters=False, settings_vacation=False),
    )

    assert h.run().status == "completed"
    assert destination.identities[0]["name"] == "Destination Name"
    assert destination.identities[0]["email"] == "alice@example.org"
    assert destination.identities[0]["textSignature"] == "Plain"
    assert destination.identities[0]["htmlSignature"] == "<b>HTML</b>"
    assert h.task["copied"] == 1


def test_duplicate_source_signature_emails_collapse_or_skip_as_a_group(tmp_path):
    source = State(
        identities=[
            {
                "id": "source-a-1",
                "email": "Alice@Example.org",
                "textSignature": "First",
            },
            {
                "id": "source-a-2",
                "email": "alice@example.org",
                "textSignature": "Different",
            },
            {
                "id": "source-b-1",
                "email": "Bob@Example.org",
                "textSignature": "Regards",
            },
            {
                "id": "source-b-2",
                "email": "bob@example.org",
                "textSignature": "Regards",
            },
        ]
    )
    destination = State(
        identities=[
            {
                "id": "dest-a",
                "email": "alice@example.org",
                "textSignature": "Keep me",
            },
            {
                "id": "dest-b",
                "email": "bob@example.org",
                "textSignature": "",
            },
        ]
    )
    h = Harness(
        tmp_path,
        source_type="jmap",
        dest_type="jmap",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_filters=False, settings_vacation=False),
    )

    assert h.run().status == "completed"
    assert destination.identities[0]["textSignature"] == "Keep me"
    assert destination.identities[1]["textSignature"] == "Regards"
    assert destination.operations.count("signature:dest-b") == 1
    assert h.task["total"] == 2
    assert h.task["copied"] == 1
    assert h.task["skipped"] == 1
    assert sum("different signatures" in message for _, message in h.logs) == 1


def test_single_identity_signature_fallback_is_logged(tmp_path):
    source = State(
        identities=[
            {
                "id": "source-id",
                "email": "old@example.org",
                "name": "Alice",
                "textSignature": "Plain",
            }
        ]
    )
    destination = State(
        identities=[
            {
                "id": "dest-id",
                "email": "new@example.org",
                "name": "Alice",
                "textSignature": "",
            }
        ]
    )
    h = Harness(
        tmp_path,
        source_type="jmap",
        dest_type="jmap",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_filters=False, settings_vacation=False),
    )

    assert h.run().status == "completed"
    assert destination.identities[0]["textSignature"] == "Plain"
    assert any("because each account has one identity" in message for _level, message in h.logs)


def test_unmatched_signature_is_skipped_without_creating_identity(tmp_path):
    source = State(
        identities=[
            {
                "id": "source-id",
                "email": "alice@example.org",
                "textSignature": "Plain",
            }
        ]
    )
    destination = State(
        identities=[
            {"id": "dest-1", "email": "one@example.org"},
            {"id": "dest-2", "email": "two@example.org"},
        ]
    )
    h = Harness(
        tmp_path,
        source_type="jmap",
        dest_type="jmap",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_filters=False, settings_vacation=False),
    )

    assert h.run().status == "completed"
    assert len(destination.identities) == 2
    assert h.task["skipped"] == 1
    assert any("no destination identity matches" in message for _level, message in h.logs)


def test_managesieve_signatures_are_skipped_with_one_warning(tmp_path):
    source = State(
        identities=[
            {"id": "one", "email": "one@example.org", "textSignature": "One"},
            {"id": "two", "email": "two@example.org", "textSignature": "Two"},
        ]
    )
    h = Harness(
        tmp_path,
        source_type="jmap",
        dest_type="managesieve",
        source_state=source,
        options=Options(verify=False, settings_filters=False, settings_vacation=False),
    )

    assert h.run().status == "completed"
    warnings = [message for level, message in h.logs if level == "warning"]
    assert len(warnings) == 1
    assert "ManageSieve cannot store signatures" in warnings[0]
    assert h.task["skipped"] == 2


def test_signature_failure_does_not_stop_remaining_signatures(tmp_path):
    source = State(
        identities=[
            {"id": "source-1", "email": "one@example.org", "textSignature": "One"},
            {"id": "source-2", "email": "two@example.org", "textSignature": "Two"},
        ]
    )
    destination = State(
        identities=[
            {"id": "dest-1", "email": "one@example.org", "textSignature": ""},
            {"id": "dest-2", "email": "two@example.org", "textSignature": ""},
        ],
        failures={"identity:dest-1": PermanentError("identity update rejected")},
    )
    h = Harness(
        tmp_path,
        source_type="jmap",
        dest_type="jmap",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_filters=False, settings_vacation=False),
    )

    assert h.run().status == "completed_with_errors"
    assert destination.identities[0]["textSignature"] == ""
    assert destination.identities[1]["textSignature"] == "Two"
    assert h.task["failed"] == 1
    assert h.task["copied"] == 1


def test_gmail_to_gmail_filters_map_labels_and_rerun_already(tmp_path):
    source = State(
        filters=[
            {
                "id": "source-filter",
                "criteria": {"from": "alice@example.org"},
                "action": {"addLabelIds": ["Label_1", "STARRED"]},
            }
        ],
        labels=[{"id": "Label_1", "name": "Projects", "type": "user"}],
    )
    destination = State()
    h = Harness(
        tmp_path,
        source_type="gmail_api",
        dest_type="gmail_api",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_vacation=False, settings_signatures=False),
    )

    assert h.run().status == "completed"
    assert destination.labels == [{"id": "Label_1", "name": "Projects", "type": "user"}]
    assert destination.filters == [
        {
            "id": "filter-1",
            "criteria": {"from": "alice@example.org"},
            "action": {"addLabelIds": ["Label_1", "STARRED"]},
        }
    ]
    assert h.task["copied"] == 1

    assert h.run().status == "completed"
    assert h.task["copied"] == 0
    assert h.task["already"] == 1
    assert len(destination.filters) == 1
    assert destination.operations.count("label:create:Projects") == 1


def test_gmail_to_gmail_filter_with_multiple_user_labels_is_skipped(tmp_path):
    source = State(
        filters=[
            {
                "id": "source-filter",
                "criteria": {"from": "alice@example.org"},
                "action": {"addLabelIds": ["Label_1", "Label_2"]},
            }
        ],
        labels=[
            {"id": "Label_1", "name": "Projects", "type": "user"},
            {"id": "Label_2", "name": "Invoices", "type": "user"},
        ],
    )
    destination = State()
    h = Harness(
        tmp_path,
        source_type="gmail_api",
        dest_type="gmail_api",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_vacation=False, settings_signatures=False),
    )

    assert h.run().status == "completed"
    assert h.task["skipped"] == 1
    assert h.task["copied"] == 0
    assert destination.filters == []
    assert destination.labels == []
    assert any("Gmail filters can apply only one user label" in message for _level, message in h.logs)


@pytest.mark.parametrize("destination_change", ["edited", "deleted"])
def test_gmail_filter_skip_paths_do_not_create_labels(tmp_path, destination_change):
    source = State(
        filters=[
            {
                "id": "source-filter",
                "criteria": {"from": "alice@example.org"},
                "action": {"addLabelIds": ["Label_1"]},
            }
        ],
        labels=[{"id": "Label_1", "name": "Projects", "type": "user"}],
    )
    destination = State()
    h = Harness(
        tmp_path,
        source_type="gmail_api",
        dest_type="gmail_api",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_vacation=False, settings_signatures=False),
    )
    assert h.run().status == "completed"
    label_creates = sum(operation.startswith("label:create:") for operation in destination.operations)

    source.labels.append({"id": "Label_2", "name": "New Projects", "type": "user"})
    source.filters[0]["action"]["addLabelIds"] = ["Label_2"]
    if destination_change == "edited":
        destination.filters[0]["criteria"]["from"] = "user@example.org"
    else:
        destination.filters.clear()
    h.logs.clear()

    assert h.run().status == "completed"
    assert h.task["skipped"] == 1
    assert sum(operation.startswith("label:create:") for operation in destination.operations) == label_creates
    assert not any(label["name"] == "New Projects" for label in destination.labels)


@pytest.mark.parametrize(
    ("mapped_name", "reason"),
    [
        ("", "folder mapping removed all Gmail filter actions"),
        ("@archive", "label maps to a special folder"),
    ],
)
def test_gmail_filter_folder_map_can_drop_or_skip_labels(tmp_path, mapped_name, reason):
    source = State(
        filters=[
            {
                "id": "source-filter",
                "criteria": {"from": "alice@example.org"},
                "action": {"addLabelIds": ["Label_1"]},
            }
        ],
        labels=[{"id": "Label_1", "name": "Projects", "type": "user"}],
    )
    destination = State()
    h = Harness(
        tmp_path,
        source_type="gmail_api",
        dest_type="gmail_api",
        source_state=source,
        dest_state=destination,
        options=Options(
            verify=False,
            settings_vacation=False,
            settings_signatures=False,
            folder_map={"Projects": mapped_name},
        ),
    )

    assert h.run().status == "completed"
    assert h.task["skipped"] == 1
    assert destination.filters == []
    assert destination.labels == []
    assert any(reason in message for _level, message in h.logs)


def test_gmail_filter_uses_create_response_digest_after_server_normalization(tmp_path):
    source = State(
        filters=[
            {
                "id": "source-filter",
                "criteria": {"query": "from:alice@example.org "},
                "action": {"addLabelIds": ["STARRED"]},
            }
        ]
    )
    destination = State(
        filter_write_normalizer=lambda item: {
            **item,
            "criteria": {**item["criteria"], "query": item["criteria"]["query"].strip()},
        }
    )
    h = Harness(
        tmp_path,
        source_type="gmail_api",
        dest_type="gmail_api",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_vacation=False, settings_signatures=False),
    )

    assert h.run().status == "completed"
    assert destination.filters[0]["criteria"]["query"] == "from:alice@example.org"
    h.logs.clear()

    assert h.run().status == "completed"
    assert h.task["copied"] == 0
    assert h.task["already"] == 1
    assert destination.operations.count("filter:create:filter-1") == 1
    assert not any("was edited" in message for _level, message in h.logs)


def test_gmail_vacation_uses_post_write_digest_after_html_normalization(tmp_path):
    source = State(
        gmail_vacation={
            "enableAutoReply": True,
            "responseSubject": "Away",
            "responseBodyHtml": "<div>Back soon</div>",
        }
    )
    destination = State(
        gmail_vacation_write_normalizer=lambda values: {
            **values,
            "responseBodyHtml": values["responseBodyHtml"].replace("<div>", "<p>").replace("</div>", "</p>"),
        }
    )
    h = Harness(
        tmp_path,
        source_type="gmail_api",
        dest_type="gmail_api",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_filters=False, settings_signatures=False),
    )

    assert h.run().status == "completed"
    assert destination.gmail_vacation["responseBodyHtml"] == "<p>Back soon</p>"
    h.logs.clear()

    assert h.run().status == "completed"
    assert h.task["copied"] == 0
    assert h.task["already"] == 1
    assert destination.operations.count("gmail-vacation:set") == 1
    assert not any("was edited" in message for _level, message in h.logs)


def test_gmail_signature_uses_patch_response_digest_after_server_normalization(tmp_path):
    source = State(
        send_as=[
            {
                "sendAsEmail": "alice@example.org",
                "signature": "<div>Regards</div>",
            }
        ]
    )
    destination = State(
        send_as=[
            {
                "sendAsEmail": "alice@example.org",
                "signature": "",
            }
        ],
        gmail_signature_write_normalizer=lambda html: html.replace("<div>", "<p>").replace("</div>", "</p>"),
    )
    h = Harness(
        tmp_path,
        source_type="gmail_api",
        dest_type="gmail_api",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_filters=False, settings_vacation=False),
    )

    assert h.run().status == "completed"
    assert destination.send_as[0]["signature"] == "<p>Regards</p>"
    h.logs.clear()

    assert h.run().status == "completed"
    assert h.task["copied"] == 0
    assert h.task["already"] == 1
    assert destination.operations.count("gmail-signature:alice@example.org") == 1
    assert not any("edited" in message.casefold() for _level, message in h.logs)


def test_gmail_filter_replacement_creates_before_deleting_owned_filter(tmp_path):
    source = State(
        filters=[
            {
                "id": "source-filter",
                "criteria": {"from": "old@example.org"},
                "action": {},
            }
        ]
    )
    destination = State()
    h = Harness(
        tmp_path,
        source_type="gmail_api",
        dest_type="gmail_api",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_vacation=False, settings_signatures=False),
    )
    assert h.run().status == "completed"
    old_id = destination.filters[0]["id"]
    source.filters[0]["criteria"]["from"] = "new@example.org"

    assert h.run().status == "completed"
    assert len(destination.filters) == 1
    assert destination.filters[0]["criteria"] == {"from": "new@example.org"}
    operations = destination.operations
    create_new = operations.index("filter:create:filter-2")
    delete_old = operations.index(f"filter:delete:{old_id}")
    assert create_new < delete_old


@pytest.mark.parametrize("selected_is_owned", [False, True])
def test_gmail_filter_deletes_unchanged_owned_copy_when_equal_filter_exists(tmp_path, selected_is_owned):
    source = State(filters=[{"id": "source-filter", "criteria": {"from": "old@example.org"}, "action": {}}])
    destination = State()
    h = Harness(
        tmp_path,
        source_type="gmail_api",
        dest_type="gmail_api",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_vacation=False, settings_signatures=False),
    )

    assert h.run().status == "completed"
    old_id = destination.filters[0]["id"]
    source.filters[0]["criteria"]["from"] = "new@example.org"
    selected = {"id": "selected-filter", "criteria": {"from": "new@example.org"}, "action": {}}
    destination.filters.append(selected)
    selected_digest = SettingsMigration._gmail_filter_digest(selected, {})
    if selected_is_owned:
        h.store.ledger_mark(
            h.job_id,
            "settings",
            "gmail-filter:other",
            db.DONE,
            match_key=f"{selected_digest}:{selected_digest}",
            dest_ref=selected["id"],
        )

    assert h.run().status == "completed"

    assert destination.filters == [selected]
    assert destination.operations.count(f"filter:delete:{old_id}") == 1
    assert h.task["already"] == 1
    row = next(
        row
        for row in h.store.ledger_items(h.job_id, "settings", limit=None)
        if row["source_key"] == "gmail-filter:source-filter"
    )
    if selected_is_owned:
        selected_owner = next(
            row
            for row in h.store.ledger_items(h.job_id, "settings", limit=None)
            if row["source_key"] == "gmail-filter:other"
        )
        assert selected_owner["dest_ref"] == selected["id"]
        assert selected_owner["match_key"] == f"{selected_digest}:{selected_digest}"
    assert row["dest_ref"] is None
    assert row["match_key"] is None


def test_identical_source_gmail_filters_do_not_share_destination_ownership(tmp_path):
    source = State(
        filters=[
            {"id": "filter-a", "criteria": {"from": "same@example.org"}, "action": {}},
            {"id": "filter-b", "criteria": {"from": "same@example.org"}, "action": {}},
        ]
    )
    destination = State()
    h = Harness(
        tmp_path,
        source_type="gmail_api",
        dest_type="gmail_api",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_vacation=False, settings_signatures=False),
    )

    assert h.run().status == "completed"
    assert len(destination.filters) == 1
    rows = {row["source_key"]: row for row in h.store.ledger_items(h.job_id, "settings", limit=None)}
    assert rows["gmail-filter:filter-a"]["dest_ref"] == destination.filters[0]["id"]
    assert rows["gmail-filter:filter-b"]["dest_ref"] is None

    source.filters[0]["criteria"]["from"] = "changed@example.org"
    assert h.run().status == "completed"

    rows = {row["source_key"]: row for row in h.store.ledger_items(h.job_id, "settings", limit=None)}
    assert len(destination.filters) == 2
    assert rows["gmail-filter:filter-a"]["dest_ref"] != rows["gmail-filter:filter-b"]["dest_ref"]
    assert {row["dest_ref"] for key, row in rows.items() if key.startswith("gmail-filter:")} == {
        item["id"] for item in destination.filters
    }


def test_gmail_filter_dry_run_logs_deletion_when_equal_filter_exists(tmp_path):
    source = State(filters=[{"id": "source-filter", "criteria": {"from": "old@example.org"}, "action": {}}])
    destination = State()
    h = Harness(
        tmp_path,
        source_type="gmail_api",
        dest_type="gmail_api",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_vacation=False, settings_signatures=False),
    )

    assert h.run().status == "completed"
    old_id = destination.filters[0]["id"]
    destination.operations.clear()
    source.filters[0]["criteria"]["from"] = "new@example.org"
    selected = {"id": "selected-filter", "criteria": {"from": "new@example.org"}, "action": {}}
    destination.filters.append(selected)
    h.options.dry_run = True

    assert h.run().status == "completed"

    assert {item["id"] for item in destination.filters} == {old_id, selected["id"]}
    assert not any(operation.startswith("filter:delete:") for operation in destination.operations)
    assert any("Would delete" in message for _level, message in h.logs)


@pytest.mark.parametrize("destination_change", ["edited", "deleted"])
def test_gmail_filter_does_not_recreate_deleted_or_overwrite_edited_owned_filter(
    tmp_path, destination_change
):
    source = State(filters=[{"id": "source-filter", "criteria": {"from": "old@example.org"}, "action": {}}])
    destination = State()
    h = Harness(
        tmp_path,
        source_type="gmail_api",
        dest_type="gmail_api",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_vacation=False, settings_signatures=False),
    )
    assert h.run().status == "completed"
    if destination_change == "edited":
        destination.filters[0]["criteria"]["from"] = "user@example.org"
    else:
        destination.filters.clear()
    source.filters[0]["criteria"]["from"] = "new@example.org"

    assert h.run().status == "completed"
    assert h.task["skipped"] == 1
    if destination_change == "edited":
        assert destination.filters[0]["criteria"] == {"from": "user@example.org"}
    else:
        assert destination.filters == []


def test_gmail_filters_translate_to_one_sieve_script_and_count_each_filter(tmp_path):
    source = State(
        filters=[
            {
                "id": "valid",
                "criteria": {"from": "alice@example.org"},
                "action": {"addLabelIds": ["Label_1"]},
            },
            {
                "id": "forward",
                "criteria": {"from": "bob@example.org"},
                "action": {"forward": "other@example.org"},
            },
        ],
        labels=[{"id": "Label_1", "name": "Projects", "type": "user"}],
    )
    destination = State(capabilities={"copy", "fileinto"})
    h = Harness(
        tmp_path,
        source_type="gmail_api",
        dest_type="managesieve",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_vacation=False, settings_signatures=False),
    )

    assert h.run().status == "completed"
    assert [script["name"] for script in destination.scripts] == ["email-sync gmail filters"]
    assert "Projects" in destination.scripts[0]["content"]
    assert h.task["total"] == 2
    assert h.task["copied"] == 1
    assert h.task["skipped"] == 1


def test_sieve_rules_translate_to_gmail_and_create_label(tmp_path):
    source = State(
        scripts=[
            {
                "name": "rules",
                "content": (
                    'require ["fileinto"];\n'
                    'if header :contains "from" "alice@example.org" {\n'
                    '  fileinto "Projects";\n'
                    "}\n"
                ),
                "active": True,
            }
        ]
    )
    destination = State()
    h = Harness(
        tmp_path,
        source_type="managesieve",
        dest_type="gmail_api",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_vacation=False, settings_signatures=False),
    )

    assert h.run().status == "completed"
    assert destination.labels == [{"id": "Label_1", "name": "Projects", "type": "user"}]
    assert len(destination.filters) == 1
    assert "alice@example.org" in destination.filters[0]["criteria"]["query"]
    assert destination.filters[0]["action"] == {
        "addLabelIds": ["Label_1"],
        "removeLabelIds": ["INBOX"],
    }
    assert h.task["copied"] == 1


def test_gmail_vacation_round_trips_restrictions_and_epoch_milliseconds(tmp_path):
    source = State(
        gmail_vacation={
            "enableAutoReply": True,
            "responseSubject": "Away",
            "responseBodyPlainText": "Back soon",
            "responseBodyHtml": "",
            "startTime": "1738368000123",
            "endTime": "1738454400000",
            "restrictToContacts": True,
            "restrictToDomain": False,
        }
    )
    destination = State()
    h = Harness(
        tmp_path,
        source_type="gmail_api",
        dest_type="gmail_api",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_filters=False, settings_signatures=False),
    )

    assert h.run().status == "completed"
    assert destination.gmail_vacation == source.gmail_vacation
    assert h.task["copied"] == 1
    assert h.run().status == "completed"
    assert h.task["already"] == 1


def test_gmail_vacation_dates_convert_to_jmap_and_active_filter_is_preserved(tmp_path):
    source = State(
        gmail_vacation={
            "enableAutoReply": True,
            "responseSubject": "Away",
            "responseBodyPlainText": "Back soon",
            "startTime": "1738368000000",
            "endTime": "1738454400000",
        }
    )
    destination = State(
        capabilities={SIEVE, VACATIONRESPONSE},
        scripts=[{"name": "active-filter", "content": "keep;", "active": True}],
    )
    h = Harness(
        tmp_path,
        source_type="gmail_api",
        dest_type="jmap",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_filters=False, settings_signatures=False),
    )

    assert h.run().status == "completed"
    assert destination.vacation["isEnabled"] is False
    assert destination.operations.count("vacation:set") == 0
    assert h.task["skipped"] == 1
    assert any("active-filter" in message for _, message in h.logs)


def test_restricted_gmail_vacation_is_skipped_on_non_gmail_destination(tmp_path):
    source = State(
        gmail_vacation={
            "enableAutoReply": True,
            "responseSubject": "Away",
            "responseBodyPlainText": "Back soon",
            "restrictToContacts": True,
        }
    )
    destination = State(capabilities={"vacation"})
    h = Harness(
        tmp_path,
        source_type="gmail_api",
        dest_type="managesieve",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_filters=False, settings_signatures=False),
    )

    assert h.run().status == "completed"
    assert destination.scripts == []
    assert h.task["skipped"] == 1
    assert any("sender restrictions" in message for _, message in h.logs)


def test_gmail_signature_converts_html_to_text_and_updates_matching_jmap_identity(tmp_path):
    source = State(
        send_as=[
            {
                "sendAsEmail": "Alice@Example.org",
                "displayName": "Alice",
                "signature": "<p>Hello</p><p>World</p>",
            }
        ]
    )
    destination = State(
        identities=[
            {
                "id": "dest-id",
                "email": "alice@example.org",
                "textSignature": "",
                "htmlSignature": "",
            }
        ]
    )
    h = Harness(
        tmp_path,
        source_type="gmail_api",
        dest_type="jmap",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_filters=False, settings_vacation=False),
    )

    assert h.run().status == "completed"
    assert destination.identities[0]["textSignature"] == "Hello\nWorld"
    assert destination.identities[0]["htmlSignature"] == "<p>Hello</p><p>World</p>"


def test_jmap_signature_uses_primary_gmail_send_as_when_email_does_not_match(tmp_path):
    source = State(
        identities=[
            {
                "id": "source-id",
                "email": "old@example.org",
                "textSignature": "Regards",
                "htmlSignature": "",
            }
        ]
    )
    destination = State(
        send_as=[
            {
                "sendAsEmail": "primary@example.org",
                "isPrimary": True,
                "signature": "",
            }
        ]
    )
    h = Harness(
        tmp_path,
        source_type="jmap",
        dest_type="gmail_api",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_filters=False, settings_vacation=False),
    )

    assert h.run().status == "completed"
    assert destination.send_as[0]["signature"] == "Regards"
    assert any("Mapping the only source identity" in message for _, message in h.logs)


def test_gmail_duplicate_source_signatures_skip_conflicting_email_once(tmp_path):
    source = State(
        send_as=[
            {"sendAsEmail": "alice@example.org", "signature": "<b>First</b>"},
            {"sendAsEmail": "Alice@Example.org", "signature": "<b>Second</b>"},
        ]
    )
    destination = State(
        identities=[
            {
                "id": "dest-id",
                "email": "alice@example.org",
                "textSignature": "Keep",
                "htmlSignature": "",
            }
        ]
    )
    h = Harness(
        tmp_path,
        source_type="gmail_api",
        dest_type="jmap",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_filters=False, settings_vacation=False),
    )

    assert h.run().status == "completed"
    assert destination.identities[0]["textSignature"] == "Keep"
    assert h.task["total"] == 1
    assert h.task["skipped"] == 1
    assert sum("different signatures" in message for _, message in h.logs) == 1


def test_gmail_filter_orphan_is_retained_and_warned(tmp_path):
    source = State(filters=[{"id": "source-filter", "criteria": {"from": "alice@example.org"}, "action": {}}])
    destination = State()
    h = Harness(
        tmp_path,
        source_type="gmail_api",
        dest_type="gmail_api",
        source_state=source,
        dest_state=destination,
        options=Options(verify=False, settings_vacation=False, settings_signatures=False),
    )
    assert h.run().status == "completed"
    copied_id = destination.filters[0]["id"]
    source.filters.clear()

    assert h.run().status == "completed"
    assert destination.filters[0]["id"] == copied_id
    assert any("no longer exists" in message for _, message in h.logs)
