"""Draft one application: gather the material, ask the model, check the answer (§7)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from tracpilot import db, paths
from tracpilot.drafting import past_answers, prompts, questions, retrieval, validate
from tracpilot.drafting.backends.base import generate_validated
from tracpilot.drafting.models import (
    ApplicationDraft,
    DraftOutput,
    FieldValue,
    MissingInfo,
    Problem,
)
from tracpilot.profile import answers as saved_answers
from tracpilot.profile.cv_import import read_document_text
from tracpilot.profile.models import load_profile
from tracpilot.trac.form_reader import FormField, FormSchema, FormSection

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable

    from tracpilot.config import Settings
    from tracpilot.drafting.backends.base import DraftingBackend, Generation
    from tracpilot.paths import DataLayout

START_FORM = "start_form.json"  # questions Trac asks before the form opens, unanswered
MAX_JOB_CHARS = 60_000
MAX_DOCUMENT_CHARS = 20_000
# Used until the job's own form has been read: nearly every form has this box.
STATEMENT_ONLY = FormSchema(
    sections=[
        FormSection(
            title="Supporting information",
            fields=[
                FormField(
                    id="supporting-information",
                    label="Supporting information",
                    type="textarea",
                    required=True,
                    locator="",
                )
            ],
        )
    ]
)


EDITABLE = {"new", "drafted", "needs_input", "approved", "failed", "skipped", "draft_rejected"}


class CannotDraft(RuntimeError):
    """Something needed for drafting isn't there yet."""


@dataclass
class Job:
    vacancy_id: str
    title: str
    employer: str | None
    folder: Path
    text: str
    person_spec: str
    essential: int
    reference: str | None = None  # the employer's own, as Trac shows it


def job_folder(layout: DataLayout, vacancy_id: str) -> Path:
    folder = next(
        (p for p in layout.applications.glob(f"*_{vacancy_id}") if (p / "job.json").exists()), None
    )
    if folder is None:
        raise CannotDraft(f"The advert for vacancy {vacancy_id} hasn't been read yet.")
    return folder


def load_job(layout: DataLayout, vacancy_id: str) -> Job:
    folder = job_folder(layout, vacancy_id)
    data = json.loads((folder / "job.json").read_text(encoding="utf-8"))
    parts = [(folder / "advert.md").read_text(encoding="utf-8")]
    for path in sorted((folder / "attachments").glob("*")):
        text = read_document_text(path)
        if text:
            parts.append(f"[{path.name}]\n{text}")
    criteria = data.get("criteria") or []
    return Job(
        vacancy_id=vacancy_id,
        title=data["title"],
        employer=data.get("employer"),
        folder=folder,
        text="\n\n".join(parts)[:MAX_JOB_CHARS],
        person_spec="\n".join(c["text"] for c in criteria),
        essential=sum(bool(c["essential"]) for c in criteria),
        reference=(data.get("details") or {}).get("Job ref"),
    )


def _documents(layout: DataLayout) -> list[tuple[str, str]]:
    found = []
    for path in sorted(layout.context.glob("*")):
        text = read_document_text(path) if path.is_file() else None
        if text:
            found.append((path.name, text[:MAX_DOCUMENT_CHARS]))
    return found


def _answers_text(layout: DataLayout) -> str:
    """What the applicant has told TracPilot before, without the personal questions."""
    if not layout.answers_json.exists():
        return ""
    items = json.loads(paths.read_text(layout.answers_json))
    return "\n\n".join(
        f"Question: {i['question']}\nAnswer: {i['answer']}"
        for i in items
        if not questions.APPLICANT_ONLY.search(i["question"])
    )


@dataclass
class Material:
    """Everything a draft may take facts from."""

    profile: str
    documents: list[tuple[str, str]]
    examples: list[retrieval.Example]

    @property
    def facts(self) -> str:
        parts = [self.profile, *(t for _, t in self.documents)]
        return "\n".join([*parts, *(e.statement for e in self.examples)])


def gather(layout: DataLayout, conn: sqlite3.Connection, job: Job) -> Material:
    profile = load_profile(layout.profile_json)
    if profile is None:
        raise CannotDraft("There is no profile yet. Run `tracpilot setup --only profile`.")
    documents = _documents(layout)
    if told := _answers_text(layout):
        documents.insert(0, ("the applicant's answers", told))
    return Material(
        profile=prompts.profile_lines(profile),
        documents=documents,
        examples=retrieval.choose_examples(layout, conn, job.title, job.person_spec),
    )


def load_form(job: Job) -> tuple[FormSchema, bool]:
    """The job's form, and whether it has really been read from Trac."""
    path = job.folder / "form_schema.json"
    if path.exists():
        return FormSchema.model_validate_json(path.read_text(encoding="utf-8")), True
    form = STATEMENT_ONLY.model_copy(deep=True)
    start = job.folder / START_FORM
    if start.exists():
        asked = FormSchema.model_validate_json(start.read_text(encoding="utf-8"))
        form.sections += asked.sections
    return form, False


def load_draft(folder: Path) -> ApplicationDraft | None:
    path = folder / "draft.json"
    if not path.exists():
        return None
    return ApplicationDraft.model_validate_json(paths.read_text(path))


def _assemble(
    form: FormSchema, plan: questions.Plan, output: DraftOutput, facts: str, known: str, job: Job
) -> tuple[ApplicationDraft, list[Problem]]:
    """Put the model's answer into the form and check it. Also returns what a rewrite can fix."""
    statement = validate.clean(output.supporting_statement)
    box = questions.statement_field(form)
    values = list(plan.values)
    fixable: list[Problem] = []
    asked = {item.id: item for item in plan.to_draft}
    for answer in output.answers:
        item = asked.get(answer.field_id)
        text = validate.clean(answer.value)
        if item is None or not text or any(v.field_id == item.id for v in values):
            continue
        if wrong := validate.check_option(item, text):
            fixable.append(wrong)
            continue
        value = questions.to_value(item, text)
        values.append(
            FieldValue(
                field_id=item.id,
                label=item.label,
                value=value,
                shown=questions.shown(item, value),
                origin="drafted",
            )
        )
        if not item.options:
            fixable += validate.check_text(item.label, text, item.limit, known)
    if box is not None and statement:
        values.append(
            FieldValue(
                field_id=box.id, label=box.label, value=statement, shown=statement, origin="drafted"
            )
        )
    limit = box.limit if box else None
    fixable += validate.check_text("Supporting statement", statement, limit, known)
    fixable += validate.check_claims(output.claims, facts)
    answered = {v.field_id for v in values}
    asked_for = {m.field_id for m in plan.missing}
    called = questions.names(form)
    missing = plan.missing + [
        m.model_copy(update={"question": called[m.field_id].question}) if m.field_id else m
        for m in output.missing_info
        if m.field_id is None or (m.field_id in asked and m.field_id not in answered | asked_for)
    ]
    fixable += validate.check_required(form, values, missing)
    draft = ApplicationDraft(
        vacancy_id=job.vacancy_id,
        job_title=job.title,
        employer=job.employer,
        values=values,
        supporting_statement=statement,
        criteria_coverage=output.criteria_coverage,
        missing_info=missing,
        claims=output.claims,
        problems=fixable + validate.check_coverage(output.criteria_coverage, job.essential),
    )
    return draft, fixable


def _asked_elsewhere(layout: DataLayout, vacancy_id: str) -> list[str]:
    """Optional questions other applications have raised, answered or not."""
    asked: dict[str, None] = {}
    for path in sorted(layout.applications.glob("*/draft.json")):
        other = load_draft(path.parent)
        if other and other.vacancy_id != vacancy_id:
            asked.update(dict.fromkeys(other.dismissed))
            asked.update(dict.fromkeys(m.question for m in other.optional_questions))
    return list(asked)


def _optional_questions(
    draft: ApplicationDraft, before: ApplicationDraft | None, asked: list[str]
) -> list[MissingInfo]:
    """One short round per application, whatever the model returns: a later version keeps what
    is still open and adds nothing."""
    if before:
        return [m for m in before.optional_questions if m.question not in before.dismissed]
    known = {saved_answers.key(q) for q in asked}
    new = [m for m in draft.optional_questions if saved_answers.key(m.question) not in known]
    return new[: prompts.MAX_OPTIONAL_QUESTIONS]


def draft_application(
    backend: DraftingBackend,
    layout: DataLayout,
    conn: sqlite3.Connection,
    settings: Settings,
    vacancy_id: str,
    *,
    note: str = "",
    wishes: list[str] | None = None,
    earlier: str = "",
    on_usage: Callable[[Generation], None] | None = None,
) -> ApplicationDraft:
    job = load_job(layout, vacancy_id)
    material = gather(layout, conn, job)
    form, was_read = load_form(job)
    before = load_draft(job.folder)
    plan = questions.plan(
        form, saved_answers.load(layout.answers_json), past_answers.find(layout, form)
    )
    if before:  # the applicant's own answers stay, whatever is rewritten
        on_form = {f.id for f in form.fields}
        own = {
            v.field_id: v
            for v in before.values
            if v.origin == "applicant" and v.field_id in on_form
        }
        plan.values = [v for v in plan.values if v.field_id not in own] + list(own.values())
        plan.missing = [m for m in plan.missing if m.field_id not in own]
        plan.to_draft = [f for f in plan.to_draft if f.id not in own]
    dismissed = before.dismissed if before else []
    plan.missing = [m for m in plan.missing if m.question not in dismissed]
    asked = list(dict.fromkeys([*dismissed, *_asked_elsewhere(layout, vacancy_id)]))
    box = questions.statement_field(form)
    called = questions.names(form)
    prompt = prompts.user_prompt(
        profile=material.profile,
        documents=material.documents,
        examples=material.examples,
        job=job.text,
        questions=[f.model_copy(update={"label": called[f.id].question}) for f in plan.to_draft],
        limit=box.limit if box else None,
        writing=settings.writing,
        playbook=layout.playbook.read_text(encoding="utf-8") if layout.playbook.exists() else "",
        note=note,
        not_again=asked,
        may_ask=before is None,
        wishes=wishes,
        earlier=earlier,
    )
    facts = f"{material.facts}\n{note}"
    known = f"{facts}\n{job.text}"
    spent = {"in": 0, "out": 0}

    def used(gen: Generation) -> None:
        spent["in"] += gen.input_tokens + gen.cache_read_tokens + gen.cache_write_tokens
        spent["out"] += gen.output_tokens
        if on_usage:
            on_usage(gen)

    def ask(text: str) -> tuple[DraftOutput, Generation]:
        return generate_validated(
            backend,
            prompts.SYSTEM_PROMPT,
            text,
            DraftOutput,
            model=settings.models.drafter,
            on_usage=used,
        )

    output, gen = ask(prompt)
    draft, fixable = _assemble(form, plan, output, facts, known, job)
    if fixable:
        again = prompts.revision_prompt(
            prompt, output.model_dump_json(), [p.message for p in fixable]
        )
        second, gen = ask(again)
        revised, left = _assemble(form, plan, second, facts, known, job)
        if len(left) <= len(fixable):
            draft = revised
    draft.missing_info = draft.required_questions + _optional_questions(draft, before, asked)
    draft.form_was_read = was_read
    draft.dismissed = dismissed
    draft.examples_used = [e.folder for e in material.examples]
    draft.model = gen.model
    draft.input_tokens, draft.output_tokens = spent["in"], spent["out"]
    draft.created_at = db.now_iso()
    draft.written_statement = draft.supporting_statement
    draft.playbook_version = db.playbook_version(conn)
    return draft


def to_markdown(draft: ApplicationDraft) -> str:
    """The draft as the applicant reads it."""
    lines = [f"# {draft.job_title}", "", draft.employer or "", ""]
    if draft.missing_info:
        lines += ["## Questions for you", ""]
        lines += [f"- {m.question}" for m in draft.missing_info] + [""]
    if draft.problems:
        lines += ["## Check before approving", ""]
        lines += [f"- {p.message}" for p in draft.problems] + [""]
    words = validate.count(draft.supporting_statement, "words")
    lines += [f"## Supporting statement ({words} words)", "", draft.supporting_statement, ""]
    others = [v for v in draft.values if v.origin != "trac" and v.shown not in lines]
    if others:
        lines += ["## Other answers", ""]
        lines += [f"- {v.label}: {v.shown}" for v in others] + [""]
    lines += ["## Person specification", ""]
    lines += [
        f"- {c.status} ({'essential' if c.essential else 'desirable'}): {c.criterion}"
        for c in draft.criteria_coverage
    ]
    return "\n".join(lines) + "\n"


def save_draft(layout: DataLayout, conn: sqlite3.Connection, draft: ApplicationDraft) -> Path:
    """Write the draft into the job's folder and put it in the review queue."""
    folder = load_job(layout, draft.vacancy_id).folder
    paths.atomic_write_text(folder / "draft.json", draft.model_dump_json(indent=2) + "\n")
    paths.atomic_write_text(folder / "draft.md", to_markdown(draft))
    job_id, _ = db.upsert_job(conn, draft.vacancy_id, title=draft.job_title)
    row = conn.execute(
        "SELECT id, status FROM applications WHERE job_id = ? ORDER BY id DESC", (job_id,)
    ).fetchone()
    if draft.approved_at:
        status = db.AppStatus.APPROVED
    else:
        status = db.AppStatus.NEEDS_INPUT if draft.needs_input else db.AppStatus.DRAFTED
    if row is None:
        app_id = db.create_application(conn, job_id, status)
    elif row["status"] in EDITABLE:
        app_id = row["id"]
        db.set_application_status(conn, app_id, status, db.StatusSource.PIPELINE)
    else:
        raise CannotDraft(f"This application is already {row['status']}; it wasn't changed.")
    with conn:
        conn.execute(
            "UPDATE applications SET archive_dir = ?, statement_words = ?,"
            " edited_by_applicant = ?, approved_at = ?, reviewer_score = ?, playbook_version = ?"
            " WHERE id = ?",
            (
                folder.relative_to(layout.root).as_posix(),
                draft.statement_words,
                int(draft.edited_by_applicant),
                draft.approved_at,
                draft.review.overall if draft.review else None,
                draft.playbook_version,
                app_id,
            ),
        )
    return folder
