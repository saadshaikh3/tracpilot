"""Answers the applicant already gave to the same question in a submitted application (§8.7).

Only personal and legal questions with fixed choices are looked up, the wording has to be the
same, and the newest application wins. The applicant sees where each answer came from before
approving.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING

from tracpilot import paths
from tracpilot.drafting import questions
from tracpilot.profile.answers import key

if TYPE_CHECKING:
    from tracpilot.paths import DataLayout
    from tracpilot.trac.form_reader import FormField, FormSchema

MAX_AGE = timedelta(days=365)
_LINES = 30  # the longest question seen covers about ten lines
# The answer depends on the job or employer, or is consent to something new.
_NOT_THE_SAME = re.compile(
    r"consent|agree|first saw|how did you|relationship|related to"
    r"|\bthis (?:post|role|job|trust|organisation|employer|vacancy)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class PastAnswer:
    answer: str  # the option's label on the new form
    given: date


def _can_reuse(item: FormField) -> bool:
    return (
        item.type in ("select", "radio")
        and questions.row_of(item) is None  # about one job or course
        and bool(questions.APPLICANT_ONLY.search(item.label))
        and not _NOT_THE_SAME.search(item.label)
        and not questions.is_ai_question(item)
        and not questions.is_start_question(item)
    )


def _runs(lines: list[str], start: int) -> list[tuple[str, int]]:
    """The text from ``start`` on, one line longer each time, with the line after it."""
    out, text = [], ""
    for end in range(start, min(start + _LINES, len(lines))):
        text = f"{text} {lines[end]}".strip()
        out.append((text, end + 1))
    return out


def _find(lines: list[str], item: FormField) -> str | None:
    question = key(item.label)
    options = {key(o.label): o.label for o in item.options if o.value}
    answers = set()
    for start, line in enumerate(lines):
        if not question.startswith(line):
            continue
        after = next((end for text, end in _runs(lines, start) if text == question), None)
        if after is not None:
            given = [options[text] for text, _ in _runs(lines, after) if text in options]
            answers.add(given[-1] if given else None)
    # Asked twice with different answers, or an answer that can't be read: ask the applicant.
    return answers.pop() if len(answers) == 1 else None


def find(layout: DataLayout, form: FormSchema, today: date | None = None) -> dict[str, PastAnswer]:
    """Earlier answers by field ID, for the questions of this form that have one."""
    wanted = [f for f in form.fields if f.visible and not f.prefilled and _can_reuse(f)]
    out: dict[str, PastAnswer] = {}
    if not wanted:
        return out
    oldest = (today or date.today()) - MAX_AGE
    copies = sorted(layout.applications.glob("*/trac_copy/application.md"), reverse=True)
    for copy in copies:
        try:
            given = date.fromisoformat(copy.parent.parent.name[:10])
        except ValueError:
            continue
        wanted = [f for f in wanted if f.id not in out]
        if given < oldest or not wanted:
            break
        lines = [k for line in paths.read_text(copy).splitlines() if (k := key(line))]
        for item in wanted:
            if answer := _find(lines, item):
                out[item.id] = PastAnswer(answer, given)
    return out
