"""Per-source failure isolation.

Every call to an upstream source goes through a SourceGuard. The guard owns
four things for that one source, so a problem in one source never leaks into
another:

* a per-attempt timeout,
* retries with exponential backoff, only for errors that can succeed on retry,
* a circuit breaker that stops calling a source after repeated failures,
* a short-TTL last-known-good cache, served with an explicit stale_as_of label.

The guard never raises for an upstream failure. It always returns a
SourceResult with a status string, so a fan-out tool can report every source
independently.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any


class Status(StrEnum):
    OK = "ok"
    NOT_CONFIGURED = "not_configured"
    NOT_PERMITTED = "not_permitted"
    AUTH_FAILED = "auth_failed"
    NOT_FOUND = "not_found"
    RATE_LIMITED = "rate_limited"
    TIMEOUT = "timeout"
    UNAVAILABLE = "unavailable"
    MALFORMED = "malformed"
    CIRCUIT_OPEN = "circuit_open"


class SourceError(Exception):
    """Base class for an upstream failure. Subclasses set status and retryable."""

    status: Status = Status.UNAVAILABLE
    retryable: bool = False

    def __init__(self, detail: str, *, retry_at: float | None = None):
        super().__init__(detail)
        self.detail = detail
        self.retry_at = retry_at


class NotConfigured(SourceError):
    status = Status.NOT_CONFIGURED


class AuthFailed(SourceError):
    status = Status.AUTH_FAILED


class NotFound(SourceError):
    status = Status.NOT_FOUND


class RateLimited(SourceError):
    status = Status.RATE_LIMITED


class Unavailable(SourceError):
    """5xx, connection refused, DNS failure. Worth retrying."""

    status = Status.UNAVAILABLE
    retryable = True


class TimedOut(SourceError):
    status = Status.TIMEOUT
    retryable = True


class Malformed(SourceError):
    """The source answered, but not in a shape we can trust. Retrying will not help."""

    status = Status.MALFORMED


def utc_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass
class SourceResult:
    source: str
    status: Status
    data: Any = None
    detail: str | None = None
    retry_at: float | None = None
    stale_as_of: float | None = None
    elapsed_ms: int = 0

    @property
    def ok(self) -> bool:
        return self.status is Status.OK

    @property
    def has_data(self) -> bool:
        return self.data is not None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"status": self.status.value}
        if self.detail:
            out["detail"] = self.detail
        if self.retry_at is not None:
            out["retry_at"] = utc_iso(self.retry_at)
        if self.stale_as_of is not None:
            out["stale_as_of"] = utc_iso(self.stale_as_of)
            out["served_from"] = "last_known_good_cache"
        out["data"] = self.data
        return out


@dataclass
class GuardPolicy:
    timeout_s: float = 5.0  # per attempt
    deadline_s: float = 10.0  # whole call, all attempts and backoff included
    retries: int = 2
    backoff_base_s: float = 0.25
    backoff_max_s: float = 2.0
    breaker_threshold: int = 3
    breaker_cooldown_s: float = 30.0
    cache_ttl_s: float = 600.0


class CircuitBreaker:
    """Closed -> open after `threshold` consecutive failures; half-open after cooldown.

    In half-open state exactly one trial call is let through. Success closes the
    breaker; failure re-opens it for another cooldown.
    """

    def __init__(self, threshold: int, cooldown_s: float, clock: Callable[[], float]):
        self.threshold = threshold
        self.cooldown_s = cooldown_s
        self._clock = clock
        self.failures = 0
        self.opened_at: float | None = None
        self._trial_in_flight = False

    @property
    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        if self._clock() - self.opened_at >= self.cooldown_s:
            return "half_open"
        return "open"

    def allow(self) -> bool:
        state = self.state
        if state == "closed":
            return True
        if state == "half_open" and not self._trial_in_flight:
            self._trial_in_flight = True
            return True
        return False

    def reopens_at(self) -> float | None:
        return None if self.opened_at is None else self.opened_at + self.cooldown_s

    def record_success(self) -> None:
        self.failures = 0
        self.opened_at = None
        self._trial_in_flight = False

    def record_failure(self) -> None:
        self._trial_in_flight = False
        self.failures += 1
        if self.opened_at is not None or self.failures >= self.threshold:
            self.opened_at = self._clock()


@dataclass
class _CacheEntry:
    stored_at: float
    data: Any


@dataclass
class SourceGuard:
    name: str
    policy: GuardPolicy = field(default_factory=GuardPolicy)
    clock: Callable[[], float] = time.time
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep

    def __post_init__(self) -> None:
        self.breaker = CircuitBreaker(self.policy.breaker_threshold, self.policy.breaker_cooldown_s, self.clock)
        self._cache: dict[str, _CacheEntry] = {}
        # Set by a source that learns it is rate limited (e.g. GitHub X-RateLimit-Remaining: 0).
        # While set and in the future, the guard does not call the source at all.
        self.blocked_until: float | None = None
        self.blocked_reason: str | None = None

    # -- cache -----------------------------------------------------------
    def _cached(self, key: str) -> _CacheEntry | None:
        entry = self._cache.get(key)
        if entry is None:
            return None
        if self.clock() - entry.stored_at > self.policy.cache_ttl_s:
            del self._cache[key]
            return None
        return entry

    def _fallback(self, key: str, result: SourceResult) -> SourceResult:
        entry = self._cached(key)
        if entry is not None:
            result.data = entry.data
            result.stale_as_of = entry.stored_at
        return result

    def block_until(self, ts: float, reason: str) -> None:
        self.blocked_until = ts
        self.blocked_reason = reason

    # -- call ------------------------------------------------------------
    async def call(self, key: str, fn: Callable[[], Awaitable[Any]]) -> SourceResult:
        started = self.clock()
        mono_start = time.monotonic()

        def done(result: SourceResult) -> SourceResult:
            result.elapsed_ms = int((time.monotonic() - mono_start) * 1000)
            return result

        if self.blocked_until is not None:
            if started < self.blocked_until:
                return done(
                    self._fallback(
                        key,
                        SourceResult(
                            self.name,
                            Status.RATE_LIMITED,
                            detail=self.blocked_reason or "rate limited; not calling until reset",
                            retry_at=self.blocked_until,
                        ),
                    )
                )
            self.blocked_until = None
            self.blocked_reason = None

        if not self.breaker.allow():
            return done(
                self._fallback(
                    key,
                    SourceResult(
                        self.name,
                        Status.CIRCUIT_OPEN,
                        detail=f"{self.breaker.failures} consecutive failures; not calling until cooldown ends",
                        retry_at=self.breaker.reopens_at(),
                    ),
                )
            )

        attempts = self.policy.retries + 1
        last: SourceError | None = None
        for attempt in range(attempts):
            remaining = self.policy.deadline_s - (time.monotonic() - mono_start)
            if remaining <= 0:
                break
            attempt_timeout = min(self.policy.timeout_s, remaining)
            try:
                data = await asyncio.wait_for(fn(), timeout=attempt_timeout)
            except TimeoutError:
                last = TimedOut(f"no answer within {attempt_timeout:.3g}s (attempt {attempt + 1} of {attempts})")
            except SourceError as exc:
                last = exc
            else:
                self.breaker.record_success()
                self._cache[key] = _CacheEntry(self.clock(), data)
                return done(SourceResult(self.name, Status.OK, data=data))

            if isinstance(last, RateLimited) and last.retry_at:
                self.block_until(last.retry_at, last.detail)
            if not last.retryable or attempt == attempts - 1:
                break
            delay = min(self.policy.backoff_max_s, self.policy.backoff_base_s * (2**attempt))
            delay *= 0.5 + random.random() / 2
            if time.monotonic() - mono_start + delay >= self.policy.deadline_s:
                break
            await self.sleep(delay)

        assert last is not None
        # Configuration and permission problems are not outages; they should not trip the breaker.
        if last.status not in (Status.NOT_CONFIGURED, Status.NOT_FOUND):
            self.breaker.record_failure()
        return done(
            self._fallback(key, SourceResult(self.name, last.status, detail=last.detail, retry_at=last.retry_at))
        )
