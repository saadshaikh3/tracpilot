"""The settings steps of the wizard, uninstall, and what the installer scripts promise."""

from __future__ import annotations

import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tests.browser import fixture_html, no_pause, offline_page
from tests.test_profile_review import ScriptedAsker
from tracpilot import cli, lock, paths, scheduler, secrets, setup_steps, uninstall
from tracpilot.config import FilterSet, Settings
from tracpilot.trac.session import Navigator

ROOT = Path(__file__).parent.parent


# --------------------------------------------------------------------------- setup steps


@contextmanager
def board():
    def site(request):
        if request.method == "POST":
            return 200, fixture_html("healthjobsuk/results_last_page.html")
        name = "search_medical_dental" if "/job_search/s" in request.url else "home"
        return 200, fixture_html(f"healthjobsuk/{name}.html")

    with offline_page(site) as page:
        yield Navigator(page, pause=no_pause, cookie_wait_ms=0)


def test_add_a_search_with_the_job_boards_own_names() -> None:
    settings = Settings()
    asker = ScriptedAsker(
        "add", "ED", "medical", "emergency; acute", "?", "Core Trainee; speciality doctor",
        "consultant", "bristol", "locum", False, "done", False,
    )  # fmt: skip
    setup_steps.step_filters(asker, settings, board, (OSError,))
    (made,) = settings.filters
    assert (made.name, made.sector) == ("ED", "Medical & Dental")
    assert made.keywords == ["emergency", "acute"] and made.grades == ["Consultant"]
    assert [x.place for x in made.locations] == ["Bristol"]
    assert made.excluded_keywords == ["locum"]
    said = " ".join(asker.said)
    assert "could be: Core Trainee (CT1/2); Core Trainee (CT3)" in said


def test_change_and_delete_searches_without_the_job_board() -> None:
    @contextmanager
    def down():
        raise OSError("no network")
        yield

    old = [FilterSet(name="A", sector="S", keywords=["x"]), FilterSet(name="B", sector="S")]
    settings = Settings(filters=old)
    asker = ScriptedAsker(
        "change", "A", "C", None, "-", None, None, None, True, None, None, "Bad Trust",
        "8a", "5", "-", "24", "5", "8a", "£40,000", "48", "delete", "B", "done", False,
    )  # fmt: skip
    setup_steps.step_filters(asker, settings, down, (OSError,))
    (made,) = settings.filters
    assert (made.name, made.keywords, made.exclude_trusts) == ("C", [], ["Bad Trust"])
    assert (made.band_min, made.band_max, made.salary_floor) == ("5", "8a", 40000)
    assert made.min_hours_before_closing == 48
    assert any("band_min is higher" in m for m in asker.said)


def test_writing_notifications_and_schedule() -> None:
    settings = Settings()
    setup_steps.step_writing(ScriptedAsker(None, "800", "900 to 500", "400-600"), settings)
    assert settings.writing.statement_min_words == 400
    asker = ScriptedAsker(True, True, "", "587", "me@x.org", "", "smtp.x.org", "465", "me@x.org")
    setup_steps.step_notifications(asker, settings, lambda: True, lambda: "Sent.")
    mail = settings.notifications.email
    assert (mail.host, mail.to_address, mail.use_starttls) == ("smtp.x.org", "me@x.org", False)
    assert "Sent." in asker.said
    assert setup_steps.step_schedule(ScriptedAsker(True, "25:00", "8:00; 20:00"), settings)
    assert settings.schedule.times == ["08:00", "20:00"]
    assert not setup_steps.step_schedule(ScriptedAsker(False), settings)


@pytest.mark.parametrize(("typed", "on"), [("yes", False), ("I UNDERSTAND", True)])
def test_auto_submit_needs_the_exact_words(typed: str, on: bool) -> None:
    settings = Settings()
    setup_steps.step_submission(ScriptedAsker("auto", typed), settings)
    assert settings.auto_submit is on
    setup_steps.step_submission(ScriptedAsker("review"), settings)
    assert not settings.auto_submit


def test_schedule_step_command(data_dir: Path, monkeypatch) -> None:
    run = CliRunner().invoke
    run(cli.app, ["setup", "--only", "data", "--data-dir", str(data_dir), "--yes"])
    installed = []
    monkeypatch.setattr(scheduler, "install", installed.append)
    result = run(cli.app, ["setup", "--only", "schedule"], input="y\n09:00\ny\n")
    assert result.exit_code == 0, result.output
    assert installed[0].times == ["09:00"]
    assert "enabled: true" in (data_dir / "config.yaml").read_text("utf-8")


# --------------------------------------------------------------------------- uninstall


@pytest.fixture
def installed(data_dir: Path, monkeypatch) -> paths.DataLayout:
    CliRunner().invoke(cli.app, ["setup", "--only", "data", "--data-dir", str(data_dir), "--yes"])
    secrets.set_secret(secrets.SecretKey.TRAC_PASSWORD, "x")
    secrets.set_long_secret(secrets.SecretKey.TRAC_SESSION, "y" * 2500)
    for folder in (paths.browser_profile_dir(), paths.log_dir() / "runs"):
        folder.mkdir(parents=True)
        (folder / "file").write_text("x")
    monkeypatch.setattr(uninstall, "remove_browser", lambda: True)
    monkeypatch.setattr(scheduler, "remove", lambda: True)
    monkeypatch.setattr(uninstall, "installed_by_uv", lambda: False)
    return paths.DataLayout(data_dir)


def test_uninstall_leaves_only_the_data(installed, memory_keyring, isolated_home) -> None:
    result = CliRunner().invoke(cli.app, ["uninstall", "--yes"])
    assert result.exit_code == 0, result.output
    assert memory_keyring.store == {}
    assert not isolated_home.exists() or list(isolated_home.iterdir()) == []
    assert installed.settings_file.exists() and "Kept" in result.output


def test_uninstall_can_delete_the_data_but_never_other_files(installed) -> None:
    (installed.root / "holiday.jpg").write_text("mine")
    result = CliRunner().invoke(cli.app, ["uninstall", "--yes", "--delete-data"])
    assert result.exit_code == 0, result.output
    assert [p.name for p in installed.root.iterdir()] == ["holiday.jpg"]


def test_uninstall_deletes_an_empty_data_folder(installed) -> None:
    CliRunner().invoke(cli.app, ["uninstall", "--yes", "--delete-data"])
    assert not installed.root.exists()


def test_uninstall_asks_first(installed, memory_keyring) -> None:
    result = CliRunner().invoke(cli.app, ["uninstall"], input="n\n")
    assert result.exit_code == 4 and memory_keyring.store and paths.app_config_file().exists()
    result = CliRunner().invoke(cli.app, ["uninstall"], input="y\nn\n")
    assert result.exit_code == 0 and installed.settings_file.exists()


def test_uninstall_reports_what_it_could_not_remove(installed, monkeypatch) -> None:
    def stuck() -> bool:
        raise scheduler.ScheduleError("Access is denied")

    monkeypatch.setattr(scheduler, "remove", stuck)
    result = CliRunner().invoke(cli.app, ["uninstall", "--yes"])
    assert result.exit_code == 1 and "Access is denied" in result.output
    assert not paths.app_config_file().exists()  # the rest was still done


def test_uninstall_stops_a_running_tracpilot() -> None:
    code = (
        "import time\nfrom tracpilot import lock, paths\n"
        "with lock.marked(paths.review_lock_file()):\n    print('up', flush=True); time.sleep(60)"
    )
    other = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
        assert other.stdout.readline().strip() == "up"
        assert lock.holder(paths.review_lock_file()) is not None
        assert uninstall.stop_running()
        assert lock.holder(paths.review_lock_file()) is None
        deadline = time.monotonic() + 10
        while other.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
        assert other.poll() is not None
    finally:
        other.kill()
    assert not uninstall.stop_running()


def test_self_update_needs_an_installed_copy() -> None:
    result = CliRunner().invoke(cli.app, ["self-update"])
    assert result.exit_code == 1 and "wasn't installed by the installer" in result.output


# --------------------------------------------------------------------------- scripts


def test_scripts_use_this_repository_and_parse() -> None:
    for name in ("install.sh", "install.ps1", "uninstall.sh", "uninstall.ps1", "README.md"):
        text = (ROOT / name).read_text("utf-8")
        assert uninstall.REPO in text, name
        assert text.isascii() or name == "README.md", name  # read in any code page
    if sys.platform != "win32":
        for name in ("install.sh", "uninstall.sh"):
            assert subprocess.run(["sh", "-n", str(ROOT / name)]).returncode == 0
        return
    for name in ("install.ps1", "uninstall.ps1"):
        script = (
            f"$e = $null; [void][Management.Automation.Language.Parser]::ParseFile('{ROOT / name}',"
            " [ref]$null, [ref]$e); $e.Count"
        )
        done = subprocess.run(
            ["powershell", "-NoProfile", "-Command", script], capture_output=True, text=True
        )
        assert done.stdout.strip() == "0", (name, done.stdout, done.stderr)
