from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import urlsplit

import httpx

from app.core.config import get_settings

Resolver = Callable[[str, int], Awaitable[list[str]]]
DEFAULT_USER_AGENT = "Corvus/0.1 (+local authorised research)"
# Request extension carrying the validated address for transports (curl) that must keep the
# original URL host for SNI and therefore cannot have the URL rewritten to the IP.
PINNED_ADDRESS_EXTENSION = "corvus_pinned_address"
FETCH_PROFILE_IMPERSONATED = "chrome-impersonation"
FETCH_PROFILE_DEFAULT = "corvus-default"


class EgressPolicyError(ValueError):
    """Raised when an outbound request would violate Corvus egress policy."""


class EgressPayloadKind(StrEnum):
    METADATA = "metadata"
    URL_REFERENCE = "url_reference"
    MEDIA = "media"


@dataclass(frozen=True, slots=True)
class EgressDecision:
    destination: str
    payload_kind: EgressPayloadKind
    media_approved: bool


def _normalise_proxy(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _configured_proxy(url: httpx.URL) -> str | None:
    settings = get_settings()
    if url.scheme == "https":
        return _normalise_proxy(settings.https_proxy) or _normalise_proxy(settings.http_proxy)
    if url.scheme == "http":
        return _normalise_proxy(settings.http_proxy)
    return None


def is_http_proxy(proxy: str | None) -> bool:
    """True for HTTP(S) proxies, which would resolve the target hostname themselves."""

    return bool(proxy) and not (proxy or "").lower().startswith(("socks4", "socks5"))


def fetch_profile(proxy: str | None = None, *, scheme: str = "https") -> str:
    """Name the fetch technique safe_client(impersonate=True) uses, for finding metadata.

    ``chrome-impersonation`` when impersonation is enabled and usable for the effective proxy,
    otherwise ``corvus-default`` (setting off, or an HTTP proxy forcing the standard transport).
    """

    if not get_settings().browser_impersonation:
        return FETCH_PROFILE_DEFAULT
    effective = _normalise_proxy(proxy) or _configured_proxy(httpx.URL(f"{scheme}://example.invalid/"))
    return FETCH_PROFILE_DEFAULT if is_http_proxy(effective) else FETCH_PROFILE_IMPERSONATED


def safe_client(
    *,
    timeout: float | httpx.Timeout = 10.0,
    user_agent: str = DEFAULT_USER_AGENT,
    proxy: str | None = None,
    resolver: Resolver | None = None,
    impersonate: bool = False,
    space_requests: bool = True,
    session_scope: tuple[str, ...] = (),
) -> httpx.AsyncClient:
    """Create the standard Corvus client for untrusted third-party HTTP(S) targets.

    Redirects and environment-derived proxies are disabled. DNS is resolved and pinned by the
    transport, and an explicitly supplied proxy wins over the configured HTTP(S) proxy.
    Requests are paced per host and a 429/503 Retry-After is honoured once (see pacing.py).

    ``impersonate=True`` performs the request with a Chrome TLS/HTTP fingerprint and header set
    when the ``browser_impersonation`` setting is on; otherwise behaviour is the standard one.
    ``space_requests=False`` skips per-host spacing (Retry-After back-off still applies), for
    sequential same-site crawlers whose page limits would otherwise outrun their timeout.

    ``session_scope`` lists the hosts this collector may send a logged-in managed-browser session
    to. A session cookie is attached only when the request host is inside both the cookie's
    domain and this scope; without a scope no session cookie is ever sent. Bot-protection
    clearance cookies (no account identity) are attached to any host inside their own domain,
    but never through a proxy. Whenever a browser cookie is attached the request also carries the
    browser's User-Agent so the cookie and the client match.
    """

    from app.services.pacing import PacedTransport, get_pacer

    settings = get_settings()
    transport = PinnedDNSTransport(
        resolver=resolver,
        proxy=_normalise_proxy(proxy),
        impersonate=impersonate and settings.browser_impersonation,
        client_user_agent=user_agent,
        session_scope=tuple(item.lower().lstrip(".") for item in session_scope),
    )
    return httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=False,
        trust_env=False,
        transport=PacedTransport(
            transport,
            pacer=get_pacer(),
            retry_after_max=settings.retry_after_max_seconds,
            space=space_requests,
        ),
        headers={"User-Agent": user_agent},
    )


async def read_bounded_response(response: httpx.Response, *, max_bytes: int) -> bytes:
    """Read a streamed response without ever buffering more than the configured limit."""

    declared = response.headers.get("content-length")
    if declared:
        try:
            declared_size = int(declared)
        except ValueError:
            declared_size = 0
        # Outside the try: EgressPolicyError is a ValueError and must not be swallowed above.
        if declared_size > max_bytes:
            raise EgressPolicyError(f"response exceeds the {max_bytes}-byte limit")
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > max_bytes:
            raise EgressPolicyError(f"response exceeds the {max_bytes}-byte limit")
        chunks.append(chunk)
    return b"".join(chunks)


def validate_external_egress(
    destination: str,
    *,
    payload_kind: EgressPayloadKind,
    media_approved: bool = False,
    allowed_hosts: frozenset[str] | None = None,
) -> EgressDecision:
    """Validate one explicit external egress decision.

    External media is denied by default. A caller must opt into media egress for a specific
    request and the destination must still pass the normal public-HTTPS checks. Internal
    service traffic should not use this helper; this policy is for third-party destinations.
    """

    parsed = urlsplit(destination.strip())
    if parsed.scheme != "https" or not parsed.hostname:
        raise EgressPolicyError("external egress requires an HTTPS destination")
    if parsed.username or parsed.password:
        raise EgressPolicyError("credentials are not allowed in external egress destinations")
    host = parsed.hostname.casefold().rstrip(".")
    if allowed_hosts is not None and host not in allowed_hosts:
        raise EgressPolicyError("external egress destination is not allow-listed")
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise EgressPolicyError("external egress cannot target a local hostname")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if "." not in host:
            raise EgressPolicyError("external egress requires a public hostname") from None
    else:
        if not address.is_global:
            raise EgressPolicyError("external egress cannot target a private or non-routable address")
    if payload_kind == EgressPayloadKind.MEDIA and not media_approved:
        raise EgressPolicyError(
            "media egress requires an explicit per-request examiner approval"
        )
    return EgressDecision(
        destination=destination,
        payload_kind=payload_kind,
        media_approved=media_approved,
    )


async def _default_resolve(hostname: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    addresses: list[str] = []
    for info in infos:
        candidate = info[4][0]
        if candidate not in addresses:
            addresses.append(candidate)
    return addresses


def _require_global_address(address: str) -> None:
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError as exc:
        raise EgressPolicyError(f"resolved address is not a valid IP: {address}") from exc
    if not parsed.is_global:
        raise EgressPolicyError(
            f"resolved address {address} is not a public, routable address"
        )


class PinnedDNSTransport(httpx.AsyncBaseTransport):
    """Resolve each request's hostname once, validate it, and connect to that exact address.

    Validating a hostname and then handing the same hostname to the HTTP client for
    connection leaves a window between the two DNS lookups: an attacker-controlled domain
    (and Corvus's threat model is explicit that the investigated subject controls bios,
    avatar URLs and "external site" links Corvus fetches) can answer the validation lookup
    with a public address and the connection lookup, moments later, with a private or
    loopback one. Pinning closes that window by resolving once, rejecting the request if any
    resolved candidate is not a public/global address, and connecting to the validated
    address directly - while still sending the original Host header and TLS SNI so
    certificate validation and virtual hosting keep working normally.
    """

    def __init__(
        self,
        *,
        inner: httpx.AsyncBaseTransport | None = None,
        resolver: Resolver | None = None,
        proxy: str | None = None,
        impersonate: bool = False,
        client_user_agent: str | None = None,
        session_scope: tuple[str, ...] = (),
    ) -> None:
        self._session_scope = session_scope
        self._inner = inner
        self._proxy = _normalise_proxy(proxy)
        self._resolve = resolver if resolver is not None else _default_resolve
        self._impersonate = impersonate
        self._client_user_agent = client_user_agent
        self._plain: httpx.AsyncBaseTransport | None = None
        self._impersonators: dict[tuple[str | None, str | None], httpx.AsyncBaseTransport] = {}

    def _select_transport(
        self, url: httpx.URL, impersonation_target: str | None = None
    ) -> httpx.AsyncBaseTransport:
        """Pick the transport for this request (injected, impersonating, or standard httpx).

        An HTTP(S) proxy would receive the hostname in CONNECT and resolve it itself, so
        impersonation is only used without a proxy or with a SOCKS proxy (resolved locally);
        otherwise the standard transport, which sends the pinned IP to the proxy, is used.
        """

        if self._inner is not None:
            return self._inner
        proxy = self._proxy or _configured_proxy(url)
        if self._impersonate and not is_http_proxy(proxy):
            key = (proxy, impersonation_target)
            existing = self._impersonators.get(key)
            if existing is None:
                from app.services.impersonation import IMPERSONATE_TARGET, ImpersonatingTransport

                existing = ImpersonatingTransport(
                    proxy=proxy,
                    impersonate=impersonation_target or IMPERSONATE_TARGET,
                    client_user_agent=self._client_user_agent,
                )
                self._impersonators[key] = existing
            return existing
        if self._plain is None:
            self._plain = httpx.AsyncHTTPTransport(proxy=proxy)
        return self._plain

    def _attach_browser_cookies(self, request: httpx.Request) -> str | None:
        """Attach in-scope browser cookies and the matching User-Agent to this request.

        Decided per request host (redirects are followed by callers, one request at a time), so a
        cookie can never follow a redirect or a subject-controlled link to another host. Returns
        the curl_cffi impersonation target matching the browser's Chrome version, if any.
        """

        from app.services.browser_cookies import select_request_cookies

        url = request.url
        # Only the headers set by the caller are kept as the base so a retry of the same
        # request (rate-limit back-off) never stacks cookies.
        base_cookie = request.extensions.setdefault(
            "corvus_cookie_base", request.headers.get("cookie")
        )
        effective_proxy = self._proxy or _configured_proxy(url)
        selection = select_request_cookies(
            host=url.host,
            path=url.path or "/",
            https=url.scheme == "https",
            session_scope=self._session_scope,
            allow_clearance=effective_proxy is None,
            allow_session=effective_proxy is None,
        )
        if selection is None:
            if base_cookie is None:
                request.headers.pop("cookie", None)
            else:
                request.headers["cookie"] = base_cookie
            return None
        request.headers["cookie"] = (
            f"{base_cookie}; {selection.header}" if base_cookie else selection.header
        )
        request.headers["user-agent"] = selection.user_agent
        if not self._impersonate:
            return None
        from app.services.impersonation import impersonation_target_for_user_agent

        return impersonation_target_for_user_agent(selection.user_agent)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.scheme not in {"http", "https"}:
            raise EgressPolicyError("outbound requests require HTTP(S)")
        if url.username or url.password:
            raise EgressPolicyError("credentials are not allowed in outbound request URLs")
        hostname = url.host
        if not hostname:
            raise EgressPolicyError("outbound request URL has no hostname")
        impersonation_target = self._attach_browser_cookies(request)
        try:
            ipaddress.ip_address(hostname)
        except ValueError:
            pass
        else:
            _require_global_address(hostname)
            return await self._select_transport(url, impersonation_target).handle_async_request(
                request
            )

        port = url.port or (443 if url.scheme == "https" else 80)
        try:
            addresses = await self._resolve(hostname, port)
        except OSError as exc:
            raise EgressPolicyError(f"could not resolve {hostname}") from exc
        if not addresses:
            raise EgressPolicyError(f"could not resolve {hostname}")
        for address in addresses:
            _require_global_address(address)

        pinned = addresses[0]
        transport = self._select_transport(url, impersonation_target)
        if getattr(transport, "supports_pinned_address", False):
            # The transport connects to the pinned address itself (curl RESOLVE) while keeping
            # the original URL host for Host/SNI; it must never resolve the hostname again.
            request.extensions[PINNED_ADDRESS_EXTENSION] = pinned
            try:
                return await transport.handle_async_request(request)
            finally:
                request.extensions.pop(PINNED_ADDRESS_EXTENSION, None)
        request.extensions["sni_hostname"] = hostname
        request.url = url.copy_with(host=pinned)
        try:
            return await transport.handle_async_request(request)
        finally:
            request.url = url

    async def aclose(self) -> None:
        for transport in (self._inner, self._plain, *self._impersonators.values()):
            if transport is not None:
                await transport.aclose()
