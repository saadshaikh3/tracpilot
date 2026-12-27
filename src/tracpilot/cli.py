"""Command-line interface (§4)."""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime
from enum import StrEnum
from pathlib import Path

import typer
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.table import Table

from tracpilot import __version__, db, doctor, lock, paths, scheduler, secrets
from tracpilot.config import Settings, SettingsError, load_settings, save_settings
from tracpilot.run import TracUnavailable

app = typer.Typer(
    name="tracpilot",
    help="Find NHS jobs on Trac, draft applications for your review, and track them.",
    no_args_is_help=True,
    add_completion=False,
    rich_markup_mode="rich",
)
console = Console()
err = Console(stderr=True)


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

Setup takes about 20 minutes. You can stop at any point and run `tracpilot setup` again:
what you already entered is kept, and pressing Enter keeps a value."""


class SetupStep(StrEnum):
    data = "data"
    claude = "claude"
    trac = "trac"
    privacy = "privacy"
    profile = "profile"
    filters = "filters"
    writing = "writing"
    notifications = "notifications"
    schedule = "schedule"
    submission = "submission"


def _step_data(data_dir: Path | None, yes: bool) -> None:
    console.rule("Data folder")
    current = paths.read_data_dir()
    if data_dir is None:
        default = current or paths.default_data_dir()
        answer = Prompt.ask("Where should TracPilot keep your data?", default=str(default))
        data_dir = Path(answer.strip().strip("\"'"))  # pasted Windows paths are often quoted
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
        secrets.delete_long_secret(secrets.SecretKey.TRAC_SESSION)  # may be another account's
        secrets.set_secret(secrets.SecretKey.TRAC_EMAIL, email)
        secrets.set_secret(secrets.SecretKey.TRAC_PASSWORD, password)
    except secrets.KeychainError as exc:
        err.print(f"[red]{exc}[/]")
        raise typer.Exit(1) from None
    console.print("[green]Stored in the keychain.[/] It is never written to any file.")
    console.print(
        "When TracPilot signs in, Trac may email you a one time passcode. Type it in the "
        "browser window that opens; TracPilot waits for you. It then keeps you signed in, in "
        "the keychain, for as long as Trac allows."
    )


def _step_privacy() -> None:
    console.rule("Privacy notices")
    layout, settings = _settings_for_edit()
    console.print(
        'Before every application, Trac asks you to tick: "I have read and agree to the privacy '
        "notice that applies for the data submitted in my application.\" Each employer's notice "
        "is linked from its job advert on Trac.\n"
        "TracPilot can only start applications if it may tick that box for you."
    )
    settings.trac_privacy_accepted = Confirm.ask(
        "Do you agree to these privacy notices for the applications TracPilot starts for you?",
        default=settings.trac_privacy_accepted,
    )
    save_settings(settings, layout.settings_file)
    if settings.trac_privacy_accepted:
        console.print("[green]Saved.[/]")
    else:
        console.print("Saved. TracPilot won't start new applications on Trac.")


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
        command = (
            "irm https://claude.ai/install.ps1 | iex"
            if sys.platform == "win32"
            else "curl -fsSL https://claude.ai/install.sh | bash"
        )
        console.print(
            "Claude Code isn't installed yet. Leave this window open, then:\n"
            "  1. Open a new terminal window, paste this and press Enter:\n"
            f"     [bold]{command}[/]\n"
            "  2. Open another new window, type [bold]claude[/], press Enter and sign in with your "
            "Claude subscription.\n"
            "  3. Come back here."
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


def _guide(settings: Settings, layout: paths.DataLayout | None, say: Callable[[str], None]):
    """Claude, to choose clicks on pages of Trac that TracPilot doesn't know."""
    from tracpilot.drafting.backends.base import make_backend
    from tracpilot.profile.models import load_profile
    from tracpilot.trac import find_way

    if layout is None or not settings.trac_browser.claude_finds_way:
        return None

    def spent() -> float:
        with db.open_db(layout.db_path) as conn:
            return db.api_spend_this_month(conn)

    def used(generation) -> None:
        with db.open_db(layout.db_path) as conn:
            db.record_usage(conn, generation, "find_way")

    return find_way.Guide(
        make_backend(settings, spent_this_month=spent),
        model=settings.models.drafter,
        private=find_way.private_words(load_profile(layout.profile_json)),
        say=say,
        on_usage=used,
    )


@contextmanager
def _signed_in_trac(
    settings: Settings,
    layout: paths.DataLayout | None,
    note: str,
    headed: bool | None = None,
    notify: Callable[[str], None] | None = None,
):
    """A browser signed in to Trac with the keychain credentials; yields a Navigator."""
    from playwright.sync_api import Error as BrowserError

    from tracpilot.trac import saved_login, session

    headed = settings.trac_browser.visible if headed is None else headed
    record = _event_recorder(layout, note)
    with session.open_context(headed=headed) as context:
        page = session.first_page(context)
        nav = session.Navigator.for_run(
            page, settings, headed=headed, notify=notify or console.print, on_event=record
        )
        nav.guide = _guide(settings, layout, lambda m: console.print(m, markup=False))
        try:
            session.ensure_logged_in(nav)
        except (
            session.BlockDetected,
            session.LoginFailed,
            session.CredentialsMissing,
            session.SiteChanged,
        ) as exc:
            raise TracUnavailable(str(exc)) from exc
        try:
            yield nav
            saved_login.save(context, new_login=False)  # Trac may have renewed the cookie
        except BrowserError as exc:  # window closed, network down ...
            raise TracUnavailable(
                f"the browser stopped responding ({str(exc).splitlines()[0]}). What was already "
                "downloaded is kept; run the command again to carry on."
            ) from exc


@contextmanager
def _public_browser(
    settings: Settings,
    layout: paths.DataLayout | None,
    note: str,
    headed: bool | None = None,
    notify: Callable[[str], None] | None = None,
):
    """A browser for the public job board; no Trac sign-in."""
    from tracpilot.trac import session

    headed = settings.trac_browser.visible if headed is None else headed
    record = _event_recorder(layout, note)
    with session.open_context(headed=headed) as context:
        yield session.Navigator.for_run(
            session.first_page(context),
            settings,
            headed=headed,
            notify=notify or console.print,
            on_event=record,
        )


def _import_from_trac(
    settings: Settings,
    layout: paths.DataLayout,
    *,
    reimport: bool = False,
    headed: bool | None = None,
) -> list:
    """Download submitted applications; returns what was imported (raises TracUnavailable)."""
    from tracpilot.trac import past_applications
    from tracpilot.trac.session import BlockDetected, SiteChanged

    console.print(
        "Opening Trac to download your submitted applications (read-only; nothing on Trac "
        "is changed). This takes a little while: TracPilot waits a few seconds between pages."
    )
    with (
        _signed_in_trac(settings, layout, "import past applications", headed) as nav,
        db.open_db(layout.db_path) as conn,
    ):
        try:
            imported = past_applications.import_submitted_applications(
                nav,
                layout,
                conn,
                reimport=reimport,
                progress=lambda msg: console.print(f"  {msg}"),
            )
        except (BlockDetected, SiteChanged, past_applications.DownloadFailed) as exc:
            raise TracUnavailable(str(exc)) from exc
    docs = sum(len(i.documents) for i in imported)
    console.print(f"[green]Downloaded {len(imported)} applications[/] ({docs} documents).")
    unreadable = [i for i in imported if not i.text_chars]
    if unreadable:
        console.print(
            f"[yellow]Note:[/] no text could be read from {len(unreadable)} of them, so they "
            "won't be used for your profile."
        )
    return imported


def _has_trac_credentials() -> bool:
    try:
        return secrets.has_secret(secrets.SecretKey.TRAC_EMAIL) and secrets.has_secret(
            secrets.SecretKey.TRAC_PASSWORD
        )
    except secrets.KeychainError:
        return False


SOURCES_INTRO = """\
Your details (employment, qualifications, registration, referees...) can come from:

  1. Applications you have already submitted on Trac. TracPilot downloads them and their
     documents (read-only) and uses the most recent ones. Best if you've applied before:
     no CV needed, and new certifications in later applications are picked up automatically.
  2. A CV, or a folder with your CV and documents (certificates, course records, notes).
  3. Both.
"""


def _review_pending(asker, profile, layout) -> None:
    from tracpilot.profile import builder

    pending = builder.load_pending(layout)
    if not pending:
        return
    asker.say(
        f"\n[bold]{len(pending)} details in your newer applications differ from your "
        "profile.[/] Choose which to use."
    )
    remaining = []
    for change in pending:
        asker.say(change.describe())
        answer = asker.choice("Use the new value?", ["yes", "no", "later"], "yes")
        if answer == "yes":
            builder.apply_change(profile, change)
        elif answer == "later":
            remaining.append(change)
    builder.save_pending(layout, remaining)


def _step_profile(documents: Path | None) -> None:
    from tracpilot.config import ProfileSources
    from tracpilot.drafting.backends.base import BackendError, make_backend
    from tracpilot.profile import builder, review, sources
    from tracpilot.profile.models import load_profile, save_profile
    from tracpilot.trac import saved_login

    console.rule("Your profile")
    layout, settings = _settings_for_edit()
    asker = review.RichAsker(console)
    existing = load_profile(layout.profile_json)
    chosen = settings.profile_sources

    if existing is not None and not Confirm.ask(
        "You already have a profile. Read your sources again for anything new? (No just lets "
        "you review it.)",
        default=True,
    ):
        profile = existing
        _review_pending(asker, profile, layout)
        flagged: set[str] = set()
    else:
        console.print(SOURCES_INTRO)
        default = (
            "3"
            if chosen.past_applications and chosen.documents
            else ("1" if chosen.past_applications else "2")
        )
        if documents is not None:
            default = "3" if chosen.past_applications else "2"
        choice = Prompt.ask("Which?", choices=["1", "2", "3"], default=default)
        chosen = ProfileSources(
            past_applications=choice in ("1", "3"),
            documents=choice in ("2", "3"),
            recent_applications=chosen.recent_applications,
        )
        settings.profile_sources = chosen
        save_settings(settings, layout.settings_file)

        if chosen.documents:
            have = any(layout.cv.glob("*")) or any(layout.context.glob("*"))
            while True:
                if documents is None:
                    hint = " (Enter to keep the ones you added before)" if have else ""
                    answer = (
                        Prompt.ask(f"Path to your CV file or documents folder{hint}", default="")
                        .strip()
                        .strip('"')
                    )
                    if not answer:
                        break
                    documents = Path(answer).expanduser()
                if documents.exists():
                    copied = sources.add_documents(layout, documents)
                    console.print(f"Copied {len(copied)} files into {layout.root}.")
                    break
                err.print(f"[red]{documents} doesn't exist.[/]")
                documents = None

        import_failed = False
        if chosen.past_applications:
            with db.open_db(layout.db_path) as conn:
                have = len(sources.application_sources(layout, conn, 1000))
            if have and not Confirm.ask(
                f"You already have {have} applications downloaded. Open Trac to check for more? "
                "(Say yes if the last download was interrupted.)",
                default=saved_login.info() is not None,
            ):
                console.print("Using the applications already downloaded.")
            elif not _has_trac_credentials():
                err.print(
                    "[yellow]Your Trac login isn't saved yet, so past applications can't "
                    "be downloaded. Run `tracpilot setup --only trac` first.[/]"
                )
            else:
                try:
                    _import_from_trac(settings, layout)
                except TracUnavailable as exc:
                    import_failed = True
                    err.print(f"[red]Couldn't download your applications:[/] {exc}")

        with db.open_db(layout.db_path) as conn:
            found = sources.gather(layout, conn, settings)
            if not found:
                err.print(
                    "Your other settings are saved. To try again, run "
                    "`tracpilot setup --only profile`."
                    if import_failed
                    else "[red]No sources to build your profile from yet.[/] Add a CV or "
                    "documents, or save your Trac login and try again."
                )
                raise typer.Exit(1)
            console.print("Building your profile from:")
            for src in found:
                console.print(f"  - {src.label}")
            backend = make_backend(settings, spent_this_month=lambda: db.api_spend_this_month(conn))
            with console.status(
                "Reading your sources with Claude (this can take a few minutes)..."
            ):
                try:
                    incoming = builder.extract_profile(
                        backend, found, on_usage=lambda g: db.record_usage(conn, g, "profile")
                    )
                except BackendError as exc:
                    err.print(f"[red]{exc}[/]")
                    err.print("Check Claude access with `tracpilot setup --only claude`.")
                    raise typer.Exit(1) from None
        sources.write_summary(layout, found)
        flagged = builder.flagged_paths(incoming, found)

        if existing is None:
            profile = incoming
        else:
            profile, applied, pending = builder.merge(existing, incoming, "your sources")
            for line in applied:
                console.print(f"  [green]+[/] {line}")
            builder.add_pending(layout, pending)
            _review_pending(asker, profile, layout)
        if flagged:
            console.print(
                f"[yellow]{len(flagged)} details couldn't be found word for word in your "
                "sources. They're marked [!] below; please check them.[/]"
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
            "review screen, or rerun `tracpilot setup --only profile`."
        )


_SETTINGS_STEPS = {
    SetupStep.filters: "Job searches",
    SetupStep.writing: "Writing",
    SetupStep.notifications: "Notifications",
    SetupStep.schedule: "Schedule",
    SetupStep.submission: "Sending applications",
}


def _store_mail_password() -> bool:
    key = secrets.SecretKey.SMTP_PASSWORD
    try:
        if secrets.has_secret(key) and not Confirm.ask(
            "A mail password is already in the keychain. Replace it?", default=False
        ):
            return True
        value = Prompt.ask("Mail password (hidden as you type)", password=True)
        if value:
            secrets.set_secret(key, value)
        return bool(value)
    except secrets.KeychainError as exc:
        err.print(f"[red]{exc}[/]")
        return False


def _step_settings(step: SetupStep) -> None:
    import smtplib

    from playwright.sync_api import Error as BrowserError

    from tracpilot import notify, setup_steps
    from tracpilot.profile.review import RichAsker
    from tracpilot.trac import session

    console.rule(_SETTINGS_STEPS[step])
    layout, settings = _settings_for_edit()
    asker = RichAsker(console)

    def test_email() -> str:
        try:
            notify.email(settings.notifications.email, "TracPilot test", "Email works.")
        except (OSError, smtplib.SMTPException) as exc:
            return f"The email couldn't be sent ({type(exc).__name__}). Check the details."
        return "Sent. Check your inbox."

    if step is SetupStep.filters:
        setup_steps.step_filters(
            asker,
            settings,
            lambda: _public_browser(settings, layout, "tracpilot setup"),
            (BrowserError, session.BlockDetected, session.SiteChanged, lock.AlreadyRunning),
        )
    elif step is SetupStep.writing:
        setup_steps.step_writing(asker, settings)
    elif step is SetupStep.notifications:
        setup_steps.step_notifications(asker, settings, _store_mail_password, test_email)
    elif step is SetupStep.schedule:
        wanted = setup_steps.step_schedule(asker, settings)
        try:
            if wanted:
                scheduler.install(settings.schedule)
            else:
                scheduler.remove()
            settings.schedule.enabled = wanted
        except scheduler.ScheduleError as exc:
            err.print(f"[red]{exc}[/] Try `tracpilot schedule on` later.")
    else:
        setup_steps.step_submission(asker, settings)
    save_settings(settings, layout.settings_file)
    console.print("[green]Saved.[/]")


def _summary() -> None:
    layout, s = _settings_for_edit()
    console.rule("Summary")
    rows = [
        ("Data folder", str(layout.root)),
        ("Claude", "Claude Code" if s.backend == "claude_code" else "API key"),
        ("Job searches", ", ".join(f.name for f in s.filters) or "none yet"),
        (
            "Runs",
            "every day at " + ", ".join(s.schedule.times) if s.schedule.enabled else "by hand",
        ),
        ("Sending", "automatic" if s.auto_submit else "after you approve"),
        ("Starting applications", "yes" if s.trac_privacy_accepted else "no: privacy not accepted"),
        ("Email", s.notifications.email.to_address if s.notifications.email else "off"),
    ]
    for name, value in rows:
        console.print(f"[bold]{name}:[/] {value}", highlight=False)


@app.command()
def setup(
    data_dir: Path | None = typer.Option(
        None, "--data-dir", help="Use this data folder without asking.", file_okay=False
    ),
    only: list[SetupStep] | None = typer.Option(
        None,
        "--only",
        help=f"Run only these steps (repeatable): {', '.join(SetupStep)}.",
    ),
    documents: Path | None = typer.Option(
        None, "--documents", "--cv", help="Use this CV file or documents folder without asking."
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
    if SetupStep.trac in steps:
        _step_trac()
    if SetupStep.privacy in steps:
        _step_privacy()
    if SetupStep.profile in steps:
        try:
            _step_profile(documents)
        except typer.Exit:
            if only:
                raise
            console.print("Your profile isn't finished. The other steps can still be done now.")
    for step in (s for s in _SETTINGS_STEPS if s in steps):
        _step_settings(step)
    if only:
        console.print("Next: run [bold]tracpilot doctor[/] to check everything.")
        return
    _summary()
    doctor_cmd(rebuild_index=False, offline=False)


# --------------------------------------------------------------------------- pipeline stubs


@app.command()
def run(
    dry_run: bool = typer.Option(False, "--dry-run", help="Search and draft, never submit."),
    headed: bool | None = typer.Option(
        None, "--headed/--headless", help="Show the browser window (default: your setting)."
    ),
    limit: int | None = typer.Option(None, "--limit", min=0, help="Max jobs to draft."),
    job: str | None = typer.Option(None, "--job", help="Only this job: its vacancy number."),
    delay: int = typer.Option(0, "--delay", hidden=True, min=0, help="Wait up to N minutes."),
) -> None:
    """Run the daily pipeline now."""
    import random
    import time

    from tracpilot import notify
    from tracpilot import run as pipeline
    from tracpilot.drafting.backends.base import make_backend

    layout = _layout_or_exit()
    _, settings = _settings_for_edit()
    if job and not job.isdigit():
        err.print("[red]Give the vacancy number, as shown in the advert's address.[/]")
        raise typer.Exit(2)
    if delay:
        time.sleep(random.uniform(0, delay * 60))

    def make(conn: sqlite3.Connection, say: Callable[[str], None]) -> pipeline.Pipeline:
        def alert(message: str) -> None:  # something only the applicant can do, now
            say(message)
            if settings.notifications.desktop:
                notify.desktop("TracPilot needs you", message)

        return pipeline.Pipeline(
            layout=layout,
            settings=settings,
            conn=conn,
            public=lambda: _public_browser(settings, layout, "tracpilot run", headed, alert),
            trac=lambda: _signed_in_trac(settings, layout, "tracpilot run", headed, alert),
            backend=make_backend(settings, spent_this_month=lambda: db.api_spend_this_month(conn)),
            say=say,
            dry_run=dry_run,
            limit=limit,
            only=job,
        )

    try:
        report = pipeline.run(
            layout,
            settings,
            make,
            lambda m: console.print(m, markup=False, highlight=False),
            lambda title, r: notify.report(settings, title, r.summary, r.full),
            dry_run=dry_run,
        )
    except lock.AlreadyRunning as exc:
        err.print(f"[yellow]{exc}[/]")
        raise typer.Exit(1) from None
    for line in report.news:
        console.print(f"  {line}", markup=False)
    if report.status not in (db.RunStatus.SUCCESS, db.RunStatus.PARTIAL):
        raise typer.Exit(1)


@app.command()
def review() -> None:
    """Open the local web app: review queue, dashboard and insights."""
    import webbrowser

    from tracpilot.web import server

    layout = _layout_or_exit()

    def ready(link: str) -> None:
        console.print("TracPilot is open in your browser. Press Ctrl+C here to close it.")
        if not webbrowser.open(link):
            console.print(f"Open this link yourself (it works once): {link}", soft_wrap=True)

    def trac(notify: Callable[[str], None]):
        settings = load_settings(layout.settings_file)
        return _signed_in_trac(settings, layout, "tracpilot review", notify=notify)

    with lock.marked(paths.review_lock_file()):
        server.serve(layout, ready, trac)


@app.command("dashboard", hidden=True)
def dashboard() -> None:
    """Alias for `review`."""
    review()


@app.command("import-applications")
def import_applications(
    reimport: bool = typer.Option(False, "--all", help="Download every application again."),
    no_profile: bool = typer.Option(
        False, "--no-profile", help="Only download; don't update the profile."
    ),
    headed: bool | None = typer.Option(
        None, "--headed/--headless", help="Show the browser window (default: your setting)."
    ),
) -> None:
    """Download your submitted Trac applications and update your profile from new ones."""
    from tracpilot.drafting.backends.base import BackendError, make_backend
    from tracpilot.profile.models import load_profile
    from tracpilot.run import refresh_profile

    layout = _layout_or_exit()
    settings, _ = _trac_context()
    if not _has_trac_credentials():
        err.print("Save your Trac login first: `tracpilot setup --only trac`.")
        raise typer.Exit(1)
    try:
        imported = _import_from_trac(settings, layout, reimport=reimport, headed=headed)
    except TracUnavailable as exc:
        err.print(f"[red]Couldn't download your applications:[/] {exc}")
        raise typer.Exit(1) from None
    if no_profile or not imported:
        return
    if load_profile(layout.profile_json) is None:
        console.print("Next: build your profile with [bold]tracpilot setup --only profile[/].")
        return
    with db.open_db(layout.db_path) as conn:
        backend = make_backend(settings, spent_this_month=lambda: db.api_spend_this_month(conn))
        with console.status("Checking the new applications for updated details..."):
            try:
                result = refresh_profile(
                    backend, layout, conn, settings, [i.application_id for i in imported]
                )
            except BackendError as exc:
                err.print(f"[red]{exc}[/]")
                raise typer.Exit(1) from None
    if result is None:
        return
    for line in result.applied:
        console.print(f"  [green]+[/] {line}")
    if not result.applied:
        console.print("No new details found.")
    if result.pending:
        console.print(
            f"[yellow]{len(result.pending)} details differ from your profile.[/] Review them "
            "with [bold]tracpilot setup --only profile[/]."
        )


@app.command("sync-status")
def sync_status() -> None:
    """Reconcile application statuses from your Trac account now."""
    from tracpilot.reconcile import sync
    from tracpilot.storage import records
    from tracpilot.trac import past_applications, session

    layout = _layout_or_exit()
    settings = load_settings(layout.settings_file)
    try:
        with _signed_in_trac(settings, layout, "tracpilot sync-status") as nav:
            rows = past_applications.list_applications(nav)
    except (TracUnavailable, session.BlockDetected) as exc:
        err.print(f"[red]Couldn't check Trac:[/] {exc}")
        raise typer.Exit(1) from None
    if not rows:
        err.print("[red]Trac showed no applications.[/] Nothing was changed.")
        raise typer.Exit(1)
    with db.open_db(layout.db_path) as conn:
        sync.sync_from_imports(layout, conn)
        result = sync.sync_rows(conn, rows)
        records.write(layout, conn)
    console.print(
        f"Checked {len(rows)} applications: {result.added} added, {len(result.changed)} changed."
    )
    for line in result.changed:
        console.print(f"  {line}")
    if result.unknown:
        console.print(
            f"Unknown wording: {', '.join(result.unknown)}. Run `tracpilot review` to say what "
            "it means."
        )


@app.command()
def insights() -> None:
    """Run the outcome analysis now and update the playbook."""
    from tracpilot.drafting.backends.base import BackendError, make_backend
    from tracpilot.insights import analyst
    from tracpilot.reconcile import sync

    layout = _layout_or_exit()
    _, settings = _settings_for_edit()
    with db.open_db(layout.db_path) as conn:
        sync.sync_from_imports(layout, conn)
        backend = make_backend(settings, spent_this_month=lambda: db.api_spend_this_month(conn))
        try:
            with console.status("Reading your past applications. This takes a few minutes..."):
                result = analyst.run(
                    backend,
                    layout,
                    conn,
                    settings,
                    on_usage=lambda g: db.record_usage(conn, g, "insights"),
                )
        except BackendError as exc:
            err.print(f"[red]{exc}[/]")
            raise typer.Exit(1) from None
    if result is None:
        console.print("There isn't enough to learn from yet: it needs at least 3 applications.")
        return
    console.print(result.summary, markup=False)
    console.print(
        ("The playbook was updated." if result.changed else "The playbook stays as it is.")
        + (f" {result.suggestions} suggestions wait for you." if result.suggestions else "")
        + " Open `tracpilot review` and choose Insights to see it."
    )


@app.command()
def submit(
    job: str | None = typer.Option(
        None,
        "--id",
        help="Only this job: its vacancy number, as shown in the review page's address.",
    ),
    fill_only: bool = typer.Option(
        False, "--fill-only", help="Fill in and save the form on Trac, but don't submit it."
    ),
) -> None:
    """Submit all approved drafts."""
    from tracpilot import submission
    from tracpilot.storage import records
    from tracpilot.trac import session

    layout = _layout_or_exit()
    settings = load_settings(layout.settings_file)
    with db.open_db(layout.db_path) as conn:
        ready = [r for r in submission.approved_applications(conn) if job in (None, r["trac_ref"])]
        if not ready:
            err.print(
                f"Job {job} isn't approved." if job else "No approved applications.",
                "Approve it in `tracpilot review` first.",
            )
            raise typer.Exit(1)
        left = submission.left_for_now(conn, settings)
        if not fill_only and len(ready) > left:
            console.print(f"[yellow]Only {left} more can be sent now (your daily limit).[/]")
            ready = ready[:left]
            if not ready:
                raise typer.Exit(1)
        problems = 0
        try:
            with _signed_in_trac(settings, layout, "tracpilot submit") as nav:
                for row in ready:
                    console.print(f"[bold]{row['title']}[/], {row['trust']}")
                    outcome = submission.submit_one(
                        nav,
                        layout,
                        conn,
                        row["trac_ref"],
                        lambda m: console.print(f"  {m}"),
                        send=not fill_only,
                        wait_seconds=settings.trac_browser.security_check_wait_minutes * 60,
                    )
                    good = outcome.result in ("sent", "filled")
                    records.write(layout, conn)
                    problems += not good
                    console.print(f"  [{'green' if good else 'red'}]{outcome.message}[/]")
        except (TracUnavailable, session.BlockDetected) as exc:
            err.print(f"[red]Stopped:[/] {exc}")
            raise typer.Exit(1) from None
    if problems:
        raise typer.Exit(1)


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
    from tracpilot.trac import saved_login, session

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
                console.print("Sign in in the browser window. It closes by itself afterwards.")
                if not session.wait_for_manual_login(nav):
                    err.print("[red]The window closed or time ran out before you signed in.[/]")
                    raise typer.Exit(1)
        except session.BlockDetected as exc:
            err.print(f"[red]{exc}[/]")
            raise typer.Exit(1) from None
        except (session.LoginFailed, session.CredentialsMissing, session.SiteChanged) as exc:
            err.print(f"[red]{exc}[/]")
            raise typer.Exit(1) from None
    kept = saved_login.info()
    if kept:
        console.print(
            "[green]Login saved in the keychain[/] "
            f"(signed in {saved_login.ago(kept.signed_in_at)})."
            " The next run reuses it if Trac still accepts it."
        )
    else:
        console.print("[yellow]The login couldn't be saved; the next run signs in again.[/]")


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


@app.command("dev-read-job", hidden=True)
def dev_read_job(
    vacancy: str = typer.Argument(..., help="Vacancy number, or the advert's address."),
) -> None:
    """Developer tool: read one advert, its documents and its start questions. Changes nothing
    on Trac. An advert's healthjobsuk.com address is read without signing in to Trac."""
    from tracpilot import db
    from tracpilot.profile import answers
    from tracpilot.profile.models import load_profile
    from tracpilot.trac import job_page, session, start_questions
    from tracpilot.trac.form_reader import FormSchema
    from tracpilot.trac.search import vacancy_id_from_url
    from tracpilot.trac.selectors import ADVERT_URL_TEMPLATE, SEARCH_BASE_URL

    vacancy_id = vacancy if vacancy.isdigit() else vacancy_id_from_url(vacancy)
    if vacancy_id is None:
        err.print("[red]Give the vacancy number or the advert's address.[/]")
        raise typer.Exit(2)
    layout = paths.require_layout()
    settings = load_settings(layout.settings_file)
    public = vacancy.startswith(SEARCH_BASE_URL)
    url = vacancy if public else ADVERT_URL_TEMPLATE.format(vacancy_id=vacancy_id)
    opened = _public_browser if public else _signed_in_trac
    form = FormSchema()
    try:
        with (
            opened(settings, layout, "read a job") as nav,
            db.open_db(layout.db_path) as conn,
        ):
            advert, folder, failed = job_page.fetch_job(nav, layout, conn, url)
            if not public:
                nav.goto(url)
                form = start_questions.read_start_form(nav.page.content())
    except (TracUnavailable, session.BlockDetected, job_page.NotAnAdvert) as exc:
        err.print(f"[red]Couldn't read the job:[/] {exc}")
        raise typer.Exit(1) from None
    essential = sum(c.essential for c in advert.criteria)
    console.print(f"[bold]{advert.title}[/], {advert.employer}")
    console.print(
        f"{essential} essential and {len(advert.criteria) - essential} desirable criteria; "
        f"{len(advert.documents) - len(failed)} of {len(advert.documents)} documents downloaded."
    )
    profile = load_profile(layout.profile_json)
    if form.fields and profile:
        found = start_questions.answer(
            form, profile, answers.load(layout.answers_json), privacy_accepted=False
        )
        console.print(f"Start questions: {len(found.values)} answered from the profile.")
        for item in found.questions:
            console.print(f"  To ask: {item.label}")
    elif not form.fields and not public:
        console.print("No start questions shown (closed, or already started on Trac).")
    console.print(f"Saved in {folder}")


@app.command("dev-read-form", hidden=True)
def dev_read_form(
    application_id: str = typer.Argument(..., help="Application ID of a draft on Trac."),
) -> None:
    """Developer tool: open every section of a draft application and record its questions.
    Types, saves and submits nothing."""
    from tracpilot.trac import form_reader, session

    if not application_id.isdigit():
        err.print("[red]Give the application ID (a number).[/]")
        raise typer.Exit(2)
    layout = paths.require_layout()
    settings = load_settings(layout.settings_file)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    folder = Path("tests/fixtures/raw").resolve() / f"form-{application_id}-{stamp}"
    try:
        with _signed_in_trac(settings, layout, "read a form") as nav:

            def record(name: str, title: str, count: int) -> None:
                session.save_evidence(nav.page, folder, name)
                console.print(f"  {title}: {count} questions")

            schema, failed = form_reader.walk_application(nav, application_id, record)
            page = nav.page.content()
    except (TracUnavailable, session.BlockDetected, form_reader.FormNotShown) as exc:
        err.print(f"[red]Couldn't read the form:[/] {exc}")
        raise typer.Exit(1) from None
    # With its job too, so the application can be drafted from it.
    jobs = [j.parent for j in layout.applications.glob("*/job.json")]
    jobs = [j for j in jobs if j.name.rpartition("_")[2] in page]
    for target in [folder, *(jobs if len(jobs) == 1 else [])]:
        paths.atomic_write_text(
            target / "form_schema.json", schema.model_dump_json(indent=2) + "\n"
        )
    console.print(
        f"[green]Read {len(schema.sections)} sections, {len(schema.fields)} questions.[/] "
        f"Saved in {folder} (git-ignored; contains personal data)."
    )
    if failed:
        err.print(f"[red]Didn't open:[/] {', '.join(failed)}")
        raise typer.Exit(1)


@app.command("dev-draft", hidden=True)
def dev_draft(
    vacancy_id: str = typer.Argument(..., help="Vacancy number of a job already read."),
) -> None:
    """Developer tool: draft one application from saved files. Doesn't open Trac."""
    from tracpilot import db
    from tracpilot.drafting import drafter
    from tracpilot.drafting.backends.base import BackendError, make_backend
    from tracpilot.insights import critic

    layout = paths.require_layout()
    settings = load_settings(layout.settings_file)
    try:
        with db.open_db(layout.db_path) as conn:
            backend = make_backend(settings, spent_this_month=lambda: db.api_spend_this_month(conn))
            with console.status("Drafting. This takes a few minutes..."):
                written = critic.write_and_review(
                    backend,
                    layout,
                    conn,
                    settings,
                    vacancy_id,
                    on_usage=lambda g, purpose: db.record_usage(conn, g, purpose),
                )
            draft = written.draft
            critic.save(layout, conn, written)
            folder = drafter.job_folder(layout, vacancy_id)
    except (drafter.CannotDraft, BackendError) as exc:
        err.print(f"[red]Couldn't draft it:[/] {exc}")
        raise typer.Exit(1) from None
    words = len(draft.supporting_statement.split())
    console.print(f"[bold]{draft.job_title}[/]: {words}-word statement.")
    console.print(
        f"{len(draft.missing_info)} questions for you, {len(draft.problems)} points to check."
    )
    if draft.review:
        console.print(f"Review score: {draft.review.overall} out of 5.")
    if written.warning:
        console.print(f"[yellow]{written.warning}[/]")
    if not draft.form_was_read:
        console.print("This job's form hasn't been read yet, so only the statement was drafted.")
    console.print(f"Saved in {folder / 'draft.md'}")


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
    layout, settings = _settings_for_edit()
    try:
        if action is ScheduleAction.on:
            scheduler.install(settings.schedule)
        elif action is ScheduleAction.off and not scheduler.remove():
            console.print("There was no schedule.")
        there = scheduler.installed()
    except scheduler.ScheduleError as exc:
        err.print(f"[red]{exc}[/]")
        raise typer.Exit(1) from None
    if action is not ScheduleAction.show and settings.schedule.enabled != there:
        settings.schedule.enabled = there
        save_settings(settings, layout.settings_file)
    console.print(_schedule_line(settings, there))


def _schedule_line(settings: Settings, there: bool) -> str:
    if not there:
        return "[bold]Next scheduled run:[/] not scheduled (`tracpilot schedule on`)"
    plan = settings.schedule
    offset = f", up to {plan.random_offset_minutes} minutes later"
    return (
        f"[bold]Next scheduled run:[/] {scheduler.next_run(plan):%A %H:%M}"
        f"{offset if plan.random_offset_minutes else ''} (every day at {', '.join(plan.times)})"
    )


@app.command()
def uninstall(
    keep_data: bool = typer.Option(False, "--keep-data", help="Keep the data folder."),
    yes: bool = typer.Option(False, "--yes", help="No prompts (keeps data unless --delete-data)."),
    delete_data: bool = typer.Option(False, "--delete-data", help="With --yes, delete data too."),
    by_script: bool = typer.Option(False, "--by-script", hidden=True),
) -> None:
    """Remove TracPilot completely from this computer."""
    from tracpilot import uninstall as remover

    if keep_data and delete_data:
        err.print("[red]Choose --keep-data or --delete-data, not both.[/]")
        raise typer.Exit(2)
    if not yes and not Confirm.ask(
        "Remove TracPilot from this computer: its schedule, saved passwords, browser and settings?",
        default=False,
    ):
        console.print("Nothing was removed.")
        raise typer.Exit(4)
    root = paths.read_data_dir()  # recorded in a file that is about to go
    layout = paths.DataLayout(root) if root and root.is_dir() else None
    delete = delete_data
    if layout and not yes and not keep_data and not delete_data:
        console.print(
            f"\nYour CV, profile and every application are in {layout.root}. Deleting them can't"
            " be undone."
        )
        delete = Confirm.ask("Delete them too?", default=False)
    if layout and delete and not yes and Confirm.ask("Save a zip of them on your Desktop first?"):
        import platformdirs

        name = f"tracpilot-backup-{datetime.now():%Y%m%d-%H%M%S}.zip"
        dest = Path(platformdirs.user_desktop_dir()) / name
        _export_zip(layout, dest)
        console.print(f"Saved {dest}")

    result = remover.Checklist()
    remover.clean(result)
    if layout and delete:
        try:
            left = remover.remove_data(layout)
            result.removed.append(f"Your data in {layout.root}")
            if left:
                result.kept.append(f"{layout.root}: files that aren't TracPilot's")
        except OSError as exc:
            result.failed.append(f"Your data in {layout.root}: {exc}")
    elif layout:
        result.kept.append(f"Your data in {layout.root}")
    result.kept.append("uv and Claude Code, which other programs may use")
    if by_script:
        pass  # the script removes the program once this has ended
    elif remover.installed_by_uv():
        try:
            result.removed.append(remover.remove_program())
        except (OSError, RuntimeError) as exc:
            result.failed.append(f"The program: {exc}")
    else:
        result.kept.append("the program, because it wasn't installed by the installer")

    for title, style, items in (
        ("Removed", "green", result.removed),
        ("Kept", "yellow", result.kept),
        ("Couldn't be removed", "red", result.failed),
    ):
        if items:
            console.print(f"[bold {style}]{title}:[/]")
            for item in items:
                console.print(f"  - {item}", markup=False)
    if result.failed:
        raise typer.Exit(1)


@app.command("self-update")
def self_update() -> None:
    """Upgrade TracPilot to the latest release."""
    from tracpilot import uninstall as remover

    if not remover.installed_by_uv():
        err.print("This copy wasn't installed by the installer. Update it where it came from.")
        raise typer.Exit(1)
    if lock.holder(paths.lock_file()) or lock.holder(paths.review_lock_file()):
        err.print("[yellow]TracPilot is working. Close it or wait for the run to finish first.[/]")
        raise typer.Exit(1)
    console.print("Updating TracPilot...")
    raise typer.Exit(remover.update())


# --------------------------------------------------------------------------- status


@app.command()
def status() -> None:
    """Last run result, queue counts and next scheduled run."""
    layout = _layout_or_exit()
    with db.open_db(layout.db_path) as conn:
        last = db.last_run(conn)
        counts = db.queue_counts(conn)
        summary = db.session_summary(conn)
        imports = len(db.recent_imports(conn))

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
    from tracpilot.profile import builder
    from tracpilot.trac import saved_login

    kept = saved_login.info()
    if kept:
        console.print(
            f"[bold]Trac login:[/] saved; signed in {saved_login.ago(kept.signed_in_at)}, "
            f"last worked {saved_login.ago(kept.last_worked_at)}"
        )
    pending = builder.load_pending(layout)
    if pending:
        console.print(
            f"[bold yellow]Profile:[/] {len(pending)} details from newer applications are "
            "waiting for you to accept or reject (`tracpilot setup --only profile`)."
        )
    if imports:
        console.print(f"[bold]Past applications downloaded:[/] {imports}")
    try:
        console.print(_schedule_line(load_settings(layout.settings_file), scheduler.installed()))
    except (scheduler.ScheduleError, SettingsError) as exc:
        console.print(f"[bold]Next scheduled run:[/] unknown ({exc})")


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
    from tracpilot.storage import records

    layout = _layout_or_exit()
    with db.open_db(layout.db_path) as conn:
        try:
            changed = db.set_application_status(
                conn, app_id, db.AppStatus(result.value), db.StatusSource.MANUAL
            )
            row = db.get_application(conn, app_id)
            records.write(layout, conn)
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
        from tracpilot.storage import records

        layout = _layout_or_exit()
        try:
            with lock.hold():
                count, kept, lost = records.rebuild(layout)
        except (lock.AlreadyRunning, OSError) as exc:
            err.print(f"[red]The index wasn't rebuilt:[/] {exc}")
            raise typer.Exit(1) from None
        console.print(f"[green]Rebuilt the index:[/] {count} applications.")
        if kept:
            console.print(f"The old one is kept as {kept.name}.")
        if lost:
            console.print(f"[yellow]Couldn't be read from the old one:[/] {', '.join(lost)}.")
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
    try:
        app()
    except lock.AlreadyRunning as exc:  # another window has the Trac browser
        err.print(f"[yellow]{exc}[/]")
        sys.exit(1)
