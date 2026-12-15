"""Blocking probe. MANUAL USE ONLY: never invoked by pytest, CI or the application.

An officer runs this on their own network to compare how the public endpoints Corvus collectors
use answer the plain Corvus client and the browser-impersonating client. Each endpoint is requested
twice (plain, then impersonated) with a pause between every request, and a table of statuses,
Retry-After values and notes (challenge pages, blocks) is printed.

It uses ``safe_client`` so DNS pinning and the egress policy apply exactly as in the application.
Nothing is written anywhere except stdout. The Retry-After retry of the egress layer is switched
off for the probe so that a 429 is reported as the source sent it.

    uv run python scripts/blocking_probe.py --username octocat --domain example.com --pause 10
    uv run python scripts/blocking_probe.py --only devto,tiktok --pause 20
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import quote, urlencode

# Report responses as sent; must be set before the settings are first read.
os.environ["OSINT_RETRY_AFTER_MAX_SECONDS"] = "0"

import httpx  # noqa: E402

from app.core.config import get_settings  # noqa: E402
from app.services.egress_policy import (  # noqa: E402
    DEFAULT_USER_AGENT,
    EgressPolicyError,
    safe_client,
)

MAX_BYTES = 256 * 1024
CHALLENGE_MARKERS = (
    ("just a moment", "Cloudflare 'Just a moment' interstitial"),
    ("cf-chl", "Cloudflare challenge script"),
    ("cf-mitigated", "Cloudflare mitigation"),
    ("attention required", "Cloudflare 'Attention Required' page"),
    ("captcha", "captcha"),
    ("are you a robot", "robot check"),
    ("access denied", "access denied page"),
    ("unusual traffic", "unusual-traffic page"),
)


@dataclass(frozen=True)
class Endpoint:
    key: str
    label: str
    build: Callable[[str, str], str]  # (username, domain) -> URL


ENDPOINTS: tuple[Endpoint, ...] = (
    Endpoint("devto", "dev.to users API (username_public)",
             lambda u, d: "https://dev.to/api/users/by_username?" + urlencode({"url": u})),
    Endpoint("tiktok", "TikTok profile page (tiktok_public)", lambda u, d: f"https://www.tiktok.com/@{quote(u, safe='._-')}"),
    Endpoint("telegram", "Telegram t.me page (telegram_public)", lambda u, d: f"https://t.me/{quote(u, safe='._-')}"),
    Endpoint("snapchat", "Snapchat profile page (snapchat_public)", lambda u, d: f"https://www.snapchat.com/@{quote(u, safe='._-')}"),
    Endpoint("bing", "Bing RSS search (bing_name)",
             lambda u, d: "https://www.bing.com/search?" + urlencode({"format": "rss", "q": f'"{u}"'})),
    Endpoint("reddit", "Reddit about.json (profile_verification)",
             lambda u, d: f"https://www.reddit.com/user/{quote(u, safe='')}/about.json"),
    Endpoint("site", "Target site root (site_intelligence)", lambda u, d: f"https://{d}/"),
    Endpoint("keybase", "Keybase lookup API (username_public)",
             lambda u, d: "https://keybase.io/_/api/1.0/user/lookup.json?" + urlencode({"usernames": u})),
    Endpoint("dockerhub", "Docker Hub users API (username_public)",
             lambda u, d: f"https://hub.docker.com/v2/users/{quote(u.lower(), safe='')}/"),
    Endpoint("chesscom", "Chess.com public API (username_public)",
             lambda u, d: f"https://api.chess.com/pub/player/{quote(u.lower(), safe='')}"),
    Endpoint("github", "GitHub users API (username_public)", lambda u, d: f"https://api.github.com/users/{quote(u, safe='')}"),
)


@dataclass
class Outcome:
    status: str
    retry_after: str | None
    note: str


async def fetch(url: str, *, impersonate: bool, timeout: float) -> Outcome:
    notes: list[str] = []
    try:
        async with safe_client(timeout=timeout, user_agent=DEFAULT_USER_AGENT, impersonate=impersonate) as client:
            async with client.stream("GET", url, headers={"Accept": "text/html,application/json;q=0.9,*/*;q=0.5"}) as response:
                status = str(response.status_code)
                retry_after = response.headers.get("retry-after")
                if response.headers.get("cf-mitigated"):
                    notes.append(f"cf-mitigated: {response.headers['cf-mitigated']}")
                if response.is_redirect:
                    notes.append("redirect -> " + response.headers.get("location", "?")[:60])
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    chunks.append(chunk)
                    size += len(chunk)
                    if size >= MAX_BYTES:
                        break  # the first 256 KiB is enough to recognise a challenge page
                body = b"".join(chunks)[:MAX_BYTES]
        text = body.decode("utf-8", errors="replace").casefold()
        for marker, label in CHALLENGE_MARKERS:
            if marker in text:
                notes.append(f"challenge page detected: {label}")
                break
        if status in {"403", "429", "503"} and not notes:
            notes.append("blocked or throttled")
        return Outcome(status, retry_after, "; ".join(notes))
    except httpx.TimeoutException:
        return Outcome("timeout", None, "")
    except (httpx.HTTPError, EgressPolicyError) as exc:
        return Outcome("error", None, f"{type(exc).__name__}: {str(exc)[:80]}")


def print_table(rows: list[tuple[str, Outcome, Outcome]]) -> None:
    headers = ("endpoint", "plain", "impersonated", "retry-after (plain/imp)", "notes")
    body = [
        (
            label,
            plain.status,
            imp.status,
            f"{plain.retry_after or '-'}/{imp.retry_after or '-'}",
            "; ".join(part for part in (f"plain: {plain.note}" if plain.note else "", f"imp: {imp.note}" if imp.note else "") if part),
        )
        for label, plain, imp in rows
    ]
    widths = [max(len(str(row[i])) for row in [headers, *body]) for i in range(len(headers))]
    for row in [headers, tuple("-" * w for w in widths), *body]:
        print("  ".join(str(cell).ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip())


async def run(args: argparse.Namespace) -> int:
    if not get_settings().browser_impersonation:
        print("OSINT_BROWSER_IMPERSONATION is off: the 'impersonated' column will use the plain client too.", file=sys.stderr)
    wanted = {key.strip() for key in args.only.split(",") if key.strip()} if args.only else None
    selected = [e for e in ENDPOINTS if wanted is None or e.key in wanted]
    if wanted and (unknown := wanted - {e.key for e in ENDPOINTS}):
        print(f"unknown endpoint key(s): {', '.join(sorted(unknown))}", file=sys.stderr)
        return 2
    selected = selected[: args.limit] if args.limit else selected
    username = args.username.strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", username):
        print("username must be 1-64 characters of letters, digits, '_', '.' or '-'", file=sys.stderr)
        return 2
    rows: list[tuple[str, Outcome, Outcome]] = []
    for index, endpoint in enumerate(selected):
        url = endpoint.build(username, args.domain)
        print(f"[{index + 1}/{len(selected)}] {endpoint.label}", file=sys.stderr, flush=True)
        plain = await fetch(url, impersonate=False, timeout=args.timeout)
        await asyncio.sleep(args.pause)
        imp = await fetch(url, impersonate=True, timeout=args.timeout)
        rows.append((endpoint.label, plain, imp))
        if index < len(selected) - 1:
            await asyncio.sleep(args.pause)
    print()
    print_table(rows)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--username", default="octocat", help="public test username (default: octocat)")
    parser.add_argument("--domain", default="example.com", help="public test domain for the site-root probe")
    parser.add_argument("--pause", type=float, default=10.0, help="seconds between requests (default 10)")
    parser.add_argument("--timeout", type=float, default=20.0, help="per-request timeout in seconds")
    parser.add_argument("--only", default="", help="comma-separated endpoint keys: " + ",".join(e.key for e in ENDPOINTS))
    parser.add_argument("--limit", type=int, default=0, help="probe only the first N selected endpoints")
    args = parser.parse_args()
    if args.pause < 1:
        parser.error("--pause must be at least 1 second")
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
