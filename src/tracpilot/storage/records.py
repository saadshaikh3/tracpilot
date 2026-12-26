"""Keep what only the database knows in the application folders too, and rebuild the database
from the files (§8.5, §8.6)."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime
from typing import TYPE_CHECKING, Any

from tracpilot import db, paths

if TYPE_CHECKING:
    from pathlib import Path

    from tracpilot.paths import DataLayout

NO_FOLDER = "other_applications.json"  # seen on Trac, never downloaded
_SKIP = {"id", "job_id", "application_id"}
# Only the database has these: usage, run and sign-in history, and what Trac's words mean.
_CARRY = ("usage", "runs", "session_events", "trac_status_map", "meta", "playbook_versions")


def _plain(row: sqlite3.Row) -> dict[str, Any]:
    return {k: row[k] for k in row.keys() if k not in _SKIP}  # noqa: SIM118


def _write_if_changed(path: Path, data: Any) -> None:
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    if not path.exists() or paths.read_text(path) != text:
        paths.atomic_write_text(path, text)


def write(layout: DataLayout, conn: sqlite3.Connection) -> None:
    """Write outcome.json for every application."""
    others = []
    for row in conn.execute("SELECT * FROM applications ORDER BY id").fetchall():
        job = conn.execute("SELECT * FROM jobs WHERE id = ?", (row["job_id"],)).fetchone()
        history = conn.execute(
            "SELECT * FROM status_history WHERE application_id = ? ORDER BY id", (row["id"],)
        ).fetchall()
        data = {
            "application": _plain(row),
            "job": _plain(job) if job else None,
            "history": [_plain(h) for h in history],
        }
        folder = layout.root / row["archive_dir"] if row["archive_dir"] else None
        if folder and folder.is_dir():
            _write_if_changed(folder / "outcome.json", data)
        else:
            others.append(data)
    if others or (layout.applications / NO_FOLDER).exists():
        _write_if_changed(layout.applications / NO_FOLDER, others)


def _insert(conn: sqlite3.Connection, table: str, values: dict[str, Any]) -> int:
    known = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    values = {k: v for k, v in values.items() if k in known}
    marks = ", ".join("?" * len(values))
    names = ", ".join(values)
    cur = conn.execute(
        f"INSERT OR REPLACE INTO {table} ({names}) VALUES ({marks})", [*values.values()]
    )
    return int(cur.lastrowid)


def _restore(conn: sqlite3.Connection, data: dict[str, Any]) -> int:
    job_id = None
    if data.get("job"):
        found = conn.execute(
            "SELECT id FROM jobs WHERE trac_ref = ?", (data["job"]["trac_ref"],)
        ).fetchone()
        job_id = found[0] if found else _insert(conn, "jobs", data["job"])
    app_id = _insert(conn, "applications", data["application"] | {"job_id": job_id})
    for entry in data["history"]:
        _insert(conn, "status_history", entry | {"application_id": app_id})
    return app_id


def _load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _rebuild_into(conn: sqlite3.Connection, layout: DataLayout) -> int:
    """Fill an empty database from the files. Returns the number of applications."""
    from tracpilot.drafting import drafter
    from tracpilot.reconcile import sync
    from tracpilot.trac.past_applications import read_meta

    by_folder: dict[str, int] = {}
    folders = sorted(p for p in layout.applications.iterdir() if p.is_dir())
    with conn:
        for folder in folders:
            relative = folder.relative_to(layout.root).as_posix()
            if (folder / "outcome.json").exists():
                by_folder[folder.name] = _restore(conn, _load(folder / "outcome.json"))
            meta = read_meta(layout, relative)
            if meta:
                _insert(
                    conn,
                    "trac_imports",
                    {
                        "application_id": meta["application_id"],
                        "job_ref": meta.get("job_ref"),
                        "title": meta["title"],
                        "employer": meta.get("employer"),
                        "status_raw": meta["status_text"],
                        "status_date": meta.get("status_date"),
                        "archive_dir": relative,
                        "documents": len(meta.get("documents") or []),
                        "text_chars": meta.get("text_chars") or 0,
                        "imported_at": meta.get("imported_at") or db.now_iso(),
                    },
                )
        others = layout.applications / NO_FOLDER
        for data in _load(others) if others.exists() else []:
            _restore(conn, data)
    for folder in folders:  # adverts and drafts from before there was an outcome.json
        if folder.name in by_folder or not (folder / "job.json").exists():
            continue
        job = _load(folder / "job.json")
        ref = job.get("vacancy_id") or folder.name.rpartition("_")[2]
        db.upsert_job(
            conn,
            ref,
            title=job["title"],
            trust=job.get("employer"),
            advert_url=job.get("advert_url"),
        )
        draft = drafter.load_draft(folder)
        if draft:
            drafter.save_draft(layout, conn, draft)
            row = conn.execute("SELECT MAX(id) FROM applications").fetchone()
            by_folder[folder.name] = row[0]
    with conn:
        for path in sorted(layout.critiques.glob("*.json")):
            data = _load(path)
            if app_id := by_folder.get(data["application"]):
                review = data["review"]
                _insert(
                    conn,
                    "critiques",
                    {
                        "application_id": app_id,
                        "created_at": review["created_at"],
                        "model": review["model"],
                        "overall_score": review["overall"],
                        "path": path.relative_to(layout.root).as_posix(),
                    },
                )
        kept = {r[0] for r in conn.execute("SELECT version FROM playbook_versions")}
        for path in sorted(layout.playbook_history.glob("v*.json")):
            if int(path.stem[1:]) in kept:
                continue
            when = datetime.fromtimestamp(path.stat().st_mtime).astimezone()
            _insert(
                conn,
                "playbook_versions",
                {
                    "version": int(path.stem[1:]),
                    "created_at": when.isoformat(timespec="seconds"),
                    "path": path.relative_to(layout.root).as_posix(),
                    "note": "Found when the index was rebuilt",
                },
            )
    sync.sync_from_imports(layout, conn)
    return conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0]


def _carry_over(conn: sqlite3.Connection, old: Path) -> list[str]:
    """Copy what the files don't hold from the old database. Returns the tables lost."""
    lost = []
    with closing(sqlite3.connect(old)) as source:
        source.row_factory = sqlite3.Row
        for table in _CARRY:
            try:
                rows = source.execute(f"SELECT * FROM {table}").fetchall()
                with conn:
                    for row in rows:
                        _insert(conn, table, dict(row))
            except sqlite3.DatabaseError:
                lost.append(table)
        try:
            unseen = source.execute(  # started but never submitted: nothing on disk
                "SELECT * FROM trac_imports WHERE archive_dir = ''"
            ).fetchall()
            with conn:
                for row in unseen:
                    _insert(conn, "trac_imports", dict(row))
        except sqlite3.DatabaseError:
            lost.append("trac_imports")
    return lost


def rebuild(layout: DataLayout) -> tuple[int, Path | None, list[str]]:
    """Build a new database from the files. The old one is kept beside it.

    Returns (applications, where the old database is now, what couldn't be carried over).
    """
    fresh = layout.root / "tracpilot.rebuilt.db"
    for name in (fresh, *(fresh.with_name(fresh.name + s) for s in ("-wal", "-shm"))):
        name.unlink(missing_ok=True)
    old = layout.db_path
    lost: list[str] = []
    if old.exists():  # bring its last changes into the main file
        try:
            with closing(sqlite3.connect(old)) as conn:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.DatabaseError:
            pass
    with closing(db.connect(fresh)) as conn:
        db.init_db(conn)
        if old.exists():
            lost = _carry_over(conn, old)
        count = _rebuild_into(conn, layout)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    kept = None
    if old.exists():
        kept = old.with_name(f"tracpilot.old-{datetime.now():%Y%m%d-%H%M%S}.db")
        os.replace(old, kept)
        for suffix in ("-wal", "-shm"):
            old.with_name(old.name + suffix).unlink(missing_ok=True)
    os.replace(fresh, old)
    return count, kept, lost
