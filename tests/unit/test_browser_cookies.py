"""Browser cookie handling in the egress layer: session scoping, clearance, UA matching."""

from __future__ import annotations

import importlib
import sys
import types
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.core.config import Settings
from app.services import egress_policy
from app.services.browser_agent import BrowserAgentError, BrowserSessionBundle, BrowserSessionCookie
from app.services.browser_cookies import (
    CLEARANCE_COOKIE_NAMES,
    CLEARANCE_COOKIE_PREFIXES,
    CONTAINER_SESSION_SCOPES,
    BrowserCookie,
    ClearanceStore,
    SessionCookieJar,
    get_clearance_store,
    is_clearance_cookie_name,
    refresh_clearance_store,
    track_cookie_usage,
)
from app.services.egress_policy import PinnedDNSTransport, safe_client
from app.services.impersonation import impersonation_target_for_user_agent
from app.services.session_sharing import in_app_session, prepare_in_app_session

SECRET_SESSION = "synthetic-session-secret-value"  # noqa: S105
SECRET_CLEARANCE = "synthetic-clearance-secret-value"  # noqa: S105
BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
PUBLIC_IP = "93.184.216.34"


def cookie(name: str, value: str, domain: str, **extra: Any) -> BrowserCookie:
    return BrowserCookie(
        name=name,
        value=value,
        domain=domain,
        path=extra.pop("path", "/"),
        expires=extra.pop("expires", -1.0),
        secure=extra.pop("secure", True),
    )


async def resolver(hostname: str, port: int) -> list[str]:
    return [PUBLIC_IP]


class Recorder:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, text="ok")


def build_client(recorder: Recorder, **kwargs: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=PinnedDNSTransport(
            inner=httpx.MockTransport(recorder), resolver=resolver, **kwargs
        ),
        headers={"User-Agent": "Corvus/0.1 test"},
    )


def session_jar(*cookies: BrowserCookie) -> SessionCookieJar:
    return SessionCookieJar(cookies, user_agent=BROWSER_UA)


# --- classification -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "cf_clearance",
        "__cf_bm",
        "datadome",
        "_abck",
        "bm_sz",
        "ak_bmsc",
        "bm_sv",
        "incap_ses_1234_5678",
        "visid_incap_999",
        "nlbi_42",
        "reese84",
        "_px3",
        "_pxvid",
        "_pxhd",
        "pxcts",
        "aws-waf-token",
    ],
)
def test_clearance_cookie_names_are_recognised(name: str) -> None:
    assert is_clearance_cookie_name(name)


@pytest.mark.parametrize(
    "name", ["sessionid", "auth_token", "li_at", "SID", "csrftoken", "cf_other", "incap", "px3"]
)
def test_login_and_unrelated_cookies_are_not_clearance(name: str) -> None:
    assert not is_clearance_cookie_name(name)


def test_clearance_list_is_identical_in_browser_agent_and_app() -> None:
    stub = types.ModuleType("playwright")
    stub_api = types.ModuleType("playwright.async_api")
    for imported in ("BrowserContext", "Page", "Playwright", "Request", "Route"):
        setattr(stub_api, imported, object)
    stub_api.Error = Exception  # type: ignore[attr-defined]
    stub_api.async_playwright = None  # type: ignore[attr-defined]
    sys.modules.setdefault("playwright", stub)
    sys.modules.setdefault("playwright.async_api", stub_api)
    agent = importlib.import_module("browser_agent.main")
    assert agent.CLEARANCE_COOKIE_NAMES == CLEARANCE_COOKIE_NAMES
    assert tuple(agent.CLEARANCE_COOKIE_PREFIXES) == CLEARANCE_COOKIE_PREFIXES
    bridge = importlib.import_module("tool_containers.session_bridge")
    for tool_id, hosts in CONTAINER_SESSION_SCOPES.items():
        assert bridge.SESSION_HOSTS[tool_id] == hosts
        assert agent.SESSION_EXPORT_HOSTS[tool_id] == hosts or tool_id == "maigret"


# --- clearance store ------------------------------------------------------------------------


class Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def test_store_expires_at_cookie_expiry_and_applies_max_ttl_without_one() -> None:
    clock = Clock()
    store = ClearanceStore(clock=clock)
    store.replace(
        [
            cookie("cf_clearance", "a", ".example.org", expires=clock.now + 600),
            cookie("datadome", "b", ".example.org"),
        ],
        user_agent=BROWSER_UA,
        accept_language="en",
    )
    assert len(store) == 2
    clock.now += 601
    assert [item.name for item in store.cookies_for("example.org", "/", https=True)] == [
        "datadome"
    ]
    clock.now += 2 * 60 * 60
    assert len(store) == 0


def test_store_ignores_non_clearance_expired_and_excess_cookies() -> None:
    clock = Clock()
    store = ClearanceStore(clock=clock, max_entries=3)
    cookies = [cookie("sessionid", "x", ".example.org")]
    cookies.append(cookie("cf_clearance", "old", ".example.org", expires=clock.now - 5))
    cookies += [cookie(f"nlbi_{index}", "v", ".example.org") for index in range(10)]
    assert store.replace(cookies, user_agent=BROWSER_UA, accept_language="en") == 3
    assert all(is_clearance_cookie_name(item.name) for item in store.cookies_for(
        "example.org", "/", https=True
    ))


def test_store_refresh_is_throttled_across_runs() -> None:
    clock = Clock()
    store = ClearanceStore(clock=clock, refresh_interval_seconds=60)
    assert store.begin_refresh() is True
    assert store.begin_refresh() is False
    clock.now += 59
    assert store.begin_refresh() is False
    clock.now += 2
    assert store.begin_refresh() is True


@pytest.mark.asyncio
async def test_refresh_is_throttled_and_failure_keeps_existing_entries() -> None:
    calls = 0

    class Client:
        async def export_clearance(self) -> Any:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise BrowserAgentError("browser_unavailable", "down")
            return SimpleNamespace(
                user_agent=BROWSER_UA,
                accept_language="en",
                cookies=(
                    BrowserSessionCookie(
                        "cf_clearance", SECRET_CLEARANCE, ".example.org", "/", -1, True, True
                    ),
                    BrowserSessionCookie("sessionid", "login", ".example.org", "/", -1, True, True),
                ),
            )

    clock = Clock()
    store = ClearanceStore(clock=clock)
    assert await refresh_clearance_store(Client(), store=store) is True
    assert await refresh_clearance_store(Client(), store=store) is False
    assert calls == 1
    assert len(store) == 1  # the login cookie never enters the clearance store
    clock.now += 61
    assert await refresh_clearance_store(Client(), store=store) is False  # export failed
    assert len(store) == 1


# --- impersonation target -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("user_agent", "expected"),
    [
        (BROWSER_UA, "chrome131"),
        ("Mozilla/5.0 Chrome/132.0.0.0 Safari/537.36", "chrome131"),
        ("Mozilla/5.0 Chrome/140.0.0.0 Safari/537.36", "chrome142"),
        ("Mozilla/5.0 Chrome/999.0.0.0 Safari/537.36", "chrome150"),
        ("Mozilla/5.0 Chrome/1.0.0.0 Safari/537.36", "chrome99"),
        ("Mozilla/5.0 (X11; Linux x86_64; rv:130.0) Gecko/20100101 Firefox/130.0", "chrome"),
        ("", "chrome"),
    ],
)
def test_impersonation_target_is_nearest_supported_chrome(user_agent: str, expected: str) -> None:
    assert impersonation_target_for_user_agent(user_agent) == expected


@pytest.mark.asyncio
async def test_impersonating_transport_uses_target_matching_attached_user_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        egress_policy, "get_settings", lambda: SimpleNamespace(https_proxy="", http_proxy="")
    )
    get_clearance_store().replace(
        [cookie("cf_clearance", SECRET_CLEARANCE, ".example.org")],
        user_agent=BROWSER_UA,
        accept_language="en",
    )
    transport = PinnedDNSTransport(resolver=resolver, impersonate=True)
    request = httpx.Request("GET", "https://example.org/")
    target = transport._attach_browser_cookies(request)
    assert target == "chrome131"
    selected = transport._select_transport(request.url, target)
    assert selected._impersonate == "chrome131"
    plain = httpx.Request("GET", "https://other.example.net/")
    assert transport._attach_browser_cookies(plain) is None
    assert transport._select_transport(plain.url, None)._impersonate == "chrome"


# --- session cookies reach only matching, in-scope hosts -----------------------------------


@pytest.mark.asyncio
async def test_session_cookie_only_goes_to_matching_host_inside_declared_scope() -> None:
    recorder = Recorder()
    jar = session_jar(
        cookie("sessionid", SECRET_SESSION, ".tiktok.com"),
        cookie("other", "x", ".example.org"),
    )
    from app.services.browser_cookies import install_session_jar, uninstall_session_jar

    token = install_session_jar(jar)
    try:
        async with build_client(recorder, session_scope=("tiktok.com",)) as client:
            await client.get("https://www.tiktok.com/@someone")
            await client.get("https://example.org/bio-link")  # subject-controlled link
            await client.get("https://tiktok.com.attacker.example/x")  # lookalike
            await client.get("https://evil-tiktok.com/x")  # suffix lookalike
    finally:
        uninstall_session_jar(token)

    first, second, third, fourth = recorder.requests
    assert first.headers["cookie"] == f"sessionid={SECRET_SESSION}"
    assert first.headers["user-agent"] == BROWSER_UA
    for request in (second, third, fourth):
        assert "cookie" not in request.headers
        assert request.headers["user-agent"] == "Corvus/0.1 test"


@pytest.mark.asyncio
async def test_session_cookie_is_withheld_through_a_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.browser_cookies import install_session_jar, uninstall_session_jar

    monkeypatch.setattr(
        egress_policy, "get_settings", lambda: SimpleNamespace(https_proxy="", http_proxy="")
    )
    recorder = Recorder()
    token = install_session_jar(session_jar(cookie("sessionid", SECRET_SESSION, ".tiktok.com")))
    try:
        async with build_client(
            recorder, session_scope=("tiktok.com",), proxy="socks5://127.0.0.1:9050"
        ) as client:
            await client.get("https://www.tiktok.com/@someone")
    finally:
        uninstall_session_jar(token)
    assert "cookie" not in recorder.requests[0].headers
    assert recorder.requests[0].headers["user-agent"] == "Corvus/0.1 test"


def test_select_request_cookies_honours_allow_session() -> None:
    from app.services.browser_cookies import (
        install_session_jar,
        select_request_cookies,
        uninstall_session_jar,
    )

    token = install_session_jar(session_jar(cookie("sessionid", SECRET_SESSION, ".tiktok.com")))
    try:
        kwargs = {"host": "www.tiktok.com", "path": "/", "https": True,
                  "session_scope": ("tiktok.com",), "allow_clearance": False}
        assert select_request_cookies(**kwargs, allow_session=False) is None
        assert select_request_cookies(**kwargs) is not None
    finally:
        uninstall_session_jar(token)


@pytest.mark.asyncio
async def test_session_cookie_is_withheld_when_collector_declares_no_scope() -> None:
    recorder = Recorder()
    from app.services.browser_cookies import install_session_jar, uninstall_session_jar

    token = install_session_jar(session_jar(cookie("sessionid", SECRET_SESSION, ".tiktok.com")))
    try:
        async with build_client(recorder) as client:
            await client.get("https://www.tiktok.com/@someone")
        async with build_client(recorder, session_scope=("instagram.com",)) as client:
            await client.get("https://www.tiktok.com/@someone")
    finally:
        uninstall_session_jar(token)
    assert all("cookie" not in request.headers for request in recorder.requests)


@pytest.mark.asyncio
async def test_session_cookie_respects_cookie_domain_inside_wider_scope() -> None:
    recorder = Recorder()
    from app.services.browser_cookies import install_session_jar, uninstall_session_jar

    token = install_session_jar(
        session_jar(
            cookie("sessionid", SECRET_SESSION, ".instagram.com"),
            cookie("hostonly", "h", "www.reddit.com"),
        )
    )
    try:
        async with build_client(
            recorder, session_scope=("instagram.com", "reddit.com", "x.com")
        ) as client:
            await client.get("https://www.instagram.com/u/")
            await client.get("https://x.com/u")  # in scope, but no cookie for this domain
            await client.get("https://old.reddit.com/u")  # host-only cookie is not for this host
            await client.get("https://www.reddit.com/u")
    finally:
        uninstall_session_jar(token)
    instagram, x, old_reddit, reddit = recorder.requests
    assert "sessionid" in instagram.headers["cookie"]
    assert "cookie" not in x.headers and x.headers["user-agent"] == "Corvus/0.1 test"
    assert "cookie" not in old_reddit.headers
    assert reddit.headers["cookie"] == "hostonly=h"


@pytest.mark.asyncio
async def test_secure_cookie_not_sent_over_http_and_retry_does_not_stack_cookies() -> None:
    recorder = Recorder()
    from app.services.browser_cookies import install_session_jar, uninstall_session_jar

    token = install_session_jar(session_jar(cookie("sessionid", "v", ".tiktok.com")))
    try:
        transport = PinnedDNSTransport(
            inner=httpx.MockTransport(recorder), resolver=resolver, session_scope=("tiktok.com",)
        )
        async with httpx.AsyncClient(transport=transport) as client:
            await client.get("http://www.tiktok.com/")
            request = client.build_request("GET", "https://www.tiktok.com/")
            await transport.handle_async_request(request)
            await transport.handle_async_request(request)
    finally:
        uninstall_session_jar(token)
    assert "cookie" not in recorder.requests[0].headers
    assert recorder.requests[-1].headers["cookie"] == "sessionid=v"


# --- clearance reaches matching hosts only, never through a proxy ---------------------------


@pytest.mark.asyncio
async def test_clearance_is_attached_by_domain_for_unscoped_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        egress_policy, "get_settings", lambda: SimpleNamespace(https_proxy="", http_proxy="")
    )
    get_clearance_store().replace(
        [cookie("cf_clearance", SECRET_CLEARANCE, ".example.org")],
        user_agent=BROWSER_UA,
        accept_language="en",
    )
    recorder = Recorder()
    with track_cookie_usage() as usage:
        async with build_client(recorder) as client:
            await client.get("https://www.example.org/page")
            await client.get("https://example.net/page")
    matching, other = recorder.requests
    assert matching.headers["cookie"] == f"cf_clearance={SECRET_CLEARANCE}"
    assert matching.headers["user-agent"] == BROWSER_UA
    assert "cookie" not in other.headers
    assert other.headers["user-agent"] == "Corvus/0.1 test"
    assert usage.clearance_hosts == {"www.example.org"}
    assert usage.session_used is False
    assert usage.metadata() == {
        "session_mode": "anonymous",
        "clearance_used": True,
        "clearance_hosts": ["www.example.org"],
    }
    assert SECRET_CLEARANCE not in repr(usage)


@pytest.mark.asyncio
async def test_clearance_is_not_attached_when_a_proxy_is_in_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        egress_policy, "get_settings", lambda: SimpleNamespace(https_proxy="", http_proxy="")
    )
    get_clearance_store().replace(
        [cookie("cf_clearance", SECRET_CLEARANCE, ".example.org")],
        user_agent=BROWSER_UA,
        accept_language="en",
    )
    recorder = Recorder()
    async with build_client(recorder, proxy="socks5://127.0.0.1:9050") as client:
        await client.get("https://example.org/")
    assert "cookie" not in recorder.requests[0].headers

    # A proxy configured for the deployment counts too.
    monkeypatch.setattr(
        egress_policy,
        "get_settings",
        lambda: SimpleNamespace(https_proxy="socks5://127.0.0.1:9050", http_proxy=""),
    )
    recorder = Recorder()
    async with build_client(recorder) as client:
        await client.get("https://example.org/")
    assert "cookie" not in recorder.requests[0].headers


@pytest.mark.asyncio
async def test_session_and_clearance_together_use_one_browser_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        egress_policy, "get_settings", lambda: SimpleNamespace(https_proxy="", http_proxy="")
    )
    get_clearance_store().replace(
        [cookie("cf_clearance", SECRET_CLEARANCE, ".tiktok.com")],
        user_agent=BROWSER_UA,
        accept_language="en",
    )
    from app.services.browser_cookies import install_session_jar, uninstall_session_jar

    token = install_session_jar(session_jar(cookie("sessionid", SECRET_SESSION, ".tiktok.com")))
    recorder = Recorder()
    try:
        with track_cookie_usage() as usage:
            async with build_client(recorder, session_scope=("tiktok.com",)) as client:
                await client.get("https://www.tiktok.com/@a")
    finally:
        uninstall_session_jar(token)
    header = recorder.requests[0].headers["cookie"]
    assert header == f"sessionid={SECRET_SESSION}; cf_clearance={SECRET_CLEARANCE}"
    assert usage.session_used is True
    assert usage.metadata()["session_mode"] == "managed_browser"
    assert SECRET_SESSION not in str(usage.metadata())
    assert SECRET_CLEARANCE not in str(usage.metadata())


@pytest.mark.asyncio
async def test_safe_client_wires_scope_and_never_sends_to_external_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = Recorder()
    monkeypatch.setattr(egress_policy, "_default_resolve", resolver)
    monkeypatch.setattr(
        egress_policy,
        "get_settings",
        lambda: SimpleNamespace(
            https_proxy="", http_proxy="", browser_impersonation=False, retry_after_max_seconds=0
        ),
    )
    monkeypatch.setattr(
        egress_policy.httpx, "AsyncHTTPTransport", lambda proxy=None: httpx.MockTransport(recorder)
    )
    from app.services.browser_cookies import install_session_jar, uninstall_session_jar

    token = install_session_jar(session_jar(cookie("sessionid", SECRET_SESSION, ".tiktok.com")))
    try:
        async with safe_client(
            user_agent="Corvus/0.1 test", session_scope=("tiktok.com",), space_requests=False
        ) as client:
            await client.get("https://www.tiktok.com/@a")
            await client.get("https://linktr.ee/subject")
    finally:
        uninstall_session_jar(token)
    on_platform, external = recorder.requests
    assert on_platform.headers["cookie"] == f"sessionid={SECRET_SESSION}"
    assert on_platform.headers["user-agent"] == BROWSER_UA
    assert "cookie" not in external.headers


# --- run lifecycle: export once, audit counts only, fall back anonymously -------------------


def browser_settings(**overrides: Any) -> Settings:
    return Settings(  # type: ignore[call-arg]
        _env_file=None,
        browser_enabled=True,
        browser_agent_token="token-" + "x" * 40,
        browser_share_sessions=overrides.pop("browser_share_sessions", True),
        **overrides,
    )


def bundle(authenticated: bool = True) -> BrowserSessionBundle:
    return BrowserSessionBundle(
        collector_id="tiktok_public",
        exported_at=datetime.now(UTC),
        scope_hosts=("tiktok.com",),
        authenticated=authenticated,
        user_agent=BROWSER_UA,
        accept_language="en-IE,en;q=0.9",
        cookies=(
            BrowserSessionCookie("sessionid", SECRET_SESSION, ".tiktok.com", "/", -1, True, True),
        ),
    )


class FakeClient:
    def __init__(self, result: BrowserSessionBundle | BrowserAgentError) -> None:
        self.result = result
        self.exports: list[str] = []
        self.clearance_calls = 0

    async def export_session(self, collector_id: str) -> BrowserSessionBundle:
        self.exports.append(collector_id)
        if isinstance(self.result, BrowserAgentError):
            raise self.result
        return self.result

    async def export_clearance(self) -> Any:
        self.clearance_calls += 1
        raise BrowserAgentError("browser_unavailable", "no clearance in this test")


@pytest.mark.asyncio
async def test_in_app_session_exports_once_clears_afterwards_and_audits_counts_only() -> None:
    audits: list[tuple[str, dict[str, Any]]] = []
    client = FakeClient(bundle())
    recorder = Recorder()
    async with in_app_session(
        settings=browser_settings(),
        client=client,
        collector_id="tiktok_public",
        runtime_options={"browser_share_sessions": True},
        audit=lambda event, details: audits.append((event, details)),
    ) as usage:
        async with build_client(recorder, session_scope=("tiktok.com",)) as http:
            await http.get("https://www.tiktok.com/@a")
            await http.get("https://www.tiktok.com/@b")
        assert usage.session_used is True
    assert client.exports == ["tiktok_public"]
    assert audits[0][0] == "collector_session_supplied"
    assert audits[0][1]["cookie_count"] == 1
    assert SECRET_SESSION not in str(audits)

    # After the run the jar is gone: nothing is attached any more.
    recorder = Recorder()
    async with build_client(recorder, session_scope=("tiktok.com",)) as http:
        await http.get("https://www.tiktok.com/@a")
    assert "cookie" not in recorder.requests[0].headers


@pytest.mark.asyncio
async def test_in_app_session_falls_back_to_anonymous_on_export_failure() -> None:
    audits: list[tuple[str, dict[str, Any]]] = []
    session = await prepare_in_app_session(
        settings=browser_settings(),
        client=FakeClient(BrowserAgentError("browser_unavailable", "down")),
        collector_id="tiktok_public",
        runtime_options={"browser_share_sessions": True},
        audit=lambda event, details: audits.append((event, details)),
        run_id="run-1",
    )
    assert session.supplied is False
    assert audits == [
        (
            "collector_session_unavailable",
            {"tool": "tiktok_public", "run_id": "run-1", "error_code": "browser_unavailable"},
        )
    ]
    with session.activate() as usage:
        assert usage.metadata() == {"session_mode": "anonymous"}


@pytest.mark.asyncio
async def test_in_app_session_not_authenticated_and_disabled_paths() -> None:
    audits: list[tuple[str, dict[str, Any]]] = []
    session = await prepare_in_app_session(
        settings=browser_settings(),
        client=FakeClient(bundle(authenticated=False)),
        collector_id="profile_verification",
        runtime_options={"browser_share_sessions": True},
        audit=lambda event, details: audits.append((event, details)),
    )
    assert session.supplied is False
    assert audits[0][1]["error_code"] == "browser_not_authenticated"
    assert audits[0][1]["cookie_count"] == 1
    assert SECRET_SESSION not in str(audits)

    for settings, options in (
        (browser_settings(browser_share_sessions=False), {"browser_share_sessions": True}),
        (browser_settings(), {"browser_share_sessions": False}),
    ):
        client = FakeClient(bundle())
        disabled = await prepare_in_app_session(
            settings=settings,
            client=client,
            collector_id="tiktok_public",
            runtime_options=options,
        )
        assert disabled.supplied is False
        assert client.exports == [] and client.clearance_calls == 0


def test_cookie_values_never_appear_in_repr() -> None:
    item = cookie("sessionid", SECRET_SESSION, ".tiktok.com")
    assert SECRET_SESSION not in repr(item)
    exported = BrowserSessionCookie("sessionid", SECRET_SESSION, ".tiktok.com", "/", -1, True, True)
    assert SECRET_SESSION not in repr(exported)
    assert SECRET_SESSION not in repr(bundle())


def test_unsafe_exported_cookies_are_dropped() -> None:
    def make(**changes: Any) -> BrowserSessionCookie:
        values: dict[str, Any] = {
            "name": "sid",
            "value": "v",
            "domain": ".example.org",
            "path": "/",
            "expires": -1,
            "secure": True,
            "http_only": True,
        }
        values.update(changes)
        return BrowserSessionCookie(**values)

    assert BrowserCookie.from_export(make()) is not None
    for bad in (
        make(value="a;b=c"),
        make(value="line\nbreak"),
        make(name="bad name"),
        make(name="a=b"),
        make(path="nope"),
        make(domain="."),
    ):
        assert BrowserCookie.from_export(bad) is None


# --- built-in collectors declare their scope ------------------------------------------------


def patch_egress(monkeypatch: pytest.MonkeyPatch, recorder: Recorder) -> None:
    monkeypatch.setattr(egress_policy, "_default_resolve", resolver)
    monkeypatch.setattr(
        egress_policy,
        "get_settings",
        lambda: SimpleNamespace(
            https_proxy="", http_proxy="", browser_impersonation=False, retry_after_max_seconds=0
        ),
    )
    monkeypatch.setattr(
        egress_policy.httpx, "AsyncHTTPTransport", lambda proxy=None: httpx.MockTransport(recorder)
    )


@pytest.mark.asyncio
async def test_tiktok_collector_sends_session_to_tiktok_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    from app.adapters.tiktok_public import TikTokPublicAdapter
    from app.models.schemas import QueryType

    recorder = Recorder()
    patch_egress(monkeypatch, recorder)
    session = await prepare_in_app_session(
        settings=browser_settings(),
        client=FakeClient(bundle()),
        collector_id="tiktok_public",
        runtime_options={"browser_share_sessions": True},
    )
    adapter = TikTokPublicAdapter()
    command = adapter.build_command("example", QueryType.USERNAME, tmp_path, 30)
    with session.activate() as usage:
        await adapter.execute(command, tmp_path, 30, "example")
    session.close()
    request = recorder.requests[0]
    assert request.url.host == "www.tiktok.com"
    assert request.headers["cookie"] == f"sessionid={SECRET_SESSION}"
    assert request.headers["user-agent"] == BROWSER_UA
    assert usage.session_mode == "managed_browser"


@pytest.mark.asyncio
async def test_profile_verifier_never_sends_session_to_subject_controlled_hosts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.profile_verification import ProfileVerifier, VerificationTarget

    recorder = Recorder()
    patch_egress(monkeypatch, recorder)
    session = await prepare_in_app_session(
        settings=browser_settings(),
        client=FakeClient(
            BrowserSessionBundle(
                collector_id="profile_pages",
                exported_at=datetime.now(UTC),
                scope_hosts=("instagram.com", "tiktok.com"),
                authenticated=True,
                user_agent=BROWSER_UA,
                accept_language="en",
                cookies=(
                    BrowserSessionCookie(
                        "sessionid", SECRET_SESSION, ".instagram.com", "/", -1, True, True
                    ),
                ),
            )
        ),
        collector_id="profile_verification",
        runtime_options={"browser_share_sessions": True},
    )

    def target(url: str) -> VerificationTarget:
        return VerificationTarget("f", url, None, "example", ("sherlock",), {}, {}, "lead", "unknown")

    with session.activate():
        platform = await ProfileVerifier(resolver=resolver).verify(
            target("https://www.instagram.com/example/")
        )
        external = await ProfileVerifier(resolver=resolver).verify(
            target("https://example.org/example")
        )
        lookalike = await ProfileVerifier(resolver=resolver).verify(
            target("https://www.instagram.com.attacker.example/example")
        )
    session.close()
    sent = {request.url.host: request.headers.get("cookie") for request in recorder.requests}
    assert sent["www.instagram.com"] == f"sessionid={SECRET_SESSION}"
    assert sent["example.org"] is None
    assert sent["www.instagram.com.attacker.example"] is None
    assert platform.metadata()["session_mode"] == "managed_browser"
    assert external.metadata()["session_mode"] == "anonymous"
    assert lookalike.metadata()["session_mode"] == "anonymous"
    assert SECRET_SESSION not in str([platform.metadata(), external.metadata()])
