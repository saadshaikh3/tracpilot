"""Decide who answers each question on a form: Trac's copy, a saved answer, the drafting model,
or only the applicant."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from tracpilot.drafting.models import FieldValue, MissingInfo
from tracpilot.profile import answers as saved_answers
from tracpilot.trac.form_reader import FormField, FormSchema

if TYPE_CHECKING:
    from tracpilot.drafting.past_answers import PastAnswer

# §1.8: how an application was written is always the applicant's own answer.
START_SECTION = "Questions before the form opens"
_START_FIELD = "PreAppQuestions."
AI_LETTERS = re.compile(r"\bA\.?I\b")  # capitals only
AI_QUESTION = re.compile(
    r"artificial intelligence|chat\s?gpt|\bgenerative\b|language model"
    r"|how (?:this|your|the) application (?:was|has been) (?:prepared|written|completed)",
    re.IGNORECASE,
)
# Personal, legal or monitoring questions. Nobody but the applicant answers these.
APPLICANT_ONLY = re.compile(
    r"convict|caution|criminal|offence|fitness to practi|investigation|proceedings"
    r"|conditions or undertakings|restrictions|removed from the register|disciplin|dismiss"
    r"|relationship with|related to|disab|armed forces|care system|religio|ethnic|gender|\bsex\b"
    r"|sexual|think of yourself|marital|date of birth|national insurance|guaranteed interview"
    r"|specialist register|consent|first saw|how did you (?:learn|hear)|health",
    re.IGNORECASE,
)
_FOLLOW_UP = re.compile(r"^\W*if (?:yes|so|applicable)\b", re.IGNORECASE)
# Means nothing without the question it belongs to.
_DETAILS = re.compile(
    r"^\W*(?:if (?:yes|no|so|applicable|other|you (?:have )?(?:answered|selected|ticked))\b"
    r"|(?:please )?(?:provide|give|add|enter|specify)\b.{0,30}\b(?:details|information|below))",
    re.IGNORECASE,
)
# Repeated entries: jobs, courses, qualifications, referees ("...grrow_0.employment-empname").
_ROW = re.compile(r"^(.*\.grrow_(\d+))\.")
_ROW_NAME = re.compile(
    r"\b(?:name|title|qualification|course|subject|institution|start date)\b", re.IGNORECASE
)
_NOT_ROW_NAME = re.compile(r"reporting|supervisor|contact", re.IGNORECASE)
_STATEMENT = re.compile(r"supporting (?:information|statement)|suppinfo", re.IGNORECASE)


def is_ai_question(item: FormField) -> bool:
    text = f"{item.label} {item.help or ''}"
    return bool(AI_LETTERS.search(text) or AI_QUESTION.search(text))


def is_start_question(item: FormField) -> bool:
    """Asked by Trac before the form opens. A wrong answer is a false declaration, so the
    drafting model never answers one."""
    return item.id.startswith(_START_FIELD)


def statement_field(form: FormSchema) -> FormField | None:
    boxes = [f for f in form.fields if f.type == "textarea" and f.visible]
    return next((f for f in boxes if _STATEMENT.search(f"{f.id} {f.label}")), None)


@dataclass(frozen=True)
class Name:
    """How a question is put to the applicant, and what its answer is remembered under."""

    question: str
    memory: str | None  # None: can't be told apart later, so the answer isn't reused


def row_of(item: FormField) -> str | None:
    match = _ROW.match(item.id)
    return match[1] if match else None


def names(form: FormSchema) -> dict[str, Name]:
    """By field ID. Trac uses the same words for every job or course ("Contract type") and for
    follow-ups ("If yes, give details"), so those carry what they are about. Otherwise the
    answer about one job would be used for another."""
    about: dict[str, list[str]] = {}
    count: dict[str, int] = {}
    for item in form.fields:
        row = row_of(item)
        if row is None:
            if item.visible:
                label = saved_answers.key(item.label)
                count[label] = count.get(label, 0) + 1
        elif (
            item.prefilled
            and not item.options
            and _ROW_NAME.search(item.label)
            and not _NOT_ROW_NAME.search(item.label)
        ):
            about.setdefault(row, []).append(item.value)
    out: dict[str, Name] = {}
    used: dict[str, str] = {}  # question -> field ID
    for section in form.sections:
        main = section.title
        for item in section.fields:
            question = memory = item.label
            if row := row_of(item):
                if row in about:
                    question = memory = f"{item.label} ({', '.join(about[row])})"
                else:
                    question = f"{item.label} (entry {int(_ROW.match(item.id)[2]) + 1})"
                    memory = None
            else:
                repeated = count.get(saved_answers.key(item.label), 0) > 1
                if repeated or _DETAILS.match(item.label):
                    memory = f'{item.label} (after "{main}")'
                    question = memory if repeated else item.label
                if not _DETAILS.match(item.label):
                    main = item.label
            if question in used:  # the same twice: neither can be told apart later
                out[used[question]] = Name(question, None)
                number = 2
                while f"{question} [{number}]" in used:
                    number += 1
                question, memory = f"{question} [{number}]", None
            used[question] = item.id
            out[item.id] = Name(question, memory)
    return out


@dataclass
class Plan:
    values: list[FieldValue] = field(default_factory=list)
    to_draft: list[FormField] = field(default_factory=list)
    missing: list[MissingInfo] = field(default_factory=list)


def shown(item: FormField, value: str) -> str:
    labels = {o.value: o.label for o in item.options}
    return ", ".join(labels.get(v, v) for v in value.split(",")) if labels else value


def to_value(item: FormField, answer: str) -> str | None:
    """The value Trac expects for an answer, or None if it isn't one of the options."""
    if not item.options:
        answer = answer.strip()
        if item.type == "date" and not re.fullmatch(r"\d{4}-\d{2}(-\d{2})?", answer):
            return None
        return answer or None
    if item.type == "checkbox":
        chosen = [item.option(part) for part in answer.split("; ")]
        return ",".join(o.value for o in chosen) if chosen and all(chosen) else None
    option = item.option(answer)
    return option.value if option else None


def plan(
    form: FormSchema, given: dict[str, str], earlier: Mapping[str, PastAnswer] | None = None
) -> Plan:
    """``given`` holds saved answers by question, ``earlier`` those from past applications by
    field ID. A saved answer wins: the applicant gave it to TracPilot itself."""
    out = Plan()
    earlier = earlier or {}
    statement = statement_field(form)
    called = names(form)
    previous: str | None = None  # the answer to the question just before
    for item in form.fields:
        if not item.visible or item is statement:
            continue
        name = called[item.id]
        answer = given.get(saved_answers.key(name.memory)) if name.memory else None
        value = to_value(item, answer) if answer else None
        if is_ai_question(item):
            out.missing.append(MissingInfo(field_id=item.id, question=name.question))
            previous = None
        elif item.is_declaration:
            continue  # ticked only when the applicant approves
        elif item.prefilled:
            previous = shown(item, item.value)
            _add(out, item, item.value, "trac")
        elif value:
            previous = shown(item, value)
            _add(out, item, value, "saved_answer")
        elif (past := earlier.get(item.id)) and (value := to_value(item, past.answer)):
            previous = shown(item, value)
            _add(out, item, value, "past_application")
            out.values[-1].given = past.given
        elif is_start_question(item):
            out.missing.append(MissingInfo(field_id=item.id, question=name.question))
            previous = None
        elif _FOLLOW_UP.match(item.label):
            if (previous or "").casefold() == "no":
                if item.required and not item.options:
                    _add(out, item, "Not applicable", "not_applicable")
            elif item.required:
                question = f"Only if you answer yes to the question before: {name.question}"
                out.missing.append(MissingInfo(field_id=item.id, question=question))
            # An optional follow-up stays empty. "previous" still belongs to the main question.
        elif APPLICANT_ONLY.search(item.label):
            if item.required or item.type in ("select", "radio"):
                out.missing.append(MissingInfo(field_id=item.id, question=name.question))
            previous = None
        else:
            if item.required:
                out.to_draft.append(item)
            previous = None
    return out


def _add(out: Plan, item: FormField, value: str, origin: str) -> None:
    out.values.append(
        FieldValue(
            field_id=item.id,
            label=item.label,
            value=value,
            shown=shown(item, value),
            origin=origin,
        )
    )
