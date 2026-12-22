"""Gather the material a profile is built from (§8.7).

Sources are past applications downloaded from Trac (with their attached documents), the
applicant's CV, and anything in the documents folder. They are returned newest first,
because a newer source supersedes an older one for the same fact.
"""

from __future__ import annotations

import json
import re
import shutil
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from tracpilot import paths
from tracpilot.profile.cv_import import SUPPORTED, read_document_text
from tracpilot.trac.past_applications import ATTACHMENTS_DIR, COPY_DIR, read_meta

if TYPE_CHECKING:
    import sqlite3

    from tracpilot.config import Settings
    from tracpilot.paths import DataLayout

SourceKind = Literal["trac_application", "cv", "document"]
MAX_SOURCE_CHARS = 100_000  # the longest real application so far has 79,000
MAX_TOTAL_CHARS = 400_000
_STAMP = re.compile(r"^(\d{4}-\d{2}-\d{2})_")


@dataclass
class Source:
    kind: SourceKind
    label: str
    date: str | None  # YYYY-MM-DD when known
    ref: str  # Trac application ID, or path relative to the data folder
    text: str

    def summary(self) -> dict:
        data = asdict(self)
        data["chars"] = len(data.pop("text"))
        return data


def _clip(text: str, limit: int = MAX_SOURCE_CHARS) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "\n[... shortened ...]"


def application_sources(layout: DataLayout, conn: sqlite3.Connection, limit: int) -> list[Source]:
    """The ``limit`` most recent submitted applications, each with its documents' text."""
    from tracpilot import db

    out: list[Source] = []
    for row in db.recent_imports(conn):
        if len(out) == limit:
            break
        meta = read_meta(layout, row["archive_dir"])
        if meta is None or not meta["text_chars"]:
            continue  # no readable copy of the form
        folder = layout.root / row["archive_dir"]
        form = folder / COPY_DIR / "application.md"
        parts = [form.read_text(encoding="utf-8")] if form.exists() else []
        attachments = folder / ATTACHMENTS_DIR
        if attachments.is_dir():
            for doc in sorted(attachments.iterdir()):
                text = read_document_text(doc)
                if text:
                    parts.append(f"## Attached document: {doc.name}\n\n{_clip(text, 20_000)}")
        if not parts:
            continue
        # When it was submitted, not when the outcome arrived: that decides which is newer.
        date = meta["submission_date"] or (row["status_date"] or "")[:10] or None
        out.append(
            Source(
                kind="trac_application",
                label=f"Application submitted on Trac: {row['title']}, {row['employer'] or ''}"
                f" (application ID {row['application_id']}, status {row['status_raw']})",
                date=date,
                ref=row["application_id"],
                text=_clip("\n\n".join(parts)),
            )
        )
    return out


def _file_date(path: Path) -> str | None:
    match = _STAMP.match(path.name)
    return match.group(1) if match else None


def document_sources(layout: DataLayout) -> list[Source]:
    """The newest CV in cv/ plus every readable file in context/."""
    out: list[Source] = []
    cvs = sorted(
        (p for p in layout.cv.glob("*") if p.is_file() and p.suffix.lower() in SUPPORTED),
        key=lambda p: (_file_date(p) or "", p.stat().st_mtime),
        reverse=True,
    )
    if cvs:
        text = read_document_text(cvs[0])
        if text:
            out.append(
                Source(
                    "cv",
                    f"CV: {cvs[0].name}",
                    _file_date(cvs[0]),
                    cvs[0].relative_to(layout.root).as_posix(),
                    _clip(text),
                )
            )
    if layout.context.is_dir():
        for doc in sorted(layout.context.rglob("*")):
            if not doc.is_file():
                continue
            text = read_document_text(doc)
            if text:
                out.append(
                    Source(
                        "document",
                        f"Document: {doc.name}",
                        _file_date(doc),
                        doc.relative_to(layout.root).as_posix(),
                        _clip(text, 20_000),
                    )
                )
    return out


def gather(layout: DataLayout, conn: sqlite3.Connection, settings: Settings) -> list[Source]:
    """Every enabled source, newest first, within the total size limit."""
    chosen = settings.profile_sources
    sources: list[Source] = []
    if chosen.past_applications:
        sources += application_sources(layout, conn, chosen.recent_applications)
    if chosen.documents:
        sources += document_sources(layout)
    sources.sort(key=lambda s: s.date or "", reverse=True)  # stable: undated keep order
    kept, total = [], 0
    for source in sources:
        if total + len(source.text) > MAX_TOTAL_CHARS:
            continue
        kept.append(source)
        total += len(source.text)
    return kept


def write_summary(layout: DataLayout, sources: list[Source]) -> Path:
    path = layout.profile / "sources.json"
    paths.atomic_write_text(path, json.dumps([s.summary() for s in sources], indent=2) + "\n")
    return path


def add_documents(layout: DataLayout, source: Path) -> list[Path]:
    """Copy a CV file, or every readable file in a folder, into the data folder.

    A single file goes to cv/ (dated); files from a folder go to context/, except ones
    whose name contains "cv" or "resume", which go to cv/.
    """
    from tracpilot.profile.cv_import import store_cv

    files = [source] if source.is_file() else sorted(p for p in source.rglob("*") if p.is_file())
    copied: list[Path] = []
    for file in files:
        if file.suffix.lower() not in SUPPORTED:
            continue
        looks_like_cv = source.is_file() or re.search(
            r"\b(cv|resume|r[ée]sum[ée])\b", file.stem.lower().replace("_", " ")
        )
        if looks_like_cv:
            copied.append(store_cv(layout.cv, file))
        else:
            layout.context.mkdir(parents=True, exist_ok=True)
            target = layout.context / file.name
            if not target.exists() or target.read_bytes() != file.read_bytes():
                shutil.copy2(file, target)
            copied.append(target)
    return copied
