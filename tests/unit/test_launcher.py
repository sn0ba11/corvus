from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from scripts import installer

ROOT = Path(__file__).resolve().parents[2]


def read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def test_shortcuts_point_at_start_launcher_not_the_bare_url() -> None:
    workbench = read("OSINTWorkbench.ps1")
    block = workbench[workbench.index("function Refresh-WindowsShortcuts"):workbench.index("function Get-EnvValues")]
    assert '$startScript = Join-Path $Root "Start-Corvus.ps1"' in block
    assert '$shortcutPath = Join-Path $target "Corvus.lnk"' in block
    assert "-File `\"$startScript`\"" in block
    assert "$shortcut.TargetPath = $powershellExe" in block
    assert "-WindowStyle Hidden" in block
    assert "$shortcut.Arguments = $workbenchUrl" not in block
    assert '$shortcut.IconLocation = "$icon,0"' in block
    nsis = read("installer/windows/OSINTWorkbench.nsi")
    assert "Start-Corvus.ps1" in nsis
    assert 'CreateShortCut "$DESKTOP\\Stop Corvus.lnk"' in nsis
    assert 'CreateShortCut "$SMPROGRAMS\\Corvus\\Stop Corvus.lnk"' in nsis
    assert 'Delete "$DESKTOP\\Stop Corvus.lnk"' in nsis


def test_stop_shortcut_exists_and_stop_script_uses_stop_not_down() -> None:
    workbench = read("OSINTWorkbench.ps1")
    assert '$stopShortcutPath = Join-Path $target "Stop Corvus.lnk"' in workbench
    assert 'Join-Path $Root "Stop-Corvus.ps1"' in workbench
    assert '[ValidateSet("install", "update", "rollback", "backup", "status", "shortcuts", "start", "stop")]' in workbench
    stop = read("Stop-Corvus.ps1")
    assert '@("compose", "stop")' in stop
    assert '"down"' not in stop
    assert "Stop Corvus and free its memory?" in stop
    assert "running will be stopped" in stop
    assert "docker desktop" in stop.lower()


def test_start_launcher_never_rebuilds_and_checks_services() -> None:
    start = read("Start-Corvus.ps1")
    assert '"up", "-d", "--no-build"' in start
    assert '"build"' not in start
    assert '"--force-recreate"' not in start
    common = read("Corvus-Launcher.Common.ps1")
    assert '"config", "--services"' in common
    assert '"ps", "--status", "running", "--services"' in common
    assert "/healthz" in start
    assert "launcher.log" in start
    assert "Docker Desktop.exe" in common


def test_no_wsl_shutdown_anywhere() -> None:
    for name in ("Start-Corvus.ps1", "Stop-Corvus.ps1", "Corvus-Launcher.Common.ps1", "OSINTWorkbench.ps1"):
        text = read(name).lower()
        assert not re.search(r"wsl(\.exe)?\s+--shutdown", text), name


def test_uninstaller_removes_stop_shortcut() -> None:
    uninstall = read("installer/windows/Uninstall-OSINTWorkbench.ps1")
    assert '"Stop Corvus.lnk"' in uninstall
    assert "Remove-Item" in uninstall


def test_healthz_route_exists() -> None:
    assert '@router.get("/healthz")' in read("app/api/routes.py")


def _record(monkeypatch: pytest.MonkeyPatch, outputs: dict[tuple[str, ...], str]) -> list[tuple[str, ...]]:
    calls: list[tuple[str, ...]] = []

    def fake_compose(*args: str, capture: bool = False, check: bool = True) -> str:
        calls.append(args)
        return outputs.get(args, "")

    monkeypatch.setattr(installer, "compose", fake_compose)
    monkeypatch.setattr(installer, "prerequisites", lambda: None)
    monkeypatch.setattr(installer, "health", lambda deadline=0: True)
    return calls


def test_installer_start_uses_no_build_and_retries_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    ps = ("ps", "--status", "running", "--services")
    calls = _record(monkeypatch, {("config", "--services"): "app\nmaigret\n", ps: "app\n"})
    installer.start_command()
    assert calls[0] == ("up", "-d", "--no-build")
    assert ("up", "-d", "--no-build", "maigret") in calls
    assert all("build" not in c or "--no-build" in c for c in calls)
    assert not any(c and c[0] == "down" for c in calls)


def test_installer_start_skips_retry_when_all_running(monkeypatch: pytest.MonkeyPatch) -> None:
    ps = ("ps", "--status", "running", "--services")
    calls = _record(monkeypatch, {("config", "--services"): "app\n", ps: "app\n"})
    installer.start_command()
    assert [c for c in calls if c[:2] == ("up", "-d")] == [("up", "-d", "--no-build")]


def test_installer_stop_uses_compose_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _record(monkeypatch, {})
    installer.stop_command()
    assert calls == [("stop",)]


def test_installer_cli_accepts_start_and_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    monkeypatch.setattr(installer, "start_command", lambda: seen.append("start"))
    monkeypatch.setattr(installer, "stop_command", lambda: seen.append("stop"))
    for command in ("start", "stop"):
        monkeypatch.setattr("sys.argv", ["installer.py", command])
        installer.main()
    assert seen == ["start", "stop"]


def test_blackbird_is_a_core_service() -> None:
    assert "blackbird" in installer.CORE_SERVICES
    assert '"blackbird"' in read("OSINTWorkbench.ps1")


def test_powershell_scripts_parse() -> None:
    import shutil

    pwsh = shutil.which("pwsh")
    if pwsh is None:
        pytest.skip("pwsh not available")
    for name in ("Start-Corvus.ps1", "Stop-Corvus.ps1", "Corvus-Launcher.Common.ps1", "OSINTWorkbench.ps1",
                 "installer/windows/Uninstall-OSINTWorkbench.ps1"):
        script = (
            "$e=$null;$t=$null;[void][System.Management.Automation.Language.Parser]::ParseFile("
            f"'{ROOT / name}',[ref]$t,[ref]$e);if($e){{$e|%{{$_.Message}};exit 1}}"
        )
        result = subprocess.run(  # noqa: S603
            [pwsh, "-NoProfile", "-Command", script], capture_output=True, text=True
        )
        assert result.returncode == 0, f"{name}: {result.stdout}{result.stderr}"
