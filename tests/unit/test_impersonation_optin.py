"""Guards the documented decision about which collectors impersonate a browser."""

from __future__ import annotations

import ast
from pathlib import Path

APP = Path(__file__).resolve().parents[2] / "app"

# Ordinary websites and profile pages. Documented APIs that expect an honest client identity
# or an API key (GitHub, Companies House, GLEIF, OpenAlex, RDAP, CRO, VIES, OTX, URLScan, Steam,
# keyservers, Gravatar, Common Crawl, Wayback, OpenPhish, DuckDuckGo, federated/Entra discovery,
# infrastructure lookups, WhatsMyName dataset) must stay on the default client.
IMPERSONATING_MODULES = {
    "adapters/bing_name.py",
    "adapters/marketplace_profiles.py",
    "adapters/phone_presence.py",
    "adapters/site_intelligence.py",
    "adapters/telegram_public.py",  # also serves snapchat_public
    "adapters/tiktok_public.py",
    "adapters/username_public.py",  # dev.to only; see IMPERSONATED_PROVIDERS
    "services/image_cache.py",
    "services/location_collection.py",
    "services/profile_enrichment.py",
    "services/profile_verification.py",
}


def _modules_calling_safe_client(*, impersonating: bool) -> set[str]:
    found: set[str] = set()
    for path in APP.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and getattr(node.func, "id", None) == "safe_client"):
                continue
            opted_in = any(
                kw.arg == "impersonate" and isinstance(kw.value, ast.Constant) and kw.value.value is True
                for kw in node.keywords
            )
            if opted_in == impersonating:
                found.add(path.relative_to(APP).as_posix())
    return found


def test_only_website_collectors_opt_in_to_impersonation() -> None:
    assert _modules_calling_safe_client(impersonating=True) == IMPERSONATING_MODULES


def test_username_public_impersonates_only_devto() -> None:
    from app.adapters.username_public import IMPERSONATED_PROVIDERS, PROVIDERS

    assert IMPERSONATED_PROVIDERS == {"devto"} and "devto" in PROVIDERS
