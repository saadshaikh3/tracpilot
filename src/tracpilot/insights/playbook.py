"""The playbook: short guidance on style and emphasis that the drafter reads (§10.4).

``playbook.json`` holds the items; ``playbook.md`` is the readable copy the drafter gets.
Every change makes a new version, kept in ``playbook_history/``. What the applicant wrote,
edited or pinned is never changed by the analyst, which can only suggest changes to it.
"""

from __future__ import annotations

import difflib
import re
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field

from tracpilot import db, paths
from tracpilot.drafting import validate

if TYPE_CHECKING:
    import sqlite3
    from pathlib import Path

    from tracpilot.paths import DataLayout

MAX_ITEMS = 25
MAX_CHARS = 300
Basis = Literal["outcomes", "critiques", "edits", "applicant"]
Confidence = Literal["low", "medium", "high"]
BASIS_TEXT = {
    "outcomes": "results of past applications",
    "critiques": "reviews of drafts",
    "edits": "changes made to drafts",
    "applicant": "added by you",
}


class Item(BaseModel):
    id: int
    text: str
    basis: Basis = "applicant"
    evidence: list[str] = Field(default_factory=list)  # application folders
    confidence: Confidence = "medium"
    pinned: bool = False
    by_applicant: bool = False  # written or edited by the applicant

    @property
    def protected(self) -> bool:
        return self.pinned or self.by_applicant


class Suggestion(BaseModel):
    """A change to a protected item, waiting for the applicant."""

    id: int
    item_id: int
    action: Literal["change", "remove"]
    text: str = ""
    why: str = ""


class Playbook(BaseModel):
    version: int = 0
    items: list[Item] = Field(default_factory=list)
    suggestions: list[Suggestion] = Field(default_factory=list)
    removed: list[str] = Field(default_factory=list)  # by the applicant: never suggest again
    next_id: int = 1

    def new_id(self) -> int:
        self.next_id += 1
        return self.next_id - 1

    def item(self, item_id: int) -> Item:
        found = next((i for i in self.items if i.id == item_id), None)
        if found is None:
            raise NotPossible("That item isn't in the playbook any more.")
        return found


class NotPossible(ValueError):
    """The change can't be made; the message says why."""


def _json_path(layout: DataLayout) -> Path:
    return layout.learning / "playbook.json"


def _history_path(layout: DataLayout, version: int) -> Path:
    return layout.playbook_history / f"v{version:04d}.json"


def load(layout: DataLayout) -> Playbook:
    path = _json_path(layout)
    return Playbook.model_validate_json(paths.read_text(path)) if path.exists() else Playbook()


def to_markdown(book: Playbook) -> str:
    lines = []
    for item in book.items:
        source = BASIS_TEXT[item.basis]
        if item.evidence:
            source += f", {len(item.evidence)} applications, {item.confidence} confidence"
        lines.append(f"- {item.text} ({source})")
    return "\n".join(lines) + ("\n" if lines else "")


def _store(layout: DataLayout, book: Playbook) -> None:
    paths.atomic_write_text(_json_path(layout), book.model_dump_json(indent=2) + "\n")


def save(layout: DataLayout, conn: sqlite3.Connection, book: Playbook, note: str) -> None:
    """Store a change to the items as a new version."""
    book.version = max(book.version, db.playbook_version(conn) or 0) + 1
    path = _history_path(layout, book.version)
    paths.atomic_write_text(path, book.model_dump_json(indent=2) + "\n")
    paths.atomic_write_text(layout.playbook, to_markdown(book))
    _store(layout, book)
    with conn:
        conn.execute(
            "INSERT INTO playbook_versions (version, created_at, path, note) VALUES (?, ?, ?, ?)",
            (book.version, db.now_iso(), path.relative_to(layout.root).as_posix(), note),
        )


# --------------------------------------------------------------------------- the applicant


def _checked(text: str) -> str:
    text = " ".join(validate.clean(text).split())
    if not text:
        raise NotPossible("Write something first.")
    if len(text) > MAX_CHARS:
        raise NotPossible(f"Keep it under {MAX_CHARS} characters.")
    return text


def add(book: Playbook, text: str) -> None:
    if len(book.items) >= MAX_ITEMS:
        raise NotPossible(f"The playbook is full ({MAX_ITEMS} items). Delete one first.")
    book.items.append(Item(id=book.new_id(), text=_checked(text), by_applicant=True))


def edit(book: Playbook, item_id: int, text: str) -> None:
    item = book.item(item_id)
    item.text, item.by_applicant = _checked(text), True


def pin(book: Playbook, item_id: int, pinned: bool) -> None:
    book.item(item_id).pinned = pinned


def delete(book: Playbook, item_id: int) -> None:
    item = book.item(item_id)
    book.items.remove(item)
    book.removed.append(item.text)
    book.suggestions = [s for s in book.suggestions if s.item_id != item_id]


def answer_suggestion(book: Playbook, suggestion_id: int, accept: bool) -> bool:
    """Returns whether the items changed."""
    found = next((s for s in book.suggestions if s.id == suggestion_id), None)
    if found is None:
        raise NotPossible("That suggestion has already been dealt with.")
    book.suggestions.remove(found)
    if not accept:
        return False
    if found.action == "remove":
        delete(book, found.item_id)
    else:
        book.item(found.item_id).text = found.text
    return True


def roll_back(layout: DataLayout, book: Playbook, version: int) -> None:
    """Put back the items of an earlier version (saved as a new version)."""
    path = _history_path(layout, version)
    if not path.exists():
        raise NotPossible("That version isn't kept.")
    old = Playbook.model_validate_json(path.read_text(encoding="utf-8"))
    book.items = old.items
    book.suggestions = []
    book.next_id = max(book.next_id, old.next_id)


# --------------------------------------------------------------------------- the analyst


def key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def propose(
    book: Playbook,
    action: Literal["add", "change", "remove"],
    *,
    text: str = "",
    item_id: int | None = None,
    basis: Basis = "critiques",
    evidence: list[str] | None = None,
    confidence: Confidence = "low",
    why: str = "",
) -> bool:
    """Make one change the analyst wants, or turn it into a suggestion if the applicant's own
    work is involved. Returns whether the items changed."""
    if action != "remove":
        try:
            text = _checked(text)
        except NotPossible:
            return False
        if validate.attribution_words(text):
            return False
        same = {key(i.text) for i in book.items} | {key(t) for t in book.removed}
        if key(text) in same:
            return False
    if action == "add":
        if len(book.items) >= MAX_ITEMS:
            return False
        book.items.append(
            Item(
                id=book.new_id(),
                text=text,
                basis=basis,
                evidence=evidence or [],
                confidence=confidence,
            )
        )
        return True
    item = next((i for i in book.items if i.id == item_id), None)
    if item is None:
        return False
    if item.protected:
        book.suggestions = [s for s in book.suggestions if s.item_id != item.id]
        book.suggestions.append(
            Suggestion(id=book.new_id(), item_id=item.id, action=action, text=text, why=why)
        )
        return False
    if action == "remove":
        book.items.remove(item)
    else:
        item.text, item.basis, item.confidence = text, basis, confidence
        item.evidence = evidence or []
    return True


def save_suggestions(layout: DataLayout, book: Playbook) -> None:
    """Suggestions change nothing the drafter reads, so they don't make a version."""
    _store(layout, book)


# --------------------------------------------------------------------------- versions


def versions(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT version, created_at, note FROM playbook_versions ORDER BY version DESC"
    ).fetchall()


def changes(layout: DataLayout, version: int) -> list[tuple[str, str]]:
    """What a version changed from the one before: ("+", text) or ("-", text)."""

    def texts(number: int) -> list[str]:
        path = _history_path(layout, number)
        if not path.exists():
            return []
        return [
            i.text for i in Playbook.model_validate_json(path.read_text(encoding="utf-8")).items
        ]

    lines = difflib.ndiff(texts(version - 1), texts(version))
    return [(line[0], line[2:]) for line in lines if line[0] in "+-"]
