from __future__ import annotations

import zipfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tracpilot import db, doctor, paths
from tracpilot.cli import EXIT_NOT_BUILT, app

runner = CliRunner()

SPEC_COMMANDS = [
    "setup",
    "run",
    "review",
    "import-applications",
    "sync-status",
    "insights",
    "submit",
    "status",
    "outcome",
    "login",
    "schedule",
    "doctor",
    "export",
    "uninstall",
    "self-update",
]


def _setup(data_dir: Path) -> paths.DataLayout:
    result = runner.invoke(app, ["setup", "--only", "data", "--data-dir", str(data_dir), "--yes"])
    assert result.exit_code == 0, result.output
    return paths.DataLayout(data_dir.resolve())


def test_help_lists_every_spec_command() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for name in SPEC_COMMANDS:
        assert name in result.output, name


def test_version() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.output.startswith("tracpilot ")


@pytest.mark.parametrize(
    "args",
    [
        ["run", "--dry-run"],
        ["review"],
        ["dashboard"],
        ["sync-status"],
        ["insights"],
        ["submit", "--id", "3"],
        ["schedule", "show"],
        ["uninstall", "--keep-data"],
        ["self-update"],
    ],
)
def test_unbuilt_commands_fail_loudly(args: list[str]) -> None:
    result = runner.invoke(app, args)
    assert result.exit_code == EXIT_NOT_BUILT
    assert "isn't built yet" in result.output


def test_setup_creates_and_reuses_data_folder(data_dir: Path) -> None:
    layout = _setup(data_dir)
    assert layout.missing_directories() == []
    assert layout.settings_file.exists()
    assert layout.db_path.exists()
    assert paths.read_data_dir() == data_dir.resolve()
    again = runner.invoke(app, ["setup", "--only", "data", "--data-dir", str(data_dir)])
    assert again.exit_code == 0
    assert "Reusing existing TracPilot data" in again.output


def test_setup_interactive_prompt(data_dir: Path) -> None:
    result = runner.invoke(app, ["setup", "--only", "data"], input=f"{data_dir}\n")
    assert result.exit_code == 0, result.output
    assert paths.read_data_dir() == data_dir.resolve()


def test_setup_asks_before_using_non_empty_folder(data_dir: Path) -> None:
    data_dir.mkdir()
    (data_dir / "holiday.jpg").write_text("x", encoding="utf-8")
    result = runner.invoke(
        app, ["setup", "--only", "data", "--data-dir", str(data_dir)], input="n\n"
    )
    assert result.exit_code == 1
    assert paths.read_data_dir() is None


def test_status_requires_setup() -> None:
    result = runner.invoke(app, ["status"])
    assert result.exit_code == 1
    assert "tracpilot setup" in result.output


def test_status_shows_counts(data_dir: Path) -> None:
    layout = _setup(data_dir)
    with db.open_db(layout.db_path) as conn:
        db.upsert_job(conn, "R1", title="Staff Nurse")
        run_id = db.start_run(conn)
        db.finish_run(conn, run_id, db.RunStatus.BLOCKED, "CAPTCHA shown; run tracpilot login")
    result = runner.invoke(app, ["status"])
    assert result.exit_code == 0, result.output
    assert "blocked" in result.output
    assert "CAPTCHA" in result.output
    assert "Queue" in result.output


def test_outcome(data_dir: Path) -> None:
    layout = _setup(data_dir)
    with db.open_db(layout.db_path) as conn:
        job_id, _ = db.upsert_job(conn, "R1", title="Staff Nurse")
        app_id = db.create_application(conn, job_id, db.AppStatus.SUBMITTED)
    result = runner.invoke(app, ["outcome", str(app_id), "interview"])
    assert result.exit_code == 0, result.output
    assert "Recorded" in result.output
    with db.open_db(layout.db_path) as conn:
        row = db.get_application(conn, app_id)
    assert (row["status"], row["status_source"]) == ("interview", "manual")

    assert runner.invoke(app, ["outcome", "999", "offer"]).exit_code == 1
    assert runner.invoke(app, ["outcome", str(app_id), "maybe"]).exit_code == 2


def test_export(data_dir: Path) -> None:
    layout = _setup(data_dir)
    (layout.profile / "profile.json").write_text("{}", encoding="utf-8")
    (layout.exports / "old.zip").write_text("x", encoding="utf-8")
    result = runner.invoke(app, ["export"])
    assert result.exit_code == 0, result.output
    [zip_path] = [p for p in layout.exports.glob("tracpilot-backup-*.zip")]
    with zipfile.ZipFile(zip_path) as zf:
        names = set(zf.namelist())
    assert {"profile/profile.json", "tracpilot.db", "config.yaml"} <= names
    assert not any(n.startswith("exports/") for n in names)


def test_doctor_reports_and_exits_nonzero_on_failure(monkeypatch) -> None:
    def fake_checks(probe_claude=False):
        return [
            doctor.Check("Python", doctor.Level.OK, "3.12"),
            doctor.Check("Data folder", doctor.Level.FAIL, "not set up", "Run `tracpilot setup`."),
        ]

    monkeypatch.setattr(doctor, "run_checks", fake_checks)
    result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 1
    assert "Data folder" in result.output
    assert "How to fix" in result.output


def test_doctor_rebuild_index_not_built() -> None:
    assert runner.invoke(app, ["doctor", "--rebuild-index"]).exit_code == EXIT_NOT_BUILT


def test_setup_trac_step_stores_credentials_in_keychain(data_dir: Path, memory_keyring) -> None:
    _setup(data_dir)
    result = runner.invoke(
        app, ["setup", "--only", "trac"], input="y\nnurse@example.org\nhunter2\n"
    )
    assert result.exit_code == 0, result.output
    assert memory_keyring.store[("tracpilot", "trac_email")] == "nurse@example.org"
    assert memory_keyring.store[("tracpilot", "trac_password")] == "hunter2"
    assert "hunter2" not in result.output
    for f in data_dir.rglob("*"):
        if f.is_file() and f.suffix in {".yaml", ".json", ".txt"}:
            assert "hunter2" not in f.read_text(encoding="utf-8", errors="ignore")
    # Rerun: declining to replace keeps what's stored.
    again = runner.invoke(app, ["setup", "--only", "trac"], input="n\n")
    assert again.exit_code == 0
    assert memory_keyring.store[("tracpilot", "trac_password")] == "hunter2"


def test_setup_trac_step_needs_data_folder() -> None:
    result = runner.invoke(app, ["setup", "--only", "trac"])
    assert result.exit_code == 1


def test_login_requires_visible_browser() -> None:
    result = runner.invoke(app, ["login", "--headless"])
    assert result.exit_code == 2


def test_status_shows_trac_session_age(data_dir: Path) -> None:
    layout = _setup(data_dir)
    result = runner.invoke(app, ["status"])
    assert "no security check completed yet" in result.output
    with db.open_db(layout.db_path) as conn:
        db.record_session_event(conn, db.SessionEvent.SECURITY_CHECK_CLEARED)
    result = runner.invoke(app, ["status"])
    assert result.exit_code == 0, result.output
    assert "security check last completed today" in result.output


def test_search_needs_a_filter_set(data_dir: Path) -> None:
    _setup(data_dir)
    result = runner.invoke(app, ["search"])
    assert result.exit_code == 2
    assert "No filter sets" in result.output


def test_search_save_needs_data_folder() -> None:
    result = runner.invoke(app, ["search", "--sector", "Medical & Dental", "--save"])
    assert result.exit_code == 2
    assert "data folder" in result.output


def test_import_applications_needs_trac_login(tmp_path, monkeypatch) -> None:
    from tracpilot import cli, paths

    layout = paths.DataLayout(tmp_path / "data").ensure()
    monkeypatch.setattr(paths, "require_layout", lambda: layout)
    monkeypatch.setattr(cli, "_has_trac_credentials", lambda: False)
    result = runner.invoke(app, ["import-applications"])
    assert result.exit_code == 1
    assert "setup --only trac" in result.output


def test_status_shows_pending_profile_changes(tmp_path, monkeypatch) -> None:
    from tracpilot import paths
    from tracpilot.profile import builder

    layout = paths.DataLayout(tmp_path / "data").ensure()
    monkeypatch.setattr(paths, "require_layout", lambda: layout)
    builder.save_pending(
        layout, [builder.Change("courses", "ALS", "completed", "2023", "2026", "src")]
    )
    result = runner.invoke(app, ["status"])
    assert result.exit_code == 0, result.output
    assert "1 details from newer applications" in result.output


def test_setup_accepts_a_quoted_data_folder(tmp_path, isolated_home) -> None:
    from tracpilot import paths

    target = tmp_path / "my data"
    result = runner.invoke(app, ["setup", "--only", "data"], input=f'"{target}"\n')
    assert result.exit_code == 0, result.output
    assert paths.read_data_dir() == target.resolve()


def test_profile_step_can_reuse_downloaded_applications(tmp_path, monkeypatch) -> None:
    from tests.test_profile_sources import make_import
    from tracpilot import cli, db, paths
    from tracpilot.config import Settings, save_settings
    from tracpilot.drafting.backends import base

    layout = paths.DataLayout(tmp_path / "data").ensure()
    paths.write_data_dir(layout.root)
    save_settings(Settings(), layout.settings_file)
    with db.open_db(layout.db_path) as conn:
        make_import(layout, conn, "300", "2026-10-17", "GMC number 7654321")

    def no_trac(*_args, **_kwargs):
        raise AssertionError("Trac must not be opened")

    seen: list[str] = []

    class Stop(Exception):
        pass

    class Backend:
        def generate_json(self, system, user, schema, *, model=None):
            seen.append(user)
            raise Stop

    monkeypatch.setattr(cli, "_import_from_trac", no_trac)
    monkeypatch.setattr(base, "make_backend", lambda *_a, **_k: Backend())
    # Sources: past applications; then Enter, because without a saved login the default is no.
    result = runner.invoke(app, ["setup", "--only", "profile"], input="1\n\n")
    assert isinstance(result.exception, Stop), result.output
    assert "already have 1 applications" in result.output
    assert "GMC number 7654321" in seen[0]


def test_status_shows_how_long_the_trac_login_lasted(tmp_path, monkeypatch) -> None:
    import json
    from datetime import UTC, datetime, timedelta

    from tracpilot import paths, secrets

    layout = paths.DataLayout(tmp_path / "data").ensure()
    monkeypatch.setattr(paths, "require_layout", lambda: layout)
    now = datetime.now(UTC)
    kept = {
        "signed_in_at": (now - timedelta(days=2, hours=1)).isoformat(),
        "last_worked_at": (now - timedelta(hours=3, minutes=1)).isoformat(),
        "cookies": [{"name": "prs", "value": "hidden-value"}],
    }
    secrets.set_long_secret(secrets.SecretKey.TRAC_SESSION, json.dumps(kept))
    result = runner.invoke(app, ["status"])
    assert "signed in 2 days ago" in result.output and "3 hours ago" in result.output
    assert "hidden-value" not in result.output
