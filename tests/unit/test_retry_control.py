import re
import threading
import time

import pytest

from emailsync.errors import (
    AuthError,
    DailyLimitError,
    PermanentError,
    RunStopped,
    ThrottledError,
    TransientError,
    backoff,
    throttle_backoff,
)
from emailsync.jobs.control import RunControl, TaskResult
from emailsync.jobs.retry import (
    DAILY_LIMIT_FALLBACK_WAITS,
    DAILY_LIMIT_MAX_SECONDS,
    DAILY_LIMIT_REASON,
    DAILY_LIMIT_WAIT_SECONDS,
    MAX_ATTEMPTS,
    MAX_THROTTLES,
    daily_limit_warning,
    retry_call,
)


def test_task_result_retryable_preserves_existing_equality_and_repr():
    result = TaskResult("completed", retryable=2)

    assert tuple(result) == ("completed", None)
    assert result == TaskResult("completed")
    assert repr(result) == "TaskResult(status='completed', error=None)"


class Reconnectable:
    def __init__(self):
        self.reconnects = 0

    def reconnect(self):
        self.reconnects += 1


class NoWaitControl:
    def __init__(self):
        self.stopped = False
        self.aborted = False
        self.throttles = []

    def wait_throttle(self, _on_wait=None):
        return self.stopped

    def throttle(self, seconds, reason=None):
        self.throttles.append(seconds)

    def sleep(self, _seconds):
        return self.stopped


def test_retry_reconnects_on_transient_error(monkeypatch):
    control = RunControl()
    connection = Reconnectable()
    monkeypatch.setattr("emailsync.jobs.retry.backoff", lambda _attempt: 0)
    calls = 0

    def operation():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TransientError("temporary")
        return "ok"

    assert retry_call(operation, control, connection=connection) == "ok"
    assert calls == 2
    assert connection.reconnects == 1


def test_daily_limit_reconnects_and_resets_transient_attempt_budget(monkeypatch):
    control = NoWaitControl()
    connection = Reconnectable()
    monkeypatch.setattr("emailsync.jobs.retry.backoff", lambda _attempt: 0)
    monkeypatch.setattr("emailsync.jobs.retry.random.uniform", lambda low, _high: low)
    calls = 0
    reconnect_counts = []

    def operation():
        nonlocal calls
        calls += 1
        reconnect_counts.append(connection.reconnects)
        if calls <= 6 or 7 < calls <= 13:
            raise TransientError("temporary")
        if calls == 7:
            raise DailyLimitError("daily limit")
        return "ok"

    assert retry_call(operation, control, connection=connection) == "ok"

    assert calls == 14
    assert reconnect_counts[7] == reconnect_counts[6] + 1
    assert connection.reconnects == 13
    assert control.throttles == [DAILY_LIMIT_WAIT_SECONDS]


def test_throttle_retries_without_reconnect_or_attempt_failure():
    control = NoWaitControl()
    calls = 0

    def operation():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ThrottledError("slow down", 0)
        return "ok"

    assert retry_call(operation, control) == "ok"
    assert calls == 2


def test_daily_limit_waits_separately_from_generic_throttle_budget(monkeypatch):
    control = NoWaitControl()
    monkeypatch.setattr("emailsync.jobs.retry.random.uniform", lambda low, _high: low)
    calls = 0

    def operation():
        nonlocal calls
        calls += 1
        if calls <= MAX_THROTTLES - 1:
            raise ThrottledError("slow down", 0)
        if calls <= MAX_THROTTLES + 1:
            raise DailyLimitError("daily limit")
        if calls == MAX_THROTTLES + 2:
            raise ThrottledError("slow down", 0)
        return "ok"

    assert retry_call(operation, control) == "ok"
    assert calls == MAX_THROTTLES + 3
    assert control.throttles.count(DAILY_LIMIT_WAIT_SECONDS) == 2


def test_daily_limit_warning_shows_automatic_resume_time():
    assert re.fullmatch(
        r"Mail: daily limit reached on the server; resuming automatically at \d{2}:\d{2}",
        daily_limit_warning("Mail", 0),
    )


def test_daily_limit_retries_after_a_few_hourly_waits(monkeypatch):
    control = NoWaitControl()
    monkeypatch.setattr("emailsync.jobs.retry.random.uniform", lambda low, _high: low)
    calls = 0
    notices = []

    def operation():
        nonlocal calls
        calls += 1
        if calls <= 3:
            raise DailyLimitError("daily limit")
        return "ok"

    assert (
        retry_call(
            operation,
            control,
            on_throttle=lambda delay, error: notices.append((delay, error)),
        )
        == "ok"
    )
    assert control.throttles == [DAILY_LIMIT_WAIT_SECONDS] * 3
    assert [delay for delay, _error in notices] == [DAILY_LIMIT_WAIT_SECONDS] * 3


def test_daily_limit_honors_longer_retry_after(monkeypatch):
    control = NoWaitControl()
    monkeypatch.setattr("emailsync.jobs.retry.random.uniform", lambda low, _high: low)

    def operation():
        if not control.throttles:
            raise DailyLimitError("daily limit", 7200)
        return "ok"

    assert retry_call(operation, control) == "ok"
    assert control.throttles == [7200]


def test_daily_limit_raises_after_48_waits(monkeypatch):
    control = NoWaitControl()
    monkeypatch.setattr("emailsync.jobs.retry.random.uniform", lambda low, _high: low)

    def operation():
        raise DailyLimitError("daily limit")

    with pytest.raises(DailyLimitError):
        retry_call(operation, control)

    assert DAILY_LIMIT_FALLBACK_WAITS == 48
    assert control.throttles == [DAILY_LIMIT_WAIT_SECONDS] * DAILY_LIMIT_FALLBACK_WAITS


def test_daily_limit_window_expires_across_calls(monkeypatch):
    class NoWaitRunControl(RunControl):
        def __init__(self):
            super().__init__()
            self.throttles = []

        def wait_throttle(self, _on_wait=None):
            return self.stopped or self.aborted

        def throttle(self, seconds, reason=None):
            self.throttles.append(seconds)
            return super().throttle(seconds, reason)

    now = [100.0]
    monkeypatch.setattr("emailsync.jobs.control.time.monotonic", lambda: now[0])
    monkeypatch.setattr("emailsync.jobs.retry.random.uniform", lambda low, _high: low)
    monkeypatch.setattr("emailsync.jobs.retry.backoff", lambda _attempt: 0)
    control = NoWaitRunControl()
    calls = 0

    def first_call():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise DailyLimitError("daily limit")
        raise PermanentError("stop after one wait")

    with pytest.raises(PermanentError):
        retry_call(first_call, control)

    assert control.throttles == [DAILY_LIMIT_WAIT_SECONDS]
    now[0] += DAILY_LIMIT_MAX_SECONDS + 1
    calls = 0

    def second_call():
        nonlocal calls
        calls += 1
        raise DailyLimitError("daily limit")

    with pytest.raises(DailyLimitError):
        retry_call(second_call, control)

    assert calls == 1
    assert control.throttles == [DAILY_LIMIT_WAIT_SECONDS]


def test_daily_limit_window_resets_after_success(monkeypatch):
    class NoWaitRunControl(RunControl):
        def __init__(self):
            super().__init__()
            self.throttles = []

        def wait_throttle(self, _on_wait=None):
            return self.stopped or self.aborted

        def throttle(self, seconds, reason=None):
            self.throttles.append(seconds)
            return super().throttle(seconds, reason)

    now = [100.0]
    monkeypatch.setattr("emailsync.jobs.control.time.monotonic", lambda: now[0])
    monkeypatch.setattr("emailsync.jobs.retry.random.uniform", lambda low, _high: low)
    control = NoWaitRunControl()

    connection = object()

    def daily_once_then_succeed():
        attempts = 0

        def operation():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise DailyLimitError("daily limit")
            return "ok"

        return retry_call(operation, control, connection=connection)

    assert daily_once_then_succeed() == "ok"
    now[0] += DAILY_LIMIT_MAX_SECONDS + 1
    assert daily_once_then_succeed() == "ok"
    assert control.throttles == [DAILY_LIMIT_WAIT_SECONDS] * 2


def test_daily_limit_window_is_not_cleared_by_success_on_another_connection(monkeypatch):
    class NoWaitRunControl(RunControl):
        def __init__(self):
            super().__init__()
            self.throttles = []

        def wait_throttle(self, _on_wait=None):
            return self.stopped or self.aborted

        def throttle(self, seconds, reason=None):
            self.throttles.append(seconds)
            return super().throttle(seconds, reason)

    now = [100.0]
    monkeypatch.setattr("emailsync.jobs.control.time.monotonic", lambda: now[0])
    monkeypatch.setattr("emailsync.jobs.retry.random.uniform", lambda low, _high: low)
    control = NoWaitRunControl()
    limited_connection = object()
    other_connection = object()
    calls = 0

    def daily_then_fail():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise DailyLimitError("daily limit")
        raise PermanentError("stop after one wait")

    with pytest.raises(PermanentError):
        retry_call(daily_then_fail, control, connection=limited_connection)

    assert retry_call(lambda: "ok", control, connection=other_connection) == "ok"
    now[0] += DAILY_LIMIT_MAX_SECONDS + 1

    def limited_again():
        raise DailyLimitError("daily limit")

    with pytest.raises(DailyLimitError):
        retry_call(limited_again, control, connection=limited_connection)

    assert control.throttles == [DAILY_LIMIT_WAIT_SECONDS]


def test_daily_limit_windows_are_independent_across_child_controls(monkeypatch):
    now = [100.0]
    monkeypatch.setattr("emailsync.jobs.control.time.monotonic", lambda: now[0])
    parent = RunControl()
    limited = parent.child()
    sibling = parent.child()

    assert limited.note_daily_limit() == 0
    now[0] += DAILY_LIMIT_MAX_SECONDS + 1

    assert limited.note_daily_limit() > DAILY_LIMIT_MAX_SECONDS
    assert sibling.note_daily_limit() == 0


@pytest.mark.parametrize(("attempt", "delay"), [(1, 2), (2, 4), (7, 120), (10, 120)])
def test_backoff_uses_equal_jitter_and_caps(monkeypatch, attempt, delay):
    monkeypatch.setattr("emailsync.errors.random.uniform", lambda low, _high: low)
    assert backoff(attempt) == delay / 2
    monkeypatch.setattr("emailsync.errors.random.uniform", lambda _low, high: high)
    assert backoff(attempt) == delay


@pytest.mark.parametrize(("count", "delay"), [(1, 60), (2, 120), (4, 480), (5, 600), (8, 600)])
def test_throttle_backoff_uses_equal_jitter_and_caps(monkeypatch, count, delay):
    monkeypatch.setattr("emailsync.errors.random.uniform", lambda low, _high: low)
    assert throttle_backoff(count) == delay / 2
    monkeypatch.setattr("emailsync.errors.random.uniform", lambda _low, high: high)
    assert throttle_backoff(count) == delay


@pytest.mark.parametrize(("factor", "expected"), [(1.0, 10), (1.1, 11)])
def test_retry_call_hinted_throttle_waits_at_least_retry_after(monkeypatch, factor, expected):
    control = NoWaitControl()
    monkeypatch.setattr("emailsync.jobs.retry.random.uniform", lambda _low, _high: factor)
    calls = 0

    def operation():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ThrottledError("slow down", 10)
        return "ok"

    assert retry_call(operation, control) == "ok"
    assert control.throttles == [expected]
    assert 10 <= control.throttles[0] <= 11


def test_retry_call_no_hint_throttles_escalate_without_consuming_attempts(monkeypatch):
    control = NoWaitControl()
    connection = Reconnectable()
    monkeypatch.setattr("emailsync.errors.random.uniform", lambda _low, high: high)
    monkeypatch.setattr("emailsync.jobs.retry.backoff", lambda _attempt: 0)
    calls = 0

    def operation():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ThrottledError("slow down")
        if calls == 2:
            raise TransientError("temporary")
        return "ok"

    assert retry_call(operation, control, connection=connection, attempts=2) == "ok"
    assert control.throttles == [60]
    assert connection.reconnects == 1
    assert calls == 3


def test_retry_call_escalates_no_hint_delays(monkeypatch):
    control = NoWaitControl()
    monkeypatch.setattr("emailsync.errors.random.uniform", lambda _low, high: high)
    calls = 0

    def operation():
        nonlocal calls
        calls += 1
        if calls <= 5:
            raise ThrottledError("slow down")
        return "ok"

    assert retry_call(operation, control) == "ok"
    assert control.throttles == [60, 120, 240, 480, 600]


def test_retry_call_stops_after_seven_transient_attempts(monkeypatch):
    control = NoWaitControl()
    connection = Reconnectable()
    calls = 0
    monkeypatch.setattr("emailsync.jobs.retry.backoff", lambda _attempt: 0)

    def operation():
        nonlocal calls
        calls += 1
        raise TransientError("temporary")

    assert MAX_ATTEMPTS == 7
    with pytest.raises(TransientError):
        retry_call(operation, control, connection=connection)
    assert calls == 7
    assert connection.reconnects == 6


def test_retry_call_raises_when_stopped_before_first_attempt():
    control = RunControl()
    control.stop("pause")
    calls = 0

    def operation():
        nonlocal calls
        calls += 1

    with pytest.raises(RunStopped, match="Run stopped before the operation completed"):
        retry_call(operation, control)

    assert calls == 0


def test_retry_call_propagates_run_stopped_from_nested_operation():
    control = NoWaitControl()
    error = RunStopped("Run stopped before the operation completed")

    def operation():
        raise error

    with pytest.raises(RunStopped) as caught:
        retry_call(operation, control)

    assert caught.value is error


def test_retry_call_raises_when_stopped_during_transient_backoff(monkeypatch):
    control = NoWaitControl()
    calls = 0
    monkeypatch.setattr("emailsync.jobs.retry.backoff", lambda _attempt: 2)

    def stop_during_sleep(_seconds):
        control.stopped = True
        return True

    monkeypatch.setattr(control, "sleep", stop_during_sleep)

    def operation():
        nonlocal calls
        calls += 1
        raise TransientError("temporary")

    with pytest.raises(RunStopped, match="Run stopped before the operation completed"):
        retry_call(operation, control)

    assert calls == 1


def test_control_sleep_wakes_on_stop():
    control = RunControl()
    thread = threading.Thread(target=lambda: (time.sleep(0.02), control.stop("cancel")))
    thread.start()
    started = time.monotonic()
    assert control.sleep(10)
    thread.join()
    assert time.monotonic() - started < 1


def test_control_sleep_wakes_on_abort():
    control = RunControl()
    thread = threading.Thread(target=lambda: (time.sleep(0.02), control.abort(AuthError("denied"))))
    thread.start()
    started = time.monotonic()

    assert control.sleep(10)

    thread.join()
    assert time.monotonic() - started < 1


def test_child_throttle_deadlines_are_isolated():
    parent = RunControl()
    child = parent.child()
    sibling = parent.child()

    deadline = child.throttle(60)

    assert child.throttled_until == deadline
    assert parent.throttled_until == 0
    assert sibling.throttled_until == 0


def test_daily_limit_wait_is_isolated_to_one_child_control(monkeypatch):
    parent = RunControl()
    limited = parent.child()
    sibling = parent.child()
    monkeypatch.setattr(limited, "wait_throttle", lambda _on_wait=None: False)
    calls = 0

    def operation():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise DailyLimitError("daily limit")
        return "ok"

    assert retry_call(operation, limited) == "ok"
    assert limited.throttled_until > time.monotonic()
    assert sibling.throttled_until == 0


def test_daily_limit_warning_is_deduped_across_workers():
    class NoWaitRunControl(RunControl):
        def wait_throttle(self, _on_wait=None):
            return self.stopped or self.aborted

    control = NoWaitRunControl()
    barrier = threading.Barrier(2)
    call_counts = {}
    call_lock = threading.Lock()
    notices = []

    def operation():
        thread_id = threading.get_ident()
        with call_lock:
            count = call_counts.get(thread_id, 0)
            call_counts[thread_id] = count + 1
        if count == 0:
            barrier.wait(timeout=1)
            raise DailyLimitError("daily limit")
        return "ok"

    results = []

    def run():
        result = retry_call(
            operation,
            control,
            on_throttle=lambda delay, _error: notices.append(delay),
        )
        results.append(result)

    workers = [threading.Thread(target=run) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(1)

    assert all(not worker.is_alive() for worker in workers)
    assert results == ["ok", "ok"]
    assert len(notices) == 1
    assert notices[0] >= DAILY_LIMIT_WAIT_SECONDS


def test_daily_limit_warning_repeats_after_previous_wait_expires(monkeypatch):
    class NoWaitRunControl(RunControl):
        def wait_throttle(self, _on_wait=None):
            return self.stopped or self.aborted

    now = [100.0]
    monkeypatch.setattr("emailsync.jobs.control.time.monotonic", lambda: now[0])
    monkeypatch.setattr("emailsync.jobs.retry.random.uniform", lambda low, _high: low)
    control = NoWaitRunControl()
    notices = []

    def run_one_wait():
        calls = 0

        def operation():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise DailyLimitError("daily limit")
            return "ok"

        return retry_call(
            operation,
            control,
            on_throttle=lambda delay, _error: notices.append(delay),
        )

    assert run_one_wait() == "ok"
    now[0] = control.throttled_until
    assert run_one_wait() == "ok"

    assert notices == [DAILY_LIMIT_WAIT_SECONDS, DAILY_LIMIT_WAIT_SECONDS]


def test_parent_stop_stops_child():
    parent = RunControl()
    child = parent.child()

    parent.stop("pause")

    assert child.stopped
    assert child.reason == "pause"


def test_child_abort_is_shared_with_parent_and_siblings():
    parent = RunControl()
    child = parent.child()
    sibling = parent.child()
    error = AuthError("denied")

    child.abort(error)

    assert parent.aborted
    assert sibling.aborted
    assert parent.error is error
    assert sibling.error is error


def test_sibling_sleep_wakes_on_child_abort(monkeypatch):
    parent = RunControl()
    sleeper = parent.child()
    aborter = parent.child()
    entered_wait = threading.Event()
    actual_wait = parent._stop.wait
    result = []

    def observe_wait(timeout=None):
        entered_wait.set()
        return actual_wait(timeout)

    monkeypatch.setattr(parent._stop, "wait", observe_wait)
    worker = threading.Thread(target=lambda: result.append(sleeper.sleep(10)))
    worker.start()
    assert entered_wait.wait(1)
    aborter.abort(AuthError("denied"))
    worker.join(0.5)

    assert not worker.is_alive()
    assert result == [True]


def test_retry_call_does_not_run_operation_if_aborted_during_throttle_wait(monkeypatch):
    control = RunControl()
    control.throttle(60)
    sleeping = threading.Event()
    actual_sleep = control.sleep
    calls = 0
    stopped_errors = []

    def observe_sleep(seconds, throttle_padding=0.0):
        sleeping.set()
        return actual_sleep(seconds, throttle_padding=throttle_padding)

    def operation():
        nonlocal calls
        calls += 1
        return "unexpected"

    monkeypatch.setattr(control, "sleep", observe_sleep)

    def run():
        try:
            retry_call(operation, control)
        except RunStopped as exc:
            stopped_errors.append(exc)

    worker = threading.Thread(target=run)
    worker.start()
    assert sleeping.wait(1)
    control.abort(AuthError("denied"))
    worker.join(0.5)

    assert not worker.is_alive()
    assert len(stopped_errors) == 1
    assert calls == 0


def test_retry_call_rechecks_abort_after_throttle_wait(monkeypatch):
    control = NoWaitControl()
    calls = 0

    def abort_before_wait_returns(_on_wait=None):
        control.aborted = True
        return False

    def operation():
        nonlocal calls
        calls += 1
        return "unexpected"

    monkeypatch.setattr(control, "wait_throttle", abort_before_wait_returns)

    with pytest.raises(RunStopped):
        retry_call(operation, control)
    assert calls == 0


def test_wait_throttle_adds_stagger(monkeypatch):
    control = RunControl()
    sleeps = []
    monkeypatch.setattr("emailsync.jobs.control.time.monotonic", lambda: 100.0)
    monkeypatch.setattr("emailsync.jobs.control.random.uniform", lambda _low, high: high)
    monkeypatch.setattr(
        control,
        "sleep",
        lambda seconds, throttle_padding=0: sleeps.append((seconds, throttle_padding)) or False,
    )

    control.throttle(10)
    assert not control.wait_throttle()
    assert sleeps == [(0, 5)]


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        (DAILY_LIMIT_REASON, DAILY_LIMIT_REASON),
        (None, "Throttled by server"),
    ],
)
def test_wait_throttle_displays_latest_reason(monkeypatch, reason, expected):
    control = RunControl()
    control.throttle(60, reason="older reason")
    control.throttle(60, reason=reason)
    messages = []
    monkeypatch.setattr(control, "sleep", lambda *_args, **_kwargs: False)

    assert not control.wait_throttle(messages.append)
    assert messages[0].startswith(f"{expected}, waiting until ")


def test_wait_throttle_keeps_reason_when_deadline_is_not_extended(monkeypatch):
    control = RunControl()
    control.throttle(60, reason=DAILY_LIMIT_REASON)
    control.throttle(1, reason=None)
    messages = []
    monkeypatch.setattr(control, "sleep", lambda *_args, **_kwargs: False)

    assert not control.wait_throttle(messages.append)
    assert messages[0].startswith(f"{DAILY_LIMIT_REASON}, waiting until ")


def test_wait_throttle_keeps_stagger_after_shared_deadline_extension(monkeypatch):
    control = RunControl()
    now = [100.0]
    wait_calls = 0
    monkeypatch.setattr("emailsync.jobs.control.time.monotonic", lambda: now[0])
    monkeypatch.setattr("emailsync.jobs.control.random.uniform", lambda _low, _high: 0.25)
    control.throttle(1)

    def wait(seconds):
        nonlocal wait_calls
        wait_calls += 1
        if wait_calls == 1:
            assert seconds == pytest.approx(0.25)
            now[0] += 0.4
            extender = threading.Thread(target=lambda: control.throttle(1))
            extender.start()
            extender.join()
        else:
            assert seconds == pytest.approx(0.25)
            now[0] = control.throttled_until + 0.25
        return False

    monkeypatch.setattr(control._stop, "wait", wait)

    assert not control.wait_throttle()
    assert wait_calls == 2
    assert now[0] == pytest.approx(control.throttled_until + 0.25)


def test_wait_throttle_returns_promptly_when_stopped():
    control = RunControl()
    control.throttle(60)
    control.stop("pause")

    started = time.monotonic()
    assert control.wait_throttle()
    assert time.monotonic() - started < 0.5


@pytest.mark.parametrize(
    "error",
    [ThrottledError("slow down", 60), DailyLimitError("daily limit")],
)
@pytest.mark.parametrize("reason", ["pause", "cancel"])
def test_retry_call_stops_promptly_during_throttle_wait(monkeypatch, error, reason):
    control = RunControl()
    calls = 0
    stopped_errors = []
    operation_started = threading.Event()
    monkeypatch.setattr("emailsync.jobs.control.random.uniform", lambda low, _high: low)

    def operation():
        nonlocal calls
        calls += 1
        operation_started.set()
        raise error

    def run():
        try:
            retry_call(operation, control)
        except RunStopped as exc:
            stopped_errors.append(exc)

    worker = threading.Thread(target=run)
    worker.start()
    assert operation_started.wait(1)
    deadline = time.monotonic() + 1
    while control.throttled_until <= time.monotonic() and time.monotonic() < deadline:
        time.sleep(0.005)
    control.stop(reason)
    worker.join(0.5)

    assert not worker.is_alive()
    assert len(stopped_errors) == 1
    assert calls == 1
