"""In-app handling of cookies exported from the managed (Sock) browser.

Two kinds of cookie are kept apart:

* Session cookies identify a logged-in investigation account. They live in a per-run
  ``SessionCookieJar`` that a collector run installs in a context variable and clears afterwards.
  They are attached only when the request host is inside the cookie's domain AND inside the
  scope the calling collector declared (``safe_client(session_scope=...)``).
* Clearance cookies are set by a bot-protection layer once the browser has passed its check.
  They identify a browser and network, not an account. They live in a bounded, process-wide
  ``ClearanceStore`` with a short life, are attached to any ``safe_client`` request whose host is
  inside the cookie's domain, and are never attached through a proxy (clearance is bound to the
  browser's IP address).

Cookie values are secrets: nothing here logs them, and ``repr`` of a cookie omits the value.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from typing import Any

# Cookies a bot-protection layer sets after a browser passes its check.
CLEARANCE_COOKIE_NAMES = frozenset(
    {
        # Cloudflare
        "cf_clearance",
        "__cf_bm",
        # DataDome
        "datadome",
        # Akamai
        "_abck",
        "bm_sz",
        "ak_bmsc",
        "bm_sv",
        # Imperva (also incap_ses_*, visid_incap_*, nlbi_*)
        "reese84",
        # PerimeterX / HUMAN
        "_px3",
        "_pxvid",
        "_pxhd",
        "pxcts",
        # AWS WAF
        "aws-waf-token",
    }
)
CLEARANCE_COOKIE_PREFIXES = ("incap_ses_", "visid_incap_", "nlbi_")

MAX_CLEARANCE_ENTRIES = 200
CLEARANCE_MAX_TTL_SECONDS = 2 * 60 * 60
CLEARANCE_REFRESH_INTERVAL_SECONDS = 60.0

# Hosts each built-in collector family may send a logged-in session to.
TIKTOK_SESSION_SCOPE = ("tiktok.com",)
EBAY_SESSION_SCOPE = ("ebay.com",)
PROFILE_PAGE_SESSION_SCOPE = (
    "instagram.com",
    "facebook.com",
    "tiktok.com",
    "x.com",
    "twitter.com",
    "linkedin.com",
    "reddit.com",
)
# Mirror of tool_containers/session_bridge.SESSION_HOSTS (the runner enforces its own copy;
# a unit test asserts the two are identical).
CONTAINER_SESSION_SCOPES: dict[str, tuple[str, ...]] = {
    "instaloader": ("instagram.com",),
    "gallery_dl": ("instagram.com", "tiktok.com"),
    "yt_dlp_metadata": (
        "youtube.com",
        "google.com",
        "instagram.com",
        "facebook.com",
        "tiktok.com",
        "x.com",
        "twitter.com",
        "reddit.com",
    ),
    "maigret": (
        "instagram.com",
        "facebook.com",
        "linkedin.com",
        "x.com",
        "twitter.com",
        "tiktok.com",
        "reddit.com",
        "github.com",
        "gitlab.com",
    ),
}
# Container tools that also receive clearance cookies (within their own scope only).
CLEARANCE_CONTAINER_TOOLS = frozenset({"maigret", "gallery_dl", "yt_dlp_metadata"})


def is_clearance_cookie_name(name: str) -> bool:
    return name in CLEARANCE_COOKIE_NAMES or name.startswith(CLEARANCE_COOKIE_PREFIXES)


def host_in_domain_scope(host: str, scope_hosts: Iterable[str]) -> bool:
    candidate = host.lower().strip().rstrip(".")
    return any(
        candidate == scope or candidate.endswith(f".{scope}")
        for scope in (item.lower().strip().lstrip(".").rstrip(".") for item in scope_hosts)
        if scope
    )


def _has_control_character(value: str) -> bool:
    return any(ord(char) < 32 or ord(char) == 127 for char in value)


@dataclass(frozen=True, slots=True)
class BrowserCookie:
    name: str
    value: str = field(repr=False)
    domain: str
    path: str = "/"
    expires: float = -1.0
    secure: bool = False

    @classmethod
    def from_export(cls, item: Any) -> BrowserCookie | None:
        """Build a cookie from an exported record, or None when it is not safe to send."""

        try:
            name = str(item.name)
            value = str(item.value)
            domain = str(item.domain).lower().strip()
            path = str(item.path or "/")
            expires = float(item.expires)
            secure = bool(item.secure)
        except (AttributeError, TypeError, ValueError):
            return None
        if (
            not name
            or len(name) > 256
            or any(char in name for char in "=;, \t")
            or _has_control_character(name)
            or len(value) > 8192
            or _has_control_character(value)
            or ";" in value
            or not domain.strip(".")
            or len(domain) > 253
            or _has_control_character(domain)
            or not path.startswith("/")
            or len(path) > 1024
            or _has_control_character(path)
        ):
            return None
        return cls(name, value, domain, path, expires, secure)

    def applies_to(self, host: str, path: str, *, https: bool, now: float) -> bool:
        if self.secure and not https:
            return False
        if self.expires > 0 and self.expires <= now:
            return False
        domain = self.domain
        candidate = host.lower().rstrip(".")
        if domain.startswith("."):
            bare = domain.lstrip(".")
            if candidate != bare and not candidate.endswith(f".{bare}"):
                return False
        elif candidate != domain.rstrip("."):
            # A host-only cookie (no leading dot) is for that exact host.
            return False
        cookie_path = self.path
        request_path = path or "/"
        if request_path == cookie_path:
            return True
        if not request_path.startswith(cookie_path):
            return False
        return cookie_path.endswith("/") or request_path[len(cookie_path)] == "/"


class SessionCookieJar:
    """Logged-in session cookies for one collector run. Cleared when the run ends."""

    def __init__(self, cookies: Iterable[BrowserCookie], *, user_agent: str) -> None:
        self._cookies: list[BrowserCookie] = list(cookies)
        self.user_agent = user_agent
        self.used = False

    def __len__(self) -> int:
        return len(self._cookies)

    def cookies_for(
        self, host: str, path: str, *, https: bool, scope: tuple[str, ...], now: float | None = None
    ) -> list[BrowserCookie]:
        if not scope or not host_in_domain_scope(host, scope):
            return []
        moment = time.time() if now is None else now
        return [
            cookie
            for cookie in self._cookies
            if cookie.applies_to(host, path, https=https, now=moment)
        ]

    def clear(self) -> None:
        self._cookies.clear()
        self.user_agent = ""


class ClearanceStore:
    """Bounded, process-wide, expiring store of bot-protection clearance cookies."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.time,
        max_entries: int = MAX_CLEARANCE_ENTRIES,
        max_ttl_seconds: float = CLEARANCE_MAX_TTL_SECONDS,
        refresh_interval_seconds: float = CLEARANCE_REFRESH_INTERVAL_SECONDS,
    ) -> None:
        self._clock = clock
        self._max_entries = max_entries
        self._max_ttl = max_ttl_seconds
        self._refresh_interval = refresh_interval_seconds
        self._entries: dict[tuple[str, str, str], tuple[BrowserCookie, float]] = {}
        self._last_attempt: float | None = None
        self.user_agent = ""
        self.accept_language = ""

    def __len__(self) -> int:
        self._purge()
        return len(self._entries)

    def _purge(self) -> None:
        now = self._clock()
        for key in [key for key, (_, expiry) in self._entries.items() if expiry <= now]:
            del self._entries[key]

    def replace(
        self, cookies: Iterable[BrowserCookie], *, user_agent: str, accept_language: str
    ) -> int:
        """Swap in a fresh export. Non-clearance and invalid cookies are dropped."""

        now = self._clock()
        entries: dict[tuple[str, str, str], tuple[BrowserCookie, float]] = {}
        for cookie in cookies:
            if not is_clearance_cookie_name(cookie.name):
                continue
            expiry = cookie.expires if cookie.expires > 0 else now + self._max_ttl
            if expiry <= now:
                continue
            if len(entries) >= self._max_entries:
                break
            entries[(cookie.name, cookie.domain, cookie.path)] = (cookie, expiry)
        self._entries = entries
        self.user_agent = user_agent if entries else ""
        self.accept_language = accept_language if entries else ""
        return len(entries)

    def cookies_for(self, host: str, path: str, *, https: bool) -> list[BrowserCookie]:
        self._purge()
        now = self._clock()
        return [
            cookie
            for cookie, _ in self._entries.values()
            if cookie.applies_to(host, path, https=https, now=now)
        ]

    def cookies_within_scope(self, scope_hosts: Iterable[str]) -> list[BrowserCookie]:
        """Clearance cookies whose own domain lies inside the given scope (for container tools)."""

        self._purge()
        scope = tuple(scope_hosts)
        return [
            cookie
            for cookie, _ in self._entries.values()
            if host_in_domain_scope(cookie.domain.lstrip("."), scope)
        ]

    def begin_refresh(self) -> bool:
        """True when a refresh is due; records the attempt so runs do not hammer the agent."""

        now = self._clock()
        if self._last_attempt is not None and now - self._last_attempt < self._refresh_interval:
            return False
        self._last_attempt = now
        return True

    def clear(self) -> None:
        self._entries.clear()
        self._last_attempt = None
        self.user_agent = ""
        self.accept_language = ""


_CLEARANCE_STORE = ClearanceStore()
_SESSION_JAR: ContextVar[SessionCookieJar | None] = ContextVar("corvus_session_jar", default=None)


def get_clearance_store() -> ClearanceStore:
    return _CLEARANCE_STORE


def reset_clearance_store() -> None:
    _CLEARANCE_STORE.clear()


def install_session_jar(jar: SessionCookieJar) -> Token[SessionCookieJar | None]:
    return _SESSION_JAR.set(jar)


def uninstall_session_jar(token: Token[SessionCookieJar | None]) -> None:
    jar = _SESSION_JAR.get()
    _SESSION_JAR.reset(token)
    if jar is not None:
        jar.clear()


def current_session_jar() -> SessionCookieJar | None:
    return _SESSION_JAR.get()


@dataclass(slots=True)
class CookieUsage:
    """What a collector run actually sent. Hosts and flags only, never cookie values."""

    session_used: bool = False
    clearance_hosts: set[str] = field(default_factory=set)

    @property
    def session_mode(self) -> str:
        return "managed_browser" if self.session_used else "anonymous"

    def clearance_metadata(self) -> dict[str, Any]:
        if not self.clearance_hosts:
            return {}
        return {"clearance_used": True, "clearance_hosts": sorted(self.clearance_hosts)}

    def metadata(self) -> dict[str, Any]:
        return {"session_mode": self.session_mode, **self.clearance_metadata()}


_USAGE: ContextVar[CookieUsage | None] = ContextVar("corvus_cookie_usage", default=None)


@contextmanager
def track_cookie_usage() -> Iterator[CookieUsage]:
    usage = CookieUsage()
    token = _USAGE.set(usage)
    try:
        yield usage
    finally:
        _USAGE.reset(token)


@dataclass(frozen=True, slots=True)
class RequestCookies:
    header: str
    user_agent: str
    session_used: bool
    clearance_used: bool


def select_request_cookies(
    *,
    host: str,
    path: str,
    https: bool,
    session_scope: tuple[str, ...],
    allow_clearance: bool,
    allow_session: bool = True,
) -> RequestCookies | None:
    """Pick the cookies for one request. Returns None when nothing may be sent.

    ``allow_session=False`` withholds logged-in account cookies (used when the request goes
    through a proxy or Tor, where a sudden new exit address can get the account locked).
    """

    chosen: list[BrowserCookie] = []
    user_agent = ""
    session_used = False
    jar = current_session_jar()
    if allow_session and jar is not None and session_scope:
        session_cookies = jar.cookies_for(host, path, https=https, scope=session_scope)
        if session_cookies and jar.user_agent:
            chosen.extend(session_cookies)
            user_agent = jar.user_agent
            session_used = True
            jar.used = True
    clearance_used = False
    if allow_clearance:
        store = get_clearance_store()
        clearance = store.cookies_for(host, path, https=https)
        if clearance and store.user_agent:
            have = {cookie.name for cookie in chosen}
            added = [cookie for cookie in clearance if cookie.name not in have]
            if added:
                chosen.extend(added)
                user_agent = user_agent or store.user_agent
                clearance_used = True
    if not chosen or not user_agent:
        return None
    header = "; ".join(f"{cookie.name}={cookie.value}" for cookie in chosen)
    usage = _USAGE.get()
    if usage is not None:
        if session_used:
            usage.session_used = True
        if clearance_used:
            usage.clearance_hosts.add(host.lower())
    return RequestCookies(header, user_agent, session_used, clearance_used)


async def refresh_clearance_store(client: Any, *, store: ClearanceStore | None = None) -> bool:
    """Refresh the clearance store from the browser agent, at most once per refresh interval.

    Failures keep whatever is already stored (it expires on its own) and are not an error.
    """

    from app.services.browser_agent import BrowserAgentError

    target = store if store is not None else get_clearance_store()
    if not target.begin_refresh():
        return False
    try:
        bundle = await client.export_clearance()
    except BrowserAgentError:
        return False
    cookies = [
        parsed for item in bundle.cookies if (parsed := BrowserCookie.from_export(item)) is not None
    ]
    target.replace(cookies, user_agent=bundle.user_agent, accept_language=bundle.accept_language)
    return True
