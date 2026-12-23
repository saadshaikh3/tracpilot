"""Bring application statuses in line with Trac's My applications (§10.3)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from tracpilot import db
from tracpilot.db import AppStatus, StatusSource
from tracpilot.reconcile.status_sync import TRAC_STATUS_MAP, TracApplication

if TYPE_CHECKING:
    import sqlite3

    from tracpilot.paths import DataLayout

GOOD_NEWS = {AppStatus.SHORTLISTED, AppStatus.INTERVIEW, AppStatus.OFFER}


@dataclass
class SyncResult:
    added: int = 0
    changed: list[str] = field(default_factory=list)
    good_news: list[str] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)  # wording the applicant should map


def status_for(conn: sqlite3.Connection, wording: str) -> tuple[bool, AppStatus | None]:
    """(known, status). A known wording without a status isn't a submitted application."""
    if wording.casefold() in TRAC_STATUS_MAP:
        return True, TRAC_STATUS_MAP[wording.casefold()]
    row = conn.execute(
        "SELECT mapped_status FROM trac_status_map WHERE raw_text = ?", (wording,)
    ).fetchone()
    if row is None:
        with conn:
            conn.execute(
                "INSERT INTO trac_status_map (raw_text, first_seen_at) VALUES (?, ?)",
                (wording, db.now_iso()),
            )
    if row is None or row[0] is None:
        return False, None
    return True, AppStatus(row[0])


def map_wording(conn: sqlite3.Connection, wording: str, status: AppStatus) -> None:
    """Remember what a wording means and apply it to the applications that have it."""
    with conn:
        conn.execute(
            "UPDATE trac_status_map SET mapped_status = ? WHERE raw_text = ?",
            (status.value, wording),
        )
    for row in conn.execute(
        "SELECT id FROM applications WHERE trac_status_raw = ?", (wording,)
    ).fetchall():
        db.set_application_status(conn, row["id"], status, StatusSource.TRAC, note=wording)


def _find(conn: sqlite3.Connection, row: TracApplication, applied: str | None) -> int | None:
    found = conn.execute(
        "SELECT id FROM applications WHERE trac_application_ref = ?", (row.application_id,)
    ).fetchone()
    if found is None and row.vacancy_id:
        found = conn.execute(
            "SELECT a.id FROM applications a JOIN jobs j ON j.id = a.job_id"
            " WHERE j.trac_ref = ? AND a.trac_application_ref IS NULL ORDER BY a.id DESC",
            (row.vacancy_id,),
        ).fetchone()
    if found is None and applied:
        found = conn.execute(
            "SELECT a.id FROM applications a JOIN jobs j ON j.id = a.job_id"
            " WHERE a.trac_application_ref IS NULL AND lower(j.title) = lower(?)"
            " AND lower(j.trust) = lower(?) AND substr(a.submitted_at, 1, 10) = ?",
            (row.title, row.employer or "", applied[:10]),
        ).fetchone()
    return found["id"] if found else None


def _detail(row: TracApplication, *names: str) -> str | None:
    for name, value in row.details.items():
        if any(n in name.casefold() for n in names):
            # Trac's icon names ("location_city Hereford") are part of the text.
            value = re.sub(r"^[a-z]+(_[a-z]+)+\s+", "", value).strip()
            return re.sub(r"^\((.*)\)$", r"\1", value) or None
    return None


def sync_rows(
    conn: sqlite3.Connection,
    rows: list[TracApplication],
    applied_on: dict[str, str] | None = None,
) -> SyncResult:
    """Update or add an application for every submitted row. ``applied_on`` gives the date
    submitted by application ID, where it is known."""
    result = SyncResult()
    applied_on = applied_on or {}
    for row in rows:
        known, status = status_for(conn, row.status_text)
        if not known and row.status_text not in result.unknown:
            result.unknown.append(row.status_text)
        if known and status is None:
            continue  # a draft
        applied = applied_on.get(row.application_id)
        app_id = _find(conn, row, applied)
        if app_id is None:
            app_id = db.create_application(
                conn, None, AppStatus.EXTERNAL_APPLIED, StatusSource.TRAC
            )
            result.added += 1
            is_new = True
        else:
            is_new = False
        interview = (
            row.status_date
            if status is AppStatus.INTERVIEW
            and "interview" in (row.status_date_label or "").casefold()
            else None
        )
        with conn:
            conn.execute(
                "UPDATE applications SET trac_application_ref = ?, trac_status_raw = ?,"
                " ext_title = ?, ext_trust = ?, ext_band = COALESCE(?, ext_band),"
                " ext_location = COALESCE(?, ext_location),"
                " applied_at = COALESCE(applied_at, ?),"
                " interview_date = COALESCE(?, interview_date) WHERE id = ?",
                (
                    row.application_id,
                    row.status_text,
                    row.title,
                    row.employer,
                    _detail(row, "grade", "band"),
                    _detail(row, "town", "location"),
                    applied,
                    interview,
                    app_id,
                ),
            )
        if status is None:
            continue
        note = f"Trac: {row.status_text}"
        if db.set_application_status(conn, app_id, status, StatusSource.TRAC, note=note):
            line = f"{row.title}, {row.employer}: {status.value.replace('_', ' ')}"
            if not is_new:
                result.changed.append(line)
                if status in GOOD_NEWS:
                    result.good_news.append(line)
    return result


def sync_from_imports(layout: DataLayout, conn: sqlite3.Connection) -> SyncResult:
    """Add applications already downloaded from Trac, so the dashboard is complete before
    the first live sync. Rows that have been synced before are left alone."""
    from tracpilot.drafting.retrieval import statement_from_copy
    from tracpilot.trac.past_applications import COPY_DIR, read_meta

    seen = {
        r[0]
        for r in conn.execute(
            "SELECT trac_application_ref FROM applications WHERE trac_application_ref IS NOT NULL"
        )
    }
    rows, dates, folders = [], {}, {}
    for item in db.recent_imports(conn):
        app_id = item["application_id"]
        meta = read_meta(layout, item["archive_dir"])
        if app_id in seen or meta is None:
            continue
        rows.append(
            TracApplication(
                application_id=app_id,
                job_ref=item["job_ref"],
                title=item["title"],
                employer=item["employer"],
                status_text=item["status_raw"],
                status_date=item["status_date"],
                details=meta.get("details") or {},
            )
        )
        folders[app_id] = item["archive_dir"]
        if meta["submission_date"]:
            dates[app_id] = meta["submission_date"]
    result = sync_rows(conn, rows, dates)
    for app_id, folder in folders.items():
        copy = layout.root / folder / COPY_DIR / "application.md"
        text = copy.read_text(encoding="utf-8") if copy.exists() else ""
        words = len(statement_from_copy(text).split()) or None
        with conn:
            conn.execute(
                "UPDATE applications SET archive_dir = COALESCE(archive_dir, ?),"
                " statement_words = COALESCE(statement_words, ?) WHERE trac_application_ref = ?",
                (folder, words, app_id),
            )
    return result
