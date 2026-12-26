"""SQLite index of jobs, applications, statuses, runs and usage.

The database is an *index*: the files in the data folder are the source of truth and the
index must be rebuildable from them (``tracpilot doctor --rebuild-index``, Phase 8).
"""

from __future__ import annotations

import itertools
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 4


class AppStatus(StrEnum):
    # Drafting and submission lifecycle
    NEW = "new"
    DRAFTED = "drafted"
    NEEDS_INPUT = "needs_input"
    APPROVED = "approved"
    SUBMITTED = "submitted"
    FAILED = "failed"
    SKIPPED = "skipped"
    DRAFT_REJECTED = "draft_rejected"
    # After submission (reconciled from Trac or entered manually)
    UNDER_REVIEW = "under_review"
    SHORTLISTED = "shortlisted"
    INTERVIEW = "interview"
    OFFER = "offer"
    REJECTED = "rejected"
    WITHDRAWN = "withdrawn"
    CLOSED_NO_RESPONSE = "closed_no_response"
    # Applications made outside TracPilot, found by the status sync
    EXTERNAL_APPLIED = "external_applied"


# Values accepted by `tracpilot outcome`.
OUTCOME_STATUSES: tuple[AppStatus, ...] = (
    AppStatus.SHORTLISTED,
    AppStatus.INTERVIEW,
    AppStatus.OFFER,
    AppStatus.REJECTED,
    AppStatus.WITHDRAWN,
)

# Statuses that mean the application has left the draft queue.
POST_SUBMISSION: frozenset[AppStatus] = frozenset(
    {
        AppStatus.SUBMITTED,
        AppStatus.UNDER_REVIEW,
        AppStatus.SHORTLISTED,
        AppStatus.INTERVIEW,
        AppStatus.OFFER,
        AppStatus.REJECTED,
        AppStatus.WITHDRAWN,
        AppStatus.CLOSED_NO_RESPONSE,
        AppStatus.EXTERNAL_APPLIED,
    }
)


class JobStatus(StrEnum):
    NEW = "new"
    QUEUED = "queued"  # an application row exists
    SKIPPED = "skipped"  # filtered out or skipped by the applicant
    EXTERNAL = "external"  # application isn't on Trac
    CLOSED = "closed"


class RunStatus(StrEnum):
    RUNNING = "running"
    SUCCESS = "success"
    PARTIAL = "partial"
    FAILED = "failed"
    BLOCKED = "blocked"


class SessionEvent(StrEnum):
    """What happened to the Trac browser session, for measuring how long sessions last."""

    SECURITY_CHECK_SHOWN = "security_check_shown"
    SECURITY_CHECK_CLEARED = "security_check_cleared"
    SECURITY_CHECK_TIMEOUT = "security_check_timeout"
    LOGGED_IN = "logged_in"
    LOGIN_EXPIRED = "login_expired"
    LOGIN_FAILED = "login_failed"


class StatusSource(StrEnum):
    PIPELINE = "pipeline"
    TRAC = "trac"
    MANUAL = "manual"


def _check(values: Any) -> str:
    return ", ".join(f"'{v.value}'" for v in values)


SCHEMA = f"""
CREATE TABLE IF NOT EXISTS jobs (
    id                INTEGER PRIMARY KEY,
    trac_ref          TEXT NOT NULL UNIQUE,
    title             TEXT NOT NULL,
    trust             TEXT,
    site              TEXT,
    location          TEXT,
    band              TEXT,
    salary_text       TEXT,
    salary_min        INTEGER,
    salary_max        INTEGER,
    contract_type     TEXT,
    hours             TEXT,
    closing_date      TEXT,
    advert_url        TEXT,
    application_url   TEXT,
    description_text  TEXT,
    person_spec_text  TEXT,
    attachments_json  TEXT NOT NULL DEFAULT '[]',
    filter_set        TEXT,
    first_seen_at     TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'new' CHECK (status IN ({_check(JobStatus)}))
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);

CREATE TABLE IF NOT EXISTS applications (
    id                   INTEGER PRIMARY KEY,
    job_id               INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
    status               TEXT NOT NULL CHECK (status IN ({_check(AppStatus)})),
    status_source        TEXT NOT NULL DEFAULT 'pipeline'
                         CHECK (status_source IN ({_check(StatusSource)})),
    status_changed_at    TEXT NOT NULL,
    trac_status_raw      TEXT,
    trac_application_ref TEXT,
    archive_dir          TEXT,
    -- for rows imported from Trac with no local job
    ext_title            TEXT,
    ext_trust            TEXT,
    ext_band             TEXT,
    ext_location         TEXT,
    applied_at           TEXT,
    approved_at          TEXT,
    submitted_at         TEXT,
    failure_reason       TEXT,
    edited_by_applicant  INTEGER NOT NULL DEFAULT 0,
    use_as_example       INTEGER NOT NULL DEFAULT 1,
    reviewer_score       REAL,
    statement_words      INTEGER,
    playbook_version     INTEGER,
    interview_date       TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_applications_status ON applications(status);
CREATE UNIQUE INDEX IF NOT EXISTS idx_applications_trac_ref
    ON applications(trac_application_ref) WHERE trac_application_ref IS NOT NULL;

CREATE TABLE IF NOT EXISTS status_history (
    id              INTEGER PRIMARY KEY,
    application_id  INTEGER NOT NULL REFERENCES applications(id) ON DELETE CASCADE,
    changed_at      TEXT NOT NULL,
    old_status      TEXT,
    new_status      TEXT NOT NULL,
    source          TEXT NOT NULL CHECK (source IN ({_check(StatusSource)})),
    note            TEXT
);
CREATE INDEX IF NOT EXISTS idx_history_app ON status_history(application_id);

-- Trac's wording -> TracPilot status. NULL mapped_status = unknown, shown for the applicant.
CREATE TABLE IF NOT EXISTS trac_status_map (
    raw_text       TEXT PRIMARY KEY,
    mapped_status  TEXT CHECK (mapped_status IS NULL OR mapped_status IN ({_check(AppStatus)})),
    first_seen_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id            INTEGER PRIMARY KEY,
    started_at    TEXT NOT NULL,
    finished_at   TEXT,
    status        TEXT NOT NULL CHECK (status IN ({_check(RunStatus)})),
    dry_run       INTEGER NOT NULL DEFAULT 0,
    jobs_found    INTEGER NOT NULL DEFAULT 0,
    drafted       INTEGER NOT NULL DEFAULT 0,
    submitted     INTEGER NOT NULL DEFAULT 0,
    failed        INTEGER NOT NULL DEFAULT 0,
    needs_input   INTEGER NOT NULL DEFAULT 0,
    message       TEXT,
    log_path      TEXT
);

CREATE TABLE IF NOT EXISTS critiques (
    id              INTEGER PRIMARY KEY,
    application_id  INTEGER NOT NULL REFERENCES applications(id) ON DELETE CASCADE,
    created_at      TEXT NOT NULL,
    model           TEXT,
    overall_score   REAL,
    path            TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS playbook_versions (
    id          INTEGER PRIMARY KEY,
    version     INTEGER NOT NULL UNIQUE,
    created_at  TEXT NOT NULL,
    path        TEXT NOT NULL,
    note        TEXT
);

-- Token usage per Claude call, for the monthly spend cap and cost estimates.
CREATE TABLE IF NOT EXISTS usage (
    id                  INTEGER PRIMARY KEY,
    created_at          TEXT NOT NULL,
    backend             TEXT NOT NULL,
    model               TEXT NOT NULL,
    purpose             TEXT NOT NULL,
    input_tokens        INTEGER NOT NULL DEFAULT 0,
    output_tokens       INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens   INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens  INTEGER NOT NULL DEFAULT 0,
    est_cost_usd        REAL
);

-- Schema v2: Trac session history (security checks, logins).
CREATE TABLE IF NOT EXISTS session_events (
    id     INTEGER PRIMARY KEY,
    at     TEXT NOT NULL,
    kind   TEXT NOT NULL CHECK (kind IN ({_check(SessionEvent)})),
    note   TEXT
);
CREATE INDEX IF NOT EXISTS idx_session_events_kind ON session_events(kind, at);

-- Schema v3: submitted applications downloaded from Trac (profile sources, §8.7).
CREATE TABLE IF NOT EXISTS trac_imports (
    application_id  TEXT PRIMARY KEY,
    job_ref         TEXT,
    title           TEXT NOT NULL,
    employer        TEXT,
    status_raw      TEXT NOT NULL,
    status_date     TEXT,
    archive_dir     TEXT NOT NULL,
    documents       INTEGER NOT NULL DEFAULT 0,
    text_chars      INTEGER NOT NULL DEFAULT 0,
    imported_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key    TEXT PRIMARY KEY,
    value  TEXT
);
"""


class SchemaTooNew(RuntimeError):
    pass


def now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def schema_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def init_db(conn: sqlite3.Connection) -> None:
    """Create or upgrade the schema. Safe to call on every start."""
    current = schema_version(conn)
    if current > SCHEMA_VERSION:
        raise SchemaTooNew(
            f"tracpilot.db uses schema v{current}, newer than this TracPilot (v{SCHEMA_VERSION})."
            " Run `tracpilot self-update`."
        )
    with conn:
        conn.executescript(SCHEMA)
        for name in ("ext_band", "ext_location"):  # v4; missing from older files
            columns = {row[1] for row in conn.execute("PRAGMA table_info(applications)")}
            if name not in columns:
                conn.execute(f"ALTER TABLE applications ADD COLUMN {name} TEXT")
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


@contextmanager
def open_db(path: Path) -> Iterator[sqlite3.Connection]:
    conn = connect(path)
    try:
        init_db(conn)
        yield conn
    finally:
        conn.close()


# --------------------------------------------------------------------------- jobs

_JOB_FIELDS = (
    "title",
    "trust",
    "site",
    "location",
    "band",
    "salary_text",
    "salary_min",
    "salary_max",
    "contract_type",
    "hours",
    "closing_date",
    "advert_url",
    "application_url",
    "description_text",
    "person_spec_text",
    "attachments_json",
    "filter_set",
)


def upsert_job(conn: sqlite3.Connection, trac_ref: str, **fields: Any) -> tuple[int, bool]:
    """Insert or update a job keyed on Trac's reference. Returns (job id, created)."""
    unknown = set(fields) - set(_JOB_FIELDS)
    if unknown:
        raise ValueError(f"unknown job fields: {sorted(unknown)}")
    existing = conn.execute("SELECT id FROM jobs WHERE trac_ref = ?", (trac_ref,)).fetchone()
    if existing is None and not fields.get("title"):
        raise ValueError("a new job needs a title")
    with conn:
        if existing is None:
            cols = ["trac_ref", "first_seen_at", *fields]
            vals = [trac_ref, now_iso(), *fields.values()]
            cur = conn.execute(
                f"INSERT INTO jobs ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                vals,
            )
            return int(cur.lastrowid), True
        # A page that doesn't show something never wipes what another page said.
        fields = {k: v for k, v in fields.items() if v is not None}
        if fields:
            sets = ", ".join(f"{k} = ?" for k in fields)
            conn.execute(f"UPDATE jobs SET {sets} WHERE id = ?", [*fields.values(), existing["id"]])
        return int(existing["id"]), False


# --------------------------------------------------------------------------- applications


def create_application(
    conn: sqlite3.Connection,
    job_id: int | None,
    status: AppStatus = AppStatus.NEW,
    source: StatusSource = StatusSource.PIPELINE,
) -> int:
    ts = now_iso()
    with conn:
        cur = conn.execute(
            "INSERT INTO applications (job_id, status, status_source, status_changed_at,"
            " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (job_id, status.value, source.value, ts, ts, ts),
        )
        app_id = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO status_history (application_id, changed_at, old_status, new_status,"
            " source) VALUES (?, ?, NULL, ?, ?)",
            (app_id, ts, status.value, source.value),
        )
        if job_id is not None:
            conn.execute(
                "UPDATE jobs SET status = ? WHERE id = ?", (JobStatus.QUEUED.value, job_id)
            )
    return app_id


class ApplicationNotFound(LookupError):
    pass


def get_application(conn: sqlite3.Connection, app_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT a.*, j.title AS job_title, j.trust AS job_trust, j.trac_ref AS job_trac_ref"
        " FROM applications a LEFT JOIN jobs j ON j.id = a.job_id WHERE a.id = ?",
        (app_id,),
    ).fetchone()
    if row is None:
        raise ApplicationNotFound(f"No application with id {app_id}.")
    return row


def set_application_status(
    conn: sqlite3.Connection,
    app_id: int,
    new_status: AppStatus,
    source: StatusSource,
    note: str | None = None,
) -> bool:
    """Change an application's status and record it in the history.

    A status the applicant entered manually is never overwritten by the Trac sync, so
    manual entries win over automatic ones. Returns True if the status changed.
    """
    row = get_application(conn, app_id)
    old = AppStatus(row["status"])
    if source is StatusSource.TRAC and row["status_source"] == StatusSource.MANUAL.value:
        return False
    if old is new_status and row["status_source"] == source.value:
        return False
    ts = now_iso()
    with conn:
        conn.execute(
            "UPDATE applications SET status = ?, status_source = ?, status_changed_at = ?,"
            " updated_at = ? WHERE id = ?",
            (new_status.value, source.value, ts, ts, app_id),
        )
        conn.execute(
            "INSERT INTO status_history (application_id, changed_at, old_status, new_status,"
            " source, note) VALUES (?, ?, ?, ?, ?, ?)",
            (app_id, ts, old.value, new_status.value, source.value, note),
        )
    return old is not new_status


def status_history(conn: sqlite3.Connection, app_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM status_history WHERE application_id = ? ORDER BY id", (app_id,)
    ).fetchall()


def queue_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """Counts for `tracpilot status`: new jobs plus applications by queue state."""
    counts = {
        "new": int(
            conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE status = ?", (JobStatus.NEW.value,)
            ).fetchone()[0]
        ),
        "drafted": 0,
        "needs_input": 0,
        "approved": 0,
        "submitted": 0,
        "failed": 0,
    }
    for row in conn.execute("SELECT status, COUNT(*) AS n FROM applications GROUP BY status"):
        status = AppStatus(row["status"])
        if status in POST_SUBMISSION and status is not AppStatus.EXTERNAL_APPLIED:
            counts["submitted"] += row["n"]
        elif status.value in counts:
            counts[status.value] += row["n"]
    return counts


# --------------------------------------------------------------------------- runs


def start_run(conn: sqlite3.Connection, dry_run: bool = False) -> int:
    with conn:
        cur = conn.execute(
            "INSERT INTO runs (started_at, status, dry_run) VALUES (?, ?, ?)",
            (now_iso(), RunStatus.RUNNING.value, int(dry_run)),
        )
    return int(cur.lastrowid)


def finish_run(
    conn: sqlite3.Connection, run_id: int, status: RunStatus, message: str = "", **counts: int
) -> None:
    allowed = {"jobs_found", "drafted", "submitted", "failed", "needs_input"}
    if set(counts) - allowed:
        raise ValueError(f"unknown run counters: {sorted(set(counts) - allowed)}")
    sets = ", ".join(f"{k} = ?" for k in counts)
    sql = "UPDATE runs SET finished_at = ?, status = ?, message = ?"
    sql += f", {sets}" if sets else ""
    with conn:
        conn.execute(
            sql + " WHERE id = ?",
            (now_iso(), status.value, message, *counts.values(), run_id),
        )


def last_run(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()


def playbook_version(conn: sqlite3.Connection) -> int | None:
    """The playbook version drafts are written with now, or None if there isn't one."""
    return conn.execute("SELECT MAX(version) FROM playbook_versions").fetchone()[0]


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    with conn:
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))


# --------------------------------------------------------------------------- Trac session


def record_session_event(
    conn: sqlite3.Connection, kind: SessionEvent, note: str | None = None, at: str | None = None
) -> None:
    with conn:
        conn.execute(
            "INSERT INTO session_events (at, kind, note) VALUES (?, ?, ?)",
            (at or now_iso(), kind.value, note),
        )


def _last_event(conn: sqlite3.Connection, kind: SessionEvent) -> datetime | None:
    row = conn.execute(
        "SELECT at FROM session_events WHERE kind = ? ORDER BY at DESC, id DESC LIMIT 1",
        (kind.value,),
    ).fetchone()
    return datetime.fromisoformat(row[0]) if row else None


def session_summary(conn: sqlite3.Connection, now: datetime | None = None) -> dict[str, Any]:
    """How long Trac sessions are lasting, from the recorded history.

    ``typical_check_gap_days`` is the median time between security checks being shown
    (needs at least two), which says how often the applicant has to step in.
    """
    now = now or datetime.now(UTC)
    shown = [
        datetime.fromisoformat(r[0])
        for r in conn.execute(
            "SELECT at FROM session_events WHERE kind = ? ORDER BY at",
            (SessionEvent.SECURITY_CHECK_SHOWN.value,),
        )
    ]
    gaps = sorted((b - a).total_seconds() / 86400 for a, b in itertools.pairwise(shown))
    median = None
    if gaps:
        mid = len(gaps) // 2
        median = gaps[mid] if len(gaps) % 2 else (gaps[mid - 1] + gaps[mid]) / 2
    cleared = _last_event(conn, SessionEvent.SECURITY_CHECK_CLEARED)
    login = _last_event(conn, SessionEvent.LOGGED_IN)
    return {
        "last_check_cleared_at": cleared,
        "days_since_check_cleared": (now - cleared).total_seconds() / 86400 if cleared else None,
        "last_login_at": login,
        "checks_shown": len(shown),
        "typical_check_gap_days": median,
    }


# --------------------------------------------------------------------------- Claude usage


def record_usage(conn: sqlite3.Connection, generation: Any, purpose: str) -> None:
    """Record the tokens one Claude call used (for the spend cap and the dashboard)."""
    with conn:
        conn.execute(
            "INSERT INTO usage (created_at, backend, model, purpose, input_tokens, output_tokens,"
            " cache_read_tokens, cache_write_tokens, est_cost_usd)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                now_iso(),
                generation.backend,
                generation.model,
                purpose,
                generation.input_tokens,
                generation.output_tokens,
                generation.cache_read_tokens,
                generation.cache_write_tokens,
                generation.cost_usd,
            ),
        )


def api_spend_this_month(conn: sqlite3.Connection, now: datetime | None = None) -> float:
    """Estimated Anthropic API spend so far this calendar month (Claude Code use excluded:
    it is covered by the applicant's plan)."""
    month = (now or datetime.now(UTC)).strftime("%Y-%m")
    row = conn.execute(
        "SELECT COALESCE(SUM(est_cost_usd), 0) FROM usage"
        " WHERE backend = 'anthropic_api' AND substr(created_at, 1, 7) = ?",
        (month,),
    ).fetchone()
    return float(row[0])


# --------------------------------------------------------------------------- Trac imports (§8.7)


def record_import(conn: sqlite3.Connection, imported: Any) -> None:
    with conn:
        conn.execute(
            "INSERT INTO trac_imports (application_id, job_ref, title, employer, status_raw,"
            " status_date, archive_dir, documents, text_chars, imported_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(application_id) DO UPDATE SET job_ref=excluded.job_ref,"
            " title=excluded.title, employer=excluded.employer, status_raw=excluded.status_raw,"
            " status_date=excluded.status_date, archive_dir=excluded.archive_dir,"
            " documents=excluded.documents, text_chars=excluded.text_chars,"
            " imported_at=excluded.imported_at",
            (
                imported.application_id,
                imported.job_ref,
                imported.title,
                imported.employer,
                imported.status_text,
                imported.status_date,
                imported.folder,
                len(imported.documents),
                imported.text_chars,
                now_iso(),
            ),
        )


def all_imports(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Every application looked at. An empty archive_dir means it was never submitted."""
    return list(conn.execute("SELECT application_id, archive_dir FROM trac_imports"))


def import_folder(conn: sqlite3.Connection, application_id: str) -> str | None:
    row = conn.execute(
        "SELECT archive_dir FROM trac_imports WHERE application_id = ?", (application_id,)
    ).fetchone()
    return row[0] if row else None


def recent_imports(conn: sqlite3.Connection, limit: int | None = None) -> list[sqlite3.Row]:
    """Imported applications, newest first (Trac application IDs increase over time)."""
    sql = (
        "SELECT * FROM trac_imports WHERE archive_dir != ''"
        " ORDER BY CAST(application_id AS INTEGER) DESC"
    )
    if limit is not None:
        sql += f" LIMIT {int(limit)}"
    return list(conn.execute(sql))
