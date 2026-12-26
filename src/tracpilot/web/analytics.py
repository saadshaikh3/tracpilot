"""Figures for the dashboard (§10.2)."""

from __future__ import annotations

import csv
import io
import re
import sqlite3
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from tracpilot.db import POST_SUBMISSION, AppStatus

MIN_SAMPLE = 5  # rates from fewer applications are greyed out
MIN_WORDS = 50  # fewer means Trac's copy couldn't be read properly
STAGES = ("shortlisted", "interview", "offer")
_REACHED = {  # reaching a later stage means the earlier ones were passed
    AppStatus.SHORTLISTED: 1,
    AppStatus.INTERVIEW: 2,
    AppStatus.OFFER: 3,
}
_FAMILIES = (
    ("Emergency medicine", r"emergency|\bED\b|\bA&E\b"),
    ("Critical care and anaesthetics", r"critical care|intensive|\bICU\b|anaesth"),
    ("Acute medicine", r"acute|SDEC"),
    ("General medicine", r"general.*medicine|medicine"),
)
_DECIDED = {AppStatus.REJECTED, *_REACHED}


@dataclass
class Application:
    id: int
    title: str
    trust: str
    band: str | None
    location: str | None
    status: AppStatus
    status_raw: str | None
    status_changed: str
    applied: str | None
    closing: str | None
    words: int | None
    score: float | None
    interview: str | None
    vacancy_id: str | None
    advert_url: str | None
    stage: int  # 0 applied, 1 shortlisted, 2 interview, 3 offer

    @property
    def is_sent(self) -> bool:
        return self.status in POST_SUBMISSION


def _grade(text: str | None) -> str | None:
    """Trac's grade without the words every doctor's grade starts with."""
    return re.sub(r"^NHS (Medical & Dental|AfC): ", "", text) if text else None


def applications(conn: sqlite3.Connection) -> list[Application]:
    reached: dict[int, int] = defaultdict(int)
    for row in conn.execute("SELECT application_id, new_status FROM status_history"):
        stage = _REACHED.get(AppStatus(row["new_status"]), 0)
        reached[row["application_id"]] = max(reached[row["application_id"]], stage)
    out = []
    for r in conn.execute(
        "SELECT a.*, j.title, j.trust, j.band, j.location, j.site, j.closing_date, j.trac_ref,"
        " j.advert_url FROM applications a LEFT JOIN jobs j ON j.id = a.job_id"
    ):
        status = AppStatus(r["status"])
        out.append(
            Application(
                id=r["id"],
                title=r["title"] or r["ext_title"] or "Untitled",
                trust=r["trust"] or r["ext_trust"] or "",
                band=_grade(r["band"] or r["ext_band"]),
                location=r["location"] or r["site"] or r["ext_location"],
                status=status,
                status_raw=r["trac_status_raw"],
                status_changed=r["status_changed_at"],
                applied=r["submitted_at"] or r["applied_at"],
                closing=r["closing_date"],
                words=r["statement_words"],
                score=r["reviewer_score"],
                interview=r["interview_date"],
                vacancy_id=r["trac_ref"],
                advert_url=r["advert_url"],
                # A status corrected by hand to "rejected" keeps the stages it went through.
                stage=max(reached[r["id"]], _REACHED.get(status, 0)),
            )
        )
    return sorted(out, key=lambda a: (a.applied or a.status_changed, a.id), reverse=True)


@dataclass
class Rate:
    label: str
    part: int
    total: int

    @property
    def percent(self) -> int:
        return round(100 * self.part / self.total) if self.total else 0

    @property
    def small(self) -> bool:
        return self.total < MIN_SAMPLE


def funnel(sent: list[Application]) -> list[Rate]:
    """Each stage as a share of all applications sent."""
    out = [Rate("Applied", len(sent), len(sent))]
    for index, name in enumerate(STAGES, 1):
        out.append(Rate(name.capitalize(), sum(a.stage >= index for a in sent), len(sent)))
    return out


def family(title: str) -> str:
    return next((n for n, p in _FAMILIES if re.search(p, title, re.IGNORECASE)), "Other")


def has_answer(app: Application) -> bool:
    return app.status in _DECIDED or bool(app.stage)


def _length(app: Application) -> str | None:
    if not app.words or app.words < MIN_WORDS:
        return None
    low = min(app.words // 300 * 300, 1200)
    return f"{low}+ words" if low == 1200 else f"{low} to {low + 299} words"


BREAKDOWNS: dict[str, Callable[[Application], str | None]] = {
    "Type of job": lambda a: family(a.title),
    "Grade or band": lambda a: a.band,
    "Trust": lambda a: a.trust,
    "Statement length": _length,
}


def breakdown(sent: list[Application], key: Callable[[Application], str | None]) -> list[Rate]:
    """Shortlist rate by group, counting only applications with an answer."""
    groups: dict[str, list[Application]] = defaultdict(list)
    for app in sent:
        name = key(app)
        if name and has_answer(app):
            groups[name].append(app)
    rates = [Rate(n, sum(a.stage >= 1 for a in g), len(g)) for n, g in groups.items()]
    return sorted(rates, key=lambda r: (-r.total, r.label))


def all_breakdowns(conn: sqlite3.Connection) -> dict[str, list[Rate]]:
    sent = [a for a in applications(conn) if a.is_sent]
    return {name: breakdown(sent, key) for name, key in BREAKDOWNS.items()}


@dataclass
class VersionResult:
    """How drafts written with one playbook version did."""

    version: int  # 0: before there was a playbook
    drafts: int
    score: float | None  # average review score
    shortlisted: Rate


def by_playbook(conn: sqlite3.Connection, apps: list[Application]) -> list[VersionResult]:
    """Average review score and shortlist rate for each playbook version, oldest first.
    Applications made without TracPilot count as before the playbook."""
    used = dict(conn.execute("SELECT id, COALESCE(playbook_version, 0) FROM applications"))
    groups: dict[int, list[Application]] = defaultdict(list)
    for app in apps:
        groups[used.get(app.id, 0)].append(app)
    out = []
    for version in sorted(groups):
        group = groups[version]
        scores = [a.score for a in group if a.score is not None]
        answered = [a for a in group if a.is_sent and has_answer(a)]
        rate = Rate("Shortlisted", sum(a.stage >= 1 for a in answered), len(answered))
        average = round(sum(scores) / len(scores), 1) if scores else None
        out.append(VersionResult(version, len(group), average, rate))
    return out


def _day(text: str | None) -> date | None:
    try:
        return datetime.fromisoformat(text[:10]).date() if text else None
    except ValueError:
        return None


def per_week(sent: list[Application], weeks: int = 26, today: date | None = None) -> dict:
    """Applications sent in each of the last ``weeks`` weeks (Mondays)."""
    today = today or date.today()
    monday = today - timedelta(days=today.weekday())
    starts = [monday - timedelta(weeks=n) for n in range(weeks - 1, -1, -1)]
    counts = dict.fromkeys(starts, 0)
    for app in sent:
        day = _day(app.applied)
        if day and (start := day - timedelta(days=day.weekday())) in counts:
            counts[start] += 1
    return {"labels": [f"{d.day} {d:%b}" for d in starts], "values": list(counts.values())}


def shortlist_trend(sent: list[Application]) -> dict:
    """Shortlist rate so far, after each month's applications with an answer."""
    months: dict[str, list[Application]] = defaultdict(list)
    for app in sent:
        if app.applied and has_answer(app):
            months[app.applied[:7]].append(app)
    labels, values, sizes = [], [], []
    part = total = 0
    for month in sorted(months):
        part += sum(a.stage >= 1 for a in months[month])
        total += len(months[month])
        labels.append(f"{date.fromisoformat(month + '-01'):%b %Y}")
        values.append(round(100 * part / total))
        sizes.append(total)
    return {"labels": labels, "values": values, "sizes": sizes}


def search(
    apps: list[Application], *, text: str = "", status: str = "", since: str = "", until: str = ""
) -> list[Application]:
    words = text.casefold().split()
    out = []
    for app in apps:
        haystack = " ".join(
            filter(None, [app.title, app.trust, app.band, app.location, app.vacancy_id])
        ).casefold()
        when = (app.applied or app.status_changed)[:10]
        if (
            all(w in haystack for w in words)
            and status in ("", app.status.value)
            and (not since or when >= since)
            and (not until or when <= until)
        ):
            out.append(app)
    return out


def to_csv(apps: list[Application]) -> str:
    def safe(value: object) -> object:
        # A cell starting like this would run as a formula in a spreadsheet.
        return f"'{value}" if isinstance(value, str) and value[:1] in "=+-@\t\r" else value

    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(
        [
            "Applied",
            "Job",
            "Trust",
            "Grade",
            "Location",
            "Closing date",
            "Status",
            "Status recorded",
        ]
    )
    for a in apps:
        row = [a.applied, a.title, a.trust, a.band, a.location, a.closing]
        row += [a.status.value.replace("_", " "), a.status_changed]
        writer.writerow([safe(v) for v in row])
    return "\ufeff" + buffer.getvalue()  # so Excel reads it as UTF-8
