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

from tracpilot import __version__, db, doctor, paths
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

[dim]This version sets up the data folder only. The CV, Trac account, Claude access,
filters, notifications and schedule steps are added in later phases.[/]"""


@app.command()
def setup(
    data_dir: Path | None = typer.Option(
        None, "--data-dir", help="Use this data folder without asking.", file_okay=False
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Don't ask for confirmation."),
) -> None:
    """Interactive setup wizard. Safe to rerun; it edits existing settings."""
    console.print(Panel(WELCOME, title="TracPilot setup", expand=False))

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


@app.command()
def login(
    headed: bool = typer.Option(True, "--headed/--headless", help="Show the browser window."),
) -> None:
    """Open a browser so you can log in to Trac or clear an MFA/CAPTCHA step yourself."""
    _not_built("login", 2, "Trac session")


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
    console.print("[bold]Next scheduled run:[/] not scheduled (scheduling arrives in Phase 9)")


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
) -> None:
    """Check Python, browser, keychain, Claude access, Trac login, schedule and paths."""
    if rebuild_index:
        _not_built("doctor --rebuild-index", 8, "archive")
    results = doctor.run_checks()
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
