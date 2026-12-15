from __future__ import annotations

from pathlib import Path

from app.services.release_notes import MAX_NOTES, load_release_notes

ROOT = Path(__file__).resolve().parents[2]


def test_newest_section_with_bullets_is_used(tmp_path: Path) -> None:
    path = tmp_path / "CHANGELOG.md"
    path.write_text(
        "# Changelog\n\n## Unreleased\n\n## 1.2.0\n\n- First change\n  continued here.\n"
        "* Second change\n\n## 1.1.0\n\n- Older\n",
        encoding="utf-8",
    )
    notes = load_release_notes(path)
    assert notes is not None
    assert notes.version == "1.2.0" and notes.title == "Corvus 1.2.0"
    assert notes.notes == ("First change continued here.", "Second change")


def test_unreleased_section_is_titled_latest_changes(tmp_path: Path) -> None:
    path = tmp_path / "CHANGELOG.md"
    path.write_text("## Unreleased\n\n- New thing\n", encoding="utf-8")
    notes = load_release_notes(path)
    assert notes is not None and notes.title == "Latest changes"


def test_missing_empty_or_oversized_changelog_gives_none(tmp_path: Path) -> None:
    assert load_release_notes(tmp_path / "missing.md") is None
    empty = tmp_path / "empty.md"
    empty.write_text("# Changelog\n\n## 1.0\n\nNo bullets.\n", encoding="utf-8")
    assert load_release_notes(empty) is None
    big = tmp_path / "big.md"
    big.write_text("## 1.0\n" + "- x\n" * 200_000, encoding="utf-8")
    assert load_release_notes(big) is None


def test_notes_are_bounded(tmp_path: Path) -> None:
    path = tmp_path / "CHANGELOG.md"
    path.write_text("## 1.0\n" + "".join(f"- note {i}\n" for i in range(100)), encoding="utf-8")
    notes = load_release_notes(path)
    assert notes is not None and len(notes.notes) == MAX_NOTES


def test_shipped_changelog_has_release_notes() -> None:
    notes = load_release_notes(ROOT / "CHANGELOG.md")
    assert notes is not None and notes.notes
