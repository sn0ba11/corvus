"""Bounded username lookups on online marketplaces: Vinted, eBay and Adverts.ie.

Each site is checked differently because each exposes a different surface:

* Vinted has an anonymous user-search API. Only an exact, case-insensitive ``login`` match is a hit.
* eBay serves ``/usr/<name>`` pages behind bot protection. Only the page that positively says the
  user was not found is a miss; a block or an unrecognised page is inconclusive.
* Adverts.ie profiles are keyed by numeric ID, so a username cannot be looked up directly. The
  local SearXNG instance is asked for indexed member pages and each candidate page's display
  name is compared with the username.

Hits are leads for manual verification: a matching handle or display name does not establish
identity. Anonymous cookies obtained from a site stay in that site's own client and are never
written to the shared clearance store or to the findings.
"""

from __future__ import annotations

import asyncio
import html
import json
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

import httpx
from sqlalchemy.exc import SQLAlchemyError

from app.adapters.base import Adapter, ExecutionResult, HealthResult, LogCallback
from app.core.config import get_settings
from app.db.session import SessionLocal
from app.models.schemas import FindingRecord, FindingStatus, ProfileEvidence, QueryType
from app.services.browser_cookies import EBAY_SESSION_SCOPE
from app.services.egress_policy import (
    EgressPolicyError,
    fetch_profile,
    read_bounded_response,
    safe_client,
)
from app.services.searxng_settings import DEFAULT_ENGINE_IDS, get_active_searxng_engines

RESULT_FILENAME = "marketplace-profiles.json"
MAX_JSON_BYTES = 1024 * 1024
MAX_PAGE_BYTES = 2 * 1024 * 1024
MAX_SEARXNG_BYTES = 2 * 1024 * 1024
MAX_ADVERTS_CANDIDATES = 5
MIN_PARTIAL_MATCH_LENGTH = 4
SITES = ("vinted", "ebay", "adverts")
NAMES = {"vinted": "Vinted", "ebay": "eBay", "adverts": "Adverts.ie"}
USERNAME_PATTERNS = {
    "vinted": re.compile(r"[A-Za-z0-9_.\-]{2,64}"),
    "ebay": re.compile(r"[A-Za-z0-9_.\-]{3,64}"),
    "adverts": re.compile(r"[A-Za-z0-9_.\-]{3,64}"),
}
VINTED_ORIGIN = "https://www.vinted.ie"
EBAY_ORIGIN = "https://www.ebay.com"
ADVERTS_ORIGIN = "https://www.adverts.ie"
EBAY_NOT_FOUND_TEXT = "Sorry, this user was not found."
ADVERTS_MEMBER_PATH = re.compile(r"/member/(\d{1,10})/?")
ADVERTS_TITLE = re.compile(r"<title>\s*Public Profile for\s+(.{1,200}?)\s*</title>", re.S | re.I)
ADVERTS_ROW = r"<td>\s*{label}:\s*</td>\s*<td>\s*(.{{1,200}}?)\s*</td>"
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
)


def profile_url(site: str, username: str) -> str | None:
    """The page an officer opens to verify a site result, where the site has one for a name."""

    if site == "ebay":
        return f"{EBAY_ORIGIN}/usr/{quote(username, safe='._-')}"
    return None


def normalise_name(value: str) -> str:
    return re.sub(r"\s+", "", html.unescape(value)).casefold()


def _clean(value: Any, limit: int = 300) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(html.unescape(re.sub(r"<[^>]*>", " ", value)).split())
    return text[:limit] or None


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def vinted_exact_user(payload: Any, username: str) -> dict[str, Any] | None:
    users = payload.get("users") if isinstance(payload, dict) else None
    if not isinstance(users, list):
        return None
    for row in users[:50]:
        if isinstance(row, dict) and isinstance(row.get("login"), str) and row["login"].casefold() == username.casefold():
            return row
    return None


def vinted_public_fields(user: dict[str, Any]) -> dict[str, Any]:
    """Pick the public profile fields only; tokens, anonymous IDs and real names are never kept."""

    identifier = user.get("id")
    login = _clean(user.get("login"), 100)
    share = _clean(user.get("share_profile_url"), 500)
    if not isinstance(identifier, int) or isinstance(identifier, bool) or not login:
        return {}
    if not (share and share.startswith(f"{VINTED_ORIGIN}/member/")):
        share = f"{VINTED_ORIGIN}/member/{identifier}-{quote(login, safe='')}"
    photo = user.get("photo")
    avatar = _clean(photo.get("url") if isinstance(photo, dict) else None, 1000)
    reputation = user.get("feedback_reputation")
    return {
        "id": identifier,
        "login": login,
        "profile_url": share,
        "about": _clean(user.get("about"), 1000),
        "country": _clean(user.get("country_title"), 100),
        "country_code": _clean(user.get("country_iso_code") or user.get("country_code"), 8),
        "city": _clean(user.get("city"), 100),
        "avatar_url": avatar if avatar and avatar.startswith("https://") else None,
        "item_count": _count(user.get("item_count")),
        "followers": _count(user.get("followers_count")),
        "following": _count(user.get("following_count")),
        "feedback_count": _count(user.get("feedback_count")),
        "positive_feedback_count": _count(user.get("positive_feedback_count")),
        "neutral_feedback_count": _count(user.get("neutral_feedback_count")),
        "negative_feedback_count": _count(user.get("negative_feedback_count")),
        "feedback_reputation": reputation
        if isinstance(reputation, int | float) and not isinstance(reputation, bool)
        else None,
        "last_seen_at": _clean(user.get("last_loged_on_ts"), 40),
        "is_on_holiday": user.get("is_on_holiday") if isinstance(user.get("is_on_holiday"), bool) else None,
        "business_account": user.get("business") if isinstance(user.get("business"), bool) else None,
    }


def ebay_page_verdict(status_code: int, text: str, username: str) -> str:
    """``not_found`` only when eBay's own profile page says the user does not exist."""

    if status_code not in {200, 404}:
        return "blocked"
    echoed = f'"usr":"{username.casefold()}"' in text.casefold().replace(" ", "")
    if EBAY_NOT_FOUND_TEXT in text and "profilesweb" in text and echoed:
        return "not_found"
    # An existing profile: eBay's profile app echoes the name, titles the page "<name> on eBay"
    # and shows "Member since", with no not-found notice. All four signals are required.
    title = re.search(r"<title>\s*(.*?)\s*</title>", text, re.S | re.I)
    if (
        status_code == 200
        and "profilesweb" in text
        and echoed
        and EBAY_NOT_FOUND_TEXT not in text
        and "Member since" in text
        and title is not None
        and title.group(1).casefold() == f"{username.casefold()} on ebay"
    ):
        return "found"
    return "blocked" if "Error Page | eBay" in text else "unrecognised"


def adverts_member_url(url: str) -> str | None:
    """Canonical member URL for a search hit, or None unless it is exactly a member page."""

    try:
        parsed = urlsplit(url.strip())
    except ValueError:
        return None
    if parsed.scheme != "https" or parsed.netloc.casefold() not in {"adverts.ie", "www.adverts.ie"}:
        return None
    if parsed.query or parsed.fragment:
        return None
    match = ADVERTS_MEMBER_PATH.fullmatch(parsed.path)
    return f"{ADVERTS_ORIGIN}/member/{int(match.group(1))}/" if match else None


def parse_adverts_member(text: str) -> dict[str, Any] | None:
    title = ADVERTS_TITLE.search(text)
    name = _clean(title.group(1), 200) if title else None
    if not name:
        return None
    record: dict[str, Any] = {"display_name": name}
    for key, label in (("member_since", "Member since"), ("last_online", "Last online"), ("location", "Location")):
        row = re.search(ADVERTS_ROW.format(label=label), text, re.S)
        record[key] = _clean(row.group(1), 200) if row else None
    return record


def adverts_name_match(display_name: str, username: str) -> str | None:
    name, wanted = normalise_name(display_name), normalise_name(username)
    if not wanted:
        return None
    if name == wanted:
        return "found"
    if len(wanted) >= MIN_PARTIAL_MATCH_LENGTH and wanted in name:
        return "likely"
    return None


class MarketplaceProfilesAdapter(Adapter):
    tool_id = "marketplace_profiles"
    display_name = "Marketplace Profiles"
    executable = "marketplace-profiles"
    capabilities = frozenset({"username_search", "marketplace_profile", "profile_metadata"})
    supported_query_types = frozenset({QueryType.USERNAME})
    default_timeout = 90
    concurrency_limit = 1

    def __init__(
        self,
        transport: httpx.AsyncBaseTransport | None = None,
        searxng_url: str | None = None,
    ) -> None:
        super().__init__()
        self.transport = transport
        self.searxng_url = (searxng_url or get_settings().searxng_url).rstrip("/")
        self.cancel_requested = False

    async def healthcheck(self) -> HealthResult:
        return HealthResult(True, "ready", "bounded marketplace profile lookups")

    async def cancel(self) -> None:
        self.cancel_requested = True
        await super().cancel()

    def build_command(
        self,
        query: str,
        query_type: QueryType,
        output_dir: Path,
        timeout: int,
        proxy: str | None = None,
    ) -> list[str]:
        username = query.strip().removeprefix("@").strip()
        if query_type != QueryType.USERNAME or not re.fullmatch(r"[A-Za-z0-9_.\-]{1,64}", username):
            raise ValueError("Marketplace profile lookup requires one valid username")
        command = [self.executable, "--username", username]
        if proxy:
            command.extend(["--proxy", proxy])
        return command

    def _client(
        self, timeout: float, proxy: str | None, *, scope: tuple[str, ...] = ()
    ) -> httpx.AsyncClient:
        """A client with its own cookie jar; anonymous site cookies never leave it."""

        if self.transport is not None:
            return httpx.AsyncClient(
                transport=self.transport, timeout=timeout, follow_redirects=False, trust_env=False,
                headers={"User-Agent": BROWSER_USER_AGENT},
            )
        return safe_client(
            timeout=timeout, user_agent=BROWSER_USER_AGENT, proxy=proxy, impersonate=True,
            session_scope=scope,
        )

    async def execute(
        self,
        command: list[str],
        output_dir: Path,
        timeout: int,
        query: str,
        log: LogCallback | None = None,
    ) -> ExecutionResult:
        username = query.strip().removeprefix("@").strip()
        if command[:3] != [self.executable, "--username", username] or len(command) not in {3, 5} or (
            len(command) == 5 and command[3] != "--proxy"
        ):
            return ExecutionResult(
                None, "", "", error_code="invalid_command",
                error_message="Marketplace profile command did not match its query",
            )
        output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        proxy = command[4] if len(command) == 5 else None
        self.cancel_requested = False
        request_timeout = min(20.0, max(5.0, float(timeout)))
        technique = fetch_profile(proxy)
        sites: dict[str, dict[str, Any]] = {}
        lookups: dict[str, Callable[[], Awaitable[dict[str, Any]]]] = {
            "vinted": lambda: self._vinted(username, request_timeout, proxy),
            "ebay": lambda: self._ebay(username, request_timeout, proxy),
            "adverts": lambda: self._adverts(username, request_timeout, proxy),
        }

        async def run(site: str) -> None:
            if not USERNAME_PATTERNS[site].fullmatch(username):
                sites[site] = {
                    "status": "unknown", "note": f"{NAMES[site]} usernames cannot take this form; no request was made",
                    "lookup_status": "unsupported_username",
                }
                return
            try:
                sites[site] = await lookups[site]()
            except (httpx.TimeoutException, TimeoutError):
                sites[site] = {"status": "error", "lookup_status": "timed_out",
                               "note": f"{NAMES[site]} did not answer in time"}
            except (httpx.HTTPError, EgressPolicyError, ValueError) as exc:
                sites[site] = {"status": "error", "lookup_status": "source_error",
                               "note": f"{NAMES[site]} lookup failed: {type(exc).__name__}"}
            sites[site].setdefault("fetch_profile", technique)

        try:
            async with asyncio.timeout(timeout):
                await asyncio.gather(*(run(site) for site in SITES))
        except TimeoutError:
            for site in SITES:
                sites.setdefault(site, {"status": "error", "lookup_status": "timed_out",
                                        "note": f"{NAMES[site]} lookup exceeded {timeout}s"})
        if self.cancel_requested:
            return ExecutionResult(None, "", "", cancelled=True, error_code="cancelled",
                                   error_message="Marketplace profile collection was cancelled")
        path = output_dir / RESULT_FILENAME
        payload = {"query": username, "observed_at": datetime.now(UTC).isoformat(), "sites": sites}
        path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        path.chmod(0o600)
        hits = sum(entry.get("status") in {"found", "likely"} for entry in sites.values())
        if log:
            await log("stdout", f"Marketplace profiles: {hits} of {len(SITES)} sites returned a profile lead")
        return ExecutionResult(0, json.dumps({"profile_leads": hits}), "", output_files=[path])

    async def _vinted(self, username: str, timeout: float, proxy: str | None) -> dict[str, Any]:
        async with self._client(timeout, proxy) as client:
            # Anonymous cookies from the home page (access_token_web, v_udt) authorise the API
            # call. They live in this client's cookie jar only and are never stored.
            home = await client.get(f"{VINTED_ORIGIN}/", headers={"Accept": "text/html,application/xhtml+xml"})
            if home.status_code in {401, 403, 429}:
                return self._blocked("vinted", home.status_code)
            endpoint = f"{VINTED_ORIGIN}/api/v2/users?" + urlencode({"search_text": username, "per_page": 20})
            async with client.stream("GET", endpoint, headers={"Accept": "application/json"}) as response:
                if response.status_code in {401, 403, 429} or response.is_redirect:
                    return self._blocked("vinted", response.status_code)
                if response.status_code >= 400:
                    return {"status": "error", "http_status": response.status_code, "lookup_status": "source_error",
                            "note": f"Vinted returned HTTP {response.status_code}"}
                raw = await read_bounded_response(response, max_bytes=MAX_JSON_BYTES)
                status_code = response.status_code
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = None
        if not isinstance(payload, dict) or not isinstance(payload.get("users"), list):
            return {"status": "rate_limited", "http_status": status_code, "lookup_status": "challenge_or_unexpected_response",
                    "note": "Vinted did not return its user search JSON (likely a bot-protection challenge); the result is inconclusive"}
        user = vinted_exact_user(payload, username)
        if user is not None:
            fields = vinted_public_fields(user)
            if fields:
                return {"status": "found", "http_status": status_code, "lookup_status": "exact_match",
                        "url": fields["profile_url"], "profile": fields,
                        "candidates_returned": len(payload["users"])}
            return {"status": "unknown", "http_status": status_code, "lookup_status": "incomplete_profile",
                    "note": "Vinted returned an exact login but no valid public profile identifier",
                    "candidates_returned": len(payload["users"])}
        pagination = payload.get("pagination")
        pages = pagination.get("total_pages") if isinstance(pagination, dict) else None
        if type(pages) is int and pages > 1:
            return {"status": "unknown", "http_status": status_code, "lookup_status": "more_results_than_checked",
                    "note": "Vinted returned more than one page of similar names and none on the first page was an exact match; later pages were not checked",
                    "candidates_returned": len(payload["users"])}
        users = payload["users"]
        if (type(pages) is not int or pages not in {0, 1} or (pages == 0 and users)
                or len(users) > 50 or any(not isinstance(row, dict) or not isinstance(row.get("login"), str)
                                         or not row["login"].strip() for row in users)):
            return {"status": "unknown", "http_status": status_code, "lookup_status": "incomplete_search_results",
                    "note": "Vinted returned incomplete search results; absence of an exact match is inconclusive",
                    "candidates_returned": len(users)}
        return {"status": "not_found", "http_status": status_code, "lookup_status": "no_exact_match",
                "candidates_returned": len(payload["users"])}

    @staticmethod
    def _blocked(site: str, status_code: int) -> dict[str, Any]:
        return {"status": "rate_limited", "http_status": status_code, "lookup_status": "access_blocked",
                "note": f"{NAMES[site]} refused the request (HTTP {status_code}); the result is inconclusive"}

    async def _ebay(self, username: str, timeout: float, proxy: str | None) -> dict[str, Any]:
        url = profile_url("ebay", username) or ""
        manual = (f"eBay blocked or did not recognise the response. Open {url} in the Sock Browser to check "
                  "manually; passing eBay's check there also gives later runs clearance.")
        async with self._client(timeout, proxy, scope=EBAY_SESSION_SCOPE) as client:
            # The home page sets eBay's anonymous bot-protection cookies for this client; its own
            # status is irrelevant (it may be 403 while still issuing them).
            try:
                async with client.stream("GET", f"{EBAY_ORIGIN}/", headers={"Accept": "text/html"}) as home:
                    await read_bounded_response(home, max_bytes=MAX_PAGE_BYTES)
            except (httpx.HTTPError, EgressPolicyError):
                pass
            async with client.stream(
                "GET", url,
                headers={"Accept": "text/html,application/xhtml+xml", "Accept-Language": "en-IE,en;q=0.9",
                         "Referer": f"{EBAY_ORIGIN}/"},
            ) as response:
                status_code = response.status_code
                raw = await read_bounded_response(response, max_bytes=MAX_PAGE_BYTES)
        verdict = ebay_page_verdict(status_code, raw.decode("utf-8", errors="replace"), username)
        if verdict == "not_found":
            return {"status": "not_found", "http_status": status_code, "lookup_status": "profile_page_says_not_found", "url": url}
        if verdict == "found":
            return {"status": "found", "http_status": status_code, "lookup_status": "profile_page_found", "url": url}
        return {"status": "rate_limited", "http_status": status_code,
                "lookup_status": "access_blocked" if verdict == "blocked" else "unrecognised_page",
                "url": url, "note": manual}

    async def _searxng_member_urls(self, username: str, timeout: float) -> list[str]:
        try:
            with SessionLocal() as db:
                engines = get_active_searxng_engines(db)
        except SQLAlchemyError:
            engines = DEFAULT_ENGINE_IDS
        found: list[str] = []
        async with httpx.AsyncClient(
            transport=self.transport, timeout=timeout, follow_redirects=False, trust_env=False,
            headers={"Accept": "application/json", "User-Agent": "OSINT-Workbench/0.1",
                     "X-Forwarded-For": "127.0.0.1", "X-Real-IP": "127.0.0.1"},
        ) as client:
            for query in (f'site:adverts.ie/member "{username}"', f'site:adverts.ie "{username}"'):
                response = await client.get(
                    f"{self.searxng_url}/search",
                    params={"q": query, "engines": ",".join(engines), "format": "json",
                            "language": "en", "safesearch": "0"},
                )
                if response.status_code != 200 or len(response.content) > MAX_SEARXNG_BYTES:
                    raise ValueError(f"SearXNG returned HTTP {response.status_code}")
                data = response.json()
                results = data.get("results") if isinstance(data, dict) else None
                for item in (results if isinstance(results, list) else [])[:50]:
                    candidate = adverts_member_url(str(item.get("url") or "")) if isinstance(item, dict) else None
                    if candidate and candidate not in found:
                        found.append(candidate)
                if found:
                    break
        return found[:MAX_ADVERTS_CANDIDATES]

    async def _adverts(self, username: str, timeout: float, proxy: str | None) -> dict[str, Any]:
        unknown = {"status": "unknown", "lookup_status": "no_indexed_profile",
                   "note": "No indexed Adverts.ie profile found; Adverts.ie cannot be searched by username directly"}
        try:
            candidates = await self._searxng_member_urls(username, timeout)
        except (httpx.HTTPError, ValueError, TypeError):
            return {**unknown, "lookup_status": "searxng_unavailable",
                    "note": unknown["note"] + ". The local SearXNG search was unavailable"}
        if not candidates:
            return unknown
        matches: list[dict[str, Any]] = []
        blocked = 0
        async with self._client(timeout, proxy) as client:
            for url in candidates:
                if self.cancel_requested:
                    break
                async with client.stream("GET", url, headers={"Accept": "text/html"}) as response:
                    if response.status_code in {401, 403, 429}:
                        blocked += 1
                        continue
                    if response.status_code != 200:
                        continue  # includes the redirect to /member-not-found
                    raw = await read_bounded_response(response, max_bytes=MAX_PAGE_BYTES)
                record = parse_adverts_member(raw.decode("utf-8", errors="replace"))
                kind = adverts_name_match(record["display_name"], username) if record else None
                if record and kind:
                    matches.append({**record, "url": url, "match": kind})
        matches.sort(key=lambda row: row["match"] != "found")
        if not matches:
            if blocked:
                return {"status": "rate_limited", "lookup_status": "access_blocked", "candidates_checked": len(candidates),
                        "note": "Adverts.ie refused the profile requests; the result is inconclusive"}
            return {**unknown, "candidates_checked": len(candidates)}
        best = matches[0]
        return {"status": best["match"], "lookup_status": f"display_name_{best['match']}", "url": best["url"],
                "profile": best, "candidates_checked": len(candidates),
                "other_matches": [row["url"] for row in matches[1:]]}

    def parse_results(self, result: ExecutionResult, output_dir: Path) -> list[dict[str, Any]]:
        path = output_dir / RESULT_FILENAME
        if not path.is_file() or path.stat().st_size > 2 * MAX_JSON_BYTES:
            return []
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return [payload] if isinstance(payload, dict) else []

    def normalise_results(
        self,
        records: list[dict[str, Any]],
        query: str,
        query_type: QueryType,
        raw_reference: str | None,
    ) -> list[FindingRecord]:
        username = query.strip().removeprefix("@").strip()
        if not records or records[0].get("query") != username:
            return []
        sites = records[0].get("sites")
        if not isinstance(sites, dict):
            return []
        statuses = {item.value: item for item in FindingStatus}
        findings: list[FindingRecord] = []
        for site in SITES:
            entry = sites.get(site)
            if not isinstance(entry, dict):
                continue
            status = statuses.get(str(entry.get("status")), FindingStatus.UNKNOWN)
            url = entry.get("url") if isinstance(entry.get("url"), str) else None
            raw_profile = entry.get("profile")
            profile: dict[str, Any] = raw_profile if isinstance(raw_profile, dict) else {}
            metadata: dict[str, Any] = {
                "source_scope": {"vinted": "anonymous_user_search_api", "ebay": "public_profile_page",
                                 "adverts": "indexed_member_page_display_name"}[site],
                "lookup_status": entry.get("lookup_status"),
                "http_status": entry.get("http_status"),
                "fetch_profile": entry.get("fetch_profile"),
            }
            for key in ("candidates_returned", "candidates_checked", "other_matches"):
                if entry.get(key) not in (None, []):
                    metadata[key] = entry[key]
            if entry.get("note"):
                metadata["note"] = entry["note"]
            hit = status in {FindingStatus.FOUND, FindingStatus.LIKELY} and bool(profile)
            if not hit:
                findings.append(FindingRecord(
                    query_type=query_type, queried_value=query, finding_type="username_lookup_status",
                    platform=NAMES[site], value=username, canonical_url=url, display_url=url, status=status,
                    title=f"{NAMES[site]}: {str(entry.get('lookup_status') or status.value).replace('_', ' ')}",
                    description=entry.get("note") if isinstance(entry.get("note"), str) else None,
                    metadata=metadata, source_tool=self.tool_id,
                    source_record_id=f"{site}:{username}:outcome", raw_output_reference=raw_reference,
                ))
                continue
            if site == "vinted":
                findings.append(self._vinted_finding(profile, username, query, query_type, metadata, raw_reference))
            else:
                findings.append(self._adverts_finding(profile, status, username, query, query_type, metadata, raw_reference))
        return findings

    def _vinted_finding(self, p: dict[str, Any], username: str, query: str, query_type: QueryType,
                        metadata: dict[str, Any], raw_reference: str | None) -> FindingRecord:
        location = ", ".join(x for x in (p.get("city"), p.get("country")) if x) or None
        metadata.update({key: p.get(key) for key in (
            "item_count", "feedback_count", "positive_feedback_count", "neutral_feedback_count",
            "negative_feedback_count", "feedback_reputation", "last_seen_at", "country_code",
            "is_on_holiday", "business_account") if p.get(key) is not None})
        return FindingRecord(
            query_type=query_type, queried_value=query, finding_type="profile", platform="Vinted",
            value=str(p["login"]), canonical_url=p["profile_url"], display_url=p["profile_url"],
            status=FindingStatus.FOUND, confidence=0.98, title=str(p["login"]),
            description="Exact Vinted user search match; a matching handle does not establish the subject's identity.",
            metadata=metadata,
            profile=ProfileEvidence(
                account_id=str(p["id"]), display_name=str(p["login"]), biography=p.get("about"),
                avatar_url=p.get("avatar_url"), location=location, followers=p.get("followers"),
                following=p.get("following"),
            ),
            source_tool=self.tool_id, source_record_id=f"vinted:{p['id']}", raw_output_reference=raw_reference,
        )

    def _adverts_finding(self, p: dict[str, Any], status: FindingStatus, username: str, query: str,
                         query_type: QueryType, metadata: dict[str, Any],
                         raw_reference: str | None) -> FindingRecord:
        exact = status == FindingStatus.FOUND
        member_id = p["url"].rstrip("/").rsplit("/", 1)[-1]
        metadata.update({key: p.get(key) for key in ("member_since", "last_online") if p.get(key)})
        return FindingRecord(
            query_type=query_type, queried_value=query, finding_type="profile", platform="Adverts.ie",
            value=username, canonical_url=p["url"], display_url=p["url"], status=status,
            title=str(p["display_name"]),
            description=("The profile display name equals the username." if exact else
                         "The profile display name contains the username.")
            + " Adverts.ie has no username field, so this is a name match only and needs manual verification.",
            metadata=metadata,
            profile=ProfileEvidence(account_id=member_id, display_name=str(p["display_name"]),
                                    location=p.get("location")),
            source_tool=self.tool_id, source_record_id=f"adverts:{member_id}", raw_output_reference=raw_reference,
        )
