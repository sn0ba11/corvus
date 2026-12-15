"""Per-host request pacing and Retry-After handling for the egress layer.

``HostPacer`` spaces request starts to the same registrable host and lets a Retry-After
back-off apply to every concurrent task talking to that host. ``PacedTransport`` wraps any
httpx async transport with the pacer plus a single Retry-After retry for idempotent requests.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import random
import time
from collections.abc import Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

logger = logging.getLogger(__name__)

RETRYABLE_STATUS_CODES = frozenset({429, 503})
RETRYABLE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
MAX_TRACKED_HOSTS = 512

# Second-level labels that are, under a two-letter country code, part of the public suffix
# (co.uk, com.au, ac.jp ...). A full public-suffix list is deliberately not a dependency; a
# wrong guess only makes pacing slightly tighter or looser for an unusual domain.
_SECOND_LEVEL_LABELS = frozenset({"co", "com", "org", "net", "gov", "edu", "ac", "ne", "or", "go"})


def registrable_host(hostname: str) -> str:
    """Return a pacing key approximating the registrable domain of ``hostname``."""

    host = hostname.strip().casefold().rstrip(".")
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        pass
    else:
        return host
    labels = [label for label in host.split(".") if label]
    if len(labels) <= 2:
        return ".".join(labels)
    if len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVEL_LABELS:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def parse_retry_after(
    value: str | None, *, now: Callable[[], datetime] | None = None
) -> float | None:
    """Parse a Retry-After header (delta-seconds or HTTP-date) into seconds, or None."""

    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    if text.isascii() and text.isdigit():
        return float(int(text))
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    current = (now or (lambda: datetime.now(UTC)))()
    return max(0.0, (when - current).total_seconds())


class HostPacer:
    """Shared, concurrency-safe pacing state keyed by registrable host.

    Slots are reserved synchronously (no await between reading and writing the state), so
    concurrent asyncio tasks always receive distinct, correctly spaced start times. The clock,
    sleep and random source are injectable so tests never need real delays.
    """

    def __init__(
        self,
        *,
        min_interval: float = 1.5,
        jitter: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], object] | None = None,
        rand: Callable[[], float] = random.random,
        max_hosts: int = MAX_TRACKED_HOSTS,
    ) -> None:
        self.min_interval = max(0.0, min_interval)
        self.jitter = max(0.0, jitter)
        self._clock = clock
        self._sleep = sleep if sleep is not None else asyncio.sleep
        self._rand = rand
        self._max_hosts = max(1, max_hosts)
        self._next_start: dict[str, float] = {}
        self._blocked_until: dict[str, float] = {}

    @property
    def enabled(self) -> bool:
        return self.min_interval > 0

    def _prune(self, now: float) -> None:
        if len(self._next_start) + len(self._blocked_until) <= self._max_hosts:
            return
        for table in (self._next_start, self._blocked_until):
            for key in [k for k, until in table.items() if until <= now]:
                del table[key]
        while len(self._next_start) + len(self._blocked_until) > self._max_hosts:
            table = self._next_start if self._next_start else self._blocked_until
            del table[min(table, key=table.__getitem__)]

    def block(self, hostname: str, seconds: float) -> None:
        """Make every request to this host wait at least ``seconds`` from now."""

        if seconds <= 0:
            return
        key = registrable_host(hostname)
        now = self._clock()
        self._blocked_until[key] = max(self._blocked_until.get(key, 0.0), now + seconds)
        self._prune(now)

    async def _sleep_for(self, seconds: float) -> None:
        result = self._sleep(seconds)
        if asyncio.iscoroutine(result) or isinstance(result, asyncio.Future):
            await result

    async def wait_turn(self, hostname: str, *, space: bool = True) -> None:
        """Wait until a request to ``hostname`` may start, then reserve the next slot.

        ``space=False`` only waits out a Retry-After back-off for the host; it neither waits
        for nor reserves a spacing slot (for sequential crawlers bounded by their own limits).
        """

        key = registrable_host(hostname)
        while True:
            now = self._clock()
            blocked = self._blocked_until.get(key, 0.0)
            if blocked > now:
                await self._sleep_for(blocked - now)
                continue
            self._blocked_until.pop(key, None)
            if not self.enabled or not space:
                return
            slot = max(now, self._next_start.get(key, 0.0))
            self._next_start[key] = slot + self.min_interval + self._rand() * self.jitter
            self._prune(now)
            if slot > now:
                await self._sleep_for(slot - now)
                # A Retry-After may have been recorded while this task was queued.
                if self._blocked_until.get(key, 0.0) > self._clock():
                    continue
            return


class PacedTransport(httpx.AsyncBaseTransport):
    """Pace requests per host and honour one Retry-After retry for idempotent requests."""

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport,
        *,
        pacer: HostPacer,
        retry_after_max: float = 30.0,
        wall_clock: Callable[[], datetime] | None = None,
        space: bool = True,
    ) -> None:
        self._inner = inner
        self._space = space
        self._pacer = pacer
        self._retry_after_max = max(0.0, retry_after_max)
        self._wall_clock = wall_clock

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        await self._pacer.wait_turn(host, space=self._space)
        response = await self._inner.handle_async_request(request)
        if (
            response.status_code not in RETRYABLE_STATUS_CODES
            or request.method.upper() not in RETRYABLE_METHODS
            or self._retry_after_max <= 0
        ):
            return response
        wait = parse_retry_after(response.headers.get("retry-after"), now=self._wall_clock)
        if wait is None or wait > self._retry_after_max:
            return response
        await response.aclose()
        logger.info(
            "Retry-After: %s answered %s; waiting %.1fs before one retry of %s %s",
            host,
            response.status_code,
            wait,
            request.method,
            request.url.copy_with(query=None, fragment=None),
        )
        self._pacer.block(host, wait)
        await self._pacer.wait_turn(host, space=self._space)
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


_shared_pacer: HostPacer | None = None


def get_pacer() -> HostPacer:
    """Process-wide pacer configured from settings (created lazily)."""

    global _shared_pacer
    if _shared_pacer is None:
        from app.core.config import get_settings

        settings = get_settings()
        _shared_pacer = HostPacer(
            min_interval=settings.host_min_interval_seconds,
            jitter=settings.host_interval_jitter_seconds,
        )
    return _shared_pacer


def reset_pacer() -> None:
    """Drop the shared pacer so the next use re-reads settings (tests, reconfiguration)."""

    global _shared_pacer
    _shared_pacer = None
