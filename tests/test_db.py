from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from tracpilot import db
from tracpilot.db import AppStatus, RunStatus, StatusSource


@pytest.fixture
def conn(tmp_path: Path):
    with db.open_db(tmp_path / "tracpilot.db") as c:
        yield c


def test_schema_version_and_idempotent_init(conn: sqlite3.Connection) -> None:
    assert db.schema_version(conn) == db.SCHEMA_VERSION
    db.init_db(conn)  # running again is harmless
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {
        "jobs",
        "applications",
        "status_history",
        "trac_status_map",
        "runs",
        "critiques",
        "playbook_versions",
        "usage",
        "meta",
    } <= tables


def test_newer_schema_is_refused(conn: sqlite3.Connection) -> None:
    conn.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
    with pytest.raises(db.SchemaTooNew):
        db.init_db(conn)


def test_upsert_job(conn: sqlite3.Connection) -> None:
    job_id, created = db.upsert_job(conn, "C9123-24-0001", title="Staff Nurse", band="5")
    assert created
    again, created = db.upsert_job(conn, "C9123-24-0001", closing_date="2027-01-10")
    assert (again, created) == (job_id, False)
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    assert (row["title"], row["band"], row["closing_date"]) == ("Staff Nurse", "5", "2027-01-10")
    assert row["status"] == "new"
    with pytest.raises(ValueError):
        db.upsert_job(conn, "NEW-REF", band="5")
    with pytest.raises(ValueError):
        db.upsert_job(conn, "C9123-24-0001", nonsense=1)


def test_check_constraint_rejects_unknown_status(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO applications (status, status_changed_at, created_at, updated_at)"
            " VALUES ('maybe', 'x', 'x', 'x')"
        )


def test_status_history_and_manual_precedence(conn: sqlite3.Connection) -> None:
    job_id, _ = db.upsert_job(conn, "REF1", title="Physiotherapist")
    app_id = db.create_application(conn, job_id, AppStatus.DRAFTED)
    assert conn.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()[0] == "queued"

    assert db.set_application_status(conn, app_id, AppStatus.SUBMITTED, StatusSource.PIPELINE)
    assert db.set_application_status(conn, app_id, AppStatus.INTERVIEW, StatusSource.MANUAL)
    # The Trac sync can't overwrite what the applicant entered.
    assert not db.set_application_status(conn, app_id, AppStatus.REJECTED, StatusSource.TRAC)
    assert db.get_application(conn, app_id)["status"] == "interview"

    history = [
        (h["old_status"], h["new_status"], h["source"]) for h in db.status_history(conn, app_id)
    ]
    assert history == [
        (None, "drafted", "pipeline"),
        ("drafted", "submitted", "pipeline"),
        ("submitted", "interview", "manual"),
    ]


def test_unknown_application(conn: sqlite3.Connection) -> None:
    with pytest.raises(db.ApplicationNotFound):
        db.set_application_status(conn, 999, AppStatus.OFFER, StatusSource.MANUAL)


def test_queue_counts(conn: sqlite3.Connection) -> None:
    db.upsert_job(conn, "NEW1", title="A")
    j2, _ = db.upsert_job(conn, "Q1", title="B")
    j3, _ = db.upsert_job(conn, "Q2", title="C")
    j4, _ = db.upsert_job(conn, "Q3", title="D")
    db.create_application(conn, j2, AppStatus.DRAFTED)
    db.create_application(conn, j3, AppStatus.NEEDS_INPUT)
    db.create_application(conn, j4, AppStatus.SHORTLISTED)
    db.create_application(conn, None, AppStatus.EXTERNAL_APPLIED, StatusSource.TRAC)
    assert db.queue_counts(conn) == {
        "new": 1,
        "drafted": 1,
        "needs_input": 1,
        "approved": 0,
        "submitted": 1,
        "failed": 0,
    }


def test_runs(conn: sqlite3.Connection) -> None:
    assert db.last_run(conn) is None
    run_id = db.start_run(conn, dry_run=True)
    assert db.last_run(conn)["status"] == "running"
    db.finish_run(conn, run_id, RunStatus.PARTIAL, "1 failed", jobs_found=4, failed=1)
    row = db.last_run(conn)
    assert (row["status"], row["jobs_found"], row["failed"], row["dry_run"]) == (
        "partial",
        4,
        1,
        1,
    )
    assert row["finished_at"]
    with pytest.raises(ValueError):
        db.finish_run(conn, run_id, RunStatus.SUCCESS, bogus=1)
