from __future__ import annotations

from pathlib import Path

from tracpilot import doctor, paths, secrets
from tracpilot.config import Settings, save_settings
from tracpilot.doctor import Context, Level


def _setup_data(data_dir: Path) -> paths.DataLayout:
    layout = paths.DataLayout(data_dir).ensure()
    paths.write_data_dir(data_dir)
    return layout


def test_data_folder_not_set_up() -> None:
    c = doctor.check_data_folder(Context())
    assert c.level is Level.FAIL
    assert "tracpilot setup" in c.fix


def test_data_folder_ok_and_missing_subfolder(data_dir: Path) -> None:
    layout = _setup_data(data_dir)
    ctx = Context()
    assert doctor.check_data_folder(ctx).level is Level.OK
    assert ctx.layout == layout
    layout.critiques.rmdir()
    assert doctor.check_data_folder(Context()).level is Level.WARN


def test_settings_and_database_checks(data_dir: Path) -> None:
    layout = _setup_data(data_dir)
    ctx = Context(layout=layout)
    assert doctor.check_settings(ctx).level is Level.WARN  # no config.yaml yet
    save_settings(Settings(), layout.settings_file)
    assert doctor.check_settings(ctx).level is Level.OK
    layout.settings_file.write_text("api_key: abc\n", encoding="utf-8")
    assert doctor.check_settings(ctx).level is Level.FAIL
    assert doctor.check_database(ctx).level is Level.OK


def test_same_drafter_and_reviewer_warns(data_dir: Path) -> None:
    layout = _setup_data(data_dir)
    save_settings(
        Settings(models={"drafter": "claude-sonnet-5-5", "reviewer": "claude-sonnet-5-5"}),
        layout.settings_file,
    )
    assert doctor.check_settings(Context(layout=layout)).level is Level.WARN


def test_keychain_and_credentials() -> None:
    ctx = Context()
    assert doctor.check_keychain(ctx).level is Level.OK
    assert doctor.check_trac_credentials(ctx).level is Level.WARN
    secrets.set_secret(secrets.SecretKey.TRAC_EMAIL, "a@example.org")
    secrets.set_secret(secrets.SecretKey.TRAC_PASSWORD, "pw")
    assert doctor.check_trac_credentials(ctx).level is Level.OK


def test_api_backend_requires_key() -> None:
    ctx = Context(settings=Settings(backend="anthropic_api"), keychain_ok=True)
    [c] = doctor.check_backends(ctx)
    assert (c.name, c.level) == ("Anthropic API key", Level.FAIL)
    secrets.set_secret(secrets.SecretKey.ANTHROPIC_API_KEY, "k")
    [c] = doctor.check_backends(ctx)
    assert c.level is Level.OK


def test_claude_backend_missing_executable(monkeypatch) -> None:
    monkeypatch.setattr(doctor.shutil, "which", lambda _name: None)
    [c] = doctor.check_backends(Context(settings=Settings()))
    assert (c.name, c.level) == ("Claude Code", Level.FAIL)


def test_crashing_check_is_reported_not_raised() -> None:
    def check_broken(_ctx):
        raise RuntimeError("bad")

    [c] = doctor.run_checks([check_broken])
    assert c.level is Level.FAIL
    assert "bad" in c.detail
    assert doctor.has_failures([c])


def test_later_phase_checks_skip() -> None:
    assert doctor.check_trac_login(Context()).level is Level.SKIP
    assert doctor.check_schedule(Context()).level is Level.SKIP


def test_backend_probe_reports_failures(monkeypatch) -> None:
    from tracpilot.drafting.backends.base import BackendError, FailureKind

    secrets.set_secret(secrets.SecretKey.ANTHROPIC_API_KEY, "k")
    ctx = Context(settings=Settings(backend="anthropic_api"), keychain_ok=True, probe_claude=True)
    monkeypatch.setattr(doctor, "probe_backend", lambda backend: None)
    [c] = doctor.check_backends(ctx)
    assert c.level is Level.OK and "answered" in c.detail

    monkeypatch.setattr(
        doctor, "probe_backend", lambda backend: str(BackendError(FailureKind.AUTH, "bad key"))
    )
    [c] = doctor.check_backends(ctx)
    assert c.level is Level.FAIL and "bad key" in c.detail


def test_probe_backend_returns_problem_text() -> None:
    from tracpilot.drafting.backends.base import BackendError, FailureKind, Generation

    class Ok:
        def generate_json(self, *a, **k):
            return Generation({"ok": True}, "x", "m")

    class Broken:
        def generate_json(self, *a, **k):
            raise BackendError(FailureKind.USAGE_LIMIT)

    assert doctor.probe_backend(Ok()) is None
    assert "allowance" in doctor.probe_backend(Broken())
