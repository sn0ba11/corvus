import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from app.adapters import REGISTRY
from app.adapters.base import ExecutionResult
from app.adapters.builtin import (
    MAILCAT_PROVIDERS,
    MAX_DNSTWIST_FINDINGS,
    DnstwistAdapter,
    MailcatAdapter,
)
from app.models.schemas import FindingStatus, QueryType

FIXTURES = Path(__file__).parents[1] / "fixtures"
RUNNER = Path(__file__).parents[2] / "tool_containers" / "runner.py"
JOB_ID = "00000000-0000-0000-0000-000000000000"


def result(stdout: str = "") -> ExecutionResult:
    return ExecutionResult(0, stdout, "")


def load_runner(monkeypatch: pytest.MonkeyPatch, tool_id: str) -> ModuleType:
    bridge = ModuleType("session_bridge")
    for name in (
        "validate_session_context",
        "write_instaloader_session_bundle",
        "write_netscape_cookie_jar",
    ):
        setattr(bridge, name, lambda *_a, **_k: {})
    monkeypatch.setitem(sys.modules, "session_bridge", bridge)
    monkeypatch.setenv("TOOL_ID", tool_id)
    monkeypatch.setenv("UPSTREAM_COMMIT", "0" * 40)
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/local/bin/tool")
    monkeypatch.setattr(
        subprocess, "run", lambda *_a, **_k: SimpleNamespace(returncode=0, stdout="ok", stderr="")
    )
    spec = importlib.util.spec_from_file_location(f"runner_{tool_id}", RUNNER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- dnstwist -------------------------------------------------------------------------


def test_dnstwist_registration_and_selection_policy() -> None:
    adapter = REGISTRY["dnstwist"]()
    assert adapter.display_name == "dnstwist Lookalike Domains"
    assert adapter.supported_query_types == frozenset({QueryType.DOMAIN})
    assert adapter.default_selected is False
    assert adapter.concurrency_limit == 1
    assert adapter.default_timeout == 300


def test_dnstwist_command_is_exact_and_ignores_proxy(tmp_path: Path) -> None:
    adapter = DnstwistAdapter()
    expected = [
        "dnstwist",
        "--registered",
        "--format",
        "json",
        "--threads",
        "8",
        "--output",
        str(tmp_path / "dnstwist.json"),
        "example.com",
    ]
    assert adapter.build_command("example.com", QueryType.DOMAIN, tmp_path, 300) == expected
    assert (
        adapter.build_command("example.com", QueryType.DOMAIN, tmp_path, 300, "socks5h://tor:9050")
        == expected
    )


def test_dnstwist_command_flags_are_all_runner_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = load_runner(monkeypatch, "dnstwist")
    command = DnstwistAdapter().build_command("example.com", QueryType.DOMAIN, tmp_path, 300)
    flags = {arg for arg in command if arg.startswith("-")}
    assert flags == {"--registered", "--format", "--threads", "--output"}
    assert runner.ALLOWED_FLAGS["dnstwist"] == flags


def test_dnstwist_rejects_option_like_domain(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        DnstwistAdapter().build_command("--banners", QueryType.DOMAIN, tmp_path, 300)


def test_dnstwist_parses_fixture_and_skips_original(tmp_path: Path) -> None:
    (tmp_path / "dnstwist.json").write_bytes((FIXTURES / "dnstwist.json").read_bytes())
    adapter = DnstwistAdapter()
    records = adapter.parse_results(result(), tmp_path)
    assert [r["domain"] for r in records] == [
        "examplea.test",
        "examp1e.test",
        "example.example",
        "exmple.test",
    ]
    assert all(r["fuzzer"] != "*original" for r in records)
    findings = adapter.normalise_results(records, "example.test", QueryType.DOMAIN, "raw")
    assert [f.value for f in findings] == [
        "examp1e.test",
        "examplea.test",
        "example.example",
        "exmple.test",
    ]
    top = findings[0]
    assert top.finding_type == "lookalike_domain"
    assert top.source_tool == "dnstwist"
    assert top.status == FindingStatus.FOUND
    assert top.confidence is None
    assert top.metadata["fuzzer"] == "homoglyph"
    assert top.metadata["dns_a"] == ["192.0.2.11"]
    assert top.metadata["dns_aaaa"] == ["2001:db8::11"]
    assert top.metadata["dns_mx"] == ["mx.examp1e.test"]
    assert top.metadata["dns_ns"] == ["ns.registrar.test"]
    assert top.metadata["truncated"] is False
    description = (top.description or "").casefold()
    assert "lead" in description and "not shown" in description
    assert "owned by" not in description
    assert findings[-1].metadata["dns_a"] == []


def test_dnstwist_caps_findings_and_records_truncation(tmp_path: Path) -> None:
    entries = [{"fuzzer": "*original", "domain": "example.test"}] + [
        {"fuzzer": "addition", "domain": f"example{index}.test", "dns_a": ["192.0.2.1"]}
        for index in range(MAX_DNSTWIST_FINDINGS + 25)
    ]
    (tmp_path / "dnstwist.json").write_text(json.dumps(entries), encoding="utf-8")
    adapter = DnstwistAdapter()
    findings = adapter.normalise_results(
        adapter.parse_results(result(), tmp_path), "example.test", QueryType.DOMAIN, None
    )
    assert MAX_DNSTWIST_FINDINGS == 300
    assert len(findings) == 300
    assert all(f.metadata["truncated"] is True for f in findings)
    assert all(f.metadata["bounded_result_limit"] == 300 for f in findings)
    assert all(f.metadata["upstream_record_count"] == 325 for f in findings)


@pytest.mark.parametrize(
    "content",
    [None, "", "not json", "{}", '"text"', "[1, null, \"x\", {}]", '[{"fuzzer": "addition"}]'],
)
def test_dnstwist_malformed_or_empty_output_yields_nothing(
    tmp_path: Path, content: str | None
) -> None:
    if content is not None:
        (tmp_path / "dnstwist.json").write_text(content, encoding="utf-8")
    adapter = DnstwistAdapter()
    records = adapter.parse_results(result(), tmp_path)
    assert adapter.normalise_results(records, "example.test", QueryType.DOMAIN, None) == []


def test_dnstwist_drops_invalid_domain_names_and_non_list_dns(tmp_path: Path) -> None:
    entries = [
        {"fuzzer": "addition", "domain": "bad domain.test", "dns_a": ["192.0.2.1"]},
        {"fuzzer": "addition", "domain": "<script>.test", "dns_a": ["192.0.2.1"]},
        {"fuzzer": "addition", "domain": "ok.test", "dns_a": "192.0.2.5", "dns_mx": {"x": 1}},
    ]
    (tmp_path / "dnstwist.json").write_text(json.dumps(entries), encoding="utf-8")
    records = DnstwistAdapter().parse_results(result(), tmp_path)
    assert [r["domain"] for r in records] == ["ok.test"]
    assert records[0]["dns_a"] == ["192.0.2.5"]
    assert records[0]["dns_mx"] == []


def test_dnstwist_runner_rejects_forbidden_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = load_runner(monkeypatch, "dnstwist")
    ok = ["dnstwist", "--registered", "--format", "json", "--threads", "8", "--output",
          f"/output/{JOB_ID}/dnstwist.json", "example.com"]
    assert runner.validate(ok, JOB_ID) == ok
    for flag in (
        "--banners", "--mxcheck", "--lsh", "--phash", "--screenshots", "--whois", "--geoip",
        "--dictionary", "--tld", "--nameservers", "--useragent", "-b", "-w",
    ):
        with pytest.raises(ValueError, match="not allowed"):
            runner.validate([*ok[:-1], flag, "x", "example.com"], JOB_ID)
    assert runner.EXECUTABLES["dnstwist"] == "dnstwist"
    assert runner.probe_health() == (True, "ready")


def test_dnstwist_health_probe_command(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(command: list[str], **_kwargs: object) -> SimpleNamespace:
        calls.append(command)
        return SimpleNamespace(returncode=0, stdout="dnstwist 20250130", stderr="")

    runner = load_runner(monkeypatch, "dnstwist")
    monkeypatch.setattr(subprocess, "run", fake_run)
    assert runner.probe_health() == (True, "ready")
    assert calls == [["dnstwist", "--version"]]


# --- mailcat --------------------------------------------------------------------------


def test_mailcat_registration_and_selection_policy() -> None:
    adapter = REGISTRY["mailcat"]()
    assert adapter.display_name == "Mailcat Email Candidates"
    assert adapter.supported_query_types == frozenset({QueryType.USERNAME})
    assert adapter.default_selected is False
    assert adapter.recovery_endpoint is True
    assert adapter.concurrency_limit == 1
    assert adapter.default_timeout == 240


def test_mailcat_provider_allowlist_excludes_chromium_providers() -> None:
    assert len(MAILCAT_PROVIDERS) == 23
    assert len(set(MAILCAT_PROVIDERS)) == 23
    assert not {"fastmail", "intpl", "onet"} & set(MAILCAT_PROVIDERS)
    assert {"gmail", "mailRu", "mailDe", "duckgo", "mailum"} <= set(MAILCAT_PROVIDERS)


def test_mailcat_command_is_exact(tmp_path: Path) -> None:
    adapter = MailcatAdapter()
    providers = [item for provider in MAILCAT_PROVIDERS for item in ("-p", provider)]
    assert adapter.build_command("jdoe", QueryType.USERNAME, tmp_path, 240) == [
        "mailcat", "-s", "-t", "10", "-m", "5", *providers, "jdoe",
    ]
    assert adapter.build_command(
        "jdoe", QueryType.USERNAME, tmp_path, 240, "socks5h://tor:9050"
    ) == [
        "mailcat", "-s", "-t", "10", "-m", "5", "--proxy", "socks5h://tor:9050", *providers, "jdoe",
    ]


@pytest.mark.parametrize("username", ["--file", "-d", "a@b", "two words", "a\tb"])
def test_mailcat_rejects_option_like_or_malformed_usernames(tmp_path: Path, username: str) -> None:
    with pytest.raises(ValueError):
        MailcatAdapter().build_command(username, QueryType.USERNAME, tmp_path, 240)


def test_mailcat_command_is_accepted_by_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = load_runner(monkeypatch, "mailcat")
    command = MailcatAdapter().build_command(
        "jdoe", QueryType.USERNAME, tmp_path, 240, "socks5h://tor:9050"
    )
    assert runner.validate(command, JOB_ID) == command
    flags = {arg for arg in command if arg.startswith("-")}
    assert flags <= runner.ALLOWED_FLAGS["mailcat"]
    assert runner.ALLOWED_FLAGS["mailcat"] == {"-s", "-t", "-m", "-p", "--proxy"}


def test_mailcat_runner_rejects_forbidden_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = load_runner(monkeypatch, "mailcat")
    for flag in ("--file", "-f", "--tor", "--list", "-l", "-d", "--debug", "-v", "--progressbar"):
        with pytest.raises(ValueError, match="not allowed"):
            runner.validate(["mailcat", "-s", flag, "/etc/passwd", "jdoe"], JOB_ID)
    # The raised argument limit applies to mailcat only.
    runner_other = load_runner(monkeypatch, "dnstwist")
    with pytest.raises(ValueError, match="invalid command array"):
        runner_other.validate(["dnstwist"] + ["example.com"] * 25, JOB_ID)


def test_mailcat_health_probe_does_not_touch_network(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(command: list[str], **_kwargs: object) -> SimpleNamespace:
        calls.append(command)
        return SimpleNamespace(returncode=0, stdout="usage: mailcat", stderr="")

    runner = load_runner(monkeypatch, "mailcat")
    monkeypatch.setattr(subprocess, "run", fake_run)
    assert runner.probe_health() == (True, "ready")
    assert calls == [["mailcat", "--help"]]


def test_mailcat_parses_fixture_strips_ansi_and_drops_junk() -> None:
    text = (FIXTURES / "mailcat.txt").read_text(encoding="utf-8")
    assert "\x1b[" in text
    records = MailcatAdapter().parse_results(result(text), Path("."))
    candidates = [(r["provider"], r["value"]) for r in records if r["type"] == "email_candidate"]
    assert candidates == [
        ("Google", "jdoe@gmail.com"),
        ("Yandex", "jdoe@yandex.com"),
        ("Yandex", "jdoe@ya.ru"),
        ("Proton", "jdoe@proton.me"),
        ("Proton", "jdoe@yandex.com"),
    ]
    assert all("\x1b" not in str(value) for record in records for value in record.values())
    assert not any("not an address" in str(r["value"]) for r in records)


def test_mailcat_error_and_timeout_lines_are_inconclusive_not_negative() -> None:
    adapter = MailcatAdapter()
    text = (FIXTURES / "mailcat.txt").read_text(encoding="utf-8")
    findings = adapter.normalise_results(
        adapter.parse_results(result(text), Path(".")), "jdoe", QueryType.USERNAME, "raw"
    )
    errors = [f for f in findings if f.finding_type == "provider_error"]
    assert {f.value for f in errors} == {"proton", "outlook"}
    for finding in errors:
        assert finding.status == FindingStatus.ERROR
        assert finding.status != FindingStatus.NOT_FOUND
        assert finding.metadata["inconclusive"] is True
        assert "does not show that no address exists" in (finding.description or "")
    assert not any(f.status == FindingStatus.NOT_FOUND for f in findings)


def test_mailcat_findings_are_leads_merged_per_address() -> None:
    adapter = MailcatAdapter()
    text = (FIXTURES / "mailcat.txt").read_text(encoding="utf-8")
    findings = adapter.normalise_results(
        adapter.parse_results(result(text), Path(".")), "jdoe", QueryType.USERNAME, "raw"
    )
    emails = [f for f in findings if f.finding_type == "email_candidate"]
    assert [f.value for f in emails] == [
        "jdoe@gmail.com",
        "jdoe@yandex.com",
        "jdoe@ya.ru",
        "jdoe@proton.me",
    ]
    shared = emails[1]
    assert shared.metadata["providers"] == ["Yandex", "Proton"]
    assert shared.status == FindingStatus.FOUND
    assert shared.confidence is None
    assert shared.source_tool == "mailcat"
    description = (shared.description or "").casefold()
    assert "possible email address" in description
    assert "reports this address exists" in description
    assert "does not show the subject owns it" in description
    # Candidate addresses must not look like explicit email pivots to the pivot service.
    assert "email" not in shared.metadata


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   \n\n",
        "garbage\n*  jdoe@gmail.com\n",  # address with no provider header
        "Google:\n*  nobody\n*  @x.com\n*  a b@c.com\n*  a@b\n",
        "\x1b[1;38;5;75m\x1b[0m\n",
    ],
)
def test_mailcat_empty_or_malformed_output_yields_no_findings(text: str) -> None:
    adapter = MailcatAdapter()
    records = adapter.parse_results(result(text), Path("."))
    assert adapter.normalise_results(records, "jdoe", QueryType.USERNAME, None) == []
