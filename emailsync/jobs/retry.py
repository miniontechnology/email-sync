import random
from collections.abc import Callable
from datetime import datetime, timedelta

from emailsync.errors import (
    AuthError,
    DailyLimitError,
    FatalError,
    PermanentError,
    RunStopped,
    ThrottledError,
    TransientError,
    backoff,
    throttle_backoff,
    wrap,
)

MAX_ATTEMPTS = 7
MAX_THROTTLES = 50
DAILY_LIMIT_WAIT_SECONDS = 3600.0
DAILY_LIMIT_MAX_SECONDS = 48 * 3600
DAILY_LIMIT_FALLBACK_WAITS = 48
DAILY_LIMIT_REASON = "Daily limit reached on the server"


def daily_limit_warning(part: str, delay: float) -> str:
    when = datetime.now().astimezone() + timedelta(seconds=delay)
    return f"{part}: daily limit reached on the server; resuming automatically at {when:%H:%M}"


def reconnect(connection) -> None:
    method = getattr(connection, "reconnect", None)
    if method:
        method()
        return
    close = getattr(connection, "close", None)
    if close:
        close()
    connect = getattr(connection, "connect", None)
    if connect:
        connect()


def retry_call(
    operation: Callable,
    control,
    *,
    connection=None,
    on_wait=None,
    attempts: int = MAX_ATTEMPTS,
    on_retry: Callable[[int, BaseException], None] | None = None,
    on_throttle: Callable[[float, BaseException], None] | None = None,
):
    attempt = 0
    throttles = 0
    no_hint_throttles = 0
    fallback_daily_waits = 0
    reconnect_pending = False
    key = id(connection) if connection is not None else None
    while not control.stopped and not control.aborted:
        if control.wait_throttle(on_wait):
            raise RunStopped("Run stopped before the operation completed")
        if control.stopped or control.aborted:
            raise RunStopped("Run stopped before the operation completed")
        if reconnect_pending:
            reconnect_pending = False
            try:
                if connection is not None:
                    reconnect(connection)
            except BaseException as reconnect_exc:
                reconnect_error = wrap(reconnect_exc)
                if isinstance(reconnect_error, (AuthError, FatalError)):
                    raise reconnect_error from reconnect_exc
        try:
            result = operation()
        except BaseException as exc:
            error = wrap(exc)
            if isinstance(error, RunStopped):
                raise error from None
            if isinstance(error, (AuthError, FatalError)):
                raise error from exc
            if isinstance(error, DailyLimitError):
                note_daily_limit = getattr(control, "note_daily_limit", None)
                if note_daily_limit is not None:
                    if note_daily_limit(key) > DAILY_LIMIT_MAX_SECONDS:
                        raise error from exc
                else:
                    fallback_daily_waits += 1
                    if fallback_daily_waits > DAILY_LIMIT_FALLBACK_WAITS:
                        raise error from exc
                attempt = 0
                reconnect_pending = True
                delay = max(error.retry_after or 0, DAILY_LIMIT_WAIT_SECONDS) * random.uniform(1.0, 1.1)
                control.throttle(delay, reason=DAILY_LIMIT_REASON)
                claim_start = getattr(control, "claim_throttle_start", None)
                if on_throttle and (claim_start is None or claim_start(DAILY_LIMIT_REASON)):
                    on_throttle(delay, error)
                continue
            if isinstance(error, ThrottledError):
                throttles += 1
                if throttles > MAX_THROTTLES:
                    raise error from exc
                if error.retry_after is None:
                    no_hint_throttles += 1
                    delay = throttle_backoff(no_hint_throttles)
                else:
                    delay = error.retry_after * random.uniform(1.0, 1.1)
                control.throttle(delay)
                continue
            if isinstance(error, TransientError):
                attempt += 1
                if attempt >= attempts:
                    raise error from exc
                if on_retry:
                    on_retry(attempt, error)
                try:
                    if connection is not None:
                        reconnect(connection)
                except BaseException as reconnect_exc:
                    reconnect_error = wrap(reconnect_exc)
                    if isinstance(reconnect_error, (AuthError, FatalError)):
                        raise reconnect_error from reconnect_exc
                if control.sleep(backoff(attempt)):
                    raise RunStopped("Run stopped before the operation completed") from exc
                continue
            if isinstance(error, PermanentError):
                raise error from exc
            raise error from exc
        else:
            clear_daily_limit = getattr(control, "clear_daily_limit", None)
            if clear_daily_limit is not None:
                clear_daily_limit(key)
            return result
    raise RunStopped("Run stopped before the operation completed")
