"""Read the applicant's Trac "Applications" list (§10.3).

Phase 2 provides the parser, built from the real page; matching rows to local applications,
the status history and notifications follow in Phase 6.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import urljoin

from tracpilot.db import AppStatus
from tracpilot.trac import selectors as sel

_SPACE = re.compile(r"\s+")

# Trac wording -> TracPilot status. Wording not listed here is kept raw and shown to the
# applicant to map once (Phase 6). Seen on the real site 2026-12-21: Draft, Deadline passed,
# Unsuccessful, Interview.
TRAC_STATUS_MAP: dict[str, AppStatus | None] = {
    "draft": None,  # started on Trac but not submitted: not an application yet
    "submitted": AppStatus.SUBMITTED,
    "deadline passed": None,  # a draft whose vacancy closed: never submitted (2026-12-22)
    "shortlisted": AppStatus.SHORTLISTED,
    "interview": AppStatus.INTERVIEW,
    "unsuccessful": AppStatus.REJECTED,
    "withdrawn": AppStatus.WITHDRAWN,
}


@dataclass
class TracApplication:
    application_id: str
    job_ref: str | None
    title: str
    employer: str | None
    status_text: str
    status_date_label: str | None = None  # e.g. "Last update:", "This vacancy closed on"
    status_date: str | None = None  # ISO date (and time when Trac shows one)
    details: dict[str, str] = field(default_factory=dict)  # Main area, Salary, Grade, ...
    manage_url: str | None = None

    @property
    def vacancy_id(self) -> str | None:
        """Trac job refs usually end in the vacancy number, e.g. 100-EX-1234567."""
        match = re.search(r"(\d{6,})$", self.job_ref or "")
        return match.group(1) if match else None

    @property
    def status(self) -> AppStatus | None:
        return TRAC_STATUS_MAP.get(self.status_text.casefold())


def _soup(html: str):
    from bs4 import BeautifulSoup

    return BeautifulSoup(html, "html.parser")


def _text(el) -> str:
    return _SPACE.sub(" ", el.get_text(" ")).strip() if el is not None else ""


def parse_trac_date(text: str) -> str | None:
    """'14-Dec-2026 00:00' -> '2026-12-14T00:00'; '23-Nov-2026' -> '2026-11-23'.

    Trac shortens months the British way, so September is "Sept".
    """
    text = re.sub(r"-([A-Za-z]{3})[A-Za-z]*-", r"-\1-", text.strip())
    for fmt, out in (("%d-%b-%Y %H:%M", "%Y-%m-%dT%H:%M"), ("%d-%b-%Y", "%Y-%m-%d")):
        try:
            return datetime.strptime(text, fmt).strftime(out)
        except ValueError:
            continue
    return None


def parse_application_list(
    html: str, base_url: str = sel.BASE_URL
) -> tuple[list[TracApplication], str | None]:
    """Parse one page of Trac's Applications list. Returns (rows, next page URL)."""
    s = sel.MY_APPLICATIONS
    soup = _soup(html)
    rows: list[TracApplication] = []
    for card in soup.select(s.card):
        refs: dict[str, str] = {}
        for ref in card.select(s.reference):
            value = ref.select_one(s.reference_value)
            if value is None:
                continue
            label = _text(ref).replace(_text(value), "").strip().casefold()
            refs[label] = _text(value)
        app_id = refs.get("application id")
        status_el = card.select_one(s.status)
        if not app_id or status_el is None:
            continue
        for hidden in status_el.select(".visually-hidden"):
            hidden.extract()

        details: dict[str, str] = {}
        for dt in card.select(s.info_term):
            dd = dt.find_next_sibling("dd")
            if dd is not None:
                details[_text(dt)] = _text(dd)

        label = date = None
        date_el = card.select_one(s.status_date)
        if date_el is not None:
            strong = date_el.find("strong")
            label = _text(strong) or None
            raw = _text(date_el).replace(label or "", "").strip()
            date = parse_trac_date(raw)

        link = card.select_one(s.manage_link)
        rows.append(
            TracApplication(
                application_id=app_id,
                job_ref=refs.get("job ref"),
                title=_text(card.select_one(s.title)),
                employer=_text(card.select_one(s.employer)) or None,
                status_text=_text(status_el),
                status_date_label=label,
                status_date=date,
                details=details,
                manage_url=urljoin(base_url, link["href"]) if link is not None else None,
            )
        )
    nxt = soup.select_one(s.next_page)
    next_url = urljoin(base_url, nxt["href"]) if nxt is not None and nxt.get("href") else None
    return rows, next_url
