"""ImpersonatingTransport and its DNS-pinning contract. curl_cffi's AsyncSession is mocked."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from curl_cffi import CurlOpt
from curl_cffi.requests import exceptions as curl_exc

from app.services import egress_policy
from app.services.egress_policy import (
    EgressPolicyError,
    PinnedDNSTransport,
    fetch_profile,
    read_bounded_response,
    safe_client,
)
from app.services.impersonation import ImpersonatingTransport
from app.services.pacing import PacedTransport


class FakeHeaders:
    def __init__(self, items: list[tuple[str, str]]) -> None:
        self._items = items

    def multi_items(self) -> list[tuple[str, str]]:
        return self._items


class FakeCurlResponse:
    def __init__(
        self,
        *,
        status_code: int = 200,
        headers: list[tuple[str, str]] | None = None,
        chunks: list[bytes] | None = None,
        primary_ip: str = "",
        error_after: Exception | None = None,
        endless: bool = False,
    ) -> None:
        self.status_code = status_code
        self.headers = FakeHeaders(headers or [("Content-Type", "text/html")])
        self.reason = "OK"
        self.http_version = 3
        self.primary_ip = primary_ip
        self.quit_now = asyncio.Event()
        self.chunks = chunks if chunks is not None else [b"hello"]
        self.error_after = error_after
        self.endless = endless
        self.sent = 0
        self.closed = False

    async def aiter_content(self) -> AsyncIterator[bytes]:
        if self.endless:
            while not self.quit_now.is_set():
                self.sent += 1
                yield b"x" * 100
                await asyncio.sleep(0)
            return
        for chunk in self.chunks:
            self.sent += 1
            yield chunk
        if self.error_after is not None:
            raise self.error_after

    async def aclose(self) -> None:
        self.closed = True


class FakeSessionFactory:
    """Stands in for curl_cffi's AsyncSession; records how it was built and used."""

    def __init__(self, response: FakeCurlResponse | None = None, error: Exception | None = None) -> None:
        self.response = response or FakeCurlResponse()
        self.error = error
        self.inits: list[dict[str, Any]] = []
        self.requests: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.closed = 0

    def __call__(self, **kwargs: Any) -> FakeSessionFactory:
        self.inits.append(kwargs)
        return self

    async def request(self, *args: Any, **kwargs: Any) -> FakeCurlResponse:
        self.requests.append((args, kwargs))
        if self.error is not None:
            raise self.error
        return self.response

    async def close(self) -> None:
        self.closed += 1


def public_resolver(address: str = "93.184.216.34"):
    async def resolver(hostname: str, port: int) -> list[str]:
        return [address]

    return resolver


def pinned(factory: FakeSessionFactory, *, address: str = "93.184.216.34", proxy: str | None = None,
           client_user_agent: str | None = None) -> PinnedDNSTransport:
    return PinnedDNSTransport(
        inner=ImpersonatingTransport(
            proxy=proxy, session_factory=factory, client_user_agent=client_user_agent
        ),
        resolver=public_resolver(address),
    )


async def test_request_and_response_are_mapped_and_streamed() -> None:
    factory = FakeSessionFactory(
        FakeCurlResponse(
            status_code=200,
            headers=[("Content-Type", "text/html"), ("Set-Cookie", "a=1"), ("Set-Cookie", "b=2"),
                     ("Content-Encoding", "gzip")],
            chunks=[b"hel", b"lo"],
            primary_ip="93.184.216.34",
        )
    )
    async with httpx.AsyncClient(transport=pinned(factory)) as client:
        response = await client.post(
            "https://example.org/path?q=1", content=b"payload", headers={"Content-Type": "text/plain"}
        )
    assert response.status_code == 200 and response.content == b"hello"
    assert response.headers.get_list("set-cookie") == ["a=1", "b=2"]
    # curl already decoded the body, so the encoding header must not make httpx decode twice.
    assert "content-encoding" not in response.headers
    assert response.extensions["http_version"] == b"HTTP/2" or response.http_version == "HTTP/2"
    (args, kwargs), = factory.requests
    assert args == ("POST", "https://example.org/path?q=1")
    assert kwargs["content"] == b"payload" and kwargs["stream"] is True
    assert factory.inits[0]["impersonate"] == "chrome" and factory.inits[0]["verify"] is True
    assert factory.closed == 1  # session released once the body was consumed and closed


async def test_redirects_are_never_followed() -> None:
    factory = FakeSessionFactory(
        FakeCurlResponse(status_code=302, headers=[("Location", "http://127.0.0.1/admin")], chunks=[])
    )
    async with httpx.AsyncClient(transport=pinned(factory)) as client:
        response = await client.get("https://example.org/")
    assert response.status_code == 302 and response.headers["location"] == "http://127.0.0.1/admin"
    assert len(factory.requests) == 1
    assert factory.requests[0][1]["allow_redirects"] is False


async def test_bounded_read_aborts_the_transfer_without_buffering_the_rest() -> None:
    curl_response = FakeCurlResponse(endless=True)
    factory = FakeSessionFactory(curl_response)
    async with httpx.AsyncClient(transport=pinned(factory)) as client:
        async with client.stream("GET", "https://example.org/big") as response:
            with pytest.raises(EgressPolicyError, match="250-byte limit"):
                await read_bounded_response(response, max_bytes=250)
    assert curl_response.sent <= 4
    assert curl_response.quit_now.is_set()  # curl is told to stop downloading
    assert curl_response.closed and factory.closed == 1


async def test_declared_content_length_is_still_checked_before_reading() -> None:
    factory = FakeSessionFactory(
        FakeCurlResponse(headers=[("Content-Length", "5000"), ("Content-Type", "text/html")])
    )
    async with httpx.AsyncClient(transport=pinned(factory)) as client:
        async with client.stream("GET", "https://example.org/") as response:
            with pytest.raises(EgressPolicyError):
                await read_bounded_response(response, max_bytes=100)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (curl_exc.Timeout("timed out", 28), httpx.ConnectTimeout),
        (curl_exc.ConnectionError("refused", 7), httpx.ConnectError),
        (curl_exc.DNSError("no dns", 6), httpx.ConnectError),
        (curl_exc.SSLError("tls", 35), httpx.ConnectError),
        (curl_exc.ProxyError("proxy", 97), httpx.ProxyError),
        (curl_exc.InvalidURL("bad", 3), httpx.UnsupportedProtocol),
        (curl_exc.IncompleteRead("short", 18), httpx.RemoteProtocolError),
        (curl_exc.RequestException("other", 0), httpx.TransportError),
    ],
)
async def test_curl_errors_map_to_httpx_exceptions(error: Exception, expected: type[Exception]) -> None:
    factory = FakeSessionFactory(error=error)
    async with httpx.AsyncClient(transport=pinned(factory)) as client:
        with pytest.raises(expected):
            await client.get("https://example.org/")
    assert factory.closed == 1


async def test_mid_stream_timeout_is_a_read_timeout() -> None:
    factory = FakeSessionFactory(
        FakeCurlResponse(chunks=[b"a"], error_after=curl_exc.Timeout("slow", 28))
    )
    async with httpx.AsyncClient(transport=pinned(factory)) as client:
        with pytest.raises(httpx.ReadTimeout):
            await client.get("https://example.org/")


async def test_cancellation_propagates_and_releases_the_session() -> None:
    class Hanging(FakeSessionFactory):
        async def request(self, *args: Any, **kwargs: Any) -> FakeCurlResponse:
            await asyncio.sleep(60)
            return self.response

    factory = Hanging()
    async with httpx.AsyncClient(transport=pinned(factory)) as client:
        task = asyncio.create_task(client.get("https://example.org/"))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert factory.closed == 1


async def test_timeout_is_passed_to_curl() -> None:
    factory = FakeSessionFactory()
    async with httpx.AsyncClient(transport=pinned(factory), timeout=httpx.Timeout(7.0, connect=3.0)) as client:
        await client.get("https://example.org/")
    assert factory.requests[0][1]["timeout"] == (3.0, 7.0)


async def test_corvus_identity_headers_are_dropped_and_functional_headers_kept() -> None:
    factory = FakeSessionFactory()
    transport = pinned(factory, client_user_agent="Corvus public username profiles")
    async with httpx.AsyncClient(
        transport=transport, headers={"User-Agent": "Corvus public username profiles"}
    ) as client:
        await client.get(
            "https://example.org/",
            headers={
                "Authorization": "Bearer secret",
                "Referer": "https://example.org/from",
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Cookie": "session=abc",
            },
        )
    sent = {name.lower(): value for name, value in factory.requests[0][1]["headers"]}
    assert "user-agent" not in sent  # Chrome's own User-Agent is used by curl
    assert "host" not in sent and "accept-encoding" not in sent and "connection" not in sent
    assert sent["authorization"] == "Bearer secret"
    assert sent["referer"] == "https://example.org/from"
    assert sent["accept"] == "application/json"
    assert sent["content-type"] == "application/json"
    assert sent["cookie"] == "session=abc"


async def test_default_httpx_headers_and_osint_workbench_agent_are_dropped() -> None:
    factory = FakeSessionFactory()
    async with httpx.AsyncClient(transport=pinned(factory)) as client:
        await client.get("https://example.org/", headers={"User-Agent": "OSINT-Workbench/1 (+local)"})
        await client.get("https://example.org/")
    for _, kwargs in factory.requests:
        sent = {name.lower(): value for name, value in kwargs["headers"] or []}
        assert "user-agent" not in sent
        assert sent.get("accept") != "*/*"


async def test_pinned_address_is_passed_as_resolve_and_url_host_not_rewritten() -> None:
    factory = FakeSessionFactory(FakeCurlResponse(primary_ip="93.184.216.34"))
    async with httpx.AsyncClient(transport=pinned(factory)) as client:
        await client.get("https://example.org:8443/path")
    (args, kwargs), = factory.requests
    assert args[1] == "https://example.org:8443/path"  # original hostname: SNI and Host intact
    assert factory.inits[0]["curl_options"] == {CurlOpt.RESOLVE: ["example.org:8443:93.184.216.34"]}


async def test_ipv6_pin_is_bracketed_in_resolve() -> None:
    factory = FakeSessionFactory()
    async with httpx.AsyncClient(transport=pinned(factory, address="2606:4700:4700::1111")) as client:
        await client.get("https://example.org/")
    assert factory.inits[0]["curl_options"] == {CurlOpt.RESOLVE: ["example.org:443:[2606:4700:4700::1111]"]}


async def test_pin_extension_is_not_left_on_the_request() -> None:
    factory = FakeSessionFactory()
    transport = pinned(factory)
    request = httpx.Request("GET", "https://example.org/")
    response = await transport.handle_async_request(request)
    await response.aclose()
    assert egress_policy.PINNED_ADDRESS_EXTENSION not in request.extensions
    assert request.url.host == "example.org"


async def test_connection_to_an_unexpected_address_is_refused() -> None:
    curl_response = FakeCurlResponse(primary_ip="10.0.0.9")
    factory = FakeSessionFactory(curl_response)
    async with httpx.AsyncClient(transport=pinned(factory)) as client:
        with pytest.raises(EgressPolicyError, match="not the pinned address"):
            await client.get("https://example.org/")
    assert factory.closed == 1 and curl_response.quit_now.is_set()


@pytest.mark.parametrize("address", ["10.0.0.5", "127.0.0.1", "169.254.169.254", "::1"])
async def test_private_resolution_is_rejected_before_any_curl_session(address: str) -> None:
    factory = FakeSessionFactory()
    async with httpx.AsyncClient(transport=pinned(factory, address=address)) as client:
        with pytest.raises(EgressPolicyError, match="not a public"):
            await client.get("https://example.org/")
    assert factory.inits == [] and factory.requests == []


async def test_mixed_public_and_private_answers_are_rejected() -> None:
    async def resolver(hostname: str, port: int) -> list[str]:
        return ["93.184.216.34", "192.168.1.1"]

    factory = FakeSessionFactory()
    transport = PinnedDNSTransport(
        inner=ImpersonatingTransport(session_factory=factory), resolver=resolver
    )
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(EgressPolicyError):
            await client.get("https://example.org/")
    assert factory.inits == []


async def test_literal_private_ip_is_rejected_and_literal_public_ip_needs_no_resolve() -> None:
    factory = FakeSessionFactory()
    async with httpx.AsyncClient(transport=pinned(factory)) as client:
        with pytest.raises(EgressPolicyError):
            await client.get("http://127.0.0.1/admin")
        assert factory.inits == []
        await client.get("https://93.184.216.34/")
    assert factory.inits[0]["curl_options"] is None


async def test_the_transport_refuses_to_let_curl_resolve_an_unpinned_hostname() -> None:
    factory = FakeSessionFactory()
    transport = ImpersonatingTransport(session_factory=factory)
    with pytest.raises(EgressPolicyError, match="pinned"):
        await transport.handle_async_request(httpx.Request("GET", "https://example.org/"))
    assert factory.inits == []


async def test_credentials_and_non_http_schemes_are_rejected() -> None:
    transport = ImpersonatingTransport(session_factory=FakeSessionFactory())
    with pytest.raises(EgressPolicyError):
        await transport.handle_async_request(httpx.Request("GET", "https://u:p@example.org/"))
    with pytest.raises(EgressPolicyError):
        await transport.handle_async_request(httpx.Request("GET", "ftp://example.org/"))


async def test_socks_proxy_is_used_with_local_resolution_semantics() -> None:
    factory = FakeSessionFactory()
    async with httpx.AsyncClient(
        transport=pinned(factory, proxy="socks5h://user:pw@proxy.local:9050")
    ) as client:
        await client.get("https://example.org/")
    # socks5h would hand the hostname to the proxy; socks5 makes curl use the pinned RESOLVE entry.
    assert factory.requests[0][1]["proxy"] == "socks5://user:pw@proxy.local:9050"
    assert factory.inits[0]["curl_options"] == {CurlOpt.RESOLVE: ["example.org:443:93.184.216.34"]}


async def test_socks4a_is_normalised_too() -> None:
    transport = ImpersonatingTransport(proxy="socks4a://proxy:1080", session_factory=FakeSessionFactory())
    assert transport._proxy == "socks4://proxy:1080"


def test_http_proxies_are_refused_by_the_impersonating_transport() -> None:
    with pytest.raises(EgressPolicyError, match="HTTP proxy"):
        ImpersonatingTransport(proxy="http://proxy.local:8080")


def _settings(**overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "browser_impersonation": True,
        "retry_after_max_seconds": 30.0,
        "http_proxy": None,
        "https_proxy": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _chain(client: httpx.AsyncClient) -> tuple[PacedTransport, PinnedDNSTransport]:
    paced = client._transport
    assert isinstance(paced, PacedTransport)
    pinned_transport = paced._inner
    assert isinstance(pinned_transport, PinnedDNSTransport)
    return paced, pinned_transport


def test_setting_off_gives_exactly_the_standard_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(egress_policy, "get_settings", lambda: _settings(browser_impersonation=False))
    client = safe_client(impersonate=True)
    _, transport = _chain(client)
    assert transport._impersonate is False
    selected = transport._select_transport(httpx.URL("https://example.org/"))
    assert isinstance(selected, httpx.AsyncHTTPTransport)
    assert not isinstance(selected, ImpersonatingTransport)
    assert client.headers["User-Agent"].startswith("Corvus/")
    assert fetch_profile() == "corvus-default"


def test_impersonate_flag_selects_the_impersonating_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(egress_policy, "get_settings", lambda: _settings())
    _, enabled = _chain(safe_client(impersonate=True))
    assert isinstance(enabled._select_transport(httpx.URL("https://example.org/")), ImpersonatingTransport)
    _, default = _chain(safe_client())
    assert isinstance(default._select_transport(httpx.URL("https://example.org/")), httpx.AsyncHTTPTransport)
    assert fetch_profile() == "chrome-impersonation"


def test_http_proxy_falls_back_to_the_standard_transport_and_is_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(egress_policy, "get_settings", lambda: _settings())
    _, explicit = _chain(safe_client(impersonate=True, proxy="http://proxy.local:8080"))
    selected = explicit._select_transport(httpx.URL("https://example.org/"))
    assert not isinstance(selected, ImpersonatingTransport)
    assert fetch_profile("http://proxy.local:8080") == "corvus-default"

    monkeypatch.setattr(
        egress_policy, "get_settings", lambda: _settings(https_proxy="http://configured:3128")
    )
    _, configured = _chain(safe_client(impersonate=True))
    assert not isinstance(
        configured._select_transport(httpx.URL("https://example.org/")), ImpersonatingTransport
    )
    assert fetch_profile() == "corvus-default"
    # SOCKS proxies resolve locally, so impersonation stays on.
    assert fetch_profile("socks5h://tor:9050") == "chrome-impersonation"


def test_socks_proxy_keeps_impersonation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(egress_policy, "get_settings", lambda: _settings())
    _, transport = _chain(safe_client(impersonate=True, proxy="socks5h://tor:9050"))
    selected = transport._select_transport(httpx.URL("https://example.org/"))
    assert isinstance(selected, ImpersonatingTransport) and selected._proxy == "socks5://tor:9050"


async def test_http_proxy_path_still_pins_by_rewriting_the_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """Behaviour with an HTTP proxy is exactly today's: the proxy sees the validated IP."""

    monkeypatch.setattr(egress_policy, "get_settings", lambda: _settings())
    seen: dict[str, Any] = {}

    class Recorder(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            seen["host"] = request.url.host
            seen["sni"] = request.extensions.get("sni_hostname")
            return httpx.Response(200)

    transport = PinnedDNSTransport(
        resolver=public_resolver(), proxy="http://proxy.local:8080", impersonate=True
    )
    transport._plain = Recorder()
    response = await transport.handle_async_request(httpx.Request("GET", "https://example.org/"))
    assert response.status_code == 200
    assert seen == {"host": "93.184.216.34", "sni": "example.org"}
