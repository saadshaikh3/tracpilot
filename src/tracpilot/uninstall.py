"""Remove everything TracPilot created on this computer (§11.2).

The program itself goes last. On Windows a running program can't be deleted, so the
uninstall script, or a helper that waits for this process to end, does that part.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from tracpilot import lock, paths, scheduler, secrets

REPO = "saadshaikh3/tracpilot"
SCRIPTS = f"https://raw.githubusercontent.com/{REPO}/main"
_DATA_FILES = ("config.yaml", "tracpilot.db", "tracpilot.db-wal", "tracpilot.db-shm")


@dataclass
class Checklist:
    removed: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)

    def attempt(self, what: str, work: Callable[[], bool]) -> None:
        """``work`` returns False if there was nothing to remove."""
        try:
            if work():
                self.removed.append(what)
        except (OSError, RuntimeError) as exc:
            self.failed.append(f"{what}: {exc}")


def stop_running() -> bool:
    """Stop a run or the review page. The lock proves the process is ours."""
    found = False
    for file in (paths.lock_file(), paths.review_lock_file()):
        pid = lock.holder(file)
        if pid is None or pid == os.getpid():
            continue
        found = True
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + 15
        while lock.holder(file) is not None:
            if time.monotonic() > deadline:
                raise RuntimeError(f"process {pid} is still running. Close TracPilot first")
            time.sleep(0.2)
    return found


def _remove_tree(path: Path) -> bool:
    if not path.exists():
        return False
    for attempt in range(10):  # a browser that was just stopped lets go of its files late
        try:
            shutil.rmtree(path)
            return True
        except FileNotFoundError:
            continue
        except OSError:
            if attempt == 9:
                raise
            time.sleep(0.5)
    return True


def remove_secrets(result: Checklist) -> None:
    report = secrets.delete_all()
    if report.deleted:
        result.removed.append(f"{len(report.deleted)} keychain entries")
    result.failed += [f"Keychain: {why}" for why in report.failed.values()]


def remove_data(layout: paths.DataLayout) -> list[str]:
    """Delete TracPilot's own files from the data folder. Returns what else is in it: the
    applicant may have chosen a folder that already held other things."""
    for folder in {d.relative_to(layout.root).parts[0] for d in layout.directories()}:
        _remove_tree(layout.root / folder)
    for name in _DATA_FILES:
        (layout.root / name).unlink(missing_ok=True)
    for old in layout.root.glob("tracpilot.old-*.db"):
        old.unlink()
    left = sorted(p.name for p in layout.root.iterdir())
    if not left:
        layout.root.rmdir()
    return left


def remove_browser() -> bool:
    """Remove the Chromium that Playwright downloaded for TracPilot. Playwright keeps a
    browser that another program on this computer also uses."""
    done = subprocess.run(
        [sys.executable, "-m", "playwright", "uninstall"],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=300,
    )
    if done.returncode:
        raise RuntimeError((done.stderr or done.stdout).strip()[-200:] or "it didn't say why")
    return "Removing" in done.stdout or "Deleting" in done.stdout


def clean(result: Checklist) -> None:
    """Everything except the data folder and the program."""
    result.attempt("Daily schedule", scheduler.remove)
    result.attempt("Running TracPilot", stop_running)
    remove_secrets(result)
    result.attempt("Chromium browser", remove_browser)
    for folder in paths.machine_dirs():
        result.attempt(f"App files in {folder}", lambda f=folder: _remove_tree(f))


# --------------------------------------------------------------------------- the program itself


def installed_by_uv() -> bool:
    return (Path(sys.prefix) / "uv-receipt.toml").exists()


def _uv() -> str:
    beside = Path.home() / ".local" / "bin" / ("uv.exe" if sys.platform == "win32" else "uv")
    found = shutil.which("uv") or (str(beside) if beside.exists() else None)
    if not found:
        raise RuntimeError("uv wasn't found. Remove it with: uv tool uninstall tracpilot")
    return found


def _after_exit(command: str) -> None:
    """Run a PowerShell command in its own window once this program has ended."""
    waiting = f"Wait-Process -Id {os.getpid()},{os.getppid()} -Timeout 60 -ErrorAction Ignore"
    subprocess.Popen(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
         f"{waiting}; {command}"],
        creationflags=subprocess.CREATE_NEW_CONSOLE,
    )  # fmt: skip


def remove_program() -> str:
    """Uninstall the program. Returns what to tell the applicant."""
    uv = _uv()
    if sys.platform == "win32":
        _after_exit(f"& '{uv}' tool uninstall tracpilot; Start-Sleep 3")
        return "The program itself is removed as soon as this command ends."
    done = subprocess.run([uv, "tool", "uninstall", "tracpilot"], capture_output=True, text=True)
    if done.returncode:
        raise RuntimeError(done.stderr.strip()[-200:])
    return "The program itself was removed."


def update() -> int:
    """Install the latest release over this one."""
    if sys.platform == "win32":
        _after_exit(
            "$env:TRACPILOT_NO_SETUP = '1';"
            f" Invoke-RestMethod {SCRIPTS}/install.ps1 | Invoke-Expression;"
            " Read-Host 'Press Enter to close'"
        )
        return 0
    return subprocess.call(
        ["sh", "-c", f"curl -LsSf {SCRIPTS}/install.sh | sh"],
        env=os.environ | {"TRACPILOT_NO_SETUP": "1"},
    )
