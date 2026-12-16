import asyncio

import pytest

from engagement_mcp.resilience import (
    AuthFailed,
    GuardPolicy,
    Malformed,
    RateLimited,
    SourceGuard,
    Status,
    Unavailable,
)

from .conftest import Clock


def guard(clock, **kw):
    defaults = dict(timeout_s=0.2, deadline_s=1.0, retries=2, backoff_base_s=0.001, backoff_max_s=0.002)
    defaults.update(kw)
    return SourceGuard("test", GuardPolicy(**defaults), clock=clock)


class Flaky:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    async def __call__(self):
        self.calls += 1
        outcome = self.outcomes.pop(0) if self.outcomes else "ok"
        if isinstance(outcome, Exception):
            raise outcome
        if outcome == "hang":
            await asyncio.sleep(10)
        return {"value": self.calls}


async def test_ok_result_is_cached_and_returned():
    g = guard(Clock())
    result = await g.call("k", Flaky())
    assert result.status is Status.OK and result.data == {"value": 1}
    assert result.stale_as_of is None


async def test_retryable_error_is_retried_then_succeeds():
    fn = Flaky(Unavailable("503"), Unavailable("503"))
    result = await guard(Clock()).call("k", fn)
    assert result.status is Status.OK
    assert fn.calls == 3


@pytest.mark.parametrize("error", [Malformed("bad shape"), AuthFailed("401"), RateLimited("429", retry_at=None)])
async def test_non_retryable_errors_are_not_retried(error):
    fn = Flaky(error)
    result = await guard(Clock()).call("k", fn)
    assert result.status is error.status
    assert fn.calls == 1


async def test_timeout_is_reported_as_timeout_and_retried():
    fn = Flaky("hang", "hang", "hang")
    result = await guard(Clock(), timeout_s=0.05, deadline_s=1.0).call("k", fn)
    assert result.status is Status.TIMEOUT
    assert fn.calls == 3


async def test_deadline_bounds_total_time_across_retries():
    fn = Flaky("hang", "hang", "hang")
    loop = asyncio.get_running_loop()
    start = loop.time()
    result = await guard(Clock(), timeout_s=0.2, deadline_s=0.3).call("k", fn)
    assert result.status is Status.TIMEOUT
    assert loop.time() - start < 0.5
    assert fn.calls == 2  # 0.2s + 0.1s remaining, then the deadline is spent


async def test_failure_serves_last_known_good_with_stale_label():
    clock = Clock()
    g = guard(clock)
    await g.call("k", Flaky())
    clock.advance(120)
    result = await g.call("k", Flaky(Malformed("x")))
    assert result.status is Status.MALFORMED
    assert result.data == {"value": 1}
    assert result.stale_as_of == clock.t - 120
    as_dict = result.to_dict()
    assert as_dict["served_from"] == "last_known_good_cache" and "stale_as_of" in as_dict


async def test_cache_expires_after_ttl():
    clock = Clock()
    g = guard(clock, cache_ttl_s=60)
    await g.call("k", Flaky())
    clock.advance(61)
    result = await g.call("k", Flaky(Malformed("x")))
    assert result.data is None and result.stale_as_of is None


async def test_cache_is_per_key():
    g = guard(Clock())
    await g.call("customer-a", Flaky())
    result = await g.call("customer-b", Flaky(Malformed("x")))
    assert result.data is None


async def test_breaker_opens_after_threshold_and_stops_calling():
    clock = Clock()
    g = guard(clock, retries=0, breaker_threshold=3, breaker_cooldown_s=30)
    for _ in range(3):
        await g.call("k", Flaky(Malformed("x")))
    fn = Flaky()
    result = await g.call("k", fn)
    assert result.status is Status.CIRCUIT_OPEN
    assert fn.calls == 0
    assert result.retry_at == pytest.approx(clock.t + 30)


async def test_breaker_half_open_trial_closes_on_success():
    clock = Clock()
    g = guard(clock, retries=0, breaker_threshold=2, breaker_cooldown_s=30)
    for _ in range(2):
        await g.call("k", Flaky(Malformed("x")))
    clock.advance(31)
    assert g.breaker.state == "half_open"
    result = await g.call("k", Flaky())
    assert result.status is Status.OK
    assert g.breaker.state == "closed"


async def test_breaker_half_open_trial_failure_reopens():
    clock = Clock()
    g = guard(clock, retries=0, breaker_threshold=2, breaker_cooldown_s=30)
    for _ in range(2):
        await g.call("k", Flaky(Malformed("x")))
    clock.advance(31)
    await g.call("k", Flaky(Malformed("x")))
    assert g.breaker.state == "open"


async def test_rate_limit_blocks_further_calls_until_reset():
    clock = Clock()
    g = guard(clock)
    await g.call("k", Flaky(RateLimited("limited", retry_at=clock.t + 600)))
    fn = Flaky()
    blocked = await g.call("k", fn)
    assert blocked.status is Status.RATE_LIMITED and fn.calls == 0
    assert blocked.retry_at == clock.t + 600
    clock.advance(601)
    assert (await g.call("k", fn)).status is Status.OK


async def test_not_found_does_not_trip_breaker():
    from engagement_mcp.resilience import NotFound

    g = guard(Clock(), retries=0, breaker_threshold=1)
    await g.call("k", Flaky(NotFound("404")))
    assert g.breaker.state == "closed"
