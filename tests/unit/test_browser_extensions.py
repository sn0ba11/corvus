import importlib.util
import json
import re
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.upstreams import upstreams
from app.models.db import Base
from app.services.browser_extensions import (
    BUNDLED_EXTENSION_CATALOG,
    EXTENSION_OPTION_DEFAULTS,
    enabled_extension_ids,
)
from app.services.runtime_settings import (
    get_runtime_options,
    reset_runtime_options,
    save_runtime_options,
)
from browser_agent import extensions as ext

ROOT = Path(__file__).parents[2]
BASE_ARGS = ("--disable-crash-reporter",)
BASE_IGNORED = ("--disable-dev-shm-usage",)


@pytest.fixture
def extension_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "extensions"
    for spec in ext.BUNDLED_EXTENSIONS:
        directory = root / spec.directory
        directory.mkdir(parents=True)
        (directory / "manifest.json").write_text(
            json.dumps({"manifest_version": 3, "name": spec.name, "version": "1.2.3"}),
            encoding="utf-8",
        )
    monkeypatch.setattr(ext, "EXTENSIONS_DIR", root)
    return root


def plan(engine: str, enabled: Any, **kwargs: Any) -> ext.LaunchPlan:
    return ext.plan_launch(
        engine, enabled, base_args=BASE_ARGS, base_ignored=BASE_IGNORED, **kwargs
    )


def test_launch_args_are_built_from_the_enabled_set(extension_root: Path) -> None:
    result = plan("chromium", ["mitaka", "archiveweb_page", "unknown"])
    paths = f"{extension_root}/archiveweb_page,{extension_root}/mitaka"
    assert f"--load-extension={paths}" in result.args
    assert f"--disable-extensions-except={paths}" in result.args
    assert result.args[0] == "--disable-crash-reporter"
    assert [spec.id for spec in result.loaded] == ["archiveweb_page", "mitaka"]
    assert str(extension_root / "singlefile") not in " ".join(result.args)


def test_buster_is_off_by_default(tmp_path: Path) -> None:
    assert "buster" not in ext.default_enabled_ids()
    assert ext.read_enabled_ids(tmp_path) == ext.default_enabled_ids()
    assert EXTENSION_OPTION_DEFAULTS["extension_buster"] is False
    assert all(
        value for key, value in EXTENSION_OPTION_DEFAULTS.items() if key != "extension_buster"
    )


def test_disable_extensions_is_ignored_only_when_extensions_are_loaded(
    extension_root: Path,
) -> None:
    assert "--disable-extensions" in plan("chromium", ["mitaka"]).ignored_default_args
    assert "--disable-dev-shm-usage" in plan("chromium", ["mitaka"]).ignored_default_args
    empty = plan("chromium", [])
    assert empty.ignored_default_args == BASE_IGNORED
    assert empty.args == BASE_ARGS
    # An enabled extension whose files are missing from the image is skipped.
    missing = plan("chromium", ["mitaka"], root=extension_root / "absent")
    assert missing.args == BASE_ARGS
    assert "--disable-extensions" not in missing.ignored_default_args


def test_analytics_hosts_are_blocked_while_extensions_load(extension_root: Path) -> None:
    assert ext.TELEMETRY_HOST_BLOCK_ARG in plan("chromium", ["invid_weverify"]).args
    assert ext.TELEMETRY_HOST_BLOCK_ARG not in plan("chromium", []).args


def test_firefox_engine_gets_no_extension_arguments(extension_root: Path) -> None:
    result = plan("firefox", ext.EXTENSION_IDS)
    assert result.args == BASE_ARGS
    assert result.ignored_default_args == BASE_IGNORED
    assert result.loaded == ()


def test_capture_mode_leaves_out_extensions_with_page_scripts(extension_root: Path) -> None:
    result = plan("chromium", ext.EXTENSION_IDS, capture_mode=True)
    loaded = {spec.id for spec in result.loaded}
    assert loaded == {"archiveweb_page", "invid_weverify"}
    assert {spec.id for spec in result.suspended} == {
        "search_by_image",
        "singlefile",
        "mitaka",
        "buster",
    }
    assert "singlefile" not in " ".join(result.args)


def test_selection_persists_and_ignores_unknown_ids(tmp_path: Path) -> None:
    assert ext.write_enabled_ids(tmp_path, ["buster", "bogus", "mitaka"]) == ("mitaka", "buster")
    assert ext.read_enabled_ids(tmp_path) == ("mitaka", "buster")
    assert ext.write_enabled_ids(tmp_path, []) == ()
    assert ext.read_enabled_ids(tmp_path) == ()
    ext.config_path(tmp_path).write_text("not json", encoding="utf-8")
    assert ext.read_enabled_ids(tmp_path) == ext.default_enabled_ids()


def test_settings_round_trip() -> None:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        defaults = get_runtime_options(db)
        assert defaults["extension_buster"] is False
        assert "buster" not in enabled_extension_ids(defaults)
        assert "singlefile" in enabled_extension_ids(defaults)
        saved = save_runtime_options(
            db, {"extension_buster": True, "extension_singlefile": False}
        )
        db.commit()
        assert saved["extension_buster"] is True
        reloaded = get_runtime_options(db)
        assert reloaded["extension_buster"] is True
        assert reloaded["extension_singlefile"] is False
        assert "buster" in enabled_extension_ids(reloaded)
        assert "singlefile" not in enabled_extension_ids(reloaded)
        assert reset_runtime_options(db)["extension_buster"] is False
        db.commit()
        assert get_runtime_options(db)["extension_buster"] is False


def test_app_catalogue_matches_the_browser_agent() -> None:
    assert [item.id for item in BUNDLED_EXTENSION_CATALOG] == list(ext.EXTENSION_IDS)
    for item, spec in zip(BUNDLED_EXTENSION_CATALOG, ext.BUNDLED_EXTENSIONS, strict=True):
        assert item.default_enabled == spec.default_enabled
        assert item.name == spec.name


def test_shipped_manifests_match_the_page_script_flags() -> None:
    """Flags reflect the bundled manifests: content scripts on ordinary web pages."""
    flagged = {spec.id for spec in ext.BUNDLED_EXTENSIONS if spec.page_scripts}
    assert flagged == {"search_by_image", "singlefile", "mitaka", "buster"}


@pytest.fixture
def agent_main(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    api = ModuleType("playwright.async_api")
    for name in ("BrowserContext", "Page", "Playwright", "Request", "Route"):
        setattr(api, name, type(name, (), {}))
    api.Error = type("PlaywrightError", (Exception,), {})  # type: ignore[attr-defined]
    api.async_playwright = lambda: None  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright", ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.async_api", api)
    path = ROOT / "browser_agent" / "main.py"
    spec = importlib.util.spec_from_file_location("browser_agent_main_ext_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "browser_agent_main_ext_test", module)
    spec.loader.exec_module(module)
    return module


def test_agent_launch_plan_follows_engine_and_saved_selection(
    agent_main: ModuleType, extension_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent_main, "PROFILE_DIR", tmp_path / "profile")
    ext.write_enabled_ids(tmp_path / "profile", ["mitaka"])
    monkeypatch.setattr(agent_main, "_active_browser_engine", "chromium")
    chromium = agent_main.current_launch_plan()
    assert any(arg.startswith("--load-extension=") for arg in chromium.args)
    assert "--disable-extensions" in chromium.ignored_default_args
    monkeypatch.setattr(agent_main, "_active_browser_engine", "firefox")
    firefox = agent_main.current_launch_plan()
    assert not any("extension" in arg for arg in firefox.args)
    assert "--disable-extensions" not in firefox.ignored_default_args


async def test_capture_manifest_records_enabled_extensions(
    agent_main: ModuleType, tmp_path: Path, extension_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakePage:
        url = "https://example.org/profile"

        async def title(self) -> str:
            return "Example"

        async def screenshot(self, **kwargs: Any) -> None:
            Path(kwargs["path"]).write_bytes(b"png")

        async def content(self) -> str:
            return "<html></html>"

    async def no_challenge(_page: object) -> None:
        return None

    monkeypatch.setattr(agent_main, "PROFILE_DIR", tmp_path / "profile")
    ext.write_enabled_ids(tmp_path / "profile", ["mitaka", "invid_weverify"])
    monkeypatch.setattr(agent_main, "detect_challenge", no_challenge)
    monkeypatch.setattr(agent_main, "validate_public_target", lambda url: url)
    monkeypatch.setattr(agent_main, "platform_policy", lambda url: None)
    monkeypatch.setattr(agent_main, "_active_browser_engine", "chromium")
    monkeypatch.setattr(
        agent_main, "_context", SimpleNamespace(browser=SimpleNamespace(version="149.0"))
    )
    plan_in_capture = ext.plan_launch(
        "chromium", ["mitaka", "invid_weverify"], base_args=(), base_ignored=(), capture_mode=True
    )
    monkeypatch.setattr(
        agent_main, "_loaded_extensions", tuple(ext.describe(s) for s in plan_in_capture.loaded)
    )
    monkeypatch.setattr(
        agent_main, "_suspended_extensions", tuple(s.id for s in plan_in_capture.suspended)
    )
    job = agent_main.PendingJob(
        request=agent_main.CaptureRequest(
            job_id="11111111-1111-1111-1111-111111111111",
            investigation_id="22222222-2222-2222-2222-222222222222",
            url="https://example.org/profile",
        ),
        page=FakePage(),
        artifact_dir=tmp_path / "artifacts",
    )
    job.artifact_dir.mkdir()
    result = await agent_main.capture_current_page(job)
    manifest = json.loads((job.artifact_dir / "manifest.json").read_text(encoding="utf-8"))
    recorded = manifest["extensions"]
    assert recorded["configured"] == ["invid_weverify", "mitaka"]
    assert [item["id"] for item in recorded["loaded"]] == ["invid_weverify"]
    assert recorded["loaded"][0]["version"] == "1.2.3"
    assert recorded["suspended_for_capture"] == ["mitaka"]
    assert [item["id"] for item in result.extensions] == ["invid_weverify"]
    assert result.extensions_suspended == ["mitaka"]


async def test_capture_manifest_has_no_extensions_for_firefox(
    agent_main: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakePage:
        url = "https://example.org/"

        async def title(self) -> str:
            return "Example"

        async def screenshot(self, **kwargs: Any) -> None:
            Path(kwargs["path"]).write_bytes(b"png")

        async def content(self) -> str:
            return "<html></html>"

    async def no_challenge(_page: object) -> None:
        return None

    monkeypatch.setattr(agent_main, "detect_challenge", no_challenge)
    monkeypatch.setattr(agent_main, "validate_public_target", lambda url: url)
    monkeypatch.setattr(agent_main, "platform_policy", lambda url: None)
    monkeypatch.setattr(agent_main, "_active_browser_engine", "firefox")
    monkeypatch.setattr(agent_main, "_loaded_extensions", ())
    monkeypatch.setattr(agent_main, "_suspended_extensions", ())
    monkeypatch.setattr(
        agent_main, "_context", SimpleNamespace(browser=SimpleNamespace(version="140.0"))
    )
    job = agent_main.PendingJob(
        request=agent_main.CaptureRequest(
            job_id="11111111-1111-1111-1111-111111111111",
            investigation_id="22222222-2222-2222-2222-222222222222",
            url="https://example.org/",
        ),
        page=FakePage(),
        artifact_dir=tmp_path / "artifacts",
    )
    job.artifact_dir.mkdir()
    result = await agent_main.capture_current_page(job)
    manifest = json.loads((job.artifact_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["extensions"] is None
    assert result.extensions == []


def test_dockerfile_pins_every_extension() -> None:
    dockerfile = (ROOT / "browser_agent" / "Dockerfile").read_text(encoding="utf-8")
    lock = upstreams()
    prebuilt = {
        "sock_ext_search_by_image": "SEARCH_BY_IMAGE_SHA256",
        "sock_ext_archiveweb_page": "ARCHIVEWEB_SHA256",
        "sock_ext_buster": "BUSTER_SHA256",
    }
    for key, arg in prebuilt.items():
        digest = lock[key]["sha256"]
        assert re.fullmatch(r"[0-9a-f]{64}", digest)
        assert f"ARG {arg}={digest}" in dockerfile
        assert lock[key]["artifact"] in dockerfile
        assert f"/{lock[key]['tag']}/" in dockerfile
    assert "sha256sum --check --strict" in dockerfile
    built = {
        "sock_ext_invid_weverify": "INVID_COMMIT",
        "sock_ext_singlefile": "SINGLEFILE_COMMIT",
        "sock_ext_mitaka": "MITAKA_COMMIT",
    }
    for key, arg in built.items():
        commit = lock[key]["commit"]
        assert re.fullmatch(r"[0-9a-f]{40}", commit)
        assert f"ARG {arg}={commit}" in dockerfile
    assert "pnpm install --frozen-lockfile" in dockerfile
    assert dockerfile.count("npm ci") == 2
    assert re.search(r"FROM node:[\w.-]+@sha256:[0-9a-f]{64}", dockerfile)
    for key in (*prebuilt, *built):
        assert lock[key]["license"]
        assert lock[key]["commit"] in (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_capture_mode_swap_is_off_by_default_and_never_relaunches(
    agent_main: ModuleType, extension_root: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The relaunch closes the officer's tabs, so it only happens when explicitly enabled.
    assert agent_main.EXTENSION_CAPTURE_MODE is False
    relaunched: list[bool] = []

    async def fake_relaunch() -> None:
        relaunched.append(True)

    monkeypatch.setattr(agent_main, "PROFILE_DIR", tmp_path / "profile")
    ext.write_enabled_ids(tmp_path / "profile", ["mitaka", "invid_weverify"])
    monkeypatch.setattr(agent_main, "_active_browser_engine", "chromium")
    monkeypatch.setattr(agent_main, "_relaunch_active_context", fake_relaunch)
    await agent_main.enter_capture_mode()
    assert relaunched == [] and agent_main._extension_capture_mode is False

    monkeypatch.setattr(agent_main, "EXTENSION_CAPTURE_MODE", True)
    await agent_main.enter_capture_mode()
    assert relaunched == [True]
    monkeypatch.setattr(agent_main, "_extension_capture_mode", False)
