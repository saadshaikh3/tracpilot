"""Visible runs wait for the applicant to complete a security check (§1.5 decision)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tracpilot import db
from tracpilot.config import Settings
from tracpilot.db import SessionEvent
from tracpilot.trac import session
from tracpilot.trac.session import BlockDetected, BlockKind

CHECK_HTML = (Path(__file__).parent / "fixtures" / "trac" / "security_check.html").read_text(
    encoding="utf-8"
)
NORMAL_HTML = "<html><head><title>Search jobs</title></head><body><h1>Jobs</h1></body></html>"


class FakePage:
    """Minimal stand-in for a Playwright page whose content changes over time."""

    def __init__(self, pages: list[tuple[str, str]]) -> None:
        self._pages = pages  # (html, title) shown in turn on each wait
        self._i = 0
        self.url = "https://apps.trac.jobs/"
        self.waits = 0
        self.closed = False

    def content(self) -> str:
        return self._pages[self._i][0]

    def title(self) -> str:
        return self._pages[self._i][1]

    def inner_text(self, _selector: str, timeout: int = 0) -> str:
        return session.visible_text(self.content())

    def wait_for_timeout(self, _ms: int) -> None:
        self.waits += 1
        self._i = min(self._i + 1, len(self._pages) - 1)

    def is_closed(self) -> bool:
        return self.closed

    # used by save_evidence
    def screenshot(self, **_kwargs) -> None:
        raise RuntimeError("no screenshots in tests")

    def locator(self, _css: str) -> None:
        return None

    def get_by_label(self, _pattern) -> None:
        return None


CHECK = (CHECK_HTML, "Just a moment...")
NORMAL = (NORMAL_HTML, "Search jobs")


def _ticker():
    t = {"now": 0.0}

    def clock() -> float:
        t["now"] += 5.0
        return t["now"]

    return clock


def test_visible_run_waits_until_applicant_completes_check() -> None:
    page = FakePage([CHECK, CHECK, NORMAL])
    events: list[SessionEvent] = []
    notes: list[str] = []
    session.check_page(page, wait_seconds=600, notify=notes.append, on_event=events.append)
    assert events == [SessionEvent.SECURITY_CHECK_SHOWN, SessionEvent.SECURITY_CHECK_CLEARED]
    assert "Waiting up to 10 minutes" in notes[0]
    assert page.waits == 2


def test_wait_times_out_then_blocks(isolated_home: Path) -> None:
    page = FakePage([CHECK])
    events: list[SessionEvent] = []
    with pytest.raises(BlockDetected) as exc:
        session.check_page(page, wait_seconds=0.001, on_event=events.append)
    # wait_seconds tiny: no loop iterations, so it times out at once
    assert exc.value.kind is BlockKind.SECURITY_CHECK
    assert events == [SessionEvent.SECURITY_CHECK_SHOWN, SessionEvent.SECURITY_CHECK_TIMEOUT]
    assert exc.value.evidence_dir and (exc.value.evidence_dir / "security_check.html").exists()


def test_headless_run_never_waits(isolated_home: Path) -> None:
    page = FakePage([CHECK, NORMAL])
    with pytest.raises(BlockDetected):
        session.check_page(page, wait_seconds=0)
    assert page.waits == 0


def test_unusual_activity_never_waits(isolated_home: Path) -> None:
    page = FakePage([("<p>We noticed unusual activity</p>", "Trac"), NORMAL])
    with pytest.raises(BlockDetected) as exc:
        session.check_page(page, wait_seconds=600)
    assert exc.value.kind is BlockKind.UNUSUAL_ACTIVITY
    assert page.waits == 0


def test_closing_the_window_stops_waiting() -> None:
    page = FakePage([CHECK])
    page.closed = True
    assert session.wait_for_applicant(page, timeout_seconds=60, clock=_ticker()) is False


def test_wait_respects_timeout() -> None:
    page = FakePage([CHECK])
    assert session.wait_for_applicant(page, timeout_seconds=20, clock=_ticker()) is False
    assert page.waits == 3


def test_normal_page_passes_straight_through() -> None:
    page = FakePage([NORMAL])
    session.check_page(page, wait_seconds=600)
    assert page.waits == 0


def test_wait_seconds_follow_settings() -> None:
    s = Settings()
    assert s.trac_browser.visible is True
    assert session.wait_seconds_for(s, headed=True) == 30 * 60
    assert session.wait_seconds_for(s, headed=False) == 0


# --------------------------------------------------------------------------- session history


@pytest.fixture
def conn(tmp_path: Path):
    with db.open_db(tmp_path / "tracpilot.db") as c:
        yield c


def test_session_summary(conn: sqlite3.Connection) -> None:
    empty = db.session_summary(conn)
    assert empty["last_check_cleared_at"] is None
    assert empty["typical_check_gap_days"] is None

    start = datetime(2027, 1, 1, 7, 30, tzinfo=UTC)
    for days in (0, 9, 21):  # checks shown on day 0, 9 and 21 -> gaps 9 and 12
        at = (start + timedelta(days=days)).isoformat()
        db.record_session_event(conn, SessionEvent.SECURITY_CHECK_SHOWN, at=at)
        db.record_session_event(conn, SessionEvent.SECURITY_CHECK_CLEARED, at=at)
    summary = db.session_summary(conn, now=start + timedelta(days=24))
    assert summary["checks_shown"] == 3
    assert summary["typical_check_gap_days"] == pytest.approx(10.5)
    assert summary["days_since_check_cleared"] == pytest.approx(3)


def test_v1_database_upgrades_to_v2(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    raw = sqlite3.connect(path)
    raw.executescript(db.SCHEMA.split("-- Schema v2")[0])  # tables as of v1
    raw.execute("PRAGMA user_version = 1")
    raw.commit()
    raw.close()
    with db.open_db(path) as c:
        assert db.schema_version(c) == db.SCHEMA_VERSION
        db.record_session_event(c, SessionEvent.LOGGED_IN)
        assert db.session_summary(c)["last_login_at"] is not None
