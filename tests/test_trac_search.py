"""Searching HealthJobsUK (Trac's job board): parsing, local filters and the live form."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from tests.browser import fixture_html, no_pause, offline_page
from tracpilot import db
from tracpilot.config import FilterSet, Location
from tracpilot.trac import search
from tracpilot.trac.search import JobSummary, SearchOptionNotFound
from tracpilot.trac.session import Navigator

PAGE1 = fixture_html("healthjobsuk/results_page1.html")
LAST = fixture_html("healthjobsuk/results_last_page.html")
NONE = fixture_html("healthjobsuk/results_none.html")
HOME = fixture_html("healthjobsuk/home.html")
SECTOR = fixture_html("healthjobsuk/search_medical_dental.html")


def test_parse_results_page() -> None:
    page = search.parse_results(PAGE1)
    assert len(page.jobs) == 6
    first = page.jobs[0]
    assert first.vacancy_id == "8419222"
    assert first.title == "Locum Consultant in General Medicine (Medicine Escalation)"
    assert first.grade == "Locum Consultant"
    assert first.employer == "University Hospitals of North Midlands NHS Trust"
    assert first.location == "Stoke-on-Trent/ Stafford"
    assert first.speciality == "General Medicine"
    assert first.salary_text.startswith("£113,565 - £150,569")
    assert first.salary_range == (113565, 150569)
    assert first.job_url.startswith("https://www.healthjobsuk.com/job/UK/")
    assert "_ts=" not in first.job_url
    assert first.application_url == "https://apps.trac.jobs/job-advert/8419222"
    assert page.next_url and "_pg=2" in page.next_url


def test_last_and_empty_pages() -> None:
    last = search.parse_results(LAST)
    assert last.jobs and last.next_url is None
    empty = search.parse_results(NONE)
    assert empty.jobs == [] and empty.next_url is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("£55,355 - £67,325 per annum, plus £149 HCAS", (55355, 67325)),
        ("£52656 - £65048 + London Weighting £2162", (52656, 65048)),
        ("£63,696 to £102,689", (63696, 102689)),
        ("£42,995 per annum", (42995, 42995)),
        ("In line with TPD sessional payments", (None, None)),
        ("Dependant on experience", (None, None)),
        (None, (None, None)),
    ],
)
def test_parse_salary(text, expected) -> None:
    assert search.parse_salary(text) == expected


def test_sector_links() -> None:
    links = search.sector_links(HOME)
    assert links["Medical & Dental"] == "https://www.healthjobsuk.com/job_search/s2/Medical_Dental"
    assert "Nursing & Midwifery" in links


def test_match_label() -> None:
    labels = ["- Any grade -", "Specialty Doctor", "Specialty Trainee (ST1/2)", "Consultant"]
    assert search.match_label("Grade", "Specialty Doctor", labels) == "Specialty Doctor"
    assert search.match_label("Grade", "specialty doctor", labels) == "Specialty Doctor"
    assert search.match_label("Grade", "ST1/2", labels) == "Specialty Trainee (ST1/2)"
    assert search.match_label("Sector", "Medical and Dental", ["Medical & Dental"]) == (
        "Medical & Dental"
    )
    with pytest.raises(SearchOptionNotFound) as exc:
        search.match_label("Grade", "Specialty", labels)  # ambiguous
    assert "Specialty Doctor" in str(exc.value)
    assert "- Any grade -" not in exc.value.available


def _job(**kw) -> JobSummary:
    base = {
        "vacancy_id": "1",
        "title": "Clinical Fellow in Emergency Medicine",
        "job_url": "https://www.healthjobsuk.com/job/x-v1",
        "grade": "Clinical Fellow",
        "employer": "Example NHS Trust",
        "salary_text": "£55,355 - £67,325",
    }
    return JobSummary(**{**base, **kw})


def test_local_filter_rules() -> None:
    fs = FilterSet(name="t", sector="Medical & Dental")
    assert search.rejection_reason(_job(), fs) is None
    assert "excluded keyword" in search.rejection_reason(
        _job(), fs.model_copy(update={"excluded_keywords": ["emergency"]})
    )
    assert "title" in search.rejection_reason(
        _job(), fs.model_copy(update={"job_titles": ["Registrar"]})
    )
    assert "include" in search.rejection_reason(
        _job(), fs.model_copy(update={"include_trusts": ["Barts"]})
    )
    assert "excluded trust" in search.rejection_reason(
        _job(), fs.model_copy(update={"exclude_trusts": ["example nhs"]})
    )
    assert "salary" in search.rejection_reason(
        _job(), fs.model_copy(update={"salary_floor": 70000})
    )
    assert (
        search.rejection_reason(
            _job(salary_text="Negotiable"), fs.model_copy(update={"salary_floor": 70000})
        )
        is None
    )  # unknown salary isn't a reason to drop a job
    nurse = _job(grade="NHS AfC: Band 5")
    assert "below" in search.rejection_reason(nurse, fs.model_copy(update={"band_min": "6"}))
    assert search.rejection_reason(nurse, fs.model_copy(update={"band_max": "6"})) is None


def test_plan_queries() -> None:
    fs = FilterSet(
        name="t",
        sector="Medical & Dental",
        keywords=["emergency", "acute"],
        grades=["Specialty Doctor"],
        locations=[Location(place="London"), Location(place="Kent")],
    )
    queries = search.plan_queries(fs)
    assert len(queries) == 4
    assert search.plan_queries(FilterSet(name="t")) == [search.Query("", None, None)]


def test_db_fields_round_trip(tmp_path: Path) -> None:
    job = search.parse_results(PAGE1).jobs[0]
    job.filter_sets.append("doctor jobs")
    with db.open_db(tmp_path / "t.db") as conn:
        job_id, created = db.upsert_job(conn, job.vacancy_id, **job.db_fields())
        assert created
        _, again = db.upsert_job(conn, job.vacancy_id, **job.db_fields())
        assert not again
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    assert row["salary_min"] == 113565
    assert row["application_url"].endswith("/job-advert/8419222")
    assert row["filter_set"] == "doctor jobs"


# --------------------------------------------------------------------------- live form


class FakeJobBoard:
    def __init__(self) -> None:
        self.searches: list[dict[str, list[str]]] = []

    def __call__(self, request):
        url = urlparse(request.url)
        if url.netloc != "www.healthjobsuk.com":
            return None
        if url.path == "/":
            return 200, HOME
        if url.path.startswith("/job_search/s2/"):
            return 200, SECTOR
        if url.path == "/job_list":
            query = parse_qs(url.query, keep_blank_values=True)
            if query.get("_pg") == ["2"]:
                return 200, LAST
            self.searches.append(query)
            return 200, PAGE1
        return None


def test_run_filter_set_fills_the_form_and_reads_every_page(isolated_home: Path) -> None:
    board = FakeJobBoard()
    fs = FilterSet(
        name="doctor jobs",
        sector="Medical and Dental",
        occupation="Medical: Accident and Emergency",
        grades=["Junior Clinical Fellow"],
        keywords=["emergency medicine"],
        locations=[Location(place="London")],
        exclude_trusts=["Barts Health"],
    )
    with offline_page(board) as page:
        nav = Navigator(page, pause=no_pause, cookie_wait_ms=0)
        outcome = search.run_filter_set(nav, fs, max_pages=5)

    assert len(board.searches) == 1
    sent = board.searches[0]
    assert sent["JobSearch_q"] == ["emergency medicine"]
    assert sent["JobSearch_d"] == ["534"]  # Medical: Accident and Emergency
    assert sent["JobSearch_g"] == ["255"]  # Junior Clinical Fellow
    assert sent["JobSearch_re_0"] == ["1"]  # UK
    assert sent["JobSearch_re_1"] == ["1-_-_-26"]  # London
    assert outcome.pages_read == 2
    ids = [j.vacancy_id for j in outcome.jobs]
    assert len(ids) == len(set(ids))
    assert all(j.filter_sets == ["doctor jobs"] for j in outcome.jobs)
    assert outcome.excluded and all("Barts" in j.employer for j, _ in outcome.excluded)


def test_unknown_grade_lists_the_choices(isolated_home: Path) -> None:
    fs = FilterSet(name="t", sector="Medical & Dental", grades=["Grade Z9"])
    with offline_page(FakeJobBoard()) as page, pytest.raises(SearchOptionNotFound) as exc:
        search.run_filter_set(Navigator(page, pause=no_pause, cookie_wait_ms=0), fs)
    assert "Specialty Doctor" in exc.value.available
    assert "Grade Z9" in str(exc.value)


def test_filter_set_needs_a_sector() -> None:
    with pytest.raises(ValueError, match="no sector"):
        search.run_filter_set(None, FilterSet(name="t"))  # type: ignore[arg-type]
