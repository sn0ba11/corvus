"""Collector-run wiring for session sharing and clearance (fake browser agent, no network)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from app.adapters.base import ExecutionResult, HealthResult
from app.core.config import Settings
from app.db.session import SessionLocal, engine
from app.models.db import AuditEvent, Base, Finding, Investigation, ToolRun
from app.models.schemas import FindingRecord, FindingStatus, QueryType
from app.services import egress_policy, jobs
from app.services.browser_agent import (
    BrowserAgentError,
    BrowserClearanceBundle,
    BrowserSessionBundle,
    BrowserSessionCookie,
)
from app.services.egress_policy import PinnedDNSTransport
from app.services.jobs import JobManager

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
LOGIN_SECRET = "synthetic-tiktok-login-secret"  # noqa: S105
CLEARANCE_SECRET = "synthetic-tiktok-clearance-secret"  # noqa: S105


class RecordingAdapter:
    tool_id = "tiktok_public"
    seen: list[httpx.Request]

    def __init__(self) -> None:
        self.seen = []

    async def healthcheck(self) -> HealthResult:
        return HealthResult(True, "ready", "test")

    def build_command(self, *_args: Any, **_kwargs: Any) -> list[str]:
        return ["tiktok-public"]

    async def execute(self, *_args: Any, **_kwargs: Any) -> ExecutionResult:
        def handler(request: httpx.Request) -> httpx.Response:
            self.seen.append(request)
            return httpx.Response(200, text="ok")

        async def resolver(hostname: str, port: int) -> list[str]:
            return ["93.184.216.34"]

        transport = PinnedDNSTransport(
            inner=httpx.MockTransport(handler), resolver=resolver, session_scope=("tiktok.com",)
        )
        async with httpx.AsyncClient(transport=transport) as client:
            await client.get("https://www.tiktok.com/@subject")
            await client.get("https://example.org/linked-from-bio")
        return ExecutionResult(0, "", "")

    def parse_results(self, *_args: Any, **_kwargs: Any) -> list[dict[str, object]]:
        return [{}]

    def normalise_results(
        self, records: list[dict[str, object]], query: str, query_type: QueryType, raw: str
    ) -> list[FindingRecord]:
        return [
            FindingRecord(
                query_type=query_type,
                queried_value=query,
                finding_type="tiktok_profile",
                platform="TikTok",
                value=query,
                canonical_url=f"https://www.tiktok.com/@{query}",
                status=FindingStatus.FOUND,
                confidence=0.9,
                source_tool="tiktok_public",
                source_record_id=f"tiktok:{query}",
            )
        ]


def make_run() -> tuple[str, str]:
    Base.metadata.create_all(engine)
    with SessionLocal.begin() as db:
        investigation = Investigation(
            title="Session",
            query=f"subject{uuid4().hex[:8]}",
            query_type="username",
            selected_tools=["tiktok_public"],
            tags=[],
            status="running",
        )
        run = ToolRun(
            tool_id="tiktok_public", display_name="TikTok", status="queued", timeout_seconds=60
        )
        investigation.runs.append(run)
        db.add(investigation)
        db.flush()
        return investigation.id, run.id


class FakeBrowser:
    exports: list[str] = []
    clearance_calls = 0
    fail = False

    def __init__(self, _settings: Settings) -> None:
        pass

    async def export_session(self, collector_id: str) -> BrowserSessionBundle:
        type(self).exports.append(collector_id)
        if type(self).fail:
            raise BrowserAgentError("browser_unavailable", "down")
        return BrowserSessionBundle(
            collector_id=collector_id,
            exported_at=datetime.now(UTC),
            scope_hosts=("tiktok.com",),
            authenticated=True,
            user_agent=UA,
            accept_language="en-IE,en;q=0.9",
            cookies=(
                BrowserSessionCookie("sessionid", LOGIN_SECRET, ".tiktok.com", "/", -1, True, True),
            ),
        )

    async def export_clearance(self) -> BrowserClearanceBundle:
        type(self).clearance_calls += 1
        return BrowserClearanceBundle(
            exported_at=datetime.now(UTC),
            user_agent=UA,
            accept_language="en-IE,en;q=0.9",
            cookies=(
                BrowserSessionCookie(
                    "cf_clearance", CLEARANCE_SECRET, ".example.org", "/", -1, True, True
                ),
            ),
        )


@pytest.fixture
def browser(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> type[FakeBrowser]:
    FakeBrowser.exports = []
    FakeBrowser.clearance_calls = 0
    FakeBrowser.fail = False
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None,
        data_dir=tmp_path,
        browser_enabled=True,
        browser_agent_token="token-" + "x" * 40,
        browser_share_sessions=True,
    )
    monkeypatch.setattr(jobs, "get_settings", lambda: settings)
    monkeypatch.setattr(jobs, "BrowserAgentClient", FakeBrowser)
    monkeypatch.setattr(
        egress_policy, "get_settings", lambda: SimpleNamespace(https_proxy="", http_proxy="")
    )
    return FakeBrowser


async def run_tool(monkeypatch: pytest.MonkeyPatch, adapter: RecordingAdapter) -> tuple[str, str]:
    investigation_id, run_id = make_run()
    manager = JobManager()

    async def fake_emit(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(jobs, "get_adapter", lambda tool_id: adapter)
    monkeypatch.setattr(manager, "emit", fake_emit)
    await manager._run_tool(investigation_id, run_id)
    return investigation_id, run_id


@pytest.mark.asyncio
async def test_builtin_collector_gets_session_and_clearance_once_and_records_modes(
    browser: type[FakeBrowser], monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = RecordingAdapter()
    investigation_id, _ = await run_tool(monkeypatch, adapter)

    assert browser.exports == ["tiktok_public"]  # exported once for the run
    assert browser.clearance_calls == 1
    platform, external = adapter.seen
    assert platform.headers["cookie"] == f"sessionid={LOGIN_SECRET}"
    assert platform.headers["user-agent"] == UA
    # The subject-controlled host gets the clearance cookie only if its own domain matches;
    # it never receives the TikTok login.
    assert LOGIN_SECRET not in external.headers.get("cookie", "")
    assert external.headers["cookie"] == f"cf_clearance={CLEARANCE_SECRET}"

    with SessionLocal() as db:
        finding = db.scalar(select(Finding).where(Finding.investigation_id == investigation_id))
        events = db.scalars(
            select(AuditEvent).where(AuditEvent.investigation_id == investigation_id)
        ).all()
    assert finding is not None
    assert finding.extra["session_mode"] == "managed_browser"
    assert finding.extra["clearance_used"] is True
    assert finding.extra["clearance_hosts"] == ["example.org"]
    supplied = [event for event in events if event.event_type == "collector_session_supplied"]
    assert supplied and supplied[0].details["cookie_count"] == 1
    for blob in (str(finding.extra), str([event.details for event in events])):
        assert LOGIN_SECRET not in blob and CLEARANCE_SECRET not in blob


@pytest.mark.asyncio
async def test_builtin_collector_falls_back_to_anonymous_when_export_fails(
    browser: type[FakeBrowser], monkeypatch: pytest.MonkeyPatch
) -> None:
    browser.fail = True
    adapter = RecordingAdapter()
    investigation_id, _ = await run_tool(monkeypatch, adapter)
    assert all(
        "sessionid" not in request.headers.get("cookie", "") for request in adapter.seen
    )
    with SessionLocal() as db:
        finding = db.scalar(select(Finding).where(Finding.investigation_id == investigation_id))
        event = db.scalar(
            select(AuditEvent).where(
                AuditEvent.investigation_id == investigation_id,
                AuditEvent.event_type == "collector_session_unavailable",
            )
        )
    assert finding is not None and finding.extra["session_mode"] == "anonymous"
    assert event is not None and event.details["error_code"] == "browser_unavailable"


@pytest.mark.asyncio
async def test_runtime_toggle_off_blocks_all_sharing(
    browser: type[FakeBrowser], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        jobs, "get_runtime_options", lambda db: {"browser_share_sessions": False}
    )
    adapter = RecordingAdapter()
    await run_tool(monkeypatch, adapter)
    assert browser.exports == [] and browser.clearance_calls == 0
    assert all("cookie" not in request.headers for request in adapter.seen)


@pytest.mark.asyncio
async def test_container_tool_gets_no_session_when_routed_through_a_proxy(
    browser: type[FakeBrowser], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None,
        data_dir=tmp_path,
        browser_enabled=True,
        browser_agent_token="token-" + "x" * 40,
        browser_share_sessions=True,
        tor_proxy="socks5://tor:9050",
    )
    monkeypatch.setattr(jobs, "get_settings", lambda: settings)
    Base.metadata.create_all(engine)
    with SessionLocal.begin() as db:
        investigation = Investigation(
            title="Proxy",
            query=f"subject{uuid4().hex[:8]}",
            query_type="username",
            selected_tools=["maigret"],
            tags=[],
            status="running",
            proxy_name="tor_proxy",
        )
        run = ToolRun(tool_id="maigret", display_name="Maigret", status="queued", timeout_seconds=60)
        investigation.runs.append(run)
        db.add(investigation)
        db.flush()
        investigation_id, run_id = investigation.id, run.id
    manager = JobManager()

    async def fake_emit(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(jobs, "get_adapter", lambda tool_id: RecordingAdapter())
    monkeypatch.setattr(manager, "emit", fake_emit)
    await manager._run_tool(investigation_id, run_id)

    assert browser.exports == [] and browser.clearance_calls == 0
    with SessionLocal() as db:
        event = db.scalar(
            select(AuditEvent).where(
                AuditEvent.investigation_id == investigation_id,
                AuditEvent.event_type == "collector_session_unavailable",
            )
        )
    assert event is not None and event.details["error_code"] == "proxy_in_use"
