"""Parsing Trac's Applications list (real page structure, scrubbed)."""

from __future__ import annotations

from tests.browser import fixture_html
from tracpilot.db import AppStatus
from tracpilot.reconcile import status_sync


def test_parse_application_list() -> None:
    rows, next_url = status_sync.parse_application_list(fixture_html("trac/application_list.html"))
    assert [r.application_id for r in rows] == ["100000001", "100000002", "100000003"]
    first = rows[0]
    assert first.job_ref == "100-EX-1000001"
    assert first.title == "Clinical Fellow in Emergency Medicine"
    assert first.employer == "Example University Health Board"
    assert first.status_text == "Deadline passed"
    assert first.status is None
    assert first.status_date_label == "This vacancy closed on"
    assert first.status_date == "2026-12-14T00:00"
    assert first.details["Main area"] == "Emergency Medicine"
    assert first.details["Grade"] == "(NHS Medical & Dental: Specialty Doctor)"
    assert first.manage_url == "https://apps.trac.jobs/application/100000001?_ts=1"
    assert [r.status for r in rows] == [
        None,
        AppStatus.REJECTED,
        AppStatus.INTERVIEW,
    ]
    assert rows[2].vacancy_id == "8000003"
    assert next_url is not None and "_pg=2" in next_url


def test_dashboard_uses_the_same_cards() -> None:
    rows, next_url = status_sync.parse_application_list(fixture_html("trac/dashboard.html"))
    assert len(rows) == 1
    assert next_url is None


def test_unknown_wording_is_kept_raw() -> None:
    row = status_sync.TracApplication("1", None, "Job", None, "Offer pending checks")
    assert row.status is None
    assert row.status_text == "Offer pending checks"


def test_parse_trac_date() -> None:
    assert status_sync.parse_trac_date("23-Nov-2026") == "2026-11-23"
    assert status_sync.parse_trac_date("14-Dec-2026 00:00") == "2026-12-14T00:00"
    assert status_sync.parse_trac_date("soon") is None


def test_september_is_written_with_four_letters() -> None:
    assert status_sync.parse_trac_date("21-Sept-2026") == "2026-09-21"
    assert status_sync.parse_trac_date("28-Sept-2026 16:32") == "2026-09-28T16:32"
