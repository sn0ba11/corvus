"""Catalogue of the extensions bundled into the managed Sock Browser.

The browser agent holds the unpacked files and the launch logic (browser_agent/extensions.py).
This module is what the Settings page uses: labels, descriptions, defaults and the runtime
option key behind each toggle. A change applies the next time the browser context is launched.
"""

from __future__ import annotations

from dataclasses import dataclass

EXTENSION_OPTION_PREFIX = "extension_"


@dataclass(frozen=True)
class BundledExtension:
    id: str
    name: str
    licence: str
    default_enabled: bool
    summary: str
    note: str = ""

    @property
    def option_key(self) -> str:
        return f"{EXTENSION_OPTION_PREFIX}{self.id}"


BUNDLED_EXTENSION_CATALOG: tuple[BundledExtension, ...] = (
    BundledExtension(
        "search_by_image",
        "Search by Image",
        "GPL-3.0",
        True,
        "Right-click an image to run a reverse image search on several engines.",
        "Sends the image or its address to the search engine you pick, only when you click.",
    ),
    BundledExtension(
        "archiveweb_page",
        "ArchiveWeb.page",
        "AGPL-3.0-or-later",
        True,
        "Record browsing into a WACZ web archive stored in the browser profile.",
        "Uses the debugger permission, which attaches only while you are recording.",
    ),
    BundledExtension(
        "singlefile",
        "SingleFile",
        "AGPL-3.0",
        True,
        "Save the current page as one self-contained HTML file.",
        "Suspended during automated captures.",
    ),
    BundledExtension(
        "invid_weverify",
        "InVID-WeVerify",
        "MIT",
        True,
        "Video and image verification toolbox: keyframes, metadata, magnifier, forensic filters.",
        "Basic tools work without an account; the advanced tools need a free account created "
        "with the extension's own sign-in.",
    ),
    BundledExtension(
        "mitaka",
        "Mitaka",
        "MIT",
        True,
        "Select an IP address, domain, hash or other indicator and search it on threat-intelligence sites.",
        "Suspended during automated captures.",
    ),
    BundledExtension(
        "buster",
        "Buster: Captcha Solver for Humans",
        "GPL-3.0",
        False,
        "Helps you solve reCAPTCHA audio challenges yourself, using a speech-recognition service.",
        "Off by default. Sends challenge audio to a third-party speech service and can use "
        "native messaging; Corvus never starts it, and it is suspended during automated captures.",
    ),
)
EXTENSION_OPTION_DEFAULTS: dict[str, bool] = {
    item.option_key: item.default_enabled for item in BUNDLED_EXTENSION_CATALOG
}


def enabled_extension_ids(runtime_options: dict[str, bool]) -> list[str]:
    return [
        item.id
        for item in BUNDLED_EXTENSION_CATALOG
        if runtime_options.get(item.option_key, item.default_enabled)
    ]
