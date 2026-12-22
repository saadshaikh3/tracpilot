"""Let the applicant check and correct their profile in the terminal (§5 step 2).

A generic editor driven by the pydantic models: every field is shown with its current value
and can be kept (press Enter) or changed. Facts that couldn't be found in the CV are marked
so the applicant checks them first. Then the questions from :func:`missing_items` are asked.
"""

from __future__ import annotations

import re
import types
import typing
from typing import Any, Protocol

from pydantic import BaseModel, ValidationError

from tracpilot.profile import models as m

UNSURE = "not sure"


class Asker(Protocol):
    def text(self, label: str, default: str = "") -> str: ...
    def confirm(self, label: str, default: bool = True) -> bool: ...
    def choice(self, label: str, choices: list[str], default: str) -> str: ...
    def say(self, message: str) -> None: ...
    def table(self, title: str, rows: list[tuple[str, str]]) -> None: ...


class RichAsker:
    """Asks in the terminal with Rich."""

    def __init__(self, console) -> None:
        self.console = console

    def text(self, label: str, default: str = "") -> str:
        from rich.prompt import Prompt

        return Prompt.ask(label, default=default, console=self.console, show_default=bool(default))

    def confirm(self, label: str, default: bool = True) -> bool:
        from rich.prompt import Confirm

        return Confirm.ask(label, default=default, console=self.console)

    def choice(self, label: str, choices: list[str], default: str) -> str:
        from rich.prompt import Prompt

        return Prompt.ask(label, choices=choices, default=default, console=self.console)

    def say(self, message: str) -> None:
        self.console.print(message)

    def table(self, title: str, rows: list[tuple[str, str]]) -> None:
        from rich.table import Table

        t = Table(title=title, show_header=False, title_justify="left")
        t.add_column("Field", style="bold")
        t.add_column("Value", overflow="fold")
        for k, v in rows:
            t.add_row(k, v)
        self.console.print(t)


# --------------------------------------------------------------------------- field kinds


def _kind(annotation: Any) -> tuple[str, type | None]:
    """Classify a field: str, bool, int, list_str, model, list_model (and the model type)."""
    origin = typing.get_origin(annotation)
    args = [a for a in typing.get_args(annotation) if a is not type(None)]
    if origin in (typing.Union, types.UnionType) and len(args) == 1:
        return _kind(args[0])
    if origin is list:
        inner = args[0] if args else str
        if isinstance(inner, type) and issubclass(inner, BaseModel):
            return "list_model", inner
        return "list_str", None
    if isinstance(annotation, type):
        if issubclass(annotation, BaseModel):
            return "model", annotation
        if annotation is bool:
            return "bool", None
        if annotation is int:
            return "int", None
    return "str", None


def label_for(name: str) -> str:
    return name.replace("_", " ").capitalize()


def fmt_value(value: Any) -> str:
    if value is None or value == [] or value == "":
        return "-"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, list):
        if value and isinstance(value[0], BaseModel):
            return "; ".join(summary(v) for v in value)
        return "; ".join(str(v) for v in value)
    if isinstance(value, BaseModel):
        return summary(value)
    return str(value)


def summary(item: BaseModel) -> str:
    """One line describing a list item (a job, a course, a referee...)."""
    if isinstance(item, m.Employment):
        when = f"{item.start or '?'} to {'now' if item.current else item.end or '?'}"
        return f"{item.role}, {item.employer} ({when})"
    if isinstance(item, m.Education):
        return f"{item.qualification}, {item.institution} ({item.end or '?'})"
    if isinstance(item, m.Registration):
        return f"{item.body} {item.number or '(number?)'}"
    if isinstance(item, m.Referee):
        return f"{item.name}, {item.role or '?'}, {item.organisation or '?'}"
    if isinstance(item, m.Course):
        return f"{item.name} ({item.completed or '?'})"
    if isinstance(item, m.EmploymentGap):
        return f"{item.start} to {item.end}: {item.explanation or '(no explanation)'}"
    values = [str(v) for v in item.model_dump().values() if v not in (None, "", [], {})]
    return ", ".join(values) or "-"


# --------------------------------------------------------------------------- editing


def _bool_text(value: bool | None) -> str:
    return UNSURE if value is None else ("yes" if value else "no")


def ask_field(asker: Asker, obj: BaseModel, name: str, *, prefix: str = "") -> None:
    """Show one field with its current value and let the applicant keep or change it."""
    field = type(obj).model_fields[name]
    kind, sub = _kind(field.annotation)
    label = prefix + label_for(name)
    current = getattr(obj, name)
    while True:
        try:
            if kind == "bool":
                answer = asker.choice(label, ["yes", "no", UNSURE], _bool_text(current))
                setattr(obj, name, None if answer == UNSURE else answer == "yes")
            elif kind == "int":
                answer = asker.text(label, "" if current is None else str(current))
                setattr(obj, name, int(answer) if answer.strip() else field.default)
            elif kind == "list_str":
                shown = "; ".join(current)
                answer = asker.text(f"{label} (separate items with ';')", shown)
                setattr(obj, name, [x.strip() for x in answer.split(";") if x.strip()])
            elif kind == "model":
                edit_model(asker, current, title=label)
            elif kind == "list_model":
                edit_list(asker, obj, name, sub)  # type: ignore[arg-type]
            else:
                answer = asker.text(label, current or "")
                value = answer.strip() or None
                if value is None and field.is_required():
                    asker.say("  This one can't be empty.")
                    continue
                setattr(obj, name, value)
            return
        except (ValidationError, ValueError) as exc:
            asker.say(f"  [red]{_first_error(exc)}[/] Please try again.")


def _first_error(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        err = exc.errors()[0]
        return str(err.get("msg", exc)).removeprefix("Value error, ")
    return str(exc)


def edit_model(
    asker: Asker, obj: BaseModel, *, title: str = "", skip: set[str] = frozenset()
) -> None:
    if title:
        asker.say(f"[bold]{title}[/] (press Enter to keep a value)")
    for name in type(obj).model_fields:
        if name not in skip:
            ask_field(asker, obj, name)


def new_item(
    asker: Asker, model_cls: type[BaseModel], preset: dict | None = None
) -> BaseModel | None:
    """Ask for each field of a new list item. Returns None if the applicant gives up."""
    data: dict[str, Any] = dict(preset or {})
    for name, field in model_cls.model_fields.items():
        if name in data:
            continue
        kind, _ = _kind(field.annotation)
        label = label_for(name)
        if kind == "bool":
            answer = asker.choice(label, ["yes", "no", UNSURE], UNSURE)
            data[name] = None if answer == UNSURE else answer == "yes"
        elif kind == "list_str":
            answer = asker.text(f"{label} (separate items with ';')", "")
            data[name] = [x.strip() for x in answer.split(";") if x.strip()]
        elif kind in ("model", "list_model", "int"):
            continue  # nested structures keep their defaults; edit them afterwards
        else:
            answer = asker.text(label + ("" if not field.is_required() else " (required)"), "")
            if answer.strip():
                data[name] = answer.strip()
    for _ in range(3):
        try:
            return model_cls.model_validate(data)
        except ValidationError as exc:
            err = exc.errors()[0]
            field_name = str(err["loc"][0]) if err.get("loc") else ""
            asker.say(f"  [red]{_first_error(exc)}[/]")
            if not field_name or not asker.confirm(f"Fix {label_for(field_name)}?", True):
                return None
            value = asker.text(label_for(field_name), str(data.get(field_name) or "")).strip()
            if not value:
                return None  # left empty again: give up on this item
            data[field_name] = value
    return None


def edit_list(asker: Asker, owner: BaseModel, name: str, item_cls: type[BaseModel]) -> None:
    label = label_for(name)
    while True:
        items: list[BaseModel] = list(getattr(owner, name))
        if items:
            asker.table(label, [(str(i + 1), summary(it)) for i, it in enumerate(items)])
        else:
            asker.say(f"{label}: none yet.")
        action = asker.choice(f"{label}: what next?", ["done", "add", "edit", "delete"], "done")
        if action == "done":
            return
        if action == "add":
            item = new_item(asker, item_cls)
            if item is not None:
                setattr(owner, name, [*items, item])
            continue
        if not items:
            continue
        which = asker.text(f"Which number (1-{len(items)})?", "1")
        if not which.isdigit() or not 1 <= int(which) <= len(items):
            asker.say("  That number isn't in the list.")
            continue
        index = int(which) - 1
        if action == "delete":
            setattr(owner, name, items[:index] + items[index + 1 :])
        else:
            edit_model(asker, items[index], title=summary(items[index]))
            setattr(owner, name, items)


# --------------------------------------------------------------------------- the review


SECTIONS = [
    ("personal", "Personal details"),
    ("right_to_work", "Right to work"),
    ("registrations", "Professional registration"),
    ("employment", "Employment history"),
    ("gaps", "Gaps in employment"),
    ("education", "Education and qualifications"),
    ("courses", "Courses and mandatory training"),
    ("skills", "Skills"),
    ("languages", "Languages"),
    ("driving_licence", "Driving licence"),
    ("referees", "Referees"),
    ("career_highlights", "Audits, teaching, research and other highlights"),
]


def section_rows(
    profile: m.ApplicantProfile, name: str, flagged: set[str]
) -> list[tuple[str, str]]:
    value = getattr(profile, name)
    mark = " [yellow][!] not found in your sources - please check[/]"
    rows: list[tuple[str, str]] = []
    if isinstance(value, BaseModel):
        for field_name in type(value).model_fields:
            path = f"{name}.{field_name}"
            rows.append(
                (
                    label_for(field_name),
                    fmt_value(getattr(value, field_name)) + (mark if path in flagged else ""),
                )
            )
    elif isinstance(value, list):
        for i, item in enumerate(value):
            text = summary(item) if isinstance(item, BaseModel) else str(item)
            bad = any(p.startswith(f"{name}[{i}]") for p in flagged)
            rows.append((str(i + 1), text + (mark if bad else "")))
    return rows


def review_profile(
    asker: Asker, profile: m.ApplicantProfile, flagged: set[str] = frozenset()
) -> m.ApplicantProfile:
    """Walk through each section; the applicant confirms it or corrects it."""
    for name, title in SECTIONS:
        rows = section_rows(profile, name, flagged)
        if rows:
            asker.table(title, rows)
        else:
            asker.say(f"[bold]{title}[/]: nothing found in your sources.")
        if not asker.confirm(f"Is '{title}' right?", default=not any("[!]" in v for _, v in rows)):
            ask_field(asker, profile, name)
    return profile


# --------------------------------------------------------------------------- missing facts


_INDEXED = re.compile(r"^(\w+)\[(\d+)\]\.(\w+)$")


def answer_missing(asker: Asker, profile: m.ApplicantProfile) -> int:
    """Ask the questions for facts Trac forms need that the profile lacks. Returns how many
    remain unanswered (the applicant can skip any by pressing Enter)."""
    items = m.missing_items(profile)
    if not items:
        return 0
    asker.say(
        f"\n[bold]{len(items)} things Trac forms usually ask for aren't in your profile yet.[/]"
        " Answer what you can; press Enter to skip one for now."
    )
    for item in items:
        _answer(asker, profile, item)
    return len(m.missing_items(profile))


def _answer(asker: Asker, profile: m.ApplicantProfile, item: m.MissingItem) -> None:
    path = item.path
    asker.say(f"\n{item.question}")
    match = _INDEXED.match(path)
    if match:
        collection, index, field_name = match.group(1), int(match.group(2)), match.group(3)
        target = getattr(profile, collection)[index]
        _ask_and_set(asker, target, field_name)
        return
    if path.startswith("gaps["):
        start, end = path[5:-1].split("..")
        explanation = asker.text("What were you doing then?", "")
        if not _skipped(explanation):
            profile.gaps = [
                *profile.gaps,
                m.EmploymentGap(start=start, end=end, explanation=explanation.strip()),
            ]
        return
    if path == "personal.address":
        lines = asker.text(
            "Address lines (separate with ';')", "; ".join(profile.personal.address_lines)
        )
        profile.personal.address_lines = [x.strip() for x in lines.split(";") if x.strip()]
        _ask_and_set(asker, profile.personal, "town")
        _ask_and_set(asker, profile.personal, "postcode")
        return
    if path in ("registrations", "referees"):
        item_cls = m.Registration if path == "registrations" else m.Referee
        while asker.confirm(
            f"Add a {'registration' if path == 'registrations' else 'referee'}?", default=True
        ):
            new = new_item(asker, item_cls)
            if new is None:
                break  # gave up on this one: don't keep asking
            setattr(profile, path, [*getattr(profile, path), new])
            if path == "registrations" or len(profile.referees) >= 2:
                break
        return
    section, _, field_name = path.partition(".")
    _ask_and_set(asker, getattr(profile, section), field_name)


_NUMBER = re.compile(r"^(?=.*\d)[A-Za-z0-9/. -]{1,25}$")


def _skipped(answer: str) -> bool:
    return answer.strip().lower().rstrip(".") in {"", "skip", "-", "n/a", "na"}


def _ask_and_set(asker: Asker, obj: BaseModel, field_name: str) -> None:
    kind, _ = _kind(type(obj).model_fields[field_name].annotation)
    label = label_for(field_name)
    for _ in range(3):
        current = getattr(obj, field_name)
        try:
            if kind == "bool":
                answer = asker.choice(label, ["yes", "no", UNSURE], _bool_text(current))
                setattr(obj, field_name, None if answer == UNSURE else answer == "yes")
            else:
                answer = asker.text(label, current or "")
                if not _skipped(answer):
                    if field_name == "number" and not _NUMBER.match(answer.strip()):
                        raise ValueError(
                            "That doesn't look like a registration number. Type only the "
                            "number, or press Enter to skip."
                        )
                    setattr(obj, field_name, answer.strip())
            return
        except (ValidationError, ValueError) as exc:
            asker.say(f"  [red]{_first_error(exc)}[/]")


# --------------------------------------------------------------------------- equal opportunities


EQUAL_OPPORTUNITY_QUESTIONS = [
    "Gender",
    "Age band",
    "Ethnic origin",
    "Disability",
    "Sexual orientation",
    "Religion or belief",
]
PREFER_NOT = "prefer not to say"


def ask_equal_opportunities(asker: Asker, profile: m.ApplicantProfile) -> None:
    """Optional. Stored only if the applicant chooses to answer (§5)."""
    if not asker.confirm(
        "Trac forms include optional equal-opportunities questions. Do you want to save "
        "answers so they can be filled in for you?",
        default=False,
    ):
        return
    existing = {a.question: a.answer for a in profile.equal_opportunities}
    answers: list[m.EqualOpportunityAnswer] = []
    for question in EQUAL_OPPORTUNITY_QUESTIONS:
        answer = asker.text(question, existing.get(question, PREFER_NOT)).strip()
        if answer and answer.lower() != PREFER_NOT:
            answers.append(m.EqualOpportunityAnswer(question=question, answer=answer))
    profile.equal_opportunities = answers
