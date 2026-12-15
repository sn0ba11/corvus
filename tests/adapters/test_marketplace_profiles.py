from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.adapters import REGISTRY
from app.adapters.marketplace_profiles import (
    MarketplaceProfilesAdapter,
    adverts_member_url,
    adverts_name_match,
    ebay_page_verdict,
)
from app.models.schemas import FindingStatus, QueryType

USER = "zzdemo-user"
SEARXNG = "http://searxng.test"


def vinted_user(login: str, user_id: int = 4242) -> dict[str, Any]:
    return {
        "id": user_id, "anon_id": "secret-anon-id", "login": login, "real_name": "Hidden Name",
        "email": None, "country_title": "Ireland", "country_iso_code": "IE", "city": "Cork",
        "share_profile_url": f"https://www.vinted.ie/member/{user_id}-{login}",
        "item_count": 7, "followers_count": 3, "following_count": 2, "feedback_count": 5,
        "positive_feedback_count": 4, "neutral_feedback_count": 1, "negative_feedback_count": 0,
        "feedback_reputation": 0.9, "last_loged_on_ts": "2026-12-01T10:00:00+00:00",
        "photo": {"url": "https://images.example/avatar.jpg"}, "about": "Synthetic seller",
    }


def ebay_not_found_html(username: str) -> str:
    return (
        '<html><head><!--profilenode#s0--></head><body><section class="page-notice">'
        f'<p>{"Sorry, this user was not found."}</p></section><script>'
        f'{{"pageName":"profilesweb","params":{{"usr":"{username}"}}}}</script></body></html>'
    )


def adverts_page(name: str) -> str:
    return (
        f"<html><head><title>Public Profile for {name}</title></head><body><table>"
        "<tr><td>Member since:</td><td>01/01/2020</td></tr>"
        "<tr><td>Last online:</td><td>2 days ago</td></tr>"
        "<tr><td>Location:</td><td>Cork</td></tr></table></body></html>"
    )


class Site:
    """Routes a mocked transport by host and records every request."""

    def __init__(
        self,
        *,
        vinted: Any = None,
        ebay: Any = None,
        searxng: Any = None,
        adverts: dict[str, httpx.Response] | None = None,
    ) -> None:
        self.vinted, self.ebay, self.searxng = vinted, ebay, searxng
        self.adverts = adverts or {}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host = request.url.host
        if host == "www.vinted.ie":
            if request.url.path == "/":
                return httpx.Response(200, text="home", headers={"set-cookie": "access_token_web=tok; Path=/"})
            return self.vinted(request) if callable(self.vinted) else self.vinted
        if host == "www.ebay.com":
            if request.url.path == "/":
                return httpx.Response(403, text="blocked")
            return self.ebay(request) if callable(self.ebay) else self.ebay
        if host == "searxng.test":
            if isinstance(self.searxng, Exception):
                raise self.searxng
            return self.searxng
        if host == "www.adverts.ie":
            return self.adverts.get(request.url.path, httpx.Response(301, headers={"location": "/member-not-found"}))
        raise AssertionError(f"unexpected host {host}")


async def run(site: Site, tmp_path: Path, username: str = USER) -> dict[str, Any]:
    adapter = MarketplaceProfilesAdapter(httpx.MockTransport(site), searxng_url=SEARXNG)
    command = adapter.build_command(username, QueryType.USERNAME, tmp_path, 30)
    result = await adapter.execute(command, tmp_path, 30, username)
    assert result.returncode == 0
    findings = adapter.normalise_results(adapter.parse_results(result, tmp_path), username, QueryType.USERNAME, "raw.json")
    assert [f.platform for f in findings] == ["Vinted", "eBay", "Adverts.ie"]
    return {f.platform: f for f in findings}


def searxng_hits(*urls: str) -> httpx.Response:
    return httpx.Response(200, json={"results": [{"url": url, "title": "x"} for url in urls]})


def quiet(**overrides: Any) -> Site:
    base: dict[str, Any] = {
        "vinted": httpx.Response(200, json={"users": [], "pagination": {"total_pages": 1}}),
        "ebay": httpx.Response(200, text=ebay_not_found_html(USER)),
        "searxng": searxng_hits(),
    }
    return Site(**{**base, **overrides})


def test_registered_and_default_selected() -> None:
    assert REGISTRY["marketplace_profiles"] is MarketplaceProfilesAdapter
    assert MarketplaceProfilesAdapter.default_selected is True
    assert MarketplaceProfilesAdapter.supported_query_types == {QueryType.USERNAME}


def test_build_command_rejects_unusable_usernames() -> None:
    adapter = MarketplaceProfilesAdapter(httpx.MockTransport(quiet()))
    with pytest.raises(ValueError):
        adapter.build_command("bad name;rm", QueryType.USERNAME, Path("."), 30)
    with pytest.raises(ValueError):
        adapter.build_command(USER, QueryType.EMAIL, Path("."), 30)


async def test_vinted_exact_match_is_found_with_public_fields_only(tmp_path: Path) -> None:
    payload = {"users": [vinted_user(USER + "x", 1), vinted_user(USER.upper(), 4242)], "pagination": {"total_pages": 1}}
    site = quiet(vinted=httpx.Response(200, json=payload))
    found = (await run(site, tmp_path))["Vinted"]
    assert found.status == FindingStatus.FOUND
    assert found.canonical_url == f"https://www.vinted.ie/member/4242-{USER.upper()}"
    assert found.profile.account_id == "4242"
    assert found.profile.location == "Cork, Ireland"
    assert found.profile.followers == 3
    assert found.metadata["feedback_count"] == 5
    assert found.metadata["fetch_profile"]
    stored = (tmp_path / "marketplace-profiles.json").read_text()
    assert "secret-anon-id" not in stored and "Hidden Name" not in stored and "tok" not in stored
    api = next(r for r in site.requests if r.url.path == "/api/v2/users")
    assert api.url.params["search_text"] == USER
    assert "access_token_web=tok" in api.headers.get("cookie", "")
    assert api.headers["accept"] == "application/json"


async def test_vinted_no_match_and_partial_only_match_are_not_found(tmp_path: Path) -> None:
    empty = (await run(quiet(), tmp_path))["Vinted"]
    assert empty.status == FindingStatus.NOT_FOUND
    partial = httpx.Response(200, json={"users": [vinted_user(USER + "_2")], "pagination": {"total_pages": 1}})
    assert (await run(quiet(vinted=partial), tmp_path))["Vinted"].status == FindingStatus.NOT_FOUND


async def test_vinted_partial_first_page_with_more_pages_is_not_a_negative(tmp_path: Path) -> None:
    more = httpx.Response(200, json={"users": [vinted_user(USER + "_2")], "pagination": {"total_pages": 3}})
    assert (await run(quiet(vinted=more), tmp_path))["Vinted"].status == FindingStatus.UNKNOWN


@pytest.mark.parametrize("payload", [
    {"users": []},
    {"users": [], "pagination": {"total_pages": None}},
    {"users": [{"login": USER}], "pagination": {"total_pages": 1}},
    {"users": [None], "pagination": {"total_pages": 1}},
])
async def test_vinted_incomplete_response_is_not_a_negative(tmp_path: Path, payload: Any) -> None:
    response = httpx.Response(200, json=payload)
    finding = (await run(quiet(vinted=response), tmp_path))["Vinted"]
    assert finding.status == FindingStatus.UNKNOWN


@pytest.mark.parametrize("response", [httpx.Response(403), httpx.Response(401), httpx.Response(429),
                                      httpx.Response(200, text="<html>challenge</html>")])
async def test_vinted_blocks_and_challenges_are_inconclusive(tmp_path: Path, response: httpx.Response) -> None:
    finding = (await run(quiet(vinted=response), tmp_path))["Vinted"]
    assert finding.status == FindingStatus.RATE_LIMITED


async def test_ebay_not_found_page_is_a_miss_with_canonical_url(tmp_path: Path) -> None:
    site = quiet()
    finding = (await run(site, tmp_path))["eBay"]
    assert finding.status == FindingStatus.NOT_FOUND
    assert finding.canonical_url == f"https://www.ebay.com/usr/{USER}"
    ebay_paths = [r.url.path for r in site.requests if r.url.host == "www.ebay.com"]
    assert ebay_paths == ["/", f"/usr/{USER}"]


async def test_ebay_403_is_inconclusive_with_sock_browser_note(tmp_path: Path) -> None:
    finding = (await run(quiet(ebay=httpx.Response(403, text="<title>Error Page | eBay</title>")), tmp_path))["eBay"]
    assert finding.status == FindingStatus.RATE_LIMITED
    assert finding.canonical_url == f"https://www.ebay.com/usr/{USER}"
    assert "Sock Browser" in (finding.description or "")


async def test_ebay_unknown_page_is_never_a_miss(tmp_path: Path) -> None:
    unknown = httpx.Response(200, text="<html><title>eBay Home</title><body>something new</body></html>")
    finding = (await run(quiet(ebay=unknown), tmp_path))["eBay"]
    assert finding.status == FindingStatus.RATE_LIMITED
    assert finding.metadata["lookup_status"] == "unrecognised_page"


def test_ebay_not_found_needs_every_marker() -> None:
    page = ebay_not_found_html(USER)
    assert ebay_page_verdict(200, page, USER) == "not_found"
    assert ebay_page_verdict(200, page, "someone-else") == "unrecognised"
    assert ebay_page_verdict(200, page.replace("Sorry, this user was not found.", "ok"), USER) == "unrecognised"
    assert ebay_page_verdict(500, page, USER) == "blocked"


def ebay_profile_html(username: str) -> str:
    return (
        f"<html><head><title>{username} on eBay</title></head><body>"
        f'<script>{{"pageName":"profilesweb","params":{{"usr":"{username}"}}}}</script>'
        "<span>Member since:\xa0</span><span>Jan 2015</span></body></html>"
    )


def test_ebay_existing_profile_needs_every_marker() -> None:
    page = ebay_profile_html(USER)
    assert ebay_page_verdict(200, page, USER) == "found"
    assert ebay_page_verdict(200, page, "someone-else") == "unrecognised"
    assert ebay_page_verdict(200, page.replace("Member since", "x"), USER) == "unrecognised"
    assert ebay_page_verdict(200, page.replace(" on eBay", ""), USER) == "unrecognised"
    assert ebay_page_verdict(404, page, USER) == "unrecognised"
    both = page.replace("</body>", "Sorry, this user was not found.</body>")
    assert ebay_page_verdict(200, both, USER) == "not_found"


async def test_ebay_existing_profile_is_found(tmp_path: Path) -> None:
    finding = (await run(quiet(ebay=httpx.Response(200, text=ebay_profile_html(USER))), tmp_path))["eBay"]
    assert finding.status == FindingStatus.FOUND
    assert finding.canonical_url == f"https://www.ebay.com/usr/{USER}"


async def test_adverts_exact_display_name_is_found(tmp_path: Path) -> None:
    site = quiet(
        searxng=searxng_hits("https://www.adverts.ie/member/777/", "https://www.adverts.ie/member/778/?x=1",
                             "https://evil.example/member/779/"),
        adverts={"/member/777/": httpx.Response(200, text=adverts_page("Zz Demo-user")),
                 "/member/778/": httpx.Response(200, text=adverts_page("Other"))},
    )
    findings = await run(site, tmp_path)
    assert findings["Adverts.ie"].status == FindingStatus.FOUND
    assert findings["Adverts.ie"].canonical_url == "https://www.adverts.ie/member/777/"
    assert findings["Adverts.ie"].profile.location == "Cork"
    fetched = {r.url.path for r in site.requests if r.url.host == "www.adverts.ie"}
    assert fetched == {"/member/777/"}
    query = next(r for r in site.requests if r.url.host == "searxng.test").url.params["q"]
    assert query == f'site:adverts.ie/member "{USER}"'


async def test_adverts_contained_name_is_likely_and_other_names_are_dropped(tmp_path: Path) -> None:
    likely = quiet(searxng=searxng_hits("https://www.adverts.ie/member/5/"),
                   adverts={"/member/5/": httpx.Response(200, text=adverts_page(f"The {USER} Shop"))})
    assert (await run(likely, tmp_path))["Adverts.ie"].status == FindingStatus.LIKELY
    other = quiet(searxng=searxng_hits("https://www.adverts.ie/member/6/"),
                  adverts={"/member/6/": httpx.Response(200, text=adverts_page("Unrelated Person"))})
    finding = (await run(other, tmp_path))["Adverts.ie"]
    assert finding.status == FindingStatus.UNKNOWN
    assert finding.canonical_url is None


@pytest.mark.parametrize("searxng", [httpx.ConnectError("down"), httpx.Response(503), searxng_hits()])
async def test_adverts_without_search_results_is_unknown_never_not_found(tmp_path: Path, searxng: Any) -> None:
    finding = (await run(quiet(searxng=searxng), tmp_path))["Adverts.ie"]
    assert finding.status == FindingStatus.UNKNOWN
    assert "cannot be searched by username directly" in (finding.description or "")


def test_adverts_url_and_name_rules() -> None:
    assert adverts_member_url("https://adverts.ie/member/12/") == "https://www.adverts.ie/member/12/"
    assert adverts_member_url("http://www.adverts.ie/member/12/") is None
    assert adverts_member_url("https://www.adverts.ie/member/12/ads/") is None
    assert adverts_member_url("https://www.adverts.ie.evil.example/member/12/") is None
    assert adverts_member_url("https://www.adverts.ie/member/abc/") is None
    assert adverts_member_url("https://www.adverts.ie:invalid/member/12/") is None
    assert adverts_member_url("https://www.adverts.ie:99999/member/12/") is None
    assert adverts_name_match("Zz Demo User", "zzdemo user") == "found"
    assert adverts_name_match("abc", "abc") == "found"
    assert adverts_name_match("xabcx", "abc") is None  # too short for a partial match
    assert adverts_name_match("The zzdemo Shop", "zzdemo") == "likely"


async def test_one_site_failing_does_not_hide_the_others(tmp_path: Path) -> None:
    def boom(_: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    findings = await run(quiet(vinted=boom), tmp_path)
    assert findings["Vinted"].status == FindingStatus.ERROR
    assert findings["eBay"].status == FindingStatus.NOT_FOUND


async def test_unsupported_username_makes_no_request_for_that_site(tmp_path: Path) -> None:
    site = quiet(ebay=httpx.Response(200, text=ebay_not_found_html("ab")),
                 vinted=httpx.Response(200, json={"users": [], "pagination": {"total_pages": 1}}))
    findings = await run(site, tmp_path, "ab")
    assert findings["eBay"].status == FindingStatus.UNKNOWN
    assert findings["Adverts.ie"].status == FindingStatus.UNKNOWN
    assert not any(r.url.host in {"www.ebay.com", "searxng.test"} for r in site.requests)


async def test_result_file_round_trips_as_json(tmp_path: Path) -> None:
    await run(quiet(), tmp_path)
    payload = json.loads((tmp_path / "marketplace-profiles.json").read_text())
    assert set(payload["sites"]) == {"vinted", "ebay", "adverts"}
