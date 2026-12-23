"""Choose past applications to show as examples (§7.2)."""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING

from tracpilot.db import AppStatus, recent_imports

if TYPE_CHECKING:
    import sqlite3

    from tracpilot.paths import DataLayout

OUTCOME_WEIGHT = {
    AppStatus.OFFER: 1.0,
    AppStatus.INTERVIEW: 0.9,
    AppStatus.SHORTLISTED: 0.75,
}
NO_OUTCOME_WEIGHT = 0.5
NEVER = {AppStatus.REJECTED, AppStatus.WITHDRAWN}
RECENCY_STEP = 0.03  # each newer application counts for a little less
_WORD = re.compile(r"[a-z][a-z]+")
_STOP = frozenset(
    re.findall(
        r"\w+",
        """
    the and for with you your our are will that this have from can not all has been
    was were who their they them his her its other any may must into which through
    when where what how is in to of on at as by be or an we it if
    """,
    )
)
_HEADING = re.compile(r"^supporting information\s*$", re.IGNORECASE)
_NEXT_SECTION = re.compile(
    r"^(pre-screening questions|further questions|armed forces|references|declaration"
    r"|questions asked before the application form was opened\.?|referee details"
    r"|equal opportunities|equality and diversity monitoring)\s*$",
    re.IGNORECASE,
)
_FOOTER = re.compile(
    r"^(page \d+ of \d+|application: \d+ \[vacancy|job (?:ref|title): )", re.IGNORECASE
)
_INSTRUCTION = re.compile(r"^(in this section you need|please (include your|do not))", re.I)


@dataclass(frozen=True)
class Example:
    title: str
    employer: str | None
    outcome: str
    statement: str
    folder: str
    score: float


def statement_from_copy(text: str) -> str:
    """The supporting statement in Trac's copy of a submitted application, or ""."""
    lines = text.splitlines()
    starts = [i for i, line in enumerate(lines) if _HEADING.match(line.strip())]
    if not starts:
        return ""
    body: list[str] = []
    for line in lines[starts[-1] + 1 :]:
        if _NEXT_SECTION.match(line.strip()):
            break
        if not _FOOTER.match(line.strip()):
            body.append(line.strip())
    # Trac prints its own guidance first; it ends with the last "Please do not include..." line.
    guidance = [i for i, line in enumerate(body[:12]) if _INSTRUCTION.match(line)]
    return "\n".join(body[guidance[-1] + 1 :] if guidance else body).strip()


def _tokens(text: str) -> list[str]:
    return [w for w in _WORD.findall(text.lower()) if w not in _STOP]


def similarities(query: str, texts: list[str]) -> list[float]:
    """TF-IDF cosine similarity of ``query`` to each text."""
    counts = [Counter(_tokens(t)) for t in [query, *texts]]
    seen = Counter(word for c in counts for word in c)
    total = len(counts)

    def vector(c: Counter[str]) -> dict[str, float]:
        return {w: (1 + math.log(n)) * (1 + math.log(total / seen[w])) for w, n in c.items()}

    def size(v: dict[str, float]) -> float:
        return math.sqrt(sum(x * x for x in v.values()))

    vectors = [vector(c) for c in counts]
    first = vectors[0]
    return [
        sum(x * v.get(w, 0.0) for w, x in first.items()) / ((size(first) * size(v)) or 1.0)
        for v in vectors[1:]
    ]


def outcome_of(raw_status: str) -> AppStatus | None:
    from tracpilot.reconcile.status_sync import TRAC_STATUS_MAP

    return TRAC_STATUS_MAP.get(raw_status.casefold())


def choose_examples(
    layout: DataLayout, conn: sqlite3.Connection, job_title: str, person_spec: str, limit: int = 3
) -> list[Example]:
    """The best past applications for this job. Unsuccessful ones are never examples."""
    found = []
    for age, row in enumerate(recent_imports(conn)):
        outcome = outcome_of(row["status_raw"])
        copy = layout.root / row["archive_dir"] / "trac_copy" / "application.md"
        if outcome in NEVER or not copy.exists():
            continue
        statement = statement_from_copy(copy.read_text(encoding="utf-8"))
        if len(statement.split()) >= 100:
            found.append((age, row, outcome, statement))
    close = similarities(
        f"{job_title} {job_title} {person_spec}",
        [f"{row['title']} {row['title']} {statement}" for _, row, _, statement in found],
    )
    scored = [
        Example(
            title=row["title"],
            employer=row["employer"],
            outcome=(outcome.value if outcome else "no outcome yet"),
            statement=statement,
            folder=row["archive_dir"],
            score=round(
                (0.5 + near) * OUTCOME_WEIGHT.get(outcome, NO_OUTCOME_WEIGHT) - RECENCY_STEP * age,
                4,
            ),
        )
        for (age, row, outcome, statement), near in zip(found, close, strict=True)
    ]
    return sorted(scored, key=lambda e: e.score, reverse=True)[:limit]
