"""Share the managed browser's logged-in session and clearance with collectors.

Container tools receive a scoped cookie jar through the runner. Built-in (in-app) collectors get a
per-run ``SessionCookieJar`` that the egress layer consults (see ``egress_policy.safe_client``).
Everything here is best effort: a failure falls back to anonymous collection and is audited by
cookie COUNT and error code only, never by cookie value.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from typing import Any

from app.core.config import Settings
from app.services.browser_agent import BrowserAgentError
from app.services.browser_cookies import (
    CLEARANCE_CONTAINER_TOOLS,
    CONTAINER_SESSION_SCOPES,
    BrowserCookie,
    CookieUsage,
    SessionCookieJar,
    get_clearance_store,
    install_session_jar,
    refresh_clearance_store,
    track_cookie_usage,
    uninstall_session_jar,
)

AuditCallback = Callable[[str, dict[str, Any]], None]

# Built-in collectors that may use a logged-in session, mapped to the browser-agent scope
# they export. The collector narrows the scope again with safe_client(session_scope=...).
IN_APP_SESSION_EXPORTS: dict[str, str] = {
    "tiktok_public": "tiktok_public",
    "profile_verification": "profile_pages",
    "profile_enrichment": "profile_pages",
}


def sharing_enabled(settings: Settings, runtime_options: dict[str, bool]) -> bool:
    """Deployment setting AND the officer's runtime toggle (and the browser itself)."""

    return bool(
        getattr(settings, "browser_enabled", False)
        and getattr(settings, "browser_share_sessions", False)
        and runtime_options.get("browser_share_sessions", True)
    )


async def refresh_clearance_best_effort(client: Any) -> None:
    """Refresh the clearance store; never lets a failure reach the collector run."""

    try:
        await refresh_clearance_store(client)
    except Exception:  # noqa: BLE001 - clearance is optional; the run must continue anonymously
        return


@dataclass(slots=True)
class InAppSession:
    collector_id: str
    jar: SessionCookieJar | None = None
    usage: CookieUsage = field(default_factory=CookieUsage)

    @property
    def supplied(self) -> bool:
        return self.jar is not None

    @contextmanager
    def activate(self) -> Iterator[CookieUsage]:
        """Install the jar for the current task and record what the run actually sent."""

        token = install_session_jar(self.jar) if self.jar is not None else None
        try:
            with track_cookie_usage() as usage:
                self.usage = usage
                yield usage
        finally:
            if token is not None:
                uninstall_session_jar(token)

    def close(self) -> None:
        """Forget the exported cookies. Call when the collector run is over."""

        if self.jar is not None:
            self.jar.clear()


async def prepare_in_app_session(
    *,
    settings: Settings,
    client: Any,
    collector_id: str,
    runtime_options: dict[str, bool],
    audit: AuditCallback | None = None,
    run_id: str | None = None,
) -> InAppSession:
    """Export the logged-in session once for one built-in collector run.

    Also refreshes the clearance store (throttled). Returns an inactive session when sharing is
    off, the collector is not eligible, or the export fails.
    """

    session = InAppSession(collector_id)
    if not sharing_enabled(settings, runtime_options):
        return session
    await refresh_clearance_best_effort(client)
    export_scope = IN_APP_SESSION_EXPORTS.get(collector_id)
    if export_scope is None:
        return session
    base: dict[str, Any] = {"tool": collector_id}
    if run_id:
        base["run_id"] = run_id
    try:
        bundle = await client.export_session(export_scope)
    except BrowserAgentError as exc:
        if audit:
            audit("collector_session_unavailable", {**base, "error_code": exc.code})
        return session
    cookies = [
        parsed
        for item in bundle.cookies
        if (parsed := BrowserCookie.from_export(item)) is not None
    ]
    if bundle.authenticated and cookies:
        session.jar = SessionCookieJar(cookies, user_agent=bundle.user_agent)
        if audit:
            audit(
                "collector_session_supplied",
                {
                    **base,
                    "cookie_count": len(cookies),
                    "scope_hosts": list(bundle.scope_hosts),
                    "browser_identity_supplied": bool(bundle.user_agent),
                    "source": "managed_browser",
                },
            )
    elif audit:
        audit(
            "collector_session_unavailable",
            {
                **base,
                "error_code": "browser_not_authenticated",
                "cookie_count": len(bundle.cookies),
                "scope_hosts": list(bundle.scope_hosts),
            },
        )
    del bundle, cookies
    return session


@asynccontextmanager
async def in_app_session(
    *,
    settings: Settings,
    client: Any,
    collector_id: str,
    runtime_options: dict[str, bool],
    audit: AuditCallback | None = None,
) -> AsyncIterator[CookieUsage]:
    """Prepare and activate a session around one built-in collector action."""

    session = await prepare_in_app_session(
        settings=settings,
        client=client,
        collector_id=collector_id,
        runtime_options=runtime_options,
        audit=audit,
    )
    try:
        with session.activate() as usage:
            yield usage
    finally:
        session.close()


@dataclass(frozen=True, slots=True)
class ContainerSessionOutcome:
    session_mode: str = "anonymous"
    clearance_supplied: bool = False


def _clearance_payloads(tool_id: str) -> tuple[list[dict[str, Any]], str, str]:
    """Clearance cookies for one tool, limited to that tool's own session scope."""

    store = get_clearance_store()
    payloads = [
        {
            "name": cookie.name,
            "value": cookie.value,
            "domain": cookie.domain,
            "path": cookie.path,
            "expires": cookie.expires,
            "secure": cookie.secure,
            "http_only": False,
        }
        for cookie in store.cookies_within_scope(CONTAINER_SESSION_SCOPES[tool_id])
    ]
    return payloads, store.user_agent, store.accept_language


async def attach_container_session(
    adapter: Any,
    tool_id: str,
    *,
    client: Any,
    audit: AuditCallback | None = None,
    run_id: str | None = None,
) -> ContainerSessionOutcome:
    """Give a container tool its scoped login session and/or clearance cookies.

    The caller has already checked ``sharing_enabled``. The cookies travel to the tool runner,
    which validates them against the tool's own scope again and removes them after the job.
    """

    base: dict[str, Any] = {"tool": tool_id}
    if run_id:
        base["run_id"] = run_id
    clearance_tool = tool_id in CLEARANCE_CONTAINER_TOOLS
    if clearance_tool:
        await refresh_clearance_best_effort(client)
    bundle = None
    try:
        bundle = await client.export_session(tool_id)
    except BrowserAgentError as exc:
        if audit:
            audit("collector_session_unavailable", {**base, "error_code": exc.code})
    clearance_cookies: list[dict[str, Any]] = []
    user_agent = ""
    accept_language = ""
    if clearance_tool:
        clearance_cookies, user_agent, accept_language = _clearance_payloads(tool_id)
    login_cookies: list[dict[str, Any]] = []
    session_mode = "anonymous"
    if bundle is not None:
        scope_hosts = list(bundle.scope_hosts)
        if bundle.authenticated and bundle.cookies:
            login_cookies = [cookie.runner_payload() for cookie in bundle.cookies]
            session_mode = "managed_browser"
            if audit:
                audit(
                    "collector_session_supplied",
                    {
                        **base,
                        "cookie_count": len(bundle.cookies),
                        "scope_hosts": scope_hosts,
                        "browser_identity_supplied": bool(
                            bundle.user_agent and bundle.accept_language
                        ),
                        "source": "managed_browser",
                    },
                )
        elif audit:
            audit(
                "collector_session_unavailable",
                {
                    **base,
                    "error_code": "browser_not_authenticated",
                    "cookie_count": len(bundle.cookies),
                    "scope_hosts": scope_hosts,
                },
            )
        user_agent = bundle.user_agent
        accept_language = bundle.accept_language
        del bundle
    known = {(item["name"], item["domain"], item["path"]) for item in login_cookies}
    clearance_extra = [
        item
        for item in clearance_cookies
        if (item["name"], item["domain"], item["path"]) not in known
    ]
    combined = [*login_cookies, *clearance_extra]
    if not combined or not user_agent:
        return ContainerSessionOutcome()
    if clearance_extra and audit:
        audit(
            "collector_clearance_supplied",
            {
                **base,
                "cookie_count": len(clearance_extra),
                "cookie_names": sorted({str(item["name"]) for item in clearance_extra}),
                "hosts": sorted({str(item["domain"]).lstrip(".") for item in clearance_extra}),
                "source": "managed_browser",
            },
        )
    adapter.set_session_context(
        combined,
        user_agent=user_agent,
        accept_language=accept_language or "en-US,en;q=0.9",
    )
    return ContainerSessionOutcome(
        session_mode=session_mode, clearance_supplied=bool(clearance_extra)
    )
