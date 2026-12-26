"""`tracpilot doctor`: check the installation and print fixes.

Each check returns a :class:`Check`. Checks for features that arrive in later phases
report ``skip`` with the phase that adds them, so nothing silently looks fine.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from tracpilot import db, paths, secrets
from tracpilot.config import Settings, SettingsError, load_settings

MIN_FREE_BYTES = 500 * 1024 * 1024


class Level(StrEnum):
    OK = "ok"
    WARN = "warn"
    FAIL = "fail"
    SKIP = "skip"


@dataclass
class Check:
    name: str
    level: Level
    detail: str
    fix: str = ""


@dataclass
class Context:
    """What earlier checks found, for later checks to use."""

    layout: paths.DataLayout | None = None
    settings: Settings | None = None
    keychain_ok: bool = False
    # Send a tiny request to each configured Claude backend (off in tests and --offline).
    probe_claude: bool = False
    extra: dict[str, object] = field(default_factory=dict)


# --------------------------------------------------------------------------- checks


def check_python(ctx: Context) -> Check:
    v = sys.version_info
    text = f"{v.major}.{v.minor}.{v.micro}"
    if v < (3, 11):
        return Check("Python", Level.FAIL, text, "TracPilot needs Python 3.11+. Reinstall it.")
    return Check("Python", Level.OK, text)


def check_data_folder(ctx: Context) -> Check:
    data_dir = paths.read_data_dir()
    if data_dir is None:
        return Check(
            "Data folder", Level.FAIL, "not set up", "Run `tracpilot setup` to choose one."
        )
    if not data_dir.is_dir():
        return Check(
            "Data folder",
            Level.FAIL,
            f"{data_dir} does not exist",
            "Reconnect the drive, or run `tracpilot setup` to choose the folder again.",
        )
    layout = paths.DataLayout(data_dir)
    ctx.layout = layout
    probe = data_dir / ".tracpilot-write-test"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        return Check(
            "Data folder",
            Level.FAIL,
            f"{data_dir} is not writable ({exc.strerror})",
            "Check the folder's permissions.",
        )
    missing = layout.missing_directories()
    if missing:
        names = ", ".join(str(p.relative_to(data_dir)) for p in missing)
        return Check(
            "Data folder",
            Level.WARN,
            f"{data_dir} (missing: {names})",
            "Run `tracpilot setup` to recreate the folder structure.",
        )
    return Check("Data folder", Level.OK, str(data_dir))


def check_settings(ctx: Context) -> Check:
    if ctx.layout is None:
        return Check("Settings", Level.SKIP, "no data folder")
    path = ctx.layout.settings_file
    if not path.exists():
        ctx.settings = Settings()
        return Check(
            "Settings",
            Level.WARN,
            "config.yaml not found; using defaults",
            "Run `tracpilot setup`.",
        )
    try:
        ctx.settings = load_settings(path)
    except SettingsError as exc:
        return Check(
            "Settings",
            Level.FAIL,
            str(exc).splitlines()[0],
            "Fix or delete config.yaml and run `tracpilot setup`.",
        )
    s = ctx.settings
    detail = f"backend={s.backend}, {len(s.filters)} filter set(s), auto_submit={s.auto_submit}"
    if s.models.drafter == s.models.reviewer:
        return Check(
            "Settings",
            Level.WARN,
            detail + "; drafter and reviewer are the same model",
            "Use a different reviewer model so critiques are independent.",
        )
    return Check("Settings", Level.OK, detail)


def check_database(ctx: Context) -> Check:
    if ctx.layout is None:
        return Check("Database", Level.SKIP, "no data folder")
    try:
        with db.open_db(ctx.layout.db_path) as conn:
            version = db.schema_version(conn)
            ok = conn.execute("PRAGMA integrity_check").fetchone()[0]
    except db.SchemaTooNew as exc:
        return Check("Database", Level.FAIL, str(exc), "Run `tracpilot self-update`.")
    except Exception as exc:  # report any sqlite/OS failure as a doctor failure
        return Check(
            "Database",
            Level.FAIL,
            f"{type(exc).__name__}: {exc}",
            "Restore tracpilot.db from a backup, or run `tracpilot doctor --rebuild-index`.",
        )
    if ok != "ok":
        return Check(
            "Database",
            Level.FAIL,
            f"integrity check: {ok}",
            "Restore tracpilot.db from a backup, or run `tracpilot doctor --rebuild-index`.",
        )
    return Check("Database", Level.OK, f"schema v{version}")


def check_keychain(ctx: Context) -> Check:
    ok, detail = secrets.check_keychain()
    ctx.keychain_ok = ok
    if not ok:
        fix = (
            "On Linux install and unlock a Secret Service keyring (e.g. GNOME Keyring)."
            if sys.platform.startswith("linux")
            else "Make sure you are logged in to your own user account."
        )
        return Check("Keychain", Level.FAIL, detail, fix)
    return Check("Keychain", Level.OK, detail)


def check_trac_credentials(ctx: Context) -> Check:
    if not ctx.keychain_ok:
        return Check("Trac credentials", Level.SKIP, "keychain unavailable")
    have_email = secrets.has_secret(secrets.SecretKey.TRAC_EMAIL)
    have_pw = secrets.has_secret(secrets.SecretKey.TRAC_PASSWORD)
    if have_email and have_pw:
        return Check("Trac credentials", Level.OK, "email and password stored in keychain")
    missing = [n for n, ok in (("email", have_email), ("password", have_pw)) if not ok]
    return Check(
        "Trac credentials",
        Level.WARN,
        f"{' and '.join(missing)} not stored",
        "Run `tracpilot setup` (Trac account step).",
    )


def resolve_claude(settings: Settings | None) -> str | None:
    configured = settings.claude_path if settings else None
    if configured and Path(configured).exists():
        return configured
    return shutil.which("claude")


def _check_claude_code(ctx: Context) -> Check:
    exe = resolve_claude(ctx.settings)
    if exe is None:
        return Check(
            "Claude Code",
            Level.FAIL,
            "`claude` not found",
            "Install Claude Code, or run `tracpilot setup` to switch backend.",
        )
    try:
        out = subprocess.run(
            [exe, "--version"], capture_output=True, text=True, timeout=30, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Check(
            "Claude Code",
            Level.FAIL,
            f"{exe} did not run ({type(exc).__name__})",
            "Reinstall Claude Code.",
        )
    if out.returncode != 0:
        return Check(
            "Claude Code",
            Level.FAIL,
            f"{exe} --version exited {out.returncode}",
            "Reinstall Claude Code.",
        )
    version = (out.stdout or "").strip().splitlines()[0] if out.stdout else "unknown version"
    level = Level.OK
    detail = f"{version} at {exe}"
    if ctx.settings and ctx.settings.claude_path is None:
        level = Level.WARN
        detail += " (path not saved; scheduled runs may not find it)"
    fix = "Run `tracpilot setup` to save the path." if level is Level.WARN else ""
    if ctx.probe_claude:
        from tracpilot.drafting.backends.claude_code import ClaudeCodeBackend

        problem = probe_backend(ClaudeCodeBackend(exe, default_model=_drafter(ctx)))
        if problem:
            return Check(
                "Claude Code",
                Level.FAIL,
                f"{detail}; test request failed: {problem}",
                "Run `claude` once and sign in, then `tracpilot setup --only claude`.",
            )
        detail += "; test request answered"
    return Check("Claude Code", level, detail, fix)


def _drafter(ctx: Context) -> str:
    return (ctx.settings or Settings()).models.drafter


def probe_backend(backend) -> str | None:
    """Send a tiny request; return a short problem description, or None if it worked."""
    from tracpilot.drafting.backends.base import BackendError

    schema = {
        "type": "object",
        "properties": {"ok": {"type": "boolean"}},
        "required": ["ok"],
        "additionalProperties": False,
    }
    try:
        backend.generate_json("Reply with ok=true.", "Test.", schema)
    except BackendError as exc:
        return str(exc)
    return None


def _check_api_key(ctx: Context) -> Check:
    if not ctx.keychain_ok:
        return Check("Anthropic API key", Level.SKIP, "keychain unavailable")
    if not secrets.has_secret(secrets.SecretKey.ANTHROPIC_API_KEY):
        return Check(
            "Anthropic API key",
            Level.FAIL,
            "not stored",
            "Run `tracpilot setup` (Claude access step).",
        )
    if ctx.probe_claude:
        from tracpilot.drafting.backends.anthropic_api import AnthropicApiBackend

        problem = probe_backend(AnthropicApiBackend(default_model=_drafter(ctx)))
        if problem:
            return Check(
                "Anthropic API key",
                Level.FAIL,
                f"test request failed: {problem}",
                "Check the key and credits, then `tracpilot setup --only claude`.",
            )
        return Check("Anthropic API key", Level.OK, "stored; test request answered")
    return Check("Anthropic API key", Level.OK, "stored (not tested: --offline)")


def check_backends(ctx: Context) -> list[Check]:
    s = ctx.settings or Settings()
    results = []
    for backend in [s.backend, *([s.fallback_backend] if s.fallback_backend else [])]:
        results.append(_check_claude_code(ctx) if backend == "claude_code" else _check_api_key(ctx))
    return results


def check_playwright(ctx: Context) -> Check:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return Check(
            "Playwright Chromium", Level.FAIL, "playwright not installed", "Reinstall TracPilot."
        )
    try:
        with sync_playwright() as p:
            exe = Path(p.chromium.executable_path)
    except Exception as exc:  # driver failed to start
        return Check(
            "Playwright Chromium",
            Level.FAIL,
            f"driver error ({type(exc).__name__})",
            "Reinstall TracPilot.",
        )
    if not exe.exists():
        return Check(
            "Playwright Chromium",
            Level.FAIL,
            "browser not downloaded",
            "Run `tracpilot install-browser`.",
        )
    return Check("Playwright Chromium", Level.OK, str(exe))


def check_machine_dirs(ctx: Context) -> Check:
    problems = []
    for d in paths.machine_dirs():
        try:
            paths.ensure_private_dir(d)
            probe = d / ".write-test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
        except OSError as exc:
            problems.append(f"{d} ({exc.strerror})")
    if problems:
        return Check("App folders", Level.FAIL, "; ".join(problems), "Check folder permissions.")
    return Check(
        "App folders",
        Level.OK,
        f"config, logs and browser profile under {paths.config_dir().parent}",
    )


def check_disk_space(ctx: Context) -> Check:
    target = ctx.layout.root if ctx.layout else Path.home()
    free = shutil.disk_usage(target).free
    gb = free / 1024**3
    if free < MIN_FREE_BYTES:
        return Check("Disk space", Level.WARN, f"{gb:.1f} GB free", "Free up some disk space.")
    return Check("Disk space", Level.OK, f"{gb:.1f} GB free")


def check_trac_login(ctx: Context) -> Check:
    return Check(
        "Trac login",
        Level.SKIP,
        "not tested here (it opens a browser)",
        "Run `tracpilot login` to check that TracPilot can sign in to Trac.",
    )


def check_schedule(ctx: Context) -> Check:
    from tracpilot import scheduler

    settings = ctx.settings or Settings()
    try:
        there = scheduler.installed()
    except scheduler.ScheduleError as exc:
        return Check("Schedule", Level.WARN, str(exc))
    if there:
        return Check("Schedule", Level.OK, f"every day at {', '.join(settings.schedule.times)}")
    if settings.schedule.enabled:
        fix = "Run `tracpilot schedule on`."
        return Check("Schedule", Level.FAIL, "turned on, but not on this computer", fix)
    return Check("Schedule", Level.SKIP, "not scheduled (`tracpilot schedule on`)")


CheckFn = Callable[[Context], "Check | list[Check]"]

ALL_CHECKS: list[CheckFn] = [
    check_python,
    check_machine_dirs,
    check_data_folder,
    check_settings,
    check_database,
    check_keychain,
    check_trac_credentials,
    check_backends,
    check_playwright,
    check_trac_login,
    check_schedule,
    check_disk_space,
]


def run_checks(checks: list[CheckFn] | None = None, *, probe_claude: bool = False) -> list[Check]:
    ctx = Context(probe_claude=probe_claude)
    results: list[Check] = []
    for fn in checks or ALL_CHECKS:
        try:
            out = fn(ctx)
        except Exception as exc:  # a broken check must not hide the others
            out = Check(
                fn.__name__.removeprefix("check_"),
                Level.FAIL,
                f"check crashed: {type(exc).__name__}: {exc}",
            )
        results.extend(out if isinstance(out, list) else [out])
    return results


def has_failures(results: list[Check]) -> bool:
    return any(c.level is Level.FAIL for c in results)
