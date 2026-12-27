"""The daily pipeline (§6).

Work that needs no sign-in comes first, so a missed passcode never stops new jobs being found,
and Trac is opened only when there is something to do there. One job that goes wrong doesn't
stop the others. Everything ends up in the run's status, its log and the notification.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import AbstractContextManager, suppress
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from playwright.sync_api import Error as BrowserError

from tracpilot import applying, db, lock, paths, submission
from tracpilot.db import AppStatus, JobStatus, RunStatus, StatusSource
from tracpilot.drafting import drafter, edit, questions
from tracpilot.drafting.backends.base import BackendError, FailureKind
from tracpilot.insights import analyst, critic
from tracpilot.profile import builder, sources
from tracpilot.profile.models import load_profile
from tracpilot.reconcile import sync
from tracpilot.storage import records
from tracpilot.trac import job_page, past_applications, search, start_application
from tracpilot.trac.form_filler import AlreadySent, CannotSubmit
from tracpilot.trac.form_reader import FormNotShown
from tracpilot.trac.selectors import ADVERT_URL_TEMPLATE
from tracpilot.trac.session import (
    BlockDetected,
    CredentialsMissing,
    LoginFailed,
    SiteChanged,
    save_evidence,
)

if TYPE_CHECKING:
    from tracpilot.config import Settings
    from tracpilot.drafting.backends.base import DraftingBackend, Generation
    from tracpilot.trac.session import Navigator

KEEP_LOGS = 60
# With these, the next request would fail too.
STOP_DRAFTING = {
    FailureKind.USAGE_LIMIT,
    FailureKind.RATE_LIMIT,
    FailureKind.AUTH,
    FailureKind.NOT_INSTALLED,
    FailureKind.NETWORK,
}
_JOB_PROBLEMS = (
    start_application.CannotStart,
    CannotSubmit,
    FormNotShown,
    drafter.CannotDraft,
    job_page.NotAnAdvert,
)


class TracUnavailable(RuntimeError):
    """Couldn't get a signed-in Trac session. The cause says whether Trac asked for something
    only the applicant can do."""

    @property
    def blocked(self) -> bool:
        return isinstance(self.__cause__, BlockDetected)


@dataclass
class Report:
    status: RunStatus = RunStatus.RUNNING
    found: int = 0
    drafted: int = 0
    needs_input: int = 0
    sent: int = 0
    failed: int = 0
    news: list[str] = field(default_factory=list)  # good news and other changes
    problems: list[str] = field(default_factory=list)
    blocked: str = ""
    broken: bool = False  # a whole part of the run couldn't be done
    waiting: int = 0  # drafts waiting for the applicant, from this and earlier runs

    @property
    def summary(self) -> str:
        parts = [
            f"{self.found} new job{'' if self.found == 1 else 's'}",
            f"{self.drafted} drafted",
            f"{self.sent} sent",
        ]
        if self.failed:
            parts.append(f"{self.failed} failed")
        text = ", ".join(parts) + "."
        if self.waiting:
            text += f" {self.waiting} waiting for you in `tracpilot review`."
        if self.blocked:
            text += f" {self.blocked}"
        elif self.problems:
            more = f" (and {len(self.problems) - 1} more)" if len(self.problems) > 1 else ""
            text += f" {self.problems[0]}{more}"
        return text

    @property
    def full(self) -> str:
        lines = [self.summary]
        for title, items in (("News", self.news), ("Needs attention", self.problems)):
            if items:
                lines += ["", f"{title}:", *(f"- {i}" for i in items)]
        return "\n".join(lines) + "\n"


Session = Callable[[], AbstractContextManager["Navigator"]]


def _midnight() -> str:
    start = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(UTC).isoformat()


def refresh_profile(
    backend: DraftingBackend,
    layout: paths.DataLayout,
    conn: sqlite3.Connection,
    settings: Settings,
    imported: list[str],
) -> builder.RefreshResult | None:
    """Update the profile from applications just downloaded (§8.7). None if they are too old
    to matter or there is no profile yet."""
    current = load_profile(layout.profile_json)
    recent = sources.application_sources(layout, conn, settings.profile_sources.recent_applications)
    new = [s for s in recent if s.ref in imported]
    if current is None or not new:
        return None
    return builder.refresh_from_sources(
        backend,
        layout,
        current,
        new,
        on_usage=lambda g: db.record_usage(conn, g, "profile_refresh"),
    )


@dataclass
class Pipeline:
    layout: paths.DataLayout
    settings: Settings
    conn: sqlite3.Connection
    public: Session  # a browser for the job board
    trac: Session  # a browser signed in to Trac; raises TracUnavailable
    backend: DraftingBackend
    say: Callable[[str], None]
    dry_run: bool = False
    limit: int | None = None
    only: str | None = None  # just this vacancy
    section_wait: float = 20
    steady: float = 1.5
    report: Report = field(default_factory=Report)
    imported: list[str] = field(default_factory=list)
    to_draft: list[str] = field(default_factory=list)

    # ------------------------------------------------------------------ helpers

    def problem(self, text: str) -> None:
        self.say(text)
        self.report.problems.append(text)

    def _name(self, vacancy_id: str) -> str:
        row = self.conn.execute(
            "SELECT title, trust FROM jobs WHERE trac_ref = ?", (vacancy_id,)
        ).fetchone()
        return f"{row['title']}, {row['trust']}" if row else f"Job {vacancy_id}"

    def _job_status(self, vacancy_id: str, status: JobStatus) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE jobs SET status = ? WHERE trac_ref = ? AND status = 'new'",
                (status.value, vacancy_id),
            )

    def _set_aside(self, vacancy_id: str, closed: start_application.Closed) -> None:
        """Its draft no longer waits for the applicant."""
        if closed.when:
            with self.conn:
                self.conn.execute(
                    "UPDATE jobs SET closing_date = ? WHERE trac_ref = ?",
                    (closed.when.isoformat(timespec="minutes"), vacancy_id),
                )
        for row in self.conn.execute(
            "SELECT a.id FROM applications a JOIN jobs j ON j.id = a.job_id"
            " WHERE j.trac_ref = ? AND a.status IN ('drafted', 'needs_input')",
            (vacancy_id,),
        ).fetchall():
            db.set_application_status(
                self.conn, row["id"], AppStatus.SKIPPED, StatusSource.PIPELINE, note=str(closed)
            )

    def _folder(self, vacancy_id: str):
        try:
            return drafter.job_folder(self.layout, vacancy_id)
        except drafter.CannotDraft:
            return None

    def _too_late(self, row: sqlite3.Row) -> bool:
        """Closed, or closing within the hours the filter asks for."""
        if not row["closing_date"]:
            return False
        names = (row["filter_set"] or "").split(", ")
        hours = [f.min_hours_before_closing for f in self.settings.filters if f.name in names]
        text = row["closing_date"]
        end = datetime.fromisoformat(text if len(text) > 10 else f"{text}T23:59")
        end = end.replace(tzinfo=ZoneInfo("Europe/London"))
        margin = 0 if self.only else min(hours, default=24)
        return end - timedelta(hours=margin) <= datetime.now().astimezone()

    def drafts_left(self) -> int:
        limits = self.settings.limits
        today = self.conn.execute(
            "SELECT COUNT(*) FROM applications WHERE job_id IS NOT NULL AND created_at >= ?",
            (_midnight(),),
        ).fetchone()[0]
        caps = [limits.max_drafts_per_run, limits.max_drafts_per_day - today]
        return max(0, min(caps + ([self.limit] if self.limit is not None else [])))

    def _new_jobs(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM jobs WHERE status = 'new' AND ? IN ('', trac_ref)"
            " ORDER BY COALESCE(closing_date, '9999'), id",
            (self.only or "",),
        ).fetchall()

    # ------------------------------------------------------------------ job board, no sign-in

    def find_jobs(self) -> None:
        if not self.settings.filters and not self.only:
            self.problem("No job searches are saved, so there was nothing to look for.")
        unread = [r for r in self._new_jobs() if not self._folder(r["trac_ref"])]
        if not (unread if self.only else unread or self.settings.filters):
            return
        try:
            with self.public() as nav:
                if not self.only:
                    self._search(nav)
                self._read_adverts(nav)
        except BlockDetected as exc:
            self.report.blocked = f"The job board stopped the search. {exc}"
        except (BrowserError, SiteChanged) as exc:
            self.report.broken = True
            self.problem(f"The job search stopped: {str(exc).splitlines()[0]}")

    def _search(self, nav: Navigator) -> None:
        for fs in self.settings.filters:
            try:
                outcome = search.run_filter_set(
                    nav,
                    fs,
                    max_pages=self.settings.limits.max_search_pages,
                    progress=lambda m, n=fs.name: self.say(f"{n}: {m}"),
                )
            except ValueError as exc:  # a choice the job board doesn't have
                self.problem(f"Search '{fs.name}': {exc}")
                continue
            for job in outcome.jobs:
                _, created = db.upsert_job(self.conn, job.vacancy_id, **job.db_fields())
                self.report.found += created
        self.say(f"{self.report.found} new jobs found")

    def _read_adverts(self, nav: Navigator) -> None:
        """Read adverts until there are enough jobs to draft. The rest wait for later runs."""
        ready = 0
        for row in self._new_jobs():
            ref = row["trac_ref"]
            if ready >= self.drafts_left():
                return
            if not self._folder(ref):
                if not row["advert_url"]:
                    continue
                self.say(f"Reading {self._name(ref)}")
                try:
                    _, _, missed = job_page.fetch_job(
                        nav, self.layout, self.conn, row["advert_url"]
                    )
                except job_page.NotAnAdvert:
                    self.say("  no longer advertised")
                    self._job_status(ref, JobStatus.CLOSED)
                    continue
                if missed:
                    self.problem(f"{self._name(ref)}: couldn't download {', '.join(missed)}")
            row = self.conn.execute("SELECT * FROM jobs WHERE trac_ref = ?", (ref,)).fetchone()
            if self._too_late(row):
                self.say("  closes too soon")
                self._job_status(ref, JobStatus.CLOSED)
                continue
            ready += 1

    # ------------------------------------------------------------------ Trac

    def _forms_to_open(self) -> list[str]:
        """New jobs, and drafts whose form couldn't be read before."""
        new = []
        for row in self._new_jobs():
            folder = self._folder(row["trac_ref"])
            if not folder or self._too_late(row):
                continue
            if len(new) + len(self.to_draft) >= self.drafts_left():
                break
            if (folder / "form_schema.json").exists():
                self.to_draft.append(row["trac_ref"])  # read earlier, but not drafted
            else:
                new.append(row["trac_ref"])
        waiting = []
        for row in self.conn.execute(
            "SELECT j.* FROM applications a JOIN jobs j ON j.id = a.job_id"
            " WHERE a.status IN ('drafted', 'needs_input') AND ? IN ('', j.trac_ref)"
            " ORDER BY COALESCE(j.closing_date, '9999')",
            (self.only or "",),
        ).fetchall():
            folder = self._folder(row["trac_ref"])
            if (
                folder
                and not (folder / "form_schema.json").exists()
                and not submission.is_closed(row["closing_date"])
                and not self._start_questions_open(row["trac_ref"])
            ):
                waiting.append(row["trac_ref"])
        return waiting + new

    def _start_questions_open(self, vacancy_id: str) -> bool:
        space = edit.open_draft(self.layout, self.conn, vacancy_id)
        edit.refresh(space)
        items = [space.field(m.field_id) for m in space.draft.missing_info]
        return any(item and questions.is_start_question(item) for item in items)

    def _sync_due(self) -> bool:
        """Once a day, while an application is waiting for an answer."""
        if self.only or db.get_meta(self.conn, "status_sync") == date.today().isoformat():
            return False
        open_ = (AppStatus.SUBMITTED, AppStatus.UNDER_REVIEW, AppStatus.SHORTLISTED)
        open_ += (AppStatus.INTERVIEW, AppStatus.EXTERNAL_APPLIED)
        marks = ", ".join("?" * len(open_))
        return bool(
            self.conn.execute(
                f"SELECT COUNT(*) FROM applications WHERE status IN ({marks})", open_
            ).fetchone()[0]
        )

    def _approved(self) -> list[sqlite3.Row]:
        if self.dry_run:
            return []
        rows = submission.approved_applications(self.conn)
        return [r for r in rows if self.only in (None, r["trac_ref"])]

    def use_trac(self) -> None:
        forms, approved, due = self._forms_to_open(), self._approved(), self._sync_due()
        if self.only and not self._folder(self.only):
            forms = [self.only]
        if not (forms or approved or due):
            self.say("Nothing to do on Trac, so no sign-in is needed")
            return
        self._with_trac(lambda nav: self._on_trac(nav, forms, due))

    def _with_trac(self, work: Callable[[Navigator], None]) -> None:
        try:
            with self.trac() as nav:
                work(nav)
        except TracUnavailable as exc:
            if exc.blocked:
                self.report.blocked = str(exc)
            else:
                self.report.broken = True
                self.problem(f"Trac couldn't be used: {exc}")
        except BlockDetected as exc:
            self.report.blocked = str(exc)
        except (SiteChanged, LoginFailed, CredentialsMissing) as exc:
            self.report.broken = True
            self.problem(str(exc))

    def _on_trac(self, nav: Navigator, forms: list[str], due: bool) -> None:
        self._submit(nav)  # first: these have waited longest
        if due:
            self._sync(nav)
        self._open_forms(nav, forms)

    def _submit(self, nav: Navigator) -> None:
        for row in self._approved():
            limits = self.settings.limits
            left = limits.max_submissions_per_day - submission.sent_today(self.conn)
            if min(left, limits.max_submissions_per_run - self.report.sent) <= 0:
                self.say("The limit for sending applications has been reached")
                return
            name = f"{row['title']}, {row['trust']}"
            self.say(f"Sending {name}")
            outcome = submission.submit_one(
                nav,
                self.layout,
                self.conn,
                row["trac_ref"],
                lambda m: self.say(f"  {m}"),
                send=True,
                wait_seconds=self.settings.trac_browser.security_check_wait_minutes * 60,
                section_wait=self.section_wait,
                steady=self.steady,
            )
            if outcome.result == "sent":
                self.report.sent += 1
                self.report.news.append(f"Sent: {name}")
                continue
            self.report.failed += outcome.result == "failed"
            self.problem(f"{name}: {outcome.message}")
            if outcome.result == "waiting":
                return  # nobody is at the computer, so don't wait again for the next one

    def _sync(self, nav: Navigator) -> None:
        self.say("Checking your applications on Trac")
        rows = past_applications.list_applications(nav)
        if not rows:
            self.problem("Trac showed no applications, so statuses weren't updated.")
            return
        result = sync.sync_rows(self.conn, rows)
        self.report.news += result.changed
        for wording in result.unknown:
            self.problem(f"Trac shows a status TracPilot doesn't know: '{wording}'.")
        if self.settings.profile_sources.past_applications:
            try:
                got = past_applications.import_submitted_applications(
                    nav, self.layout, self.conn, progress=self.say
                )
                self.imported = [i.application_id for i in got]
            except past_applications.DownloadFailed as exc:
                self.problem(f"Past applications couldn't be downloaded: {exc}")
        db.set_meta(self.conn, "status_sync", date.today().isoformat())

    def _open_forms(self, nav: Navigator, forms: list[str]) -> None:
        for ref in forms:
            try:
                if not self._folder(ref):
                    url = ADVERT_URL_TEMPLATE.format(vacancy_id=ref)
                    job_page.fetch_job(nav, self.layout, self.conn, url)
                self.say(f"Opening the form for {self._name(ref)}")
                result = applying.read_job_form(
                    nav,
                    self.layout,
                    self.conn,
                    self.settings,
                    ref,
                    lambda m: self.say(f"  {m}"),
                    section_wait=self.section_wait,
                    steady=self.steady,
                )
            except AlreadySent as exc:
                self.problem(f"{self._name(ref)}: {exc}")
                self._job_status(ref, JobStatus.SKIPPED)
                continue
            except start_application.NotOffered as exc:
                self.problem(f"{self._name(ref)}: {exc}")
                self._job_status(ref, JobStatus.CLOSED)
                if isinstance(exc, start_application.Closed):
                    self._set_aside(ref, exc)
                continue
            except _JOB_PROBLEMS as exc:
                self.problem(f"{self._name(ref)}: {exc}")
                if str(exc) == applying.PRIVACY_NEEDED:
                    return  # every other job would ask the same
                folder = paths.site_changes_dir() / f"{datetime.now():%Y%m%d-%H%M%S}-form-{ref}"
                with suppress(BrowserError, OSError):  # to see later what Trac showed
                    save_evidence(nav.page, folder, "page")
                continue
            if result == "questions":
                self.say("  Trac first asks questions only you can answer")
            self.to_draft.append(ref)

    # ------------------------------------------------------------------ writing

    def update_profile(self) -> None:
        if not self.imported:
            return
        self.say("Checking new applications for updated details")
        try:
            result = refresh_profile(
                self.backend, self.layout, self.conn, self.settings, self.imported
            )
        except BackendError as exc:
            self.problem(f"Your profile couldn't be updated: {exc}")
            return
        if result:
            self.report.news += [f"Profile: {line}" for line in result.applied]
            if result.pending:
                self.problem(
                    f"{len(result.pending)} details in newer applications differ from your"
                    " profile. Choose which to use: `tracpilot setup --only profile`."
                )

    def write_drafts(self) -> None:
        for index, ref in enumerate(self.to_draft):
            name = self._name(ref)
            try:
                if not self._write(ref, name):
                    left = len(self.to_draft) - index - 1
                    if left:
                        self.problem(f"{left} more jobs wait for the next run.")
                    return
            except drafter.CannotDraft as exc:
                self.problem(f"{name}: {exc}")
            except BackendError as exc:
                if exc.kind in STOP_DRAFTING:
                    left = len(self.to_draft) - index
                    self.problem(f"{exc} {left} job(s) wait for the next run.")
                    return
                self.report.failed += 1
                self.problem(f"{name}: {exc}")

    def _write(self, ref: str, name: str) -> bool:
        """Draft one job. Returns whether to go on with the next."""
        before = drafter.load_draft(drafter.job_folder(self.layout, ref))
        if before and before.edited_by_applicant:  # their text stays; only the form is new
            edit.open_draft(self.layout, self.conn, ref).save()
            return True
        self.say(f"Drafting {name}")

        def used(gen: Generation, purpose: str) -> None:
            db.record_usage(self.conn, gen, purpose)

        written = critic.write_and_review(
            self.backend, self.layout, self.conn, self.settings, ref, on_usage=used
        )
        critic.save(self.layout, self.conn, written)
        self.report.drafted += 1
        space = edit.open_draft(self.layout, self.conn, ref)
        edit.refresh(space)
        self.report.needs_input += space.draft.needs_input
        if written.warning:
            self.problem(f"{name}: {written.warning}")
        elif self.settings.auto_submit and not self.dry_run and not edit.blockers(space):
            edit.approve(space, edit.version(space.draft))
            self.say("  passed every check, so it will be sent (auto-submit is on)")
        return written.failure not in STOP_DRAFTING

    def send_auto_approved(self) -> None:
        if self.settings.auto_submit and not self.report.blocked and self._approved():
            self._with_trac(self._submit)

    def learn(self) -> None:
        if self.only or not analyst.is_due(self.conn, self.settings):
            return
        self.say("Looking for patterns in your past applications")
        try:
            result = analyst.run(
                self.backend,
                self.layout,
                self.conn,
                self.settings,
                on_usage=lambda g: db.record_usage(self.conn, g, "insights"),
            )
        except BackendError as exc:
            self.problem(f"The insights couldn't be updated: {exc}")
            return
        if result:
            self.report.news.append(f"New insights: {result.summary}")

    # ------------------------------------------------------------------ all of it

    def run(self) -> Report:
        report = self.report
        if load_profile(self.layout.profile_json) is None:
            report.broken = True
            self.problem("There is no profile yet. Run `tracpilot setup --only profile`.")
        else:
            self.find_jobs()
            self.use_trac()
            self.update_profile()
            self.write_drafts()
            self.send_auto_approved()
            self.learn()
        records.write(self.layout, self.conn)
        counts = db.queue_counts(self.conn)
        report.waiting = counts["drafted"] + counts["needs_input"]
        if report.blocked:
            report.status = RunStatus.BLOCKED
        elif report.broken:
            report.status = RunStatus.FAILED
        else:
            report.status = RunStatus.PARTIAL if report.problems else RunStatus.SUCCESS
        return report


def _new_log():
    folder = paths.ensure_private_dir(paths.log_dir() / "runs")
    for old in sorted(folder.glob("run-*.log"))[: -KEEP_LOGS + 1]:
        old.unlink(missing_ok=True)
    return folder / f"run-{datetime.now():%Y%m%d-%H%M%S}.log"


def run(
    layout: paths.DataLayout,
    settings: Settings,
    make: Callable[[sqlite3.Connection, Callable[[str], None]], Pipeline],
    show: Callable[[str], None],
    tell: Callable[[str, Report], list[str]],
    *,
    dry_run: bool = False,
) -> Report:
    """Run the pipeline once: lock, log, record the result and tell the applicant."""
    with lock.hold(), db.open_db(layout.db_path) as conn:
        with conn:  # we hold the lock, so a run still marked as running has died
            conn.execute(
                "UPDATE runs SET status = 'failed', finished_at = ?, message = ?"
                " WHERE status = 'running'",
                (db.now_iso(), "This run stopped before it finished."),
            )
        log = _new_log()
        run_id = db.start_run(conn, dry_run)
        with conn:
            conn.execute("UPDATE runs SET log_path = ? WHERE id = ?", (str(log), run_id))

        def say(message: str) -> None:
            show(message)
            with log.open("a", encoding="utf-8") as fh:
                fh.write(f"{datetime.now():%H:%M:%S} {message}\n")

        pipeline = make(conn, say)
        report = pipeline.report
        stopped = None
        try:
            pipeline.run()
        except KeyboardInterrupt as exc:
            report.status, stopped = RunStatus.FAILED, exc
            report.problems.insert(0, "Stopped before it finished.")
        except Exception as exc:  # whatever happens, the run is recorded and reported
            import traceback

            report.status = RunStatus.FAILED
            report.problems.insert(0, f"The run stopped unexpectedly ({type(exc).__name__}).")
            with log.open("a", encoding="utf-8") as fh:  # places only: values may be personal
                fh.writelines(traceback.format_tb(exc.__traceback__))
                fh.write(f"{type(exc).__name__}\n")
        say(f"Finished: {report.status.value}. {report.summary}")
        db.finish_run(
            conn,
            run_id,
            report.status,
            report.summary,
            jobs_found=report.found,
            drafted=report.drafted,
            submitted=report.sent,
            failed=report.failed,
            needs_input=report.needs_input,
        )
        if stopped:
            raise stopped
        for line in tell(f"TracPilot: {report.status.value}", report):
            say(line)
    return report
