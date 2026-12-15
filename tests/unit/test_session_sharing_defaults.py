"""Session sharing is on by default everywhere; a deployment-level off switch is reported."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api import routes
from app.core.config import Settings, get_settings
from app.db.session import engine
from app.main import app
from app.models.db import Base
from app.services.runtime_settings import DEFAULT_RUNTIME_OPTIONS

ROOT = Path(__file__).resolve().parents[2]


def test_deployment_setting_defaults_to_true_in_config_compose_and_env_example() -> None:
    assert Settings(_env_file=None).browser_share_sessions is True  # type: ignore[call-arg]
    assert DEFAULT_RUNTIME_OPTIONS["browser_share_sessions"] is True
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "OSINT_BROWSER_SHARE_SESSIONS: ${OSINT_BROWSER_SHARE_SESSIONS:-true}" in compose
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "OSINT_BROWSER_SHARE_SESSIONS=true" in example
    assert "OSINT_BROWSER_SHARE_SESSIONS=false" not in example


def test_installers_leave_an_explicit_choice_alone() -> None:
    # The default is already true; installers must not overwrite an operator's explicit false.
    assert "OSINT_BROWSER_SHARE_SESSIONS" not in (ROOT / "scripts" / "installer.py").read_text(
        encoding="utf-8"
    )
    assert "OSINT_BROWSER_SHARE_SESSIONS" not in (ROOT / "OSINTWorkbench.ps1").read_text(
        encoding="utf-8"
    )


def test_explicit_false_is_still_honoured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OSINT_BROWSER_SHARE_SESSIONS", "false")
    assert Settings(_env_file=None).browser_share_sessions is False  # type: ignore[call-arg]


def test_settings_page_reports_deployment_disabled_sharing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    Base.metadata.create_all(engine)
    base = get_settings()
    with TestClient(app) as client:
        enabled_page = client.get("/settings").text
        assert "disabled by the deployment" not in enabled_page

        disabled = base.model_copy(update={"browser_share_sessions": False})
        monkeypatch.setattr(routes, "get_settings", lambda: disabled)
        page = client.get("/settings").text
    assert "Session sharing is disabled by the deployment" in page
    assert "OSINT_BROWSER_SHARE_SESSIONS=false" in page
    assert "disabled by deployment" in page
