"""Readable release notes for the "What's new" panel, taken from the shipped CHANGELOG.md."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

MAX_CHANGELOG_BYTES = 512 * 1024
MAX_NOTES = 30
MAX_NOTE_LENGTH = 800
SECTION_HEADING = re.compile(r"^##\s+(?P<title>\S.*?)\s*$")
BULLET = re.compile(r"^\s*[-*]\s+(?P<text>\S.*)$")
CONTINUATION = re.compile(r"^\s{2,}(?P<text>\S.*)$")


@dataclass(frozen=True, slots=True)
class ReleaseNotes:
    version: str
    notes: tuple[str, ...]

    @property
    def title(self) -> str:
        if self.version.casefold() == "unreleased":
            return "Latest changes"
        return f"Corvus {self.version}"


def _sections(lines: list[str]) -> list[tuple[str, list[str]]]:
    sections: list[tuple[str, list[str]]] = []
    for line in lines:
        heading = SECTION_HEADING.match(line)
        if heading:
            sections.append((heading.group("title"), []))
        elif sections:
            sections[-1][1].append(line)
    return sections


def _bullets(body: list[str]) -> list[str]:
    notes: list[str] = []
    for line in body:
        bullet = BULLET.match(line)
        if bullet:
            notes.append(bullet.group("text"))
            continue
        continuation = CONTINUATION.match(line)
        if continuation and notes:
            notes[-1] = f"{notes[-1]} {continuation.group('text')}"
    return [" ".join(note.split())[:MAX_NOTE_LENGTH] for note in notes][:MAX_NOTES]


def load_release_notes(path: Path) -> ReleaseNotes | None:
    """Return the newest changelog section that lists changes, or None if there is none."""

    try:
        if not path.is_file() or path.stat().st_size > MAX_CHANGELOG_BYTES:
            return None
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return None
    for version, body in _sections(text.splitlines()):
        notes = _bullets(body)
        if notes:
            return ReleaseNotes(version=version[:80], notes=tuple(notes))
    return None
