"""Command-line interface (§4).

Commands for later phases are registered now so `--help` shows the whole tool, but they
exit with code 3 and say which phase adds them instead of pretending to work.
"""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime
from enum import StrEnum
from pathlib import Path

import typer
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.table import Table

from tracpilot import __version__, db, doctor, paths, secrets
from tracpilot.config import Settings, SettingsError, load_settings, save_settings

EXIT_NOT_BUILT = 3

app = typer.Typer(
    name="tracpilot",
    help="Find NHS jobs on Trac, draft applications for your review, and track them.",
    no_args_is_help=True,
    add_completion=False,
    rich_markup_mode="rich",
)
console = Console()
err = Console(stderr=True)


def _not_built(command: str, phase: int, what: str) -> None:
    err.print(
        f"[yellow]`tracpilot {command}` isn't built yet.[/] It arrives in Phase {phase} ({what})."
    )
    raise typer.Exit(EXIT_NOT_BUILT)


def _layout_or_exit() -> paths.DataLayout:
    try:
        layout = paths.require_layout()
    except paths.DataFolderNotConfigured as exc:
        err.print(f"[red]{exc}[/]")
        raise typer.Exit(1) from None
    if not layout.root.is_dir():
        err.print(
            f"[red]The data folder {layout.root} can't be found.[/] Reconnect the drive or run"
            " `tracpilot setup`."
        )
        raise typer.Exit(1)
    return layout


def _version_callback(value: bool) -> None:
    if value:
        console.print(f"tracpilot {__version__}")
        raise typer.Exit()


@app.callback()
def _root(
    version: bool = typer.Option(
        False, "--version", callback=_version_callback, is_eager=True, help="Show the version."
    ),
) -> None:
    pass


# --------------------------------------------------------------------------- setup

WELCOME = """\
TracPilot looks for new NHS jobs on Trac that match your filters, drafts tailored
applications from your CV and past applications, and keeps everything in one folder on
this computer.

[bold]Nothing is submitted until you approve it.[/] Every application is sent in your name
and includes a declaration that its content is true, so you are responsible for checking
each one before you approve it.

[dim]This version covers the data folder and Trac account steps. The CV, Claude access,
filters, notifications and schedule steps are added in later phases.[/]"""


class SetupStep(StrEnum):
    data = "data"
    cv = "cv"
    trac = "trac"
    claude = "claude"


def _step_data(data_dir: Path | None, yes: bool) -> None:
    console.rule("Data folder")
    current = paths.read_data_dir()
    if data_dir is None:
        default = current or paths.default_data_dir()
        answer = Prompt.ask("Where should TracPilot keep your data?", default=str(default))
        data_dir = Path(answer)
    layout = paths.DataLayout(data_dir.expanduser().resolve())

    reusing = layout.looks_like_existing_data()
    if (
        layout.root.is_dir()
        and not reusing
        and any(layout.root.iterdir())
        and not yes
        and not Confirm.ask(f"{layout.root} isn't empty. Keep TracPilot data in it anyway?")
    ):
        raise typer.Exit(1)

    layout.ensure()
    paths.write_data_dir(layout.root)

    if layout.settings_file.exists():
        try:
            load_settings(layout.settings_file)
        except SettingsError as exc:
            err.print(f"[red]{exc}[/]")
            raise typer.Exit(1) from None
    else:
        save_settings(Settings(claude_path=shutil.which("claude")), layout.settings_file)

    with db.open_db(layout.db_path):
        pass

    verb = "Reusing existing TracPilot data in" if reusing else "Data folder ready:"
    console.print(f"[green]{verb}[/] {layout.root}")


def _step_trac() -> None:
    console.rule("Trac account")
    keys = (secrets.SecretKey.TRAC_EMAIL, secrets.SecretKey.TRAC_PASSWORD)
    try:
        stored = all(secrets.has_secret(k) for k in keys)
        if stored:
            if not Confirm.ask(
                "Your Trac login is already in the keychain. Replace it?", default=False
            ):
                return
        elif not Confirm.ask(
            "Store your Trac email and password in this computer's keychain now?", default=True
        ):
            console.print("Skipped. Rerun `tracpilot setup --only trac` later.")
            return
        email = ""
        while "@" not in email:
            email = Prompt.ask("Trac email address").strip()
        password = ""
        while not password:
            password = Prompt.ask("Trac password (hidden as you type)", password=True)
        secrets.set_secret(secrets.SecretKey.TRAC_EMAIL, email)
        secrets.set_secret(secrets.SecretKey.TRAC_PASSWORD, password)
    except secrets.KeychainError as exc:
        err.print(f"[red]{exc}[/]")
        raise typer.Exit(1) from None
    console.print("[green]Stored in the keychain.[/] It is never written to any file.")
    console.print(
        "Trac shows a security check to automated browsers, so the login can't be tested"
        " automatically. Run [bold]tracpilot login --headed[/] to sign in yourself once."
    )


CLAUDE_INTRO = """\
TracPilot uses Claude to read your CV and draft applications. Choose how it reaches Claude:

  1. Your Claude subscription, through Claude Code (recommended if you have Pro or Max).
     Scheduled runs use your plan's allowance for non-interactive use; if it runs out, the
     remaining drafts wait for the next run.
  2. An Anthropic API key from console.anthropic.com, billed separately from any
     subscription.
"""


def _settings_for_edit() -> tuple[paths.DataLayout, Settings]:
    data_dir = paths.read_data_dir()
    if data_dir is None:
        err.print("[red]Set up the data folder first: `tracpilot setup --only data`.[/]")
        raise typer.Exit(1)
    layout = paths.DataLayout(data_dir)
    try:
        settings = load_settings(layout.settings_file)
    except SettingsError as exc:
        err.print(f"[red]{exc}[/]")
        raise typer.Exit(1) from None
    return layout, settings


def _test_backend(backend) -> bool:
    from tracpilot.drafting.backends.base import BackendError

    schema = {
        "type": "object",
        "properties": {"ok": {"type": "boolean"}},
        "required": ["ok"],
        "additionalProperties": False,
    }
    with console.status("Sending a tiny test request to Claude..."):
        try:
            result = backend.generate_json("Reply with ok=true.", "Test.", schema)
        except BackendError as exc:
            err.print(f"[red]{exc}[/]")
            return False
    console.print(f"[green]Claude answered[/] ({result.model}).")
    return True


def _setup_claude_code(settings: Settings) -> bool:
    from tracpilot.drafting.backends.claude_code import ClaudeCodeBackend, find_claude

    exe = find_claude(settings.claude_path)
    while exe is None:
        console.print(
            "Claude Code isn't installed (or isn't on PATH). Install it with Anthropic's "
            "official installer, from https://claude.com/claude-code, then sign in by "
            "running [bold]claude[/] once in a new terminal."
        )
        if not Confirm.ask("Check again?", default=True):
            return False
        exe = find_claude(settings.claude_path)
    settings.claude_path = exe
    console.print(f"Found Claude Code: {exe}")
    console.print(
        "If you haven't signed in yet, run [bold]claude[/] in another terminal and sign in "
        "in your browser, then come back here."
    )
    backend = ClaudeCodeBackend(exe, default_model=settings.models.drafter)
    while not _test_backend(backend):
        if not Confirm.ask("Sign in to Claude Code, then try again?", default=True):
            return False
    return True


def _setup_api_key(settings: Settings) -> bool:
    from tracpilot.drafting.backends.anthropic_api import AnthropicApiBackend

    key = secrets.SecretKey.ANTHROPIC_API_KEY
    try:
        if not secrets.has_secret(key) or Confirm.ask(
            "An API key is already in the keychain. Replace it?", default=False
        ):
            value = ""
            while not value.startswith("sk-"):
                value = Prompt.ask("Anthropic API key (hidden as you type)", password=True).strip()
            secrets.set_secret(key, value)
    except secrets.KeychainError as exc:
        err.print(f"[red]{exc}[/]")
        return False
    cap = Prompt.ask(
        "Monthly spend cap in US dollars (blank for none)",
        default=""
        if settings.monthly_spend_cap_usd is None
        else str(settings.monthly_spend_cap_usd),
    ).strip()
    settings.monthly_spend_cap_usd = float(cap) if cap else None
    return _test_backend(AnthropicApiBackend(default_model=settings.models.drafter))


def _step_claude() -> None:
    console.rule("Claude access")
    layout, settings = _settings_for_edit()
    console.print(CLAUDE_INTRO)
    choice = Prompt.ask(
        "Which one?",
        choices=["1", "2"],
        default="2" if settings.backend == "anthropic_api" else "1",
    )
    backend = "claude_code" if choice == "1" else "anthropic_api"
    ok = _setup_claude_code(settings) if backend == "claude_code" else _setup_api_key(settings)
    if not ok:
        console.print("Claude access isn't working yet. Rerun `tracpilot setup --only claude`.")
        return
    settings.backend = backend
    other = "anthropic_api" if backend == "claude_code" else "claude_code"
    if settings.fallback_backend == backend:
        settings.fallback_backend = None
    if Confirm.ask(
        f"Also set up {'an API key' if other == 'anthropic_api' else 'Claude Code'} as a "
        "fallback, for when the first one isn't available?",
        default=settings.fallback_backend == other,
    ):
        ok = _setup_claude_code(settings) if other == "claude_code" else _setup_api_key(settings)
        settings.fallback_backend = other if ok else None
    save_settings(settings, layout.settings_file)
    console.print("[green]Saved.[/]")


def _step_cv(cv_path: Path | None) -> None:
    from tracpilot.drafting.backends.base import BackendError, make_backend
    from tracpilot.profile import cv_import, review
    from tracpilot.profile.models import load_profile, save_profile

    console.rule("Your CV and profile")
    layout, settings = _settings_for_edit()
    asker = review.RichAsker(console)
    existing = load_profile(layout.profile_json)

    if (
        existing is not None
        and cv_path is None
        and not Confirm.ask(
            "You already have a profile. Import a new CV? (No keeps your profile and lets you "
            "review it.)",
            default=False,
        )
    ):
        profile = existing
        flagged: set[str] = set()
    else:
        while True:
            if cv_path is None:
                answer = Prompt.ask("Path to your CV (PDF, DOCX or TXT)").strip().strip('"')
                cv_path = Path(answer).expanduser()
            try:
                text = cv_import.extract_text(cv_path)
                break
            except cv_import.CVReadError as exc:
                err.print(f"[red]{exc}[/]")
                cv_path = None
        stored = cv_import.store_cv(layout.cv, cv_path)
        console.print(f"Copied your CV to {stored}")
        with db.open_db(layout.db_path) as conn:
            backend = make_backend(settings, spent_this_month=lambda: db.api_spend_this_month(conn))
            with console.status("Reading your CV with Claude (this can take a minute)..."):
                try:
                    profile = cv_import.profile_from_cv(
                        backend, text, on_usage=lambda g: db.record_usage(conn, g, "cv_import")
                    )
                except BackendError as exc:
                    err.print(f"[red]{exc}[/]")
                    err.print("Check Claude access with `tracpilot setup --only claude`.")
                    raise typer.Exit(1) from None
        if existing is not None:
            # A new CV shouldn't lose answers only the applicant can give.
            profile.equal_opportunities = existing.equal_opportunities
            if not profile.referees:
                profile.referees = existing.referees
            if not profile.gaps:
                profile.gaps = existing.gaps
        flagged = {u.path for u in cv_import.unverified_facts(profile, text)}
        if flagged:
            console.print(
                f"[yellow]{len(flagged)} details couldn't be found word for word in your CV. "
                "They're marked [!] below; please check them.[/]"
            )

    console.print(
        "\nCheck each section. Everything here may be used in applications you submit, so it "
        "must be accurate."
    )
    review.review_profile(asker, profile, flagged)
    remaining = review.answer_missing(asker, profile)
    review.ask_equal_opportunities(asker, profile)
    save_profile(layout.profile_json, profile)
    console.print(f"[green]Profile saved:[/] {layout.profile_json}")
    if remaining:
        console.print(
            f"{remaining} details are still missing. Drafts that need them will ask you in the "
            "review screen, or rerun `tracpilot setup --only cv`."
        )


@app.command()
def setup(
    data_dir: Path | None = typer.Option(
        None, "--data-dir", help="Use this data folder without asking.", file_okay=False
    ),
    only: list[SetupStep] | None = typer.Option(
        None, "--only", help="Run only these steps (repeatable): data, claude, cv, trac."
    ),
    cv: Path | None = typer.Option(
        None, "--cv", help="Import this CV without asking.", dir_okay=False
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Don't ask for confirmation."),
) -> None:
    """Interactive setup wizard. Safe to rerun; it edits existing settings."""
    steps = list(only) if only else list(SetupStep)
    console.print(Panel(WELCOME, title="TracPilot setup", expand=False))
    if SetupStep.data in steps:
        _step_data(data_dir, yes)
    elif paths.read_data_dir() is None:
        err.print("[red]Set up the data folder first: `tracpilot setup --only data`.[/]")
        raise typer.Exit(1)
    if SetupStep.claude in steps:
        _step_claude()
    if SetupStep.cv in steps:
        _step_cv(cv)
    if SetupStep.trac in steps:
        _step_trac()
    console.print("Next: run [bold]tracpilot doctor[/] to check everything.")


# --------------------------------------------------------------------------- pipeline stubs


@app.command()
def run(
    dry_run: bool = typer.Option(False, "--dry-run", help="Search and draft, never submit."),
    headed: bool = typer.Option(False, "--headed", help="Show the browser window."),
    limit: int | None = typer.Option(None, "--limit", min=0, help="Max jobs to draft."),
) -> None:
    """Run the daily pipeline now."""
    _not_built("run", 9, "full pipeline")


@app.command()
def review() -> None:
    """Open the local web app: review queue, dashboard and insights."""
    _not_built("review", 6, "local web app")


@app.command("dashboard", hidden=True)
def dashboard() -> None:
    """Alias for `review`."""
    _not_built("dashboard", 6, "local web app")


@app.command("sync-status")
def sync_status() -> None:
    """Reconcile application statuses from your Trac account now."""
    _not_built("sync-status", 6, "status reconciliation")


@app.command()
def insights() -> None:
    """Run the outcome analysis now and update the playbook."""
    _not_built("insights", 8, "improvement loop")


@app.command()
def submit(
    app_id: int | None = typer.Option(None, "--id", help="Submit only this application."),
) -> None:
    """Submit all approved drafts."""
    _not_built("submit", 7, "submission")


def _trac_context() -> tuple[Settings, paths.DataLayout | None]:
    """Settings and data folder for commands that use Trac (defaults if not set up yet)."""
    data_dir = paths.read_data_dir()
    layout = paths.DataLayout(data_dir) if data_dir else None
    settings = Settings()
    if layout and layout.settings_file.exists():
        try:
            settings = load_settings(layout.settings_file)
        except SettingsError as exc:
            err.print(f"[red]{exc}[/]")
            raise typer.Exit(1) from None
    return settings, layout


def _event_recorder(layout: paths.DataLayout | None, note: str):
    def record(kind: db.SessionEvent) -> None:
        if layout and layout.db_path.parent.is_dir():
            with db.open_db(layout.db_path) as conn:
                db.record_session_event(conn, kind, note)

    return record


@app.command()
def login(
    headed: bool = typer.Option(True, "--headed/--headless", help="Show the browser window."),
) -> None:
    """Open a browser to clear a Trac security check; TracPilot then signs in for you."""
    if not headed:
        err.print("Logging in needs a visible browser: run `tracpilot login --headed`.")
        raise typer.Exit(2)
    from tracpilot.trac import session

    settings, layout = _trac_context()
    have_credentials = secrets.has_secret(secrets.SecretKey.TRAC_EMAIL) and secrets.has_secret(
        secrets.SecretKey.TRAC_PASSWORD
    )
    steps = (
        "TracPilot signs in with the email and password saved in your keychain."
        if have_credentials
        else "No Trac password is saved, so sign in yourself (or run `tracpilot setup --only "
        "trac` first so TracPilot can sign in for you)."
    )
    console.print(
        Panel(
            "A browser window will open at Trac.\n\n"
            "If a security check or cookie question appears, answer it yourself in the window.\n"
            f"{steps}\n\n"
            "Your session is saved so scheduled runs can reuse it.",
            title="Trac login",
            expand=False,
        )
    )
    record = _event_recorder(layout, "tracpilot login --headed")
    with session.open_context(headed=True) as context:
        page = session.first_page(context)
        nav = session.Navigator.for_run(
            page, settings, headed=True, notify=console.print, on_event=record
        )
        nav.wait_seconds = max(nav.wait_seconds, 30 * 60)
        try:
            if have_credentials:
                fresh = session.ensure_logged_in(nav)
                console.print(
                    "[green]Signed in to Trac.[/]" if fresh else "[green]Already signed in.[/]"
                )
            else:
                nav.goto(session.sel.LOGIN.dashboard_url)
                console.print("Sign in in the browser window, then close it.")
                session.wait_until_closed(context)
        except session.BlockDetected as exc:
            err.print(f"[red]{exc}[/]")
            raise typer.Exit(1) from None
        except (session.LoginFailed, session.CredentialsMissing, session.SiteChanged) as exc:
            err.print(f"[red]{exc}[/]")
            raise typer.Exit(1) from None
    console.print("[green]Session saved.[/]")


@app.command()
def search(
    filter_name: str | None = typer.Option(
        None, "--filter", help="Run only this saved filter set."
    ),
    sector: str | None = typer.Option(
        None, help="Search once without a saved filter set: sector, e.g. 'Medical & Dental'."
    ),
    keyword: list[str] = typer.Option([], "--keyword", "-k", help="Keyword (repeatable)."),
    grade: list[str] = typer.Option([], "--grade", help="Grade label (repeatable)."),
    place: list[str] = typer.Option([], "--place", help="Location label (repeatable)."),
    occupation: str | None = typer.Option(None, help="Occupation label."),
    pages: int | None = typer.Option(None, min=1, help="Result pages per search."),
    show: int = typer.Option(10, min=0, help="How many matching jobs to list."),
    save: bool = typer.Option(False, help="Add new jobs to your TracPilot queue."),
    headed: bool | None = typer.Option(
        None, "--headed/--headless", help="Show the browser (default: your settings)."
    ),
) -> None:
    """Search for jobs now with your filter sets and list what matches (nothing is drafted)."""
    from tracpilot.config import FilterSet, Location
    from tracpilot.trac import search as trac_search
    from tracpilot.trac import session

    settings, layout = _trac_context()
    if sector or keyword:
        filter_sets = [
            FilterSet(
                name="command line",
                sector=sector,
                occupation=occupation,
                grades=grade,
                keywords=keyword,
                locations=[Location(place=p) for p in place],
            )
        ]
    else:
        filter_sets = [f for f in settings.filters if filter_name in (None, f.name)]
    if not filter_sets:
        err.print(
            "No filter sets to run. Pass --sector and --keyword, or add filter sets to your "
            "settings." + (f" (No filter set is called '{filter_name}'.)" if filter_name else "")
        )
        raise typer.Exit(2)
    if save and layout is None:
        err.print("--save needs a data folder: run `tracpilot setup` first.")
        raise typer.Exit(2)

    visible = settings.trac_browser.visible if headed is None else headed
    record = _event_recorder(layout, "tracpilot search")
    found: dict[str, trac_search.JobSummary] = {}
    excluded = 0
    with session.open_context(headed=visible) as context:
        nav = session.Navigator.for_run(
            session.first_page(context),
            settings,
            headed=visible,
            notify=console.print,
            on_event=record,
        )
        for fs in filter_sets:
            try:
                outcome = trac_search.run_filter_set(
                    nav,
                    fs,
                    max_pages=pages or settings.limits.max_search_pages,
                    progress=lambda m, n=fs.name: console.print(f"[dim]{n}:[/] {m}"),
                )
            except (trac_search.SearchOptionNotFound, ValueError) as exc:
                err.print(f"[red]{fs.name}: {exc}[/]")
                raise typer.Exit(1) from None
            except (session.BlockDetected, session.SiteChanged) as exc:
                err.print(f"[red]{exc}[/]")
                raise typer.Exit(1) from None
            excluded += len(outcome.excluded)
            for job in outcome.jobs:
                kept = found.setdefault(job.vacancy_id, job)
                for name in job.filter_sets:
                    if name not in kept.filter_sets:
                        kept.filter_sets.append(name)

    jobs = list(found.values())
    console.print(
        f"[bold]{len(jobs)}[/] matching jobs"
        + (f" ({excluded} left out by your filter rules)" if excluded else "")
    )
    if jobs and show:
        table = Table(show_lines=False)
        for col in ("Ref", "Job", "Grade", "Employer", "Location", "Salary"):
            table.add_column(col, overflow="fold")
        for job in jobs[:show]:
            table.add_row(
                job.vacancy_id,
                job.title,
                job.grade or "",
                job.employer or "",
                job.location or "",
                job.salary_text or "",
            )
        console.print(table)
    if save and layout:
        with db.open_db(layout.db_path) as conn:
            new = sum(db.upsert_job(conn, j.vacancy_id, **j.db_fields())[1] for j in jobs)
        console.print(f"Saved: {new} new job(s) added to your queue.")


@app.command("dev-capture", hidden=True)
def dev_capture(
    out: Path | None = typer.Option(None, "--out", help="Folder for the captured pages."),
    start_url: str = typer.Option("https://apps.trac.jobs", "--start-url"),
) -> None:
    """Developer tool: record every page you visit in a visible browser (selector discovery)."""
    from tracpilot.trac import capture

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    folder = (out or Path("tests/fixtures/raw") / f"capture-{stamp}").resolve()
    console.print(
        Panel(
            "A browser window will open. You drive it; TracPilot only records each page.\n\n"
            "Complete any security check and log in yourself. Then search, open adverts,\n"
            "click Apply and step through the form, but [bold]never press the final submit[/].\n"
            "Close the window to finish.\n\n"
            f"Pages are saved to {folder} (git-ignored; contains personal data).",
            title="Capture session",
            expand=False,
        )
    )
    count = capture.run_capture(folder, start_url)
    console.print(f"[green]Captured {count} pages[/] in {folder}")


class ScheduleAction(StrEnum):
    on = "on"
    off = "off"
    show = "show"


@app.command()
def schedule(action: ScheduleAction = typer.Argument(..., help="on, off or show")) -> None:
    """Install, remove or show the daily OS schedule."""
    _not_built(f"schedule {action.value}", 9, "OS scheduling")


@app.command()
def uninstall(
    keep_data: bool = typer.Option(False, "--keep-data", help="Keep the data folder."),
    yes: bool = typer.Option(False, "--yes", help="No prompts (keeps data unless --delete-data)."),
    delete_data: bool = typer.Option(False, "--delete-data", help="With --yes, delete data too."),
) -> None:
    """Remove TracPilot completely from this computer."""
    _not_built("uninstall", 10, "installers and uninstallers")


@app.command("self-update")
def self_update() -> None:
    """Upgrade TracPilot to the latest release."""
    _not_built("self-update", 10, "installers")


# --------------------------------------------------------------------------- status


@app.command()
def status() -> None:
    """Last run result, queue counts and next scheduled run."""
    layout = _layout_or_exit()
    with db.open_db(layout.db_path) as conn:
        last = db.last_run(conn)
        counts = db.queue_counts(conn)
        summary = db.session_summary(conn)

    console.print(f"[bold]Data folder:[/] {layout.root}")
    if last is None:
        console.print("[bold]Last run:[/] none yet")
    else:
        colour = {"success": "green", "partial": "yellow", "running": "cyan"}.get(
            last["status"], "red"
        )
        line = f"[bold]Last run:[/] [{colour}]{last['status']}[/] at {last['started_at']}"
        if last["dry_run"]:
            line += " (dry run)"
        console.print(line)
        if last["message"]:
            console.print(f"  {last['message']}")

    table = Table(title="Queue", show_header=True)
    for name in counts:
        table.add_column(name.replace("_", " "), justify="right")
    table.add_row(*(str(v) for v in counts.values()))
    console.print(table)
    console.print(_session_line(summary))
    console.print("[bold]Next scheduled run:[/] not scheduled (scheduling arrives in Phase 9)")


def _session_line(summary: dict) -> str:
    if summary["last_check_cleared_at"] is None:
        return (
            "[bold]Trac session:[/] no security check completed yet"
            " (run `tracpilot login --headed`)"
        )
    days = summary["days_since_check_cleared"]
    age = "today" if days < 1 else f"{days:.0f} day{'s' if days >= 1.5 else ''} ago"
    line = f"[bold]Trac session:[/] security check last completed {age}"
    gap = summary["typical_check_gap_days"]
    if gap is not None:
        line += f"; checks typically reappear every {gap:.1f} days ({summary['checks_shown']} seen)"
    return line


# --------------------------------------------------------------------------- outcome


class Outcome(StrEnum):
    shortlisted = "shortlisted"
    interview = "interview"
    offer = "offer"
    rejected = "rejected"
    withdrawn = "withdrawn"


@app.command()
def outcome(
    app_id: int = typer.Argument(..., help="Application id (from the dashboard or status)."),
    result: Outcome = typer.Argument(..., help="The outcome to record."),
) -> None:
    """Record an application's outcome. Manual entries win over the Trac sync."""
    layout = _layout_or_exit()
    with db.open_db(layout.db_path) as conn:
        try:
            changed = db.set_application_status(
                conn, app_id, db.AppStatus(result.value), db.StatusSource.MANUAL
            )
            row = db.get_application(conn, app_id)
        except db.ApplicationNotFound as exc:
            err.print(f"[red]{exc}[/]")
            raise typer.Exit(1) from None
    title = row["job_title"] or row["ext_title"] or "application"
    if changed:
        console.print(f"[green]Recorded[/] {result.value} for #{app_id} ({title}).")
    else:
        console.print(f"#{app_id} ({title}) was already {result.value}; marked as a manual entry.")


# --------------------------------------------------------------------------- doctor

_LEVEL_STYLE = {
    doctor.Level.OK: "[green]ok[/]",
    doctor.Level.WARN: "[yellow]warn[/]",
    doctor.Level.FAIL: "[red]FAIL[/]",
    doctor.Level.SKIP: "[dim]skip[/]",
}


@app.command("doctor")
def doctor_cmd(
    rebuild_index: bool = typer.Option(
        False, "--rebuild-index", help="Rebuild tracpilot.db from the data folder files."
    ),
    offline: bool = typer.Option(False, "--offline", help="Don't send a test request to Claude."),
) -> None:
    """Check Python, browser, keychain, Claude access, Trac login, schedule and paths."""
    if rebuild_index:
        _not_built("doctor --rebuild-index", 8, "archive")
    with console.status("Running checks (including a tiny test request to Claude)..."):
        results = doctor.run_checks(probe_claude=not offline)
    table = Table(show_header=True, header_style="bold")
    table.add_column("Check")
    table.add_column("Result")
    table.add_column("Detail", overflow="fold")
    for c in results:
        table.add_row(c.name, _LEVEL_STYLE[c.level], c.detail)
    console.print(table)
    fixes = [c for c in results if c.fix and c.level in (doctor.Level.FAIL, doctor.Level.WARN)]
    if fixes:
        console.print("[bold]How to fix:[/]")
        for c in fixes:
            console.print(f"  - [bold]{c.name}:[/] {c.fix}")
    if doctor.has_failures(results):
        raise typer.Exit(1)
    console.print("[green]No failures.[/]")


@app.command("install-browser")
def install_browser() -> None:
    """Download the Chromium build TracPilot drives (used by the installers)."""
    code = subprocess.call([sys.executable, "-m", "playwright", "install", "chromium"])
    raise typer.Exit(code)


# --------------------------------------------------------------------------- export


def _export_zip(layout: paths.DataLayout, dest: Path) -> int:
    """Zip the data folder to ``dest``. The database is copied with SQLite's backup API so
    the archive holds a consistent snapshot even if a run is writing to it."""
    root = layout.root
    skip_dirs = {layout.exports.resolve()}
    skip_files = {layout.db_path.name + s for s in ("", "-wal", "-shm", "-journal")}
    count = 0
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(root.rglob("*")):
            if path.is_dir() or any(p in skip_dirs for p in path.resolve().parents):
                continue
            if path.parent == root and path.name in skip_files:
                continue
            zf.write(path, path.relative_to(root).as_posix())
            count += 1
        if layout.db_path.exists():
            with tempfile.TemporaryDirectory() as tmp:
                snap = Path(tmp) / layout.db_path.name
                src = sqlite3.connect(layout.db_path)
                dst = sqlite3.connect(snap)
                try:
                    src.backup(dst)
                finally:
                    dst.close()
                    src.close()
                zf.write(snap, layout.db_path.name)
                count += 1
    return count


@app.command()
def export(
    output: Path | None = typer.Option(None, "--output", "-o", help="Where to write the zip."),
) -> None:
    """Zip the whole data folder for backup."""
    layout = _layout_or_exit()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = (output or layout.exports / f"tracpilot-backup-{stamp}.zip").expanduser().resolve()
    count = _export_zip(layout, dest)
    console.print(f"[green]Exported {count} files to[/] {dest}")


def main() -> None:
    app()
