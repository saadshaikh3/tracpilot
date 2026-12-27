"""Send approved applications (§6 step 9), one at a time."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal
from zoneinfo import ZoneInfo

from playwright.sync_api import Error as BrowserError

from tracpilot import db, paths
from tracpilot.db import AppStatus, StatusSource
from tracpilot.drafting import drafter, edit
from tracpilot.trac import form_filler, session
from tracpilot.trac.form_filler import (
    AlreadySent,
    Approved,
    CannotSubmit,
    FormChanged,
    NotPressed,
)
from tracpilot.trac.form_reader import FormNotShown

if TYPE_CHECKING:
    from tracpilot.config import Settings
    from tracpilot.paths import DataLayout
    from tracpilot.trac.session import Navigator


@dataclass
class Outcome:
    result: Literal["sent", "filled", "needs_input", "failed", "not_sent", "waiting"]
    message: str


def approved_applications(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Approved ones, the soonest closing date first."""
    return conn.execute(
        "SELECT a.id, j.trac_ref, j.title, j.trust, j.closing_date FROM applications a"
        " JOIN jobs j ON j.id = a.job_id WHERE a.status = 'approved'"
        " ORDER BY COALESCE(j.closing_date, '9999'), a.id"
    ).fetchall()


def sent_today(conn: sqlite3.Connection) -> int:
    midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    return conn.execute(
        "SELECT COUNT(*) FROM applications WHERE submitted_at >= ?",
        (midnight.astimezone(UTC).isoformat(),),
    ).fetchone()[0]


def left_for_now(conn: sqlite3.Connection, settings: Settings) -> int:
    """How many more may be sent now, within the daily and per-run limits."""
    limits = settings.limits
    return max(
        0, min(limits.max_submissions_per_run, limits.max_submissions_per_day - sent_today(conn))
    )


def is_closed(closing: str | None) -> bool:
    if not closing:
        return False
    end = datetime.fromisoformat(closing if len(closing) > 10 else f"{closing}T23:59")
    return end.replace(tzinfo=ZoneInfo("Europe/London")) <= datetime.now().astimezone()


def check_ready(space: edit.Workspace, row: sqlite3.Row) -> str:
    """The draft on Trac to fill in. Raises CannotSubmit if this can't be sent."""
    if row["status"] != AppStatus.APPROVED or not space.draft.approved_at:
        raise CannotSubmit("This application isn't approved.")
    if is_closed(row["closing_date"]):
        raise CannotSubmit("This job has closed.")
    seen = edit.version(space.draft)
    edit.refresh(space)
    if found := edit.blockers(space):
        raise CannotSubmit("This needs another look first: " + " ".join(found))
    if edit.version(space.draft) != seen:
        raise CannotSubmit("Its answers have changed since you approved it. Approve it again.")
    if not space.form.application_id:
        raise CannotSubmit("No draft has been started on Trac for this job.")
    return space.form.application_id


def submit_one(
    nav: Navigator,
    layout: DataLayout,
    conn: sqlite3.Connection,
    vacancy_id: str,
    say: Callable[[str], None],
    *,
    send: bool,
    wait_seconds: float = 1800,
    section_wait: float = 20,
    steady: float = 1.5,
    find_seconds: float = 30,
) -> Outcome:
    """Fill in one approved application on Trac and, with ``send``, submit it."""
    row = conn.execute(
        "SELECT a.id, a.status, j.closing_date FROM applications a JOIN jobs j ON j.id = a.job_id"
        " WHERE j.trac_ref = ? ORDER BY a.id DESC",
        (vacancy_id,),
    ).fetchone()
    if row is None:
        return Outcome("not_sent", "That job isn't in the review queue.")
    app_id = row["id"]
    space = edit.open_draft(layout, conn, vacancy_id)
    shots = space.job.folder / "screenshots"
    try:
        application_id = check_ready(space, row)
    except CannotSubmit as exc:
        return Outcome("not_sent", str(exc))
    approved = Approved(
        values={v.field_id: v.value for v in space.draft.values},
        from_trac={v.field_id for v in space.draft.values if v.origin == "trac"},
        known={f.id: f.visible for f in space.form.fields},
        dismissed=set(space.draft.dismissed),
        shown={v.field_id: v.shown for v in space.draft.values},
        declarations={f.id for f in space.form.fields if f.is_declaration},
        job_ref=space.job.reference,
        wait_seconds=section_wait,
        steady_seconds=steady,
    )
    try:
        form_filler.fill_application(nav, application_id, vacancy_id, approved, shots, say)
        if not send:
            return Outcome("filled", "Filled in and saved on Trac. Not submitted.")
        status = form_filler.send(
            nav, application_id, shots, say, wait_seconds=wait_seconds, find_seconds=find_seconds
        )
    except AlreadySent as exc:
        _record_sent(space, app_id, application_id, exc.status, str(exc))
        return Outcome("sent", str(exc))
    except FormChanged as exc:
        _update_form(space, exc)
        return Outcome("needs_input", f"The form needs another look. {exc}")
    except NotPressed as exc:
        return Outcome("waiting", str(exc))
    except (CannotSubmit, FormNotShown, session.SiteChanged) as exc:
        folder = paths.site_changes_dir() / f"{datetime.now():%Y%m%d-%H%M%S}-submit"
        with suppress(BrowserError):  # the window may be closed
            session.save_evidence(nav.page, folder, "page")
        with conn:
            conn.execute(
                "UPDATE applications SET failure_reason = ? WHERE id = ?", (str(exc), app_id)
            )
        db.set_application_status(
            conn, app_id, AppStatus.FAILED, StatusSource.PIPELINE, note=str(exc)
        )
        return Outcome("failed", str(exc))
    _record_sent(space, app_id, application_id, status, "Submitted")
    return Outcome("sent", "Submitted.")


def _update_form(space: edit.Workspace, changed: FormChanged) -> None:
    """Take over the form as it is now, so the applicant sees it. Withdraws the approval."""
    live = {f.id: f for f in changed.fields}
    section = next((s for s in space.form.sections if s.title == changed.section), None)
    if section is None:
        space.form.sections.append(
            drafter.FormSection(title=changed.section, fields=list(live.values()))
        )
    else:
        section.fields = [live.pop(f.id, f) for f in section.fields] + list(live.values())
    paths.atomic_write_text(
        space.job.folder / "form_schema.json", space.form.model_dump_json(indent=2) + "\n"
    )
    space.save()


def _record_sent(
    space: edit.Workspace, app_id: int, application_id: str, status: AppStatus, note: str
) -> None:
    conn = space.conn
    # The number may already be on a row the status sync added for this application.
    with conn:
        conn.execute(
            "DELETE FROM status_history WHERE application_id IN (SELECT id FROM applications"
            " WHERE trac_application_ref = ? AND id != ?)",
            (application_id, app_id),
        )
        conn.execute(
            "DELETE FROM applications WHERE trac_application_ref = ? AND id != ?",
            (application_id, app_id),
        )
        conn.execute(
            "UPDATE applications SET trac_application_ref = ?, submitted_at = ?,"
            " failure_reason = NULL WHERE id = ?",
            (application_id, db.now_iso(), app_id),
        )
    db.set_application_status(conn, app_id, AppStatus.SUBMITTED, StatusSource.PIPELINE, note=note)
    if status is not AppStatus.SUBMITTED:
        db.set_application_status(conn, app_id, status, StatusSource.TRAC, note=note)
    paths.atomic_write_text(space.job.folder / "application.md", _as_sent(space))


def _as_sent(space: edit.Workspace) -> str:
    """The application as it was sent, to read later."""
    values = {v.field_id: v.shown for v in space.draft.values}
    lines = [f"# {space.draft.job_title}", "", space.draft.employer or ""]
    for section in space.form.sections:
        answers = [(f.label, values[f.id]) for f in section.fields if values.get(f.id)]
        if answers:
            lines += ["", f"## {section.title}"]
            for label, answer in answers:
                lines += ["", f"**{label}**", "", answer]
    return "\n".join(lines) + "\n"
