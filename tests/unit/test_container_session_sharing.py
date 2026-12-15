"""Container tools receive scoped session and clearance cookies; the runner re-validates them."""

from __future__ import annotations

import importlib.util
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from app.adapters.yt_dlp_metadata import YtDlpMetadataAdapter
from app.services.browser_agent import (
    BrowserAgentError,
    BrowserSessionBundle,
    BrowserSessionCookie,
)
from app.services.browser_cookies import BrowserCookie, get_clearance_store
from app.services.session_sharing import attach_container_session
from tool_containers.session_bridge import validate_session_context

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
SECRET = "synthetic-login-secret"  # noqa: S105
CLEARANCE_SECRET = "synthetic-clearance-secret"  # noqa: S105


def login(domain: str = ".youtube.com", name: str = "SID") -> BrowserSessionCookie:
    return BrowserSessionCookie(name, SECRET, domain, "/", -1, True, True)


def bundle(
    *cookies: BrowserSessionCookie, authenticated: bool = True, tool: str = "yt_dlp_metadata"
) -> BrowserSessionBundle:
    return BrowserSessionBundle(
        collector_id=tool,
        exported_at=datetime.now(UTC),
        scope_hosts=("youtube.com",),
        authenticated=authenticated,
        user_agent=UA,
        accept_language="en-IE,en;q=0.9",
        cookies=tuple(cookies),
    )


class FakeClient:
    def __init__(self, result: BrowserSessionBundle | BrowserAgentError) -> None:
        self.result = result

    async def export_session(self, collector_id: str) -> BrowserSessionBundle:
        if isinstance(self.result, BrowserAgentError):
            raise self.result
        return self.result

    async def export_clearance(self) -> Any:
        raise BrowserAgentError("browser_unavailable", "not used")


def seed_clearance(*cookies: BrowserCookie) -> None:
    get_clearance_store().replace(list(cookies), user_agent=UA, accept_language="en-IE,en;q=0.9")


def clearance(name: str, domain: str) -> BrowserCookie:
    return BrowserCookie(name, CLEARANCE_SECRET, domain, "/", -1.0, True)


async def attach(tool_id: str, result: Any) -> tuple[YtDlpMetadataAdapter, Any, list[Any]]:
    adapter = YtDlpMetadataAdapter()
    adapter.tool_id = tool_id  # the attach logic only needs the adapter's session hook
    audits: list[Any] = []
    outcome = await attach_container_session(
        adapter,
        tool_id,
        client=FakeClient(result),
        audit=lambda event, details: audits.append((event, details)),
        run_id="r1",
    )
    return adapter, outcome, audits


@pytest.mark.asyncio
async def test_yt_dlp_receives_scoped_jar_and_browser_identity() -> None:
    adapter, outcome, audits = await attach("yt_dlp_metadata", bundle(login()))
    context = adapter._session_context
    assert context is not None
    assert context["user_agent"] == UA
    assert [cookie["domain"] for cookie in context["cookies"]] == [".youtube.com"]
    assert outcome.session_mode == "managed_browser"
    assert audits[0][0] == "collector_session_supplied"
    assert SECRET not in str(audits)
    validated = validate_session_context("yt_dlp_metadata", context)
    assert validated["user_agent"] == UA


@pytest.mark.asyncio
async def test_clearance_is_added_only_within_each_tools_own_scope() -> None:
    seed_clearance(
        clearance("cf_clearance", ".youtube.com"),
        clearance("datadome", ".tiktok.com"),
        clearance("_abck", ".example.org"),
        clearance("bm_sz", ".linkedin.com"),
    )
    adapter, outcome, audits = await attach("yt_dlp_metadata", bundle(login()))
    context = adapter._session_context
    assert context is not None
    domains = sorted(cookie["domain"] for cookie in context["cookies"])
    assert domains == [".tiktok.com", ".youtube.com", ".youtube.com"]
    assert outcome.clearance_supplied is True
    event = next(details for name, details in audits if name == "collector_clearance_supplied")
    assert event["cookie_count"] == 2
    assert event["cookie_names"] == ["cf_clearance", "datadome"]
    assert CLEARANCE_SECRET not in str(audits)

    gallery, _, _ = await attach("gallery_dl", bundle(authenticated=False, tool="gallery_dl"))
    assert gallery._session_context is not None
    assert [c["domain"] for c in gallery._session_context["cookies"]] == [".tiktok.com"]

    maigret, _, _ = await attach("maigret", bundle(authenticated=False, tool="maigret"))
    assert maigret._session_context is not None
    assert sorted(c["domain"] for c in maigret._session_context["cookies"]) == [
        ".linkedin.com",
        ".tiktok.com",
    ]


@pytest.mark.asyncio
async def test_clearance_alone_is_supplied_when_not_logged_in_or_export_fails() -> None:
    seed_clearance(clearance("cf_clearance", ".reddit.com"))
    adapter, outcome, _ = await attach(
        "yt_dlp_metadata", bundle(login(), authenticated=False)
    )
    assert outcome.session_mode == "anonymous"
    assert outcome.clearance_supplied is True
    assert adapter._session_context is not None
    assert [c["name"] for c in adapter._session_context["cookies"]] == ["cf_clearance"]
    assert adapter._session_context["user_agent"] == UA

    adapter, outcome, audits = await attach(
        "yt_dlp_metadata", BrowserAgentError("browser_unavailable", "down")
    )
    assert outcome.session_mode == "anonymous"
    assert audits[0][1]["error_code"] == "browser_unavailable"
    assert adapter._session_context is not None
    assert [c["name"] for c in adapter._session_context["cookies"]] == ["cf_clearance"]


@pytest.mark.asyncio
async def test_nothing_is_attached_without_login_or_clearance() -> None:
    adapter, outcome, _ = await attach("yt_dlp_metadata", bundle(authenticated=False))
    assert adapter._session_context is None
    assert outcome.session_mode == "anonymous" and outcome.clearance_supplied is False


@pytest.mark.asyncio
async def test_instaloader_never_receives_clearance() -> None:
    seed_clearance(clearance("cf_clearance", ".instagram.com"))
    adapter, outcome, _ = await attach(
        "instaloader",
        bundle(authenticated=False, tool="instaloader"),
    )
    assert adapter._session_context is None
    assert outcome.clearance_supplied is False


def test_runner_rejects_out_of_scope_cookie_domains_for_yt_dlp() -> None:
    inside = {"name": "SID", "value": "v", "domain": ".youtube.com", "path": "/"}
    assert validate_session_context("yt_dlp_metadata", {"cookies": [inside]})["cookies"]
    for domain in (".linkedin.com", ".github.com", ".example.org", ".youtube.com.evil.example"):
        outside = {**inside, "domain": domain}
        with pytest.raises(ValueError, match="outside the collector scope"):
            validate_session_context("yt_dlp_metadata", {"cookies": [outside]})
    clearance_cookie = {**inside, "name": "cf_clearance", "domain": ".example.org"}
    with pytest.raises(ValueError, match="outside the collector scope"):
        validate_session_context("maigret", {"cookies": [clearance_cookie]})
    with pytest.raises(ValueError, match="invalid session cookie value"):
        validate_session_context(
            "yt_dlp_metadata", {"cookies": [{**inside, "value": "bad\x00value"}]}
        )


def load_runner(monkeypatch: pytest.MonkeyPatch, tool_id: str, tmp_path: Path) -> ModuleType:
    monkeypatch.syspath_prepend(str(Path(__file__).parents[2] / "tool_containers"))
    monkeypatch.delitem(sys.modules, "session_bridge", raising=False)
    monkeypatch.setenv("TOOL_ID", tool_id)
    monkeypatch.setenv("UPSTREAM_COMMIT", "0" * 40)
    spec = importlib.util.spec_from_file_location(
        f"runner_session_{tool_id}", Path(__file__).parents[2] / "tool_containers" / "runner.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    real_path = Path

    def mapped(*parts: Any) -> Path:
        first = real_path(*parts)
        if str(first).startswith("/output"):
            return real_path(tmp_path, *first.parts[2:])
        return first

    monkeypatch.setattr(module, "Path", mapped)
    return module


def test_runner_appends_cookie_jar_and_user_agent_after_validation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runner = load_runner(monkeypatch, "yt_dlp_metadata", tmp_path)
    job_id = "12345678-1234-1234-1234-123456789abc"
    # --cookies and --user-agent are not in the caller-visible allow-list: only the runner adds them.
    assert "--cookies" not in runner.ALLOWED_FLAGS["yt_dlp_metadata"]
    assert "--user-agent" not in runner.ALLOWED_FLAGS["yt_dlp_metadata"]
    with pytest.raises(ValueError, match="option is not allowed"):
        runner.validate(["yt-dlp", "--user-agent", "x", "https://youtube.com/watch?v=1"], job_id)
    command = runner.validate(
        ["yt-dlp", "--skip-download", "https://www.youtube.com/watch?v=1"], job_id
    )
    context = validate_session_context(
        "yt_dlp_metadata",
        {
            "cookies": [
                {"name": "SID", "value": SECRET, "domain": ".youtube.com", "path": "/"},
                {"name": "cf_clearance", "value": CLEARANCE_SECRET, "domain": ".google.com"},
            ],
            "user_agent": UA,
            "accept_language": "en",
        },
    )
    seen: dict[str, Any] = {}

    def fake_popen(arguments: list[str], **_kwargs: Any) -> Any:
        seen["arguments"] = arguments
        jar = Path(arguments[arguments.index("--cookies") + 1])
        seen["jar"] = jar.read_text(encoding="utf-8")
        seen["mode"] = jar.stat().st_mode & 0o777
        seen["path"] = jar
        raise OSError("stop before executing anything")

    monkeypatch.setattr(runner.subprocess, "Popen", fake_popen)
    runner.jobs[job_id] = {"state": "queued", "logs": [], "stdout": [], "stderr": []}
    runner._run_job(job_id, command, 30, context)

    arguments = seen["arguments"]
    assert arguments[arguments.index("--user-agent") + 1] == UA
    assert ".youtube.com" in seen["jar"] and "cf_clearance" in seen["jar"]
    assert seen["mode"] == 0o600
    assert not seen["path"].exists()  # removed after the job
    assert context == {}  # cookies cleared after use
