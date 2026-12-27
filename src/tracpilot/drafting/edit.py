"""What the applicant can do with a draft: edit it, answer its questions, approve it."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from tracpilot import db
from tracpilot.drafting import drafter, past_answers, questions, validate
from tracpilot.drafting.models import ApplicationDraft, Claim, FieldValue, MissingInfo, Problem
from tracpilot.profile import answers as saved_answers
from tracpilot.trac.form_reader import FormField, FormSchema

if TYPE_CHECKING:
    import sqlite3

    from tracpilot.paths import DataLayout


class NotAllowed(ValueError):
    """The change can't be made; the message says why."""


@dataclass
class Workspace:
    """One draft with everything needed to change and check it."""

    layout: DataLayout
    conn: sqlite3.Connection
    job: drafter.Job
    form: FormSchema
    draft: ApplicationDraft
    facts: str

    def field(self, field_id: str | None) -> FormField | None:
        return next((f for f in self.form.fields if f.id == field_id), None)

    @property
    def statement_field(self) -> FormField | None:
        return questions.statement_field(self.form)

    @property
    def declarations(self) -> list[FormField]:
        return [f for f in self.form.fields if f.is_declaration and f.visible]

    def supported(self, claim: Claim) -> bool:
        return claim.text in self.draft.confirmed_claims or validate.supported(claim, self.facts)

    def save(self) -> None:
        """Check again and store. Any change to an approved draft needs a new approval."""
        self.draft.approved_at = None
        refresh(self)
        drafter.save_draft(self.layout, self.conn, self.draft)


def open_draft(layout: DataLayout, conn: sqlite3.Connection, vacancy_id: str) -> Workspace:
    job = drafter.load_job(layout, vacancy_id)
    draft = drafter.load_draft(job.folder)
    if draft is None:
        raise drafter.CannotDraft("This job hasn't been drafted yet.")
    form, was_read = drafter.load_form(job)
    draft.form_was_read = was_read
    facts = drafter.gather(layout, conn, job).facts
    return Workspace(layout, conn, job, form, draft, facts)


def refresh(space: Workspace) -> None:
    """Recompute the open questions and the checks from the draft as it is now."""
    draft, form = space.draft, space.form
    plan = questions.plan(
        form, saved_answers.load(space.layout.answers_json), past_answers.find(space.layout, form)
    )
    box = space.statement_field
    on_form = {f.id for f in form.fields}
    kept = {
        v.field_id: v
        for v in draft.values
        if v.origin in ("applicant", "drafted") and v.field_id in on_form
    }
    kept.pop(box.id if box else None, None)
    draft.values = [v for v in plan.values if v.field_id not in kept] + list(kept.values())
    if box and draft.supporting_statement:
        draft.values.append(
            FieldValue(
                field_id=box.id,
                label=box.label,
                value=draft.supporting_statement,
                shown=draft.supporting_statement,
                origin="applicant" if draft.edited_by_applicant else "drafted",
            )
        )
    filled = {v.field_id for v in draft.values}
    from_form = [m for m in plan.missing if m.field_id not in filled]
    listed = {m.field_id for m in from_form}
    called = questions.names(form)
    from_form += [
        MissingInfo(field_id=f.id, question=called[f.id].question)
        for f in plan.to_draft
        if f.id not in filled | listed
    ]
    own = [m for m in draft.missing_info if m.field_id is None]
    draft.missing_info = [m for m in from_form + own if m.question not in draft.dismissed]

    known = f"{space.facts}\n{space.job.text}"
    limit = box.limit if box else None
    problems = validate.check_text("Supporting statement", draft.supporting_statement, limit, known)
    if not draft.supporting_statement:
        problems.append(Problem(kind="required", message="The supporting statement is empty"))
    for value in draft.values:
        item = space.field(value.field_id)
        if item and not item.options and value.origin in ("drafted", "applicant") and item != box:
            problems += validate.check_text(item.label, value.value, item.limit, known)
    for problem in problems:
        # The applicant may state a new number; the model may not.
        if problem.kind == "number" and draft.edited_by_applicant:
            problem.hard = False
    problems += validate.check_claims(
        [c for c in draft.claims if c.text not in draft.confirmed_claims], space.facts
    )
    written = "\n".join([draft.supporting_statement, *(v.shown for v in draft.values)])
    problems += validate.check_review(draft.review, written, draft.confirmed_claims)
    problems += validate.check_required(form, draft.values, draft.missing_info)
    draft.problems = problems + validate.check_coverage(
        draft.criteria_coverage, space.job.essential
    )


def set_statement(space: Workspace, text: str) -> None:
    text = validate.clean(text.replace("\r\n", "\n"))
    if text != space.draft.supporting_statement:
        space.draft.supporting_statement = text
        space.draft.edited_by_applicant = True


def set_value(space: Workspace, field_id: str, answer: str) -> None:
    """The applicant's own answer to a form question. ``answer`` is the option's label."""
    item = space.field(field_id)
    if item is None or item.is_declaration:
        raise NotAllowed("That question isn't on this form.")
    answer = validate.clean(answer.replace("\r\n", "\n"))
    value = questions.to_value(item, answer)
    if value is None:
        hint = " Use YYYY-MM or YYYY-MM-DD." if item.type == "date" else ""
        raise NotAllowed(f"That isn't a possible answer to: {item.label}.{hint}")
    current = next((v for v in space.draft.values if v.field_id == field_id), None)
    if current and current.value == value:
        return
    if current and current.origin == "past_application":  # corrected, so never reuse the old one
        _remember(space, item.id, answer)
    space.draft.values = [v for v in space.draft.values if v.field_id != field_id] + [
        FieldValue(
            field_id=field_id,
            label=item.label,
            value=value,
            shown=questions.shown(item, value),
            origin="applicant",
        )
    ]


def _remember(space: Workspace, field_id: str, answer: str) -> None:
    if memory := questions.names(space.form)[field_id].memory:
        saved_answers.save(space.layout.answers_json, memory, answer)


def answer_question(space: Workspace, question: str, answer: str) -> None:
    """Answer one open question and remember it, so it is never asked again."""
    missing = next((m for m in space.draft.missing_info if m.question == question), None)
    if missing is None:
        raise NotAllowed("That question has already been dealt with.")
    if not answer.strip():
        raise NotAllowed("Type an answer first.")
    item = space.field(missing.field_id)
    if item is None:
        saved_answers.save(space.layout.answers_json, question, validate.clean(answer))
        space.draft.missing_info.remove(missing)
        space.draft.dismissed.append(question)
        # New facts to check claims against.
        space.facts = drafter.gather(space.layout, space.conn, space.job).facts
        return
    set_value(space, item.id, answer)
    if not questions.is_ai_question(item):  # that one is answered afresh every time
        _remember(space, item.id, validate.clean(answer))


def dismiss_question(space: Workspace, question: str) -> None:
    missing = next((m for m in space.draft.missing_info if m.question == question), None)
    item = space.field(missing.field_id) if missing else None
    if item is not None and item.required:
        raise NotAllowed("The form requires an answer to this question.")
    if missing:
        space.draft.dismissed.append(question)


def confirm_claim(space: Workspace, text: str) -> None:
    review = space.draft.review
    known = [c.text for c in space.draft.claims] + [
        u.quote for u in (review.unsupported if review else [])
    ]
    if text in known and text not in space.draft.confirmed_claims:
        space.draft.confirmed_claims.append(text)


def blockers(space: Workspace) -> list[str]:
    """Why this draft can't be approved yet."""
    out = []
    if not space.draft.form_was_read:
        out.append("The application form for this job hasn't been read from Trac yet.")
    if n := len(space.draft.required_questions):
        out.append(f"{n} question{'s' if n > 1 else ''} still to answer.")
    out += [p.message for p in space.draft.problems if p.hard]
    return out


def approve(space: Workspace, seen: str) -> None:
    """``seen`` is the version the applicant had on screen: they approve that, nothing newer."""
    refresh(space)
    if found := blockers(space):
        raise NotAllowed("This can't be approved yet: " + " ".join(found))
    if seen != version(space.draft):
        raise NotAllowed("The draft has changed. Read it again before approving it.")
    space.draft.approved_at = db.now_iso()
    drafter.save_draft(space.layout, space.conn, space.draft)


def version(draft: ApplicationDraft) -> str:
    """Changes with anything the applicant would be approving."""
    import hashlib

    shown = "\n".join(f"{v.field_id}={v.value}" for v in sorted(draft.values, key=_by_field))
    return hashlib.sha256(f"{draft.supporting_statement}\n{shown}".encode()).hexdigest()[:16]


def _by_field(value: FieldValue) -> str:
    return value.field_id
