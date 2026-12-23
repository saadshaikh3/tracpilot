"""Run saved filter sets on HealthJobsUK (Trac's job board) and parse the results.

Trac's own "Job Search" link goes to HealthJobsUK; each advert there links back to Trac to
apply. TracPilot fills in the sector's search form the way a person would (one search at a
time, paced), reads every results page up to ``limits.max_search_pages``, and then applies
the filter set's local rules (excluded keywords, trusts, salary floor, bands) as a second
pass. Closing dates, hours and contract types are on the advert itself and are checked when
the advert is read (Phase 4).
"""

from __future__ import annotations

import itertools
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import urljoin

from tracpilot.config import AFC_BANDS, band_index
from tracpilot.trac import selectors as sel

if TYPE_CHECKING:
    from collections.abc import Callable

    from tracpilot.config import FilterSet
    from tracpilot.trac.session import Navigator

_SPACE = re.compile(r"\s+")
_MONEY = r"(\d{1,3}(?:,\d{3})+|\d{4,})"
_SALARY = re.compile(rf"£?\s*{_MONEY}(?:\.\d+)?(?:\s*(?:-|\u2013|to)\s*£?\s*{_MONEY})?")
_BAND = re.compile(r"\bband\s*(\d(?:\s*[a-d])?)\b", re.IGNORECASE)


class SearchOptionNotFound(ValueError):
    """A filter set names a choice that isn't in HealthJobsUK's drop-down."""

    def __init__(self, what: str, wanted: str, available: list[str]) -> None:
        shown = ", ".join(available[:30]) + (" ..." if len(available) > 30 else "")
        super().__init__(f"{what} {wanted!r} isn't offered by the job board. Choices: {shown}")
        self.what, self.wanted, self.available = what, wanted, available


@dataclass
class JobSummary:
    """One search result. ``vacancy_id`` is Trac's vacancy number (the job's key)."""

    vacancy_id: str
    title: str
    job_url: str
    grade: str | None = None
    employer: str | None = None
    location: str | None = None
    speciality: str | None = None
    salary_text: str | None = None
    filter_sets: list[str] = field(default_factory=list)

    @property
    def application_url(self) -> str:
        return sel.ADVERT_URL_TEMPLATE.format(vacancy_id=self.vacancy_id)

    @property
    def salary_range(self) -> tuple[int | None, int | None]:
        return parse_salary(self.salary_text)

    def db_fields(self) -> dict[str, object]:
        low, high = self.salary_range
        return {
            "title": self.title,
            "trust": self.employer,
            "location": self.location,
            "band": self.grade,
            "salary_text": self.salary_text,
            "salary_min": low,
            "salary_max": high,
            "advert_url": self.job_url,
            "application_url": self.application_url,
            "filter_set": ", ".join(self.filter_sets) or None,
        }


@dataclass
class ResultPage:
    jobs: list[JobSummary]
    next_url: str | None


# --------------------------------------------------------------------------- parsing


def _soup(html: str):
    from bs4 import BeautifulSoup

    return BeautifulSoup(html, "html.parser")


def _text(el, caption: str | None = None) -> str | None:
    if el is None:
        return None
    if caption:
        for cap in el.select(caption):
            cap.extract()
    text = _SPACE.sub(" ", el.get_text(" ")).strip()
    return text or None


def vacancy_id_from_url(url: str) -> str | None:
    match = sel.VACANCY_ID_IN_URL.search(url) or re.search(r"/job-advert/(\d+)", url)
    return match.group(1) if match else None


def parse_results(html: str, base_url: str = sel.SEARCH_BASE_URL) -> ResultPage:
    """Parse one HealthJobsUK results page."""
    s = sel.SEARCH
    soup = _soup(html)
    jobs: list[JobSummary] = []
    for item in soup.select(s.result_item):
        link = item.select_one(s.result_link)
        if link is None or not link.get("href"):
            continue
        url = _strip_ts(urljoin(base_url, link["href"]))
        vacancy_id = vacancy_id_from_url(url)
        title = _text(item.select_one(s.result_title)) or link.get("title")
        if not vacancy_id or not title:
            continue
        jobs.append(
            JobSummary(
                vacancy_id=vacancy_id,
                title=title,
                job_url=url,
                grade=_text(item.select_one(s.result_grade)),
                employer=_text(item.select_one(s.result_employer)),
                location=_text(item.select_one(s.result_location)),
                speciality=_text(item.select_one(s.result_speciality), s.field_caption),
                salary_text=_text(item.select_one(s.result_salary), s.field_caption),
            )
        )
    nxt = soup.select_one(s.next_page)
    next_url = urljoin(base_url, nxt["href"]) if nxt is not None and nxt.get("href") else None
    return ResultPage(jobs, next_url)


def _strip_ts(url: str) -> str:
    """Drop HealthJobsUK's per-visit ``_ts`` counter so the same job keeps the same URL."""
    return re.sub(r"[?&]_ts=\d+$", "", url)


def parse_salary(text: str | None) -> tuple[int | None, int | None]:
    """First salary figure or range in the text, e.g. '£55,355 - £67,325 per annum'."""
    if not text:
        return None, None
    for match in _SALARY.finditer(text):
        low = int(match.group(1).replace(",", ""))
        if low < 1000:
            continue
        high = int(match.group(2).replace(",", "")) if match.group(2) else low
        return low, max(low, high)
    return None, None


def sector_links(html: str, base_url: str = sel.SEARCH_BASE_URL) -> dict[str, str]:
    """Sector label -> search page URL, from the HealthJobsUK home page."""
    out: dict[str, str] = {}
    for a in _soup(html).select(sel.SEARCH.sector_link):
        label = _text(a)
        if label and a.get("href"):
            out.setdefault(label, _strip_ts(urljoin(base_url, a["href"])))
    return out


def _norm(label: str) -> str:
    label = label.casefold().replace("&", " and ")
    return _SPACE.sub(" ", re.sub(r"[^\w ]", " ", label)).strip()


def match_label(what: str, wanted: str, labels: list[str]) -> str:
    """Find ``wanted`` among drop-down labels: exact, then ignoring case/punctuation/'&',
    then a single label containing it. Raises :class:`SearchOptionNotFound`."""
    if wanted in labels:
        return wanted
    target = _norm(wanted)
    exact = [lab for lab in labels if _norm(lab) == target]
    if exact:
        return exact[0]
    partial = [lab for lab in labels if target and target in _norm(lab)]
    if len(partial) == 1:
        return partial[0]
    raise SearchOptionNotFound(what, wanted, [lab for lab in labels if not lab.startswith("-")])


# --------------------------------------------------------------------------- local filters


def _band_of(grade: str | None) -> str | None:
    match = _BAND.search(grade or "")
    if not match:
        return None
    try:
        return AFC_BANDS[band_index(match.group(1).replace(" ", ""))]
    except ValueError:
        return None


def rejection_reason(job: JobSummary, fs: FilterSet) -> str | None:
    """Why the filter set's local rules exclude this job, or None if it passes."""
    # "NHS Medical & Dental: ..." starts most doctors' grades and says nothing about the job.
    grade = re.sub(r"medical\s*&\s*dental", "", job.grade or "", flags=re.IGNORECASE)
    haystack = " ".join(filter(None, [job.title, job.employer, job.speciality, grade])).casefold()
    for word in fs.excluded_keywords:
        if word.casefold() in haystack:
            return f"excluded keyword '{word}'"
    if fs.job_titles and not any(t.casefold() in job.title.casefold() for t in fs.job_titles):
        return "job title not in the list"
    employer = (job.employer or "").casefold()
    if fs.include_trusts and not any(t.casefold() in employer for t in fs.include_trusts):
        return "employer not in the trusts to include"
    for trust in fs.exclude_trusts:
        if trust.casefold() in employer:
            return f"excluded trust '{trust}'"
    _low, high = job.salary_range
    if fs.salary_floor and high is not None and high < fs.salary_floor:
        return f"salary below £{fs.salary_floor:,}"
    band = _band_of(job.grade)
    if band and fs.band_min and band_index(band) < band_index(fs.band_min):
        return f"band {band} below {fs.band_min}"
    if band and fs.band_max and band_index(band) > band_index(fs.band_max):
        return f"band {band} above {fs.band_max}"
    return None


# --------------------------------------------------------------------------- live search


@dataclass(frozen=True)
class Query:
    keyword: str
    grade: str | None
    place: str | None

    def describe(self) -> str:
        parts = [f"'{self.keyword}'" if self.keyword else "any keyword"]
        if self.grade:
            parts.append(self.grade)
        if self.place:
            parts.append(self.place)
        return ", ".join(parts)


def plan_queries(fs: FilterSet) -> list[Query]:
    """One search per keyword x grade x place (HealthJobsUK takes one of each at a time)."""
    keywords = fs.keywords or [""]
    grades: list[str | None] = list(fs.grades) or [None]
    places: list[str | None] = [loc.place for loc in fs.locations] or [None]
    return [Query(k, g, p) for k, g, p in itertools.product(keywords, grades, places)]


@dataclass
class SearchOutcome:
    jobs: list[JobSummary]
    excluded: list[tuple[JobSummary, str]]
    pages_read: int


def run_filter_set(
    nav: Navigator,
    fs: FilterSet,
    *,
    max_pages: int = 5,
    progress: Callable[[str], None] | None = None,
) -> SearchOutcome:
    """Run every search in a filter set and return the jobs that pass its local rules."""
    if not fs.sector:
        raise ValueError(
            f"Filter set '{fs.name}' has no sector. Set one such as 'Medical & Dental' or "
            "'Nursing & Midwifery'."
        )
    say = progress or (lambda _m: None)
    page = nav.page
    nav.goto(sel.SEARCH_HOME_URL)
    links = sector_links(page.content())
    if not links:
        from tracpilot.trac.session import site_changed

        raise site_changed(page, "search-home", "Couldn't find the job board's sector links.")
    sector_url = links[match_label("Sector", fs.sector, list(links))]

    found: dict[str, JobSummary] = {}
    pages_read = 0
    for query in plan_queries(fs):
        say(f"Searching {query.describe()}")
        nav.goto(sector_url)
        _fill_search_form(nav, fs, query)
        for _ in range(max_pages):
            result = parse_results(page.content())
            pages_read += 1
            for job in result.jobs:
                kept = found.setdefault(job.vacancy_id, job)
                if fs.name not in kept.filter_sets:
                    kept.filter_sets.append(fs.name)
            if not result.next_url:
                break
            nav.goto(result.next_url)

    kept_jobs: list[JobSummary] = []
    excluded: list[tuple[JobSummary, str]] = []
    for job in found.values():
        reason = rejection_reason(job, fs)
        if reason:
            excluded.append((job, reason))
        else:
            kept_jobs.append(job)
    return SearchOutcome(kept_jobs, excluded, pages_read)


def _options(page, css: str) -> list[str]:
    return page.locator(css).evaluate("el => [...el.options].map(o => o.textContent.trim())")


def _select(page, css: str, what: str, wanted: str) -> None:
    from tracpilot.trac.session import site_changed

    if page.locator(css).count() == 0:
        raise site_changed(page, "search-form", f"The search form has no {what} choice.")
    label = match_label(what, wanted, _options(page, css))
    page.locator(css).select_option(label=label)


def _fill_search_form(nav: Navigator, fs: FilterSet, query: Query) -> None:
    from tracpilot.trac.session import site_changed

    s = sel.SEARCH
    page = nav.page
    if page.locator(s.form).count() == 0:
        raise site_changed(page, "search-form", "Couldn't find the job search form.")
    page.locator(s.keywords).fill(query.keyword)
    if fs.occupation:
        _select(page, s.occupation, "Occupation", fs.occupation)
    if query.grade:
        _select(page, s.grade, "Grade", query.grade)
    if query.place:
        _select(page, s.region, "Region", s.region_uk_label)
        # The location list fills in after a region is chosen.
        page.wait_for_function(
            "css => (document.querySelector(css)?.options.length || 0) > 1",
            arg=s.location,
            timeout=15000,
        )
        _select(page, s.location, "Location", query.place)
    nav.pause()
    page.locator(s.submit).click()
    nav.settle()
