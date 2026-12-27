"""Open a job's application on Trac and record its form, so it can be drafted (§6 step 6)."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Literal

from tracpilot import db, paths
from tracpilot.drafting import drafter, questions
from tracpilot.profile import answers
from tracpilot.profile.models import load_profile
from tracpilot.trac import form_filler, form_reader, start_application
from tracpilot.trac.form_reader import FormSchema, FormSection

if TYPE_CHECKING:
    import sqlite3

    from tracpilot.config import Settings
    from tracpilot.paths import DataLayout
    from tracpilot.trac.session import Navigator

PRIVACY_NEEDED = (
    "Trac needs you to accept the employers' privacy notices first: run"
    " `tracpilot setup --only privacy`."
)


def read_job_form(
    nav: Navigator,
    layout: DataLayout,
    conn: sqlite3.Connection,
    settings: Settings,
    vacancy_id: str,
    say: Callable[[str], None] = lambda _m: None,
    *,
    section_wait: float = 20,
    steady: float = 1.5,
) -> Literal["read", "questions"]:
    """Start the application if needed and save its form. "questions" means Trac first asks
    something only the applicant can answer; those are saved for the review page."""
    job = drafter.load_job(layout, vacancy_id)
    profile = load_profile(layout.profile_json)
    if profile is None:
        raise drafter.CannotDraft("There is no profile yet. Run `tracpilot setup --only profile`.")
    draft = drafter.load_draft(job.folder)
    own = {v.field_id: v.value for v in draft.values if v.origin == "applicant"} if draft else {}
    start_file = job.folder / drafter.START_FORM
    try:
        application_id = start_application.start(
            nav,
            vacancy_id,
            profile=profile,
            given=answers.load(layout.answers_json),
            own=own,
            submitted_ids={r["application_id"] for r in db.recent_imports(conn)},
            privacy_accepted=settings.trac_privacy_accepted,
            say=say,
        )
    except start_application.QuestionsFirst as exc:
        if exc.questions:
            section = FormSection(title=questions.START_SECTION, fields=exc.questions)
            text = FormSchema(sections=[section]).model_dump_json(indent=2)
            paths.atomic_write_text(start_file, text + "\n")
            return "questions"
        raise start_application.CannotStart(PRIVACY_NEEDED) from None
    form_filler.check_right_application(
        nav.page.content(), application_id, vacancy_id, job.reference
    )
    schema, failed = form_reader.walk_application(
        nav,
        application_id,
        lambda _name, title, count: say(f"{title}: {count} questions"),
        wait_seconds=section_wait,
        steady_seconds=steady,
    )
    if failed:  # a form with gaps would hide questions from the applicant
        raise start_application.CannotStart(f"These sections didn't open: {', '.join(failed)}")
    paths.atomic_write_text(
        job.folder / "form_schema.json", schema.model_dump_json(indent=2) + "\n"
    )
    start_file.unlink(missing_ok=True)
    return "read"
