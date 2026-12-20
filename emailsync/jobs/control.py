import random
import threading
import time
from datetime import datetime

THROTTLE_STAGGER_SECONDS = 5.0


class _SharedRunState:
    def __init__(self):
        self.lock = threading.Lock()
        self.reason: str | None = None
        self.error: BaseException | None = None


class RunControl:
    def __init__(self, _stop=None, _abort=None, _shared=None):
        self._stop = _stop if _stop is not None else threading.Event()
        self._abort = _abort if _abort is not None else threading.Event()
        self._shared = _shared if _shared is not None else _SharedRunState()
        self._throttle_lock = threading.Lock()
        self._daily_limit_lock = threading.Lock()
        self._daily_limit_since: dict[object, float] = {}
        self._throttled_until = 0.0
        self._throttle_reason: str | None = None
        self._throttle_generation = 0
        self._throttle_start_reason: str | None = None
        self._throttle_notified_generation = 0

    def child(self) -> "RunControl":
        return RunControl(self._stop, self._abort, self._shared)

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    @property
    def reason(self) -> str | None:
        with self._shared.lock:
            return self._shared.reason

    @property
    def aborted(self) -> bool:
        return self._abort.is_set()

    @property
    def error(self) -> BaseException | None:
        with self._shared.lock:
            return self._shared.error

    def stop(self, reason: str) -> None:
        if reason not in ("pause", "cancel"):
            raise ValueError("stop reason must be 'pause' or 'cancel'")
        with self._shared.lock:
            self._shared.reason = reason
        self._stop.set()

    def abort(self, error: BaseException) -> None:
        with self._shared.lock:
            if self._shared.error is None:
                self._shared.error = error
        self._abort.set()

    def note_daily_limit(self, key: object | None = None) -> float:
        """Return elapsed seconds since this key's daily-limit window began."""
        with self._daily_limit_lock:
            now = time.monotonic()
            since = self._daily_limit_since.setdefault(key, now)
            return now - since

    def clear_daily_limit(self, key: object | None = None) -> None:
        """Reset this key's daily-limit window."""
        with self._daily_limit_lock:
            self._daily_limit_since.pop(key, None)

    def throttle(self, seconds: float, reason: str | None = None) -> float:
        with self._throttle_lock:
            now = time.monotonic()
            deadline = now + max(0, seconds)
            if self._throttled_until <= now:
                self._throttle_generation += 1
                self._throttle_start_reason = reason
                self._throttled_until = deadline
                self._throttle_reason = reason
            elif deadline > self._throttled_until:
                self._throttled_until = deadline
                self._throttle_reason = reason
            return self._throttled_until

    def claim_throttle_start(self, reason: str) -> bool:
        with self._throttle_lock:
            if (
                self._throttle_start_reason != reason
                or self._throttle_notified_generation == self._throttle_generation
            ):
                return False
            self._throttle_notified_generation = self._throttle_generation
            return True

    @property
    def throttled_until(self) -> float:
        with self._throttle_lock:
            return self._throttled_until

    def sleep(self, seconds: float, throttle_padding: float = 0.0) -> bool:
        """Wait until seconds elapse or the run stops or aborts; return True if so."""
        deadline = time.monotonic() + max(0, seconds)
        while not self.stopped and not self.aborted:
            now = time.monotonic()
            remaining = deadline - now
            until = self.throttled_until
            if until > 0:
                remaining = max(remaining, until + throttle_padding - now)
            if remaining <= 0:
                return self.stopped or self.aborted
            if self._stop.wait(min(remaining, 0.25)):
                return True
        return self.stopped or self.aborted

    def wait_throttle(self, on_wait=None) -> bool:
        with self._throttle_lock:
            until = self._throttled_until
            reason = self._throttle_reason
        if until <= time.monotonic():
            return self.stopped or self.aborted
        if on_wait:
            when = datetime.fromtimestamp(time.time() + until - time.monotonic()).astimezone()
            on_wait(f"{reason or 'Throttled by server'}, waiting until {when:%H:%M}")
        stagger = random.uniform(0, THROTTLE_STAGGER_SECONDS)
        return self.sleep(0, throttle_padding=stagger)


class TaskResult:
    def __init__(self, status: str, error: str | None = None, retryable: int = 0):
        self.status = status
        self.error = error
        self.retryable = retryable

    def __iter__(self):
        yield self.status
        yield self.error

    def __eq__(self, other):
        if isinstance(other, tuple):
            return (self.status, self.error) == other
        return isinstance(other, TaskResult) and (self.status, self.error) == (other.status, other.error)

    def __repr__(self):
        return f"TaskResult(status={self.status!r}, error={self.error!r})"
