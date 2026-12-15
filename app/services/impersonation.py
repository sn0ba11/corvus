"""Browser-impersonating httpx transport built on curl_cffi.

Some public websites fingerprint the TLS and HTTP/2 stack of the client and refuse Python's.
``ImpersonatingTransport`` performs the request with curl_cffi's ``impersonate="chrome"`` so the
TLS/HTTP2 fingerprint and default header set match a current Chrome release.

SSRF guarantees (see ``egress_policy.PinnedDNSTransport``):

* The transport never lets curl resolve a hostname by itself. The hostname is resolved and
  validated by Corvus; the pinned address arrives in ``request.extensions`` and is handed to
  curl with ``CURLOPT_RESOLVE`` (``host:port:ip``) so curl connects to exactly that address
  while keeping Host and SNI. The URL host is not rewritten.
* A request for a hostname without a pinned address is refused. Literal IP hosts need no pin.
* With a SOCKS proxy the destination is still resolved locally (``socks5h://`` is normalised
  to ``socks5://`` and ``socks4a://`` to ``socks4://``), so the proxy only ever sees the
  pinned IP. HTTP(S) proxies would receive the hostname in ``CONNECT`` and resolve it
  themselves, so they are not supported here: ``PinnedDNSTransport`` uses the standard httpx
  transport (which sends the pinned IP) whenever an HTTP proxy applies.
* After the response headers arrive the address curl actually used is compared with the pin.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import AsyncIterator
from typing import Any

import httpx
from curl_cffi import CurlOpt
from curl_cffi.requests import AsyncSession
from curl_cffi.requests import exceptions as curl_exceptions

from app.services.egress_policy import (
    PINNED_ADDRESS_EXTENSION,
    EgressPolicyError,
    is_http_proxy,
)

IMPERSONATE_TARGET = "chrome"
# Hard ceiling on one response body. Callers enforce their own (smaller) limits through
# read_bounded_response; this only guards callers that do not.
MAX_STREAM_BYTES = 64 * 1024 * 1024

_DROPPED_REQUEST_HEADERS = frozenset(
    {"host", "accept-encoding", "connection", "content-length", "transfer-encoding", "expect"}
)
_DROPPED_RESPONSE_HEADERS = frozenset({"content-encoding", "transfer-encoding"})
_NON_BROWSER_UA_MARKERS = ("corvus", "osint-workbench", "python-httpx")


def _supported_chrome_majors() -> dict[int, str]:
    """Plain desktop ``chromeNNN`` targets this curl_cffi build can impersonate."""

    from curl_cffi.requests import BrowserType

    majors: dict[int, str] = {}
    for member in BrowserType:
        match = re.fullmatch(r"chrome(\d+)", str(member.value))
        if match:
            majors[int(match.group(1))] = str(member.value)
    return majors


def impersonation_target_for_user_agent(user_agent: str | None) -> str:
    """The curl_cffi target whose Chrome major is closest to the one in ``user_agent``.

    Falls back to the generic ``chrome`` alias when the UA is not Chrome-based or no versioned
    target exists. On a tie the older target is used (its fingerprint is the more widely seen).
    """

    match = re.search(r"Chrome/(\d+)", user_agent or "")
    if not match:
        return IMPERSONATE_TARGET
    wanted = int(match.group(1))
    majors = _supported_chrome_majors()
    if not majors:
        return IMPERSONATE_TARGET
    best = min(majors, key=lambda major: (abs(major - wanted), major))
    return majors[best]


def normalise_proxy_for_local_resolution(proxy: str) -> str:
    """Force locally-resolved SOCKS semantics so the proxy only sees the pinned IP."""

    lowered = proxy.lower()
    if lowered.startswith("socks5h://"):
        return "socks5://" + proxy[len("socks5h://") :]
    if lowered.startswith("socks4a://"):
        return "socks4://" + proxy[len("socks4a://") :]
    return proxy


def _is_browser_hostile_header(name: str, value: str, client_user_agent: str | None) -> bool:
    lowered = name.lower()
    if lowered in _DROPPED_REQUEST_HEADERS:
        return True
    if lowered == "user-agent":
        if client_user_agent and value == client_user_agent:
            return True
        return any(marker in value.lower() for marker in _NON_BROWSER_UA_MARKERS)
    # httpx injects "Accept: */*"; Chrome's own Accept for the request kind is better.
    return lowered == "accept" and value.strip() == "*/*"


def _format_resolve(host: str, port: int, address: str) -> str:
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError as exc:
        raise EgressPolicyError(f"pinned address is not a valid IP: {address}") from exc
    shown = f"[{parsed}]" if parsed.version == 6 else str(parsed)
    return f"{host}:{port}:{shown}"


def _timeout_for_curl(request: httpx.Request) -> tuple[float, float] | None:
    raw = request.extensions.get("timeout") or {}
    connect = raw.get("connect")
    read = raw.get("read")
    if connect is None and read is None:
        return None
    first = float(connect if connect is not None else read or 0.0)
    second = float(read if read is not None else first)
    return (first, second)


def _map_error(
    exc: curl_exceptions.RequestException, request: httpx.Request
) -> httpx.TransportError:
    message = str(exc) or type(exc).__name__
    if isinstance(exc, curl_exceptions.Timeout):
        response = getattr(exc, "response", None)
        started = bool(
            response is not None
            and getattr(response, "status_code", 0) not in (0, None)
            and getattr(response, "headers", None)
        )
        if started:
            return httpx.ReadTimeout(message, request=request)
        return httpx.ConnectTimeout(message, request=request)
    if isinstance(exc, curl_exceptions.ProxyError):
        return httpx.ProxyError(message, request=request)
    if isinstance(exc, curl_exceptions.ConnectionError):
        return httpx.ConnectError(message, request=request)
    if isinstance(exc, curl_exceptions.InvalidURL | curl_exceptions.InvalidSchema):
        return httpx.UnsupportedProtocol(message, request=request)
    if isinstance(
        exc,
        curl_exceptions.HTTPError
        | curl_exceptions.ChunkedEncodingError
        | curl_exceptions.ContentDecodingError
        | curl_exceptions.IncompleteRead,
    ):
        return httpx.RemoteProtocolError(message, request=request)
    return httpx.TransportError(message, request=request)


class _CurlResponseStream(httpx.AsyncByteStream):
    """Stream a curl_cffi response body into httpx without buffering it."""

    def __init__(self, session: Any, curl_response: Any, request: httpx.Request) -> None:
        self._session = session
        self._response = curl_response
        self._request = request
        self._finished = False
        self._closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        total = 0
        try:
            async for chunk in self._response.aiter_content():
                total += len(chunk)
                if total > MAX_STREAM_BYTES:
                    raise httpx.ReadError(
                        "response exceeds the transport byte ceiling", request=self._request
                    )
                yield bytes(chunk)
            self._finished = True
        except curl_exceptions.RequestException as exc:
            self._finished = True
            mapped = _map_error(exc, self._request)
            if isinstance(mapped, httpx.ConnectTimeout):
                mapped = httpx.ReadTimeout(str(mapped), request=self._request)
            elif not isinstance(mapped, httpx.ReadTimeout | httpx.RemoteProtocolError):
                mapped = httpx.ReadError(str(mapped), request=self._request)
            raise mapped from exc

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if not self._finished:
                # Abort the transfer instead of downloading the rest of the body.
                quit_now = getattr(self._response, "quit_now", None)
                if quit_now is not None:
                    quit_now.set()
            try:
                await self._response.aclose()
            except curl_exceptions.RequestException:
                pass
        finally:
            await self._session.close()


class ImpersonatingTransport(httpx.AsyncBaseTransport):
    """httpx transport performing requests through curl_cffi with a Chrome fingerprint."""

    # Read by PinnedDNSTransport: pass the pinned address in an extension instead of
    # rewriting the URL host (which would break SNI and certificate checks).
    supports_pinned_address = True

    def __init__(
        self,
        *,
        proxy: str | None = None,
        impersonate: str = IMPERSONATE_TARGET,
        client_user_agent: str | None = None,
        session_factory: Any = AsyncSession,
    ) -> None:
        self._client_user_agent = client_user_agent
        proxy = proxy.strip() if proxy else None
        if proxy and is_http_proxy(proxy):
            raise EgressPolicyError(
                "impersonation cannot pin DNS through an HTTP proxy; use a SOCKS proxy"
            )
        self._proxy = normalise_proxy_for_local_resolution(proxy) if proxy else None
        self._impersonate = impersonate
        self._session_factory = session_factory

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.scheme not in {"http", "https"}:
            raise EgressPolicyError("outbound requests require HTTP(S)")
        if url.username or url.password:
            raise EgressPolicyError("credentials are not allowed in outbound request URLs")
        host = url.host
        port = url.port or (443 if url.scheme == "https" else 80)
        pinned = request.extensions.get(PINNED_ADDRESS_EXTENSION)
        curl_options: dict[Any, Any] = {}
        try:
            ipaddress.ip_address(host)
        except ValueError:
            if not pinned:
                raise EgressPolicyError(
                    "impersonating transport requires an address pinned by Corvus"
                ) from None
            curl_options[CurlOpt.RESOLVE] = [_format_resolve(host, port, str(pinned))]

        headers = [
            (name, value)
            for name, value in request.headers.multi_items()
            if not _is_browser_hostile_header(name, value, self._client_user_agent)
        ]
        body = b"".join([chunk async for chunk in request.stream])  # type: ignore[union-attr]

        session = self._session_factory(
            impersonate=self._impersonate,
            curl_options=curl_options or None,
            verify=True,
            trust_env=False,
        )
        try:
            curl_response = await session.request(
                request.method,
                str(url),
                headers=headers or None,
                content=body or None,
                allow_redirects=False,
                timeout=_timeout_for_curl(request),
                proxy=self._proxy,
                stream=True,
            )
        except curl_exceptions.RequestException as exc:
            await session.close()
            raise _map_error(exc, request) from exc
        except BaseException:
            await session.close()
            raise

        try:
            used = getattr(curl_response, "primary_ip", "") or ""
            if pinned and used and not self._proxy and _differs(used, str(pinned)):
                raise EgressPolicyError(
                    f"connection went to {used}, not the pinned address {pinned}"
                )
        except BaseException:
            await _discard(session, curl_response)
            raise

        response_headers = [
            (name, value)
            for name, value in curl_response.headers.multi_items()
            if value is not None and name.lower() not in _DROPPED_RESPONSE_HEADERS
        ]
        extensions: dict[str, Any] = {}
        reason = getattr(curl_response, "reason", None)
        if isinstance(reason, str) and reason:
            extensions["reason_phrase"] = reason.encode("ascii", "replace")
        version = getattr(curl_response, "http_version", 0)
        extensions["http_version"] = {
            1: b"HTTP/1.0",
            3: b"HTTP/2",
            4: b"HTTP/2",
            5: b"HTTP/2",
            30: b"HTTP/3",
            31: b"HTTP/3",
        }.get(version if isinstance(version, int) else 0, b"HTTP/1.1")
        return httpx.Response(
            status_code=curl_response.status_code,
            headers=response_headers,
            stream=_CurlResponseStream(session, curl_response, request),
            extensions=extensions,
        )


def _differs(used: str, pinned: str) -> bool:
    try:
        return ipaddress.ip_address(used.strip("[]")) != ipaddress.ip_address(pinned.strip("[]"))
    except ValueError:
        return True


async def _discard(session: Any, curl_response: Any) -> None:
    quit_now = getattr(curl_response, "quit_now", None)
    if quit_now is not None:
        quit_now.set()
    try:
        await curl_response.aclose()
    except curl_exceptions.RequestException:
        pass
    finally:
        await session.close()
