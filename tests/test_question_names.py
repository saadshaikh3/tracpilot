"""An answer about one job, course or question is never used for another."""

from __future__ import annotations

from tracpilot.drafting import questions
from tracpilot.profile.answers import key
from tracpilot.trac.form_reader import FieldOption, FormField, FormSchema, FormSection

KINDS = [FieldOption(value="1", label="Permanent"), FieldOption(value="2", label="Fixed Term")]


def text(id_: str, label: str, value: str | None = None, **more) -> FormField:
    return FormField(id=id_, label=label, type="text", locator="x", value=value, **more)


def job(row: int, employer: str | None, start: str | None = None) -> list[FormField]:
    at = f"E.otheremp.grrow_{row}.employment-"
    return [
        text(at + "empname", "Employer name", employer),
        text(at + "reportingto", "Reporting to (job title)", "Consultant"),
        text(at + "startdate", "Start date", start),
        FormField(
            id=at + "contracttype", label="Contract type", type="select", locator="x",
            required=True, options=KINDS,
        ),
    ]  # fmt: skip


def form(*fields: FormField) -> FormSchema:
    return FormSchema(sections=[FormSection(title="Jobs", fields=list(fields))])


def remembered(schema: FormSchema, field_id: str, answer: str) -> dict[str, str]:
    return {key(questions.names(schema)[field_id].memory): answer}


def test_each_job_has_its_own_question_and_answer() -> None:
    first = form(*job(0, "Wye", "2024-01"), *job(1, "Bath", "2022-01"))
    named = questions.names(first)
    kind = "E.otheremp.grrow_{}.employment-contracttype"
    assert named[kind.format(0)].question == "Contract type (Wye, 2024-01)"
    given = remembered(first, kind.format(0), "Permanent")
    # In a later application the same job is further down.
    later = form(*job(0, "Leeds", "2026-01"), *job(1, "Wye", "2024-01"), *job(2, "Bath", "2022-01"))
    plan = questions.plan(later, given)
    assert [v.field_id for v in plan.values if v.origin == "saved_answer"] == [kind.format(1)]
    assert [f.id for f in plan.to_draft] == [kind.format(0), kind.format(2)]
    # What was saved before answers carried their job is no longer used.
    assert not [v for v in questions.plan(first, {"contract type": "Permanent"}).values
                if v.origin == "saved_answer"]  # fmt: skip


def test_jobs_that_cant_be_told_apart_are_never_reused() -> None:
    kind = "E.otheremp.grrow_{}.employment-contracttype"
    empty = questions.names(form(*job(0, None), *job(1, None)))
    assert empty[kind.format(0)].question == "Contract type (entry 1)"
    same = questions.names(form(*job(0, "Wye", "2024-01"), *job(1, "Wye", "2024-01")))
    for named in (empty, same):
        assert named[kind.format(0)].question != named[kind.format(1)].question
        assert named[kind.format(0)].memory is None and named[kind.format(1)].memory is None


def test_a_follow_up_belongs_to_its_question() -> None:
    def ask(main: str) -> FormSchema:
        return form(text("a", main), text("b", "If yes, please give details", required=True))

    given = remembered(ask("Do you need any adjustments?"), "b", "A quiet room")
    plan = questions.plan(ask("Do you need any adjustments?"), given)
    assert [v.value for v in plan.values] == ["A quiet room"]
    assert questions.plan(ask("Have you been dismissed?"), given).values == []
    # Ordinary questions are remembered by their own words, wherever they are.
    assert questions.names(ask("Can you drive?"))["a"].memory == "Can you drive?"
