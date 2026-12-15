"""Per-host pacing and Retry-After handling, driven by a virtual clock (no real sleeping)."""

from __future__ import annotations

import asyncio
import heapq
import itertools
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from app.services.pacing import (
    HostPacer,
    PacedTransport,
    parse_retry_after,
    registrable_host,
)


class VirtualTime:
    """A deterministic clock whose sleeps complete only when the driver advances time."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []
        self._waiters: list[tuple[float, int, asyncio.Future[None]]] = []
        self._counter = itertools.count()

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        heapq.heappush(self._waiters, (self.now + seconds, next(self._counter), future))
        await future

    async def run(self, *coroutines: Awaitable[Any]) -> list[Any]:
        tasks = [asyncio.ensure_future(c) for c in coroutines]
        while not all(task.done() for task in tasks):
            for _ in range(30):
                await asyncio.sleep(0)
            if all(task.done() for task in tasks):
                break
            assert self._waiters, "tasks are stuck without a pending sleep"
            wake, _, future = heapq.heappop(self._waiters)
            self.now = max(self.now, wake)
            if not future.done():
                future.set_result(None)
        return [task.result() for task in tasks]


def make_pacer(vt: VirtualTime, *, interval: float = 1.5, jitter: float = 0.0, rand: float = 0.0, **kw: Any) -> HostPacer:
    return HostPacer(min_interval=interval, jitter=jitter, clock=vt.clock, sleep=vt.sleep, rand=lambda: rand, **kw)


async def start_time(vt: VirtualTime, pacer: HostPacer, host: str) -> float:
    await pacer.wait_turn(host)
    return vt.now


async def test_requests_to_the_same_host_are_spaced() -> None:
    vt = VirtualTime()
    pacer = make_pacer(vt)
    t0 = vt.now
    starts = await vt.run(*(start_time(vt, pacer, "example.org") for _ in range(3)))
    assert starts == [t0, t0 + 1.5, t0 + 3.0]


async def test_jitter_is_added_to_the_gap() -> None:
    vt = VirtualTime()
    pacer = make_pacer(vt, jitter=1.0, rand=0.5)
    t0 = vt.now
    starts = await vt.run(*(start_time(vt, pacer, "example.org") for _ in range(3)))
    assert starts == [t0, t0 + 2.0, t0 + 4.0]


async def test_different_hosts_are_not_delayed() -> None:
    vt = VirtualTime()
    pacer = make_pacer(vt)
    t0 = vt.now
    starts = await vt.run(*(start_time(vt, pacer, host) for host in ("a.example", "b.example", "c.example")))
    assert starts == [t0, t0, t0]
    assert vt.sleeps == []


async def test_sibling_subdomains_share_a_budget_but_other_domains_do_not() -> None:
    vt = VirtualTime()
    pacer = make_pacer(vt)
    t0 = vt.now
    starts = await vt.run(
        start_time(vt, pacer, "www.example.com"),
        start_time(vt, pacer, "api.example.com"),
        start_time(vt, pacer, "one.example.co.uk"),
        start_time(vt, pacer, "two.example.co.uk"),
        start_time(vt, pacer, "other.co.uk"),
    )
    assert starts == [t0, t0 + 1.5, t0, t0 + 1.5, t0]


def test_registrable_host_keys() -> None:
    assert registrable_host("WWW.Example.COM.") == "example.com"
    assert registrable_host("a.b.example.co.uk") == "example.co.uk"
    assert registrable_host("example.com") == "example.com"
    assert registrable_host("localhost") == "localhost"
    assert registrable_host("93.184.216.34") == "93.184.216.34"


async def test_zero_interval_disables_pacing() -> None:
    vt = VirtualTime()
    pacer = make_pacer(vt, interval=0.0, jitter=5.0)
    starts = await vt.run(*(start_time(vt, pacer, "example.org") for _ in range(4)))
    assert set(starts) == {1000.0} and vt.sleeps == []


async def test_idle_hosts_are_forgotten_and_memory_is_bounded() -> None:
    vt = VirtualTime()
    pacer = make_pacer(vt, interval=1.0, max_hosts=8)
    for index in range(200):
        await vt.run(start_time(vt, pacer, f"host{index}.example"))
        vt.now += 0.1
    assert len(pacer._next_start) + len(pacer._blocked_until) <= 8
    # Even when every host is still inside its interval the table cannot grow past the cap.
    for index in range(200):
        pacer._next_start[f"busy{index}.example"] = vt.now + 100
        pacer._prune(vt.now)
    assert len(pacer._next_start) <= 8


async def unspaced_start(vt: VirtualTime, pacer: HostPacer, host: str) -> float:
    await pacer.wait_turn(host, space=False)
    return vt.now


async def test_unspaced_requests_skip_spacing_but_honour_retry_after_backoff() -> None:
    vt = VirtualTime()
    pacer = make_pacer(vt)
    t0 = vt.now
    starts = await vt.run(*(unspaced_start(vt, pacer, "example.org") for _ in range(3)))
    assert starts == [t0, t0, t0]
    assert vt.sleeps == []
    pacer.block("example.org", 10)
    (later,) = await vt.run(unspaced_start(vt, pacer, "example.org"))
    assert later == t0 + 10


async def test_unspaced_requests_do_not_consume_spaced_slots() -> None:
    vt = VirtualTime()
    pacer = make_pacer(vt)
    t0 = vt.now
    await vt.run(*(unspaced_start(vt, pacer, "example.org") for _ in range(5)))
    starts = await vt.run(start_time(vt, pacer, "example.org"), start_time(vt, pacer, "example.org"))
    assert starts == [t0, t0 + 1.5]


async def test_block_makes_parallel_waiters_wait_for_the_whole_period() -> None:
    vt = VirtualTime()
    pacer = make_pacer(vt, interval=0.0)
    t0 = vt.now
    pacer.block("example.org", 10)
    starts = await vt.run(*(start_time(vt, pacer, "example.org") for _ in range(2)), start_time(vt, pacer, "other.org"))
    assert starts == [t0 + 10, t0 + 10, t0]


async def test_block_recorded_while_queued_is_honoured() -> None:
    vt = VirtualTime()
    pacer = make_pacer(vt, interval=2.0)
    t0 = vt.now

    async def blocker() -> None:
        await vt.sleep(0.5)
        pacer.block("example.org", 20)

    starts = await vt.run(
        start_time(vt, pacer, "example.org"), start_time(vt, pacer, "example.org"), blocker()
    )
    assert starts[0] == t0
    assert starts[1] >= t0 + 20.5


async def test_cancelling_a_waiting_task_propagates() -> None:
    vt = VirtualTime()
    pacer = make_pacer(vt)
    await pacer.wait_turn("example.org")
    task = asyncio.create_task(pacer.wait_turn("example.org"))
    for _ in range(10):
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def test_retry_after_seconds_and_http_date() -> None:
    now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    assert parse_retry_after("5") == 5.0
    assert parse_retry_after(" 120 ") == 120.0
    assert parse_retry_after("0") == 0.0
    assert parse_retry_after("Tue, 15 Dec 2026 12:00:07 GMT", now=lambda: now) == 7.0
    assert parse_retry_after("Tue, 15 Dec 2026 11:00:00 GMT", now=lambda: now) == 0.0  # already past
    assert parse_retry_after("Tue, 15 Dec 2026 12:00:07 +0000", now=lambda: now) == 7.0
    for bad in (None, "", "soon", "-5", "1.5", "99 days", "Foo, 99 Zzz 2026"):
        assert parse_retry_after(bad, now=lambda: now) is None


class Upstream:
    """MockTransport handler that records when each request reached the server."""

    def __init__(self, vt: VirtualTime, responses: list[httpx.Response] | Callable[[httpx.Request], httpx.Response]) -> None:
        self.vt = vt
        self.responses = responses
        self.calls: list[tuple[str, str, float]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path, self.vt.now))
        if callable(self.responses):
            return self.responses(request)
        index = min(len(self.calls) - 1, len(self.responses) - 1)
        return self.responses[index]


def paced_client(vt: VirtualTime, upstream: Upstream, *, cap: float = 30.0, interval: float = 0.0) -> httpx.AsyncClient:
    transport = PacedTransport(
        httpx.MockTransport(upstream),
        pacer=make_pacer(vt, interval=interval),
        retry_after_max=cap,
        wall_clock=lambda: datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC),
    )
    return httpx.AsyncClient(transport=transport)


async def test_429_with_retry_after_waits_and_retries_once(caplog: pytest.LogCaptureFixture) -> None:
    vt = VirtualTime()
    upstream = Upstream(vt, [httpx.Response(429, headers={"Retry-After": "4"}), httpx.Response(200, text="ok")])
    caplog.set_level(logging.INFO, logger="app.services.pacing")
    async with paced_client(vt, upstream) as client:
        (response,) = await vt.run(client.get("https://example.org/x?secret=1"))
    assert response.status_code == 200 and response.text == "ok"
    assert [call[2] for call in upstream.calls] == [1000.0, 1004.0]
    messages = [record.getMessage() for record in caplog.records if record.levelno == logging.INFO]
    assert any("Retry-After" in m and "example.org" in m and "4.0s" in m for m in messages)
    assert not any("secret=1" in m for m in messages)  # query strings are not logged


async def test_503_with_http_date_is_retried() -> None:
    vt = VirtualTime()
    upstream = Upstream(
        vt,
        [httpx.Response(503, headers={"Retry-After": "Tue, 15 Dec 2026 12:00:09 GMT"}), httpx.Response(200)],
    )
    async with paced_client(vt, upstream) as client:
        (response,) = await vt.run(client.get("https://example.org/"))
    assert response.status_code == 200
    assert upstream.calls[1][2] - upstream.calls[0][2] == 9.0


async def test_only_one_retry_is_made() -> None:
    vt = VirtualTime()
    upstream = Upstream(vt, [httpx.Response(429, headers={"Retry-After": "1"})])
    async with paced_client(vt, upstream) as client:
        (response,) = await vt.run(client.get("https://example.org/"))
    assert response.status_code == 429  # still reported as rate limited to the collector
    assert len(upstream.calls) == 2


async def test_retry_after_above_the_cap_returns_the_response_unchanged() -> None:
    vt = VirtualTime()
    upstream = Upstream(vt, [httpx.Response(429, headers={"Retry-After": "120"}, text="slow down")])
    async with paced_client(vt, upstream, cap=30.0) as client:
        (response,) = await vt.run(client.get("https://example.org/"))
    assert response.status_code == 429 and response.text == "slow down"
    assert response.headers["retry-after"] == "120"
    assert len(upstream.calls) == 1 and vt.sleeps == []


async def test_retry_at_exactly_the_cap_is_allowed_and_zero_cap_disables_retry() -> None:
    vt = VirtualTime()
    upstream = Upstream(vt, [httpx.Response(429, headers={"Retry-After": "30"}), httpx.Response(200)])
    async with paced_client(vt, upstream, cap=30.0) as client:
        (response,) = await vt.run(client.get("https://example.org/"))
    assert response.status_code == 200

    vt2 = VirtualTime()
    upstream2 = Upstream(vt2, [httpx.Response(429, headers={"Retry-After": "1"})])
    async with paced_client(vt2, upstream2, cap=0.0) as client:
        (response,) = await vt2.run(client.get("https://example.org/"))
    assert response.status_code == 429 and len(upstream2.calls) == 1


@pytest.mark.parametrize("headers", [{}, {"Retry-After": "later"}, {"Retry-After": ""}])
async def test_missing_or_invalid_retry_after_is_not_retried(headers: dict[str, str]) -> None:
    vt = VirtualTime()
    upstream = Upstream(vt, [httpx.Response(429, headers=headers)])
    async with paced_client(vt, upstream) as client:
        (response,) = await vt.run(client.get("https://example.org/"))
    assert response.status_code == 429 and len(upstream.calls) == 1


async def test_other_statuses_are_never_retried() -> None:
    vt = VirtualTime()
    upstream = Upstream(vt, [httpx.Response(500, headers={"Retry-After": "1"})])
    async with paced_client(vt, upstream) as client:
        (response,) = await vt.run(client.get("https://example.org/"))
    assert response.status_code == 500 and len(upstream.calls) == 1


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
async def test_non_idempotent_methods_are_never_retried(method: str) -> None:
    vt = VirtualTime()
    upstream = Upstream(vt, [httpx.Response(429, headers={"Retry-After": "1"}), httpx.Response(200)])
    async with paced_client(vt, upstream) as client:
        (response,) = await vt.run(client.request(method, "https://example.org/", content=b"data"))
    assert response.status_code == 429 and len(upstream.calls) == 1


async def test_head_and_streamed_gets_are_retried() -> None:
    vt = VirtualTime()
    upstream = Upstream(vt, [httpx.Response(429, headers={"Retry-After": "1"}), httpx.Response(200, text="body")])
    async with paced_client(vt, upstream) as client:

        async def streamed() -> str:
            async with client.stream("GET", "https://example.org/") as response:
                return (await response.aread()).decode()

        (text,) = await vt.run(streamed())
    assert text == "body" and len(upstream.calls) == 2


async def test_cancellation_during_the_retry_wait_propagates() -> None:
    vt = VirtualTime()
    upstream = Upstream(vt, [httpx.Response(429, headers={"Retry-After": "20"}), httpx.Response(200)])
    async with paced_client(vt, upstream) as client:
        task = asyncio.create_task(client.get("https://example.org/"))
        for _ in range(30):
            await asyncio.sleep(0)
        assert vt.sleeps == [20.0]  # parked in the Retry-After wait
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert len(upstream.calls) == 1


async def test_retry_after_backs_off_parallel_requests_to_the_same_host() -> None:
    vt = VirtualTime()

    def respond(request: httpx.Request) -> httpx.Response:
        first_hit = sum(1 for call in upstream.calls if call[1] == "/a") == 1
        if request.url.path == "/a" and first_hit:
            return httpx.Response(429, headers={"Retry-After": "5"})
        return httpx.Response(200)

    upstream = Upstream(vt, respond)

    async with paced_client(vt, upstream) as client:

        async def late_neighbour() -> httpx.Response:
            await vt.sleep(1.0)  # arrives after /a was refused but before its retry
            return await client.get("https://api.example.org/b")

        responses = await vt.run(
            client.get("https://www.example.org/a"),
            late_neighbour(),
            client.get("https://unrelated.test/c"),
        )
    assert [r.status_code for r in responses] == [200, 200, 200]
    by_path: dict[str, list[float]] = {}
    for _, path, at in upstream.calls:
        by_path.setdefault(path, []).append(at)
    assert by_path["/a"] == [1000.0, 1005.0]
    assert by_path["/b"][0] >= 1005.0  # waited out the same Retry-After
    assert by_path["/c"] == [1000.0]  # other hosts unaffected


async def test_pacing_applies_before_each_request_in_the_transport() -> None:
    vt = VirtualTime()
    upstream = Upstream(vt, [httpx.Response(200)])
    async with paced_client(vt, upstream, interval=1.5) as client:
        await vt.run(*(client.get(f"https://example.org/{n}") for n in range(3)))
    assert [call[2] for call in upstream.calls] == [1000.0, 1001.5, 1003.0]
