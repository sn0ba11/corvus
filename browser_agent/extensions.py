"""Browser extensions bundled into the managed Sock Browser (Chromium only).

The extensions are unpacked into the image at build time (see browser_agent/Dockerfile) and are
loaded with ``--load-extension``. The set that is loaded is chosen in the Corvus Settings page,
pushed to this service, and persisted next to the browser profile so that it survives restarts.
A change applies the next time the browser context is launched.

Extensions that inject content scripts into ordinary web pages are suspended while automated
captures run, so that evidence is not taken from a page an extension has touched.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

EXTENSIONS_DIR = Path(os.environ.get("BROWSER_EXTENSIONS_DIR", "/opt/corvus-extensions"))
CONFIG_FILE_NAME = ".corvus-extensions.json"
# Playwright adds this to every Chromium launch; it would silently stop --load-extension working.
DISABLE_EXTENSIONS_DEFAULT_ARG = "--disable-extensions"
# InVID-WeVerify contains a Google Analytics 4 reporter. Case data must not leave through it, so
# the analytics hosts do not resolve while extensions are loaded.
TELEMETRY_HOST_BLOCK_ARG = (
    "--host-resolver-rules="
    "MAP www.google-analytics.com ~NOTFOUND, MAP region1.google-analytics.com ~NOTFOUND, "
    "MAP analytics.google.com ~NOTFOUND"
)


@dataclass(frozen=True)
class ExtensionSpec:
    id: str
    name: str
    directory: str
    default_enabled: bool
    # True when the manifest declares content scripts that run on ordinary web pages. Such an
    # extension is not loaded while an automated capture runs.
    page_scripts: bool


BUNDLED_EXTENSIONS: tuple[ExtensionSpec, ...] = (
    ExtensionSpec("search_by_image", "Search by Image", "search_by_image", True, True),
    ExtensionSpec("archiveweb_page", "ArchiveWeb.page", "archiveweb_page", True, False),
    ExtensionSpec("singlefile", "SingleFile", "singlefile", True, True),
    ExtensionSpec("invid_weverify", "InVID-WeVerify", "invid_weverify", True, False),
    ExtensionSpec("mitaka", "Mitaka", "mitaka", True, True),
    ExtensionSpec("buster", "Buster: Captcha Solver for Humans", "buster", False, True),
)
EXTENSION_IDS: tuple[str, ...] = tuple(spec.id for spec in BUNDLED_EXTENSIONS)
ExtensionId = Literal[
    "search_by_image", "archiveweb_page", "singlefile", "invid_weverify", "mitaka", "buster"
]
_SPECS = {spec.id: spec for spec in BUNDLED_EXTENSIONS}


def default_enabled_ids() -> tuple[str, ...]:
    return tuple(spec.id for spec in BUNDLED_EXTENSIONS if spec.default_enabled)


def normalise_ids(values: Iterable[object]) -> tuple[str, ...]:
    """Known extension ids in catalogue order, without duplicates."""
    wanted = {str(value) for value in values}
    return tuple(spec.id for spec in BUNDLED_EXTENSIONS if spec.id in wanted)


def config_path(profile_dir: Path) -> Path:
    return profile_dir / CONFIG_FILE_NAME


def read_enabled_ids(profile_dir: Path) -> tuple[str, ...]:
    """The persisted selection, or the defaults when nothing valid has been saved."""
    try:
        payload = json.loads(config_path(profile_dir).read_text(encoding="utf-8"))
        enabled = payload["enabled"]
        if isinstance(enabled, list):
            return normalise_ids(enabled)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return default_enabled_ids()


def write_enabled_ids(profile_dir: Path, ids: Iterable[object]) -> tuple[str, ...]:
    selected = normalise_ids(ids)
    profile_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=profile_dir, prefix=".corvus-extensions-")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump({"enabled": list(selected)}, stream)
        os.chmod(temporary, 0o600)
        os.replace(temporary, config_path(profile_dir))
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return selected


def extension_path(spec: ExtensionSpec, root: Path | None = None) -> Path:
    return (root or EXTENSIONS_DIR) / spec.directory


def read_manifest(spec: ExtensionSpec, root: Path | None = None) -> dict[str, Any] | None:
    try:
        manifest = json.loads(
            (extension_path(spec, root) / "manifest.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return None
    return manifest if isinstance(manifest, dict) else None


def describe(spec: ExtensionSpec, root: Path | None = None) -> dict[str, object]:
    manifest = read_manifest(spec, root) or {}
    return {
        "id": spec.id,
        "name": spec.name,
        "version": str(manifest.get("version") or "unknown"),
        "manifest_version": manifest.get("manifest_version"),
        "path": str(extension_path(spec, root)),
    }


@dataclass(frozen=True)
class LaunchPlan:
    args: tuple[str, ...]
    ignored_default_args: tuple[str, ...]
    loaded: tuple[ExtensionSpec, ...]
    suspended: tuple[ExtensionSpec, ...]


def plan_launch(
    engine: str,
    enabled_ids: Iterable[object],
    *,
    base_args: Sequence[str],
    base_ignored: Sequence[str],
    capture_mode: bool = False,
    root: Path | None = None,
) -> LaunchPlan:
    """Chromium launch arguments for the selected extensions.

    The Firefox engine never receives extension arguments. In capture mode extensions with page
    content scripts are left out. Extensions whose files are missing from the image are skipped.
    """
    if engine != "chromium":
        return LaunchPlan(tuple(base_args), tuple(base_ignored), (), ())
    selected = [
        _SPECS[item]
        for item in normalise_ids(enabled_ids)
        if (extension_path(_SPECS[item], root) / "manifest.json").is_file()
    ]
    suspended = tuple(spec for spec in selected if capture_mode and spec.page_scripts)
    loaded = tuple(spec for spec in selected if spec not in suspended)
    args = list(base_args)
    ignored = list(base_ignored)
    if loaded:
        paths = ",".join(str(extension_path(spec, root)) for spec in loaded)
        args += [
            f"--disable-extensions-except={paths}",
            f"--load-extension={paths}",
            TELEMETRY_HOST_BLOCK_ARG,
        ]
        if DISABLE_EXTENSIONS_DEFAULT_ARG not in ignored:
            ignored.append(DISABLE_EXTENSIONS_DEFAULT_ARG)
    return LaunchPlan(tuple(args), tuple(ignored), loaded, suspended)
