"""outcome.json and rebuilding the database from the files."""

from __future__ import annotations

import sqlite3

from typer.testing import CliRunner

from tests.test_drafting import Model, critique, layout, output  # noqa: F401
from tests.test_insights import write
from tracpilot import db, paths
from tracpilot.db import AppStatus, StatusSource
from tracpilot.insights import playbook
from tracpilot.storage import records

GOOD = "I have treated acutely unwell adults since 2022."


def contents(layout) -> dict[str, list]:
    with db.open_db(layout.db_path) as conn:
        out = {}
        for table in ("jobs", "applications", "status_history", "critiques", "meta", "usage"):
            rows = conn.execute(f"SELECT * FROM {table}").fetchall()
            drop = {"id", "job_id", "application_id"}
            out[table] = sorted(
                str({k: r[k] for k in r.keys() if k not in drop})  # noqa: SIM118
                for r in rows
            )
        return out


def fill(layout) -> None:
    write(layout, output(GOOD), critique(4))
    with db.open_db(layout.db_path) as conn:
        app = db.create_application(conn, None, AppStatus.EXTERNAL_APPLIED, StatusSource.TRAC)
        db.set_application_status(conn, app, AppStatus.INTERVIEW, StatusSource.MANUAL)
        db.set_meta(conn, "status_sync", "2026-12-26")
        book = playbook.Playbook()
        playbook.add(book, "Open with an example.")
        playbook.save(layout, conn, book, "mine")
        records.write(layout, conn)


def test_rebuild_gives_the_same_database(layout) -> None:
    fill(layout)
    before = contents(layout)
    count, old, lost = records.rebuild(layout)
    assert count == 2 and old.exists() and lost == []
    assert contents(layout) == before
    records.rebuild(layout)
    assert contents(layout) == before  # and again


def test_rebuild_without_or_with_a_broken_database(layout) -> None:
    fill(layout)
    before = contents(layout)
    layout.db_path.write_bytes(b"not a database" * 100)
    for extra in ("-wal", "-shm"):
        layout.db_path.with_name(layout.db_path.name + extra).unlink(missing_ok=True)
    count, _, lost = records.rebuild(layout)
    assert count == 2 and "usage" in lost
    after = contents(layout)
    for table in ("jobs", "applications", "status_history", "critiques"):
        assert after[table] == before[table], table
    layout.db_path.unlink()
    assert records.rebuild(layout)[:2] == (2, None)
    with db.open_db(layout.db_path) as conn:
        assert db.playbook_version(conn) == 1


def test_drafts_from_before_outcome_files(layout) -> None:
    fill(layout)
    for file in layout.applications.rglob("*.json"):
        if file.name in ("outcome.json", records.NO_FOLDER):
            file.unlink()
    layout.db_path.unlink()
    assert records.rebuild(layout)[0] == 1


def test_doctor_rebuilds(layout) -> None:
    from tracpilot.cli import app

    fill(layout)
    paths.write_data_dir(layout.root)
    result = CliRunner().invoke(app, ["doctor", "--rebuild-index"])
    assert "2 applications" in result.output, result.output
    with sqlite3.connect(layout.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0] == 2
