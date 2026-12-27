"""The local web app: review queue, drafts and dashboard (§10).

Only this computer can reach it. The link opened by ``tracpilot review`` holds a token that
works once and is exchanged for a cookie; every other request needs that cookie.
"""

from __future__ import annotations

import html
import re
import secrets
import socket
import threading
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup

from tracpilot import db, submission
from tracpilot.config import load_settings
from tracpilot.db import AppStatus, StatusSource
from tracpilot.drafting import drafter, edit, questions, validate
from tracpilot.drafting.backends import base
from tracpilot.insights import analyst, critic, playbook
from tracpilot.reconcile import sync
from tracpilot.storage import records
from tracpilot.trac.session import BlockDetected
from tracpilot.web import analytics

if TYPE_CHECKING:
    from tracpilot.paths import DataLayout
    from tracpilot.trac.session import Navigator

WAITING = ("needs_input", "drafted", "approved", "failed")
STATUS_TEXT = {
    "needs_input": "Needs your answers",
    "drafted": "Ready to review",
    "approved": "Approved",
    "draft_rejected": "Draft rejected",
    "external_applied": "Applied",
    "rejected": "Unsuccessful",
    "closed_no_response": "Closed, no reply",
}
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:;"
        " frame-ancestors 'none'; form-action 'self'; base-uri 'none'; object-src 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",  # keeps Origin on forms; never leaves this computer
    "Cache-Control": "no-store",
}


@dataclass
class Gate:
    """Who may use the app: the browser that opened the one-time link."""

    port: int
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    session: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    used: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def cookie(self) -> str:
        return f"tracpilot_{self.port}"

    @property
    def link(self) -> str:
        return f"{self.origin}/open?token={self.token}"

    def exchange(self, token: str) -> bool:
        with self.lock:
            if self.used or not secrets.compare_digest(token.encode(), self.token.encode()):
                return False
            self.used = True
            return True

    def refuses(self, request: Request) -> str | None:
        """Why a request is refused, or None. Checks the address too, so another website
        can't reach the app through a name that points at this computer."""
        if request.headers.get("host") != f"127.0.0.1:{self.port}":
            return "Open TracPilot with `tracpilot review`."
        if request.url.path == "/open":
            return None
        cookie = request.cookies.get(self.cookie, "")
        if not secrets.compare_digest(cookie.encode(), self.session.encode()):
            return "This page has expired. Run `tracpilot review` again."
        if request.method != "GET" and request.headers.get("origin") != self.origin:
            return "That request didn't come from TracPilot."
        return None


@dataclass
class Worker:
    """Slow work on one draft at a time, in the background."""

    running: str | None = None
    message: str = ""  # what it is doing now
    results: dict[str, str] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def say(self, message: str) -> None:
        self.message = message

    def start(self, vacancy_id: str, work: Callable[[], str | None]) -> bool:
        with self.lock:
            if self.running:
                return False
            self.running = vacancy_id
            self.message = ""
            self.errors.pop(vacancy_id, None)
            self.results.pop(vacancy_id, None)

        def run() -> None:
            try:
                self.results[vacancy_id] = work() or ""
            except (drafter.CannotDraft, base.BackendError, NotSent) as exc:
                self.errors[vacancy_id] = str(exc)
            except Exception as exc:
                self.errors[vacancy_id] = f"Something went wrong ({type(exc).__name__})."
            finally:
                self.running = None

        threading.Thread(target=run, daemon=True).start()
        return True


class NotSent(RuntimeError):
    """Sending stopped; the message says why."""


def to_html(text: str) -> Markup:
    """The few Markdown marks TracPilot writes itself. Everything else is shown as text."""
    out: list[str] = []
    in_list = False
    for line in text.splitlines():
        bullet = re.match(r"^- (.*)", line)
        if in_list and not bullet:
            out.append("</ul>")
            in_list = False
        heading = re.match(r"^(#{1,4}) (.*)", line)
        if bullet:
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{html.escape(bullet[1])}</li>")
        elif heading:
            level = min(len(heading[1]) + 1, 5)
            out.append(f"<h{level}>{html.escape(heading[2])}</h{level}>")
        elif line.strip():
            out.append(f"<p>{html.escape(line)}</p>")
    if in_list:
        out.append("</ul>")
    return Markup("\n".join(out))


def _report_summary(report: str) -> str:
    """The first paragraph under a report's title."""
    parts = [p for p in report.split("\n\n") if p.strip() and not p.startswith("#")]
    return parts[0].strip() if parts else ""


def _quoted(draft: Any, message: str) -> str:
    """The reviewer's quote that a "Points to check" line is about."""
    found = draft.review.unsupported if draft.review else []
    return next((u.quote for u in found if message == f'"{u.quote}": {u.why}'), "")


def _when(value: str | None) -> str:
    if not value:
        return ""
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return value
    if moment.tzinfo:
        moment = moment.astimezone().replace(tzinfo=None)
    day = f"{moment.day} {moment:%b %Y}"
    return day if len(value) <= 10 else f"{day}, {moment:%H:%M}"


def _time_left(closing: str | None, now: datetime | None = None) -> timedelta | None:
    """Closing times are UK wall-clock times."""
    if not closing:
        return None
    from zoneinfo import ZoneInfo

    try:
        end = datetime.fromisoformat(closing if len(closing) > 10 else f"{closing}T23:59")
    except ValueError:
        return None
    end = end.replace(tzinfo=ZoneInfo("Europe/London"))
    return end - (now or datetime.now().astimezone())


def _closing_note(closing: str | None) -> tuple[str, str]:
    """(text, css class)"""
    left = _time_left(closing)
    if left is None:
        return "Closing date not known", ""
    if left <= timedelta(0):
        return f"Closed {_when(closing)}", "bad"
    if left <= timedelta(hours=48):
        return f"Closes in {int(left.total_seconds() // 3600)} hours, {_when(closing)}", "bad"
    return f"Closes {_when(closing)}", ""


# Gives a signed-in Trac browser; gets a function that shows messages to the applicant.
TracSession = Callable[[Callable[[str], None]], AbstractContextManager["Navigator"]]


def create_app(layout: DataLayout, gate: Gate, trac: TracSession | None = None) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    here = Path(str(files("tracpilot.web")))
    app.mount("/static", StaticFiles(directory=here / "static"), name="static")
    pages = Jinja2Templates(directory=here / "templates")
    pages.env.filters.update(
        when=_when,
        status_text=lambda s: STATUS_TEXT.get(str(s), str(s).replace("_", " ").capitalize()),
        closing_text=lambda c: _closing_note(c)[0],
        closing_class=lambda c: _closing_note(c)[1],
    )
    rewrites, sending = Worker(), Worker()
    writing = threading.Lock()  # one change to a draft at a time
    app.state.rewrites, app.state.sending = rewrites, sending

    @app.middleware("http")
    async def guard(request: Request, call_next: Any) -> Response:
        refused = gate.refuses(request)
        response = Response(refused, 403) if refused else await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers[name] = value
        return response

    def show(request: Request, page: str, status: int = 200, **values: Any) -> HTMLResponse:
        return pages.TemplateResponse(request, page, values, status_code=status)

    def back(path: str, message: str = "", bad: bool = False) -> RedirectResponse:
        if message:
            path += f"?{'problem' if bad else 'done'}={quote(message)}"
        return RedirectResponse(path, 303)

    @app.exception_handler(drafter.CannotDraft)
    @app.exception_handler(db.ApplicationNotFound)
    def not_found(request: Request, exc: Exception) -> HTMLResponse:
        return show(request, "message.html", 404, title="Not found", text=str(exc))

    @app.get("/open")
    def open_link(token: str = "") -> Response:
        if not gate.exchange(token):
            return Response("This link has been used. Run `tracpilot review` again.", 403)
        response = RedirectResponse("/", 303)
        response.set_cookie(gate.cookie, gate.session, httponly=True, samesite="strict")
        return response

    # ------------------------------------------------------------------ dashboard

    @app.get("/")
    def dashboard(request: Request, done: str = "", problem: str = "") -> HTMLResponse:
        with db.open_db(layout.db_path) as conn:
            apps = analytics.applications(conn)
            counts = db.queue_counts(conn)
            run = db.last_run(conn)
            unknown = [
                r[0]
                for r in conn.execute(
                    "SELECT raw_text FROM trac_status_map WHERE mapped_status IS NULL"
                )
            ]
        sent = [a for a in apps if a.is_sent]
        waiting = [a for a in apps if a.status.value in WAITING]
        return show(
            request,
            "dashboard.html",
            here="dashboard",
            counts=counts,
            run=run,
            funnel=analytics.funnel(sent),
            weeks=analytics.per_week(sent),
            trend=analytics.shortlist_trend(sent),
            breakdowns={n: analytics.breakdown(sent, k) for n, k in analytics.BREAKDOWNS.items()},
            closing=sorted((a for a in waiting if a.closing), key=lambda a: a.closing),
            interviews=[
                a for a in apps if a.status in (AppStatus.INTERVIEW, AppStatus.SHORTLISTED)
            ],
            recent=sent[:5],
            unknown=unknown,
            outcomes=[s for s in AppStatus if s in db.POST_SUBMISSION],
            playbook=playbook.load(layout).items,
            report=_report_summary(analyst.latest_report(layout)),
            done=done,
            problem=problem,
        )

    # ------------------------------------------------------------------ insights

    @app.get("/insights")
    def insights(request: Request, done: str = "", problem: str = "") -> HTMLResponse:
        book = playbook.load(layout)
        with db.open_db(layout.db_path) as conn:
            results = analytics.by_playbook(conn, analytics.applications(conn))
            versions = [
                (v, playbook.changes(layout, v["version"])) for v in playbook.versions(conn)
            ]
        return show(
            request,
            "insights.html",
            here="insights",
            book=book,
            items={i.id: i for i in book.items},
            basis=playbook.BASIS_TEXT,
            results=results,
            versions=versions,
            report=to_html(analyst.latest_report(layout)),
            done=done,
            problem=problem,
        )

    @app.post("/insights/{action}")
    async def change_playbook(request: Request, action: str) -> Response:
        form = await request.form()

        def number(name: str) -> int:
            value = str(form.get(name, ""))
            return int(value) if value.isdigit() else -1

        text = str(form.get("text", ""))
        with writing, db.open_db(layout.db_path) as conn:
            book = playbook.load(layout)
            try:
                if action == "add":
                    playbook.add(book, text)
                    note = "Added by you"
                elif action == "edit":
                    playbook.edit(book, number("id"), text)
                    note = "Edited by you"
                elif action in ("pin", "unpin"):
                    playbook.pin(book, number("id"), action == "pin")
                    note = "Pinned by you" if action == "pin" else "Unpinned by you"
                elif action == "delete":
                    playbook.delete(book, number("id"))
                    note = "Deleted by you"
                elif action == "rollback":
                    playbook.roll_back(layout, book, number("version"))
                    note = f"Back to version {number('version')}"
                elif action == "suggestion":
                    accept = form.get("accept") == "yes"
                    if not playbook.answer_suggestion(book, number("id"), accept):
                        playbook.save_suggestions(layout, book)
                        return back("/insights", "Kept your version.")
                    note = "Suggestion accepted"
                else:
                    return Response("Not found", 404)
            except playbook.NotPossible as exc:
                return back("/insights", str(exc), bad=True)
            playbook.save(layout, conn, book, note)
        return back("/insights", "Saved. New drafts will use it.")

    @app.post("/wording")
    async def wording(request: Request) -> Response:
        form = await request.form()
        try:
            status = AppStatus(str(form.get("status")))
        except ValueError:
            return back("/", "Choose what the wording means.", bad=True)
        if status not in db.POST_SUBMISSION:
            return back("/", "Choose what the wording means.", bad=True)
        with db.open_db(layout.db_path) as conn:
            sync.map_wording(conn, str(form.get("wording")), status)
        return back("/", "Saved. TracPilot will recognise that wording from now on.")

    # ------------------------------------------------------------------ applications

    def _filters(request: Request) -> dict[str, str]:
        return {n: request.query_params.get(n, "") for n in ("text", "status", "since", "until")}

    @app.get("/applications")
    def all_applications(request: Request) -> HTMLResponse:
        with db.open_db(layout.db_path) as conn:
            apps = analytics.applications(conn)
        chosen = _filters(request)
        return show(
            request,
            "applications.html",
            here="applications",
            apps=analytics.search(apps, **chosen),
            total=len(apps),
            chosen=chosen,
            statuses=sorted({a.status.value for a in apps}),
        )

    @app.get("/applications.csv")
    def export(request: Request) -> Response:
        with db.open_db(layout.db_path) as conn:
            apps = analytics.search(analytics.applications(conn), **_filters(request))
        return Response(
            analytics.to_csv(apps),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="applications.csv"'},
        )

    def _files(archive_dir: str | None) -> list[Path]:
        if not archive_dir:
            return []
        folder = (layout.root / archive_dir).resolve()
        if not folder.is_relative_to(layout.applications.resolve()):
            return []
        return sorted(p for p in folder.rglob("*") if p.suffix.lower() in (".pdf", ".docx", ".doc"))

    @app.get("/application/{app_id}")
    def application(
        request: Request, app_id: int, done: str = "", problem: str = ""
    ) -> HTMLResponse:
        with db.open_db(layout.db_path) as conn:
            row = db.get_application(conn, app_id)
            history = db.status_history(conn, app_id)
            item = next(a for a in analytics.applications(conn) if a.id == app_id)
        return show(
            request,
            "application.html",
            here="applications",
            item=item,
            row=row,
            history=history,
            files=[p.name for p in _files(row["archive_dir"])],
            outcomes=[s for s in AppStatus if s in db.POST_SUBMISSION],
            done=done,
            problem=problem,
        )

    @app.get("/application/{app_id}/file/{index}")
    def document(app_id: int, index: int) -> Response:
        with db.open_db(layout.db_path) as conn:
            found = _files(db.get_application(conn, app_id)["archive_dir"])
        if not 0 <= index < len(found):
            return Response("Not found", 404)
        path = found[index]
        shown = "inline" if path.suffix.lower() == ".pdf" else "attachment"
        return FileResponse(path, filename=path.name, content_disposition_type=shown)

    @app.post("/application/{app_id}/outcome")
    async def outcome(request: Request, app_id: int) -> Response:
        form = await request.form()
        page = f"/application/{app_id}"
        with db.open_db(layout.db_path) as conn:
            now = AppStatus(db.get_application(conn, app_id)["status"])
            try:
                status = AppStatus(str(form.get("status")))
            except ValueError:
                return back(page, "Choose a status.", bad=True)
            if now not in db.POST_SUBMISSION or status not in db.POST_SUBMISSION:
                return back(page, "Only submitted applications have an outcome.", bad=True)
            db.set_application_status(conn, app_id, status, StatusSource.MANUAL)
            records.write(layout, conn)
        return back(page, "Saved. Your entry is kept when Trac is checked.")

    # ------------------------------------------------------------------ review

    @app.get("/review")
    def queue(request: Request, done: str = "", problem: str = "") -> HTMLResponse:
        cards, aside = [], []
        with db.open_db(layout.db_path) as conn:
            for item in analytics.applications(conn):
                if not item.vacancy_id or item.status.value not in (
                    *WAITING,
                    "skipped",
                    "draft_rejected",
                ):
                    continue
                draft = drafter.load_draft(drafter.job_folder(layout, item.vacancy_id))
                (cards if item.status.value in WAITING else aside).append((item, draft))
        cards.sort(key=lambda c: c[0].closing or "9999")
        return show(
            request,
            "queue.html",
            here="review",
            cards=cards,
            aside=aside,
            running=rewrites.running,
            done=done,
            problem=problem,
        )

    def _row(conn: Any, vacancy_id: str) -> Any:
        row = conn.execute(
            "SELECT a.id, a.status, a.failure_reason, j.closing_date, j.advert_url"
            " FROM applications a"
            " JOIN jobs j ON j.id = a.job_id WHERE j.trac_ref = ? ORDER BY a.id DESC",
            (vacancy_id,),
        ).fetchone()
        if row is None:
            raise drafter.CannotDraft("That job isn't in your review queue.")
        return row

    @app.get("/review/{vacancy_id}")
    def draft_page(
        request: Request, vacancy_id: str, done: str = "", problem: str = ""
    ) -> HTMLResponse:
        with db.open_db(layout.db_path) as conn:
            row = _row(conn, vacancy_id)
            space = edit.open_draft(layout, conn, vacancy_id)
            files_ = [p.name for p in _files(space.job.folder.relative_to(layout.root).as_posix())]
        if row["status"] != "approved":
            edit.refresh(space)
        box = space.statement_field
        items = {f.id: f for f in space.form.fields}
        return show(
            request,
            "draft.html",
            here="review",
            space=space,
            draft=space.draft,
            job=space.job,
            row=row,
            app_id=row["id"],
            advert=to_html((space.job.folder / "advert.md").read_text(encoding="utf-8")),
            files=files_,
            limit=box.limit if box else None,
            items=items,
            own=[v for v in space.draft.values if v.origin != "trac" and v.field_id != box.id]
            if box
            else [],
            copied=[v for v in space.draft.values if v.origin == "trac"],
            blockers=edit.blockers(space),
            is_ai_question=questions.is_ai_question,
            version=edit.version,
            fingerprint=critic.fingerprint,
            review_quote=lambda message: _quoted(space.draft, message),
            running=rewrites.running,
            error=rewrites.errors.get(vacancy_id),
            sending=sending,
            can_send=trac is not None and space.form.application_id is not None,
            count=validate.count,
            editable=row["status"] in drafter.EDITABLE,
            done=done,
            problem=problem,
        )

    @contextmanager
    def _change(vacancy_id: str) -> Iterator[edit.Workspace]:
        """Open a draft to change it, unless it was sent or is being rewritten."""
        with writing, db.open_db(layout.db_path) as conn:
            if rewrites.running == vacancy_id:
                raise edit.NotAllowed("This draft is being rewritten. Wait for it to finish.")
            if sending.running == vacancy_id:
                raise edit.NotAllowed("This application is being sent. Wait for it to finish.")
            if _row(conn, vacancy_id)["status"] not in drafter.EDITABLE:
                raise edit.NotAllowed("This application has already been sent.")
            space = edit.open_draft(layout, conn, vacancy_id)
            edit.refresh(space)
            yield space

    @app.post("/review/{vacancy_id}/{action}")
    async def act(request: Request, vacancy_id: str, action: str) -> Response:
        from starlette.concurrency import run_in_threadpool

        form = await request.form()
        return await run_in_threadpool(_act, vacancy_id, action, form)

    def _act(vacancy_id: str, action: str, form: Any) -> Response:
        page = f"/review/{vacancy_id}"

        def text(name: str) -> str:
            return "; ".join(str(v) for v in form.getlist(name))

        def write(space: edit.Workspace) -> None:
            if "statement" in form:
                edit.set_statement(space, text("statement"))
            for name in dict.fromkeys(form.keys()):
                if name.startswith("value:") and text(name).strip():
                    edit.set_value(space, name.removeprefix("value:"), text(name))

        def answer_all(space: edit.Workspace, skip: str = "") -> int:
            done = 0
            for number in form.getlist("n"):
                question, answer = text(f"question:{number}"), text(f"answer:{number}")
                if answer.strip() and question != skip:
                    edit.answer_question(space, question, answer)
                    done += 1
            return done

        def start_sending() -> None:
            if trac is None:
                raise edit.NotAllowed("Sending isn't available here.")
            if rewrites.running == vacancy_id:
                raise edit.NotAllowed("This draft is being rewritten. Wait for it to finish.")
            if not sending.start(vacancy_id, lambda: _send(vacancy_id)):
                raise edit.NotAllowed("Another application is being sent. Try again soon.")

        try:
            if action == "save":
                with _change(vacancy_id) as space:
                    write(space)
                    space.save()
                return back(page, "Saved.")
            if action == "answers":
                with _change(vacancy_id) as space:
                    before = len(space.draft.dismissed)
                    if not answer_all(space):
                        raise edit.NotAllowed("Type or choose an answer first.")
                    space.save()
                    told = len(space.draft.dismissed) > before
                note = " Ask for a new version to use them in the statement." if told else ""
                return back(page, f"Your answers are saved.{note}")
            if action == "dismiss":
                with _change(vacancy_id) as space:
                    answer_all(space, skip=text("question"))  # keep what was typed so far
                    edit.dismiss_question(space, text("question"))
                    space.save()
                return back(page, "Question removed.")
            if action == "confirm-claim":
                with _change(vacancy_id) as space:
                    edit.confirm_claim(space, text("claim"))
                    space.save()
                return back(page, "Marked as checked by you.")
            if action == "approve":
                if form.get("agree") != "yes":
                    raise edit.NotAllowed("Tick the box to say the application is true.")
                with _change(vacancy_id) as space:
                    edit.approve(space, text("version"))
                if form.get("then") == "send":
                    start_sending()
                    return back(page)
                return back(page, "Approved. Nothing has been sent yet.")
            if action == "send":
                start_sending()
                return back(page)
            if action in ("skip", "reject", "restore"):
                with _change(vacancy_id) as space:
                    if action == "restore":
                        space.save()
                    else:
                        space.draft.approved_at = None
                        drafter.save_draft(layout, space.conn, space.draft)
                        status = AppStatus.SKIPPED if action == "skip" else AppStatus.DRAFT_REJECTED
                        db.set_application_status(
                            space.conn,
                            _row(space.conn, vacancy_id)["id"],
                            status,
                            StatusSource.MANUAL,
                        )
                words = {"skip": "Job skipped.", "reject": "Draft rejected.", "restore": ""}
                return back(page if action == "restore" else "/review", words[action])
            if action in ("rewrite", "improve"):
                with _change(vacancy_id) as space:
                    review = space.draft.review
                    if action == "improve" and not (review and text("issue") in review.issues):
                        raise edit.NotAllowed("That comment is about an earlier version.")
                note = text("note").strip()[:2000]
                wishes = [text("issue")] if action == "improve" else []
                if not rewrites.start(vacancy_id, lambda: _rewrite(vacancy_id, note, wishes)):
                    raise edit.NotAllowed("Another draft is being rewritten. Try again soon.")
                return back(page)
        except edit.NotAllowed as exc:
            return back(page, str(exc), bad=True)
        return Response("Not found", 404)

    def _send(vacancy_id: str) -> str:
        settings = load_settings(layout.settings_file)
        with db.open_db(layout.db_path) as conn:
            if _row(conn, vacancy_id)["status"] != "approved":
                raise NotSent("Approve this application first.")
            if not submission.left_for_now(conn, settings):
                raise NotSent("You have reached your limit of applications for today.")
            sending.say("Opening Trac. This can take a minute.")
            try:
                with trac(sending.say) as nav:
                    outcome = submission.submit_one(
                        nav,
                        layout,
                        conn,
                        vacancy_id,
                        sending.say,
                        send=True,
                        wait_seconds=settings.trac_browser.security_check_wait_minutes * 60,
                    )
            except RuntimeError as exc:  # no sign-in, or a page TracPilot doesn't know
                raise NotSent(str(exc)) from exc
            except BlockDetected as exc:
                raise NotSent(str(exc)) from exc
            with suppress(OSError):  # it was sent either way; the next run writes it again
                records.write(layout, conn)
        if outcome.result != "sent":
            raise NotSent(outcome.message)
        return outcome.message

    def _rewrite(vacancy_id: str, note: str, wishes: list[str]) -> None:
        settings = load_settings(layout.settings_file)
        with db.open_db(layout.db_path) as conn:
            backend = base.make_backend(
                settings, spent_this_month=lambda: db.api_spend_this_month(conn)
            )
            written = critic.write_and_review(
                backend,
                layout,
                conn,
                settings,
                vacancy_id,
                note=note,
                wishes=wishes,
                on_usage=lambda g, purpose: db.record_usage(conn, g, f"re{purpose}"),
            )
            critic.save(layout, conn, written)

    @app.get("/review/{vacancy_id}/sending")
    def sending_progress(request: Request, vacancy_id: str) -> Response:
        return show(
            request,
            "_sending.html",
            vacancy_id=vacancy_id,
            sending=sending,
        )

    @app.get("/review/{vacancy_id}/progress")
    def progress(request: Request, vacancy_id: str) -> Response:
        # A link rather than a reload, which would lose answers being typed.
        return show(
            request,
            "_progress.html",
            vacancy_id=vacancy_id,
            finished=rewrites.running != vacancy_id,
            failed=vacancy_id in rewrites.errors,
        )

    return app


def free_port() -> socket.socket:
    """A socket bound to a random free port on this computer only."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    return sock


def serve(
    layout: DataLayout, on_ready: Callable[[str], None], trac: TracSession | None = None
) -> None:
    """Run the app until Ctrl+C. ``on_ready`` gets the one-time link."""
    import uvicorn

    sock = free_port()
    gate = Gate(sock.getsockname()[1])
    with db.open_db(layout.db_path) as conn:
        sync.sync_from_imports(layout, conn)
    server = uvicorn.Server(
        uvicorn.Config(create_app(layout, gate, trac), log_level="warning", access_log=False)
    )
    opener = threading.Timer(0.8, on_ready, [gate.link])
    opener.daemon = True
    opener.start()
    try:
        server.run(sockets=[sock])
    finally:
        opener.cancel()
        sock.close()
