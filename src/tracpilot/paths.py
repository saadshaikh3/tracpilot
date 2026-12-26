"""Where TracPilot keeps things on disk.

Two kinds of location:

* **Machine folders** (platformdirs): the small app config file that records where the data
  folder is, logs, the persistent browser profile, the run lock and caches. These belong to
  this computer and are removed by ``tracpilot uninstall``.
* **The data folder** (§8.6): everything the applicant owns, in one folder they choose.
  Moving or backing up that folder moves or backs up everything.

Set ``TRACPILOT_HOME`` to put every machine folder under one directory instead (used by the
tests, and handy for trying TracPilot without touching your real setup).
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

import platformdirs

APP_NAME = "tracpilot"
HOME_ENV = "TRACPILOT_HOME"
APP_CONFIG_FILENAME = "app.json"


# --------------------------------------------------------------------------- machine folders


def _override_root() -> Path | None:
    value = os.environ.get(HOME_ENV)
    return Path(value).expanduser().resolve() if value else None


def config_dir() -> Path:
    root = _override_root()
    if root:
        return root / "config"
    return Path(platformdirs.user_config_dir(APP_NAME, appauthor=False))


def state_dir() -> Path:
    """Machine-specific state: browser profile, lock file."""
    root = _override_root()
    if root:
        return root / "state"
    return Path(platformdirs.user_data_dir(APP_NAME, appauthor=False))


def log_dir() -> Path:
    root = _override_root()
    if root:
        return root / "logs"
    return Path(platformdirs.user_log_dir(APP_NAME, appauthor=False))


def cache_dir() -> Path:
    root = _override_root()
    if root:
        return root / "cache"
    return Path(platformdirs.user_cache_dir(APP_NAME, appauthor=False))


def app_config_file() -> Path:
    return config_dir() / APP_CONFIG_FILENAME


def browser_profile_dir() -> Path:
    return state_dir() / "browser-profile"


def lock_file() -> Path:
    return state_dir() / "run.lock"


def review_lock_file() -> Path:
    return state_dir() / "review.lock"


def site_changes_dir() -> Path:
    return log_dir() / "site-changes"


def machine_dirs() -> list[Path]:
    """Every machine folder TracPilot may create (what uninstall must remove)."""
    seen: list[Path] = []
    for p in (config_dir(), state_dir(), log_dir(), cache_dir()):
        if p not in seen:
            seen.append(p)
    return seen


def ensure_private_dir(path: Path) -> Path:
    """Create ``path`` readable only by the current user.

    On macOS/Linux this sets mode 700. On Windows, folders under the user profile
    (where platformdirs puts these) already inherit an ACL limited to the user, SYSTEM
    and administrators, so no change is needed.
    """
    path.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        path.chmod(0o700)
    return path


# --------------------------------------------------------------------------- data folder


def default_data_dir() -> Path:
    """``Documents\\TracPilot`` on Windows, ``~/TracPilot`` elsewhere."""
    if sys.platform == "win32":
        return Path(platformdirs.user_documents_dir()) / "TracPilot"
    return Path.home() / "TracPilot"


@dataclass(frozen=True)
class DataLayout:
    """The structure of a data folder (§8.6)."""

    root: Path

    @property
    def cv(self) -> Path:
        return self.root / "cv"

    @property
    def profile(self) -> Path:
        return self.root / "profile"

    @property
    def profile_json(self) -> Path:
        return self.profile / "profile.json"

    @property
    def answers_json(self) -> Path:
        return self.profile / "answers.json"

    @property
    def context(self) -> Path:
        return self.root / "context"

    @property
    def applications(self) -> Path:
        return self.root / "applications"

    @property
    def learning(self) -> Path:
        return self.root / "learning"

    @property
    def playbook(self) -> Path:
        return self.learning / "playbook.md"

    @property
    def playbook_history(self) -> Path:
        return self.learning / "playbook_history"

    @property
    def critiques(self) -> Path:
        return self.learning / "critiques"

    @property
    def reports(self) -> Path:
        return self.learning / "reports"

    @property
    def exports(self) -> Path:
        return self.root / "exports"

    @property
    def db_path(self) -> Path:
        return self.root / "tracpilot.db"

    @property
    def settings_file(self) -> Path:
        return self.root / "config.yaml"

    def directories(self) -> list[Path]:
        return [
            self.cv,
            self.profile,
            self.context,
            self.applications,
            self.learning,
            self.playbook_history,
            self.critiques,
            self.reports,
            self.exports,
        ]

    def missing_directories(self) -> list[Path]:
        return [d for d in self.directories() if not d.is_dir()]

    def ensure(self) -> DataLayout:
        for d in self.directories():
            d.mkdir(parents=True, exist_ok=True)
        return self

    def looks_like_existing_data(self) -> bool:
        """True if this folder already holds TracPilot data (e.g. moved from another PC)."""
        return self.db_path.exists() or self.profile_json.exists() or self.settings_file.exists()


# --------------------------------------------------------------------------- app pointer


class DataFolderNotConfigured(RuntimeError):
    """Raised when no data folder has been chosen yet."""

    def __init__(self) -> None:
        super().__init__("No data folder is set up yet. Run `tracpilot setup` first.")


def read_data_dir() -> Path | None:
    """Return the data folder recorded in the app config, or None if not set up."""
    path = app_config_file()
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    value = raw.get("data_dir") if isinstance(raw, dict) else None
    return Path(value) if value else None


def write_data_dir(data_dir: Path) -> None:
    """Record the data folder. This is the only thing the app config stores."""
    atomic_write_text(
        app_config_file(),
        json.dumps({"data_dir": str(data_dir.resolve())}, indent=2) + "\n",
    )


def require_layout() -> DataLayout:
    data_dir = read_data_dir()
    if data_dir is None:
        raise DataFolderNotConfigured()
    return DataLayout(data_dir)


# --------------------------------------------------------------------------- helpers


T = TypeVar("T")


def _retry_while_in_use(action: Callable[[], T]) -> T:
    """Windows refuses to open a file while it is being replaced, and to replace one while it
    is open. Both last milliseconds, so wait and try again for up to two seconds."""
    for _ in range(40):
        try:
            return action()
        except PermissionError:
            time.sleep(0.05)
    return action()


def read_text(path: Path) -> str:
    """Read a file that another part of TracPilot may be replacing."""
    return _retry_while_in_use(lambda: path.read_text(encoding="utf-8"))


def atomic_write_text(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` so readers never see a half-written file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        _retry_while_in_use(lambda: os.replace(tmp, path))
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
