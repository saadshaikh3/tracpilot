from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from tracpilot.profile import models as m


def month(value: str) -> int:
    year, mon = value.split("-")
    return int(year) * 12 + int(mon) - 1


@pytest.fixture
def today(monkeypatch: pytest.MonkeyPatch):
    def set_today(value: str) -> None:
        monkeypatch.setattr(m, "_today_months", lambda: month(value))

    set_today("2026-12")
    return set_today


def doctor_profile() -> m.ApplicantProfile:
    return m.ApplicantProfile(
        personal=m.PersonalDetails(first_name="Alex", last_name="Example", email="a@x.test"),
        employment=[
            m.Employment(
                employer="City Hospital",
                role="FY1",
                start="2020-08",
                end="2021-07",
                reason_for_leaving="End of rotation",
            ),
            m.Employment(employer="Town Hospital", role="SHO", start="2022-01", current=True),
        ],
    )


@pytest.mark.parametrize("value", ["2021", "2021-01", "2021-12"])
def test_month_dates_accepted(value: str) -> None:
    assert m.Employment(employer="E", role="R", start=value).start == value


@pytest.mark.parametrize("value", ["2021-13", "Jan 2021", "21-01", "2021-1", "2021-01-05"])
def test_month_dates_rejected(value: str) -> None:
    with pytest.raises(ValidationError):
        m.Employment(employer="E", role="R", start=value)


def test_day_dates_for_expiry() -> None:
    assert m.Registration(body="GMC", expiry="2027-03-31").expiry == "2027-03-31"
    assert m.Registration(body="GMC", expiry="2027-03").expiry == "2027-03"
    assert m.Course(name="ALS", completed="2023").completed == "2023"  # CVs often give a year
    with pytest.raises(ValidationError):
        m.Registration(body="GMC", expiry="31/03/2027")


def test_blank_dates_become_none_and_assignment_is_validated() -> None:
    job = m.Employment(employer="E", role="R", start="  ")
    assert job.start is None
    with pytest.raises(ValidationError):
        job.end = "next year"


def test_unknown_fields_rejected() -> None:
    with pytest.raises(ValidationError):
        m.ApplicantProfile.model_validate({"personal": {"shoe_size": "9"}})


def test_gap_between_jobs_found(today) -> None:
    assert m.employment_gaps(doctor_profile()) == [("2021-08", "2021-12")]


def test_short_gaps_ignored(today) -> None:
    profile = doctor_profile()
    profile.employment[1].start = "2021-09"  # one-month gap
    assert m.employment_gaps(profile) == []


def test_explained_gap_and_education_count_as_covered(today) -> None:
    profile = doctor_profile()
    profile.gaps = [m.EmploymentGap(start="2021-08", end="2021-12", explanation="Travelling")]
    assert m.employment_gaps(profile) == []

    profile.gaps = [m.EmploymentGap(start="2021-08", end="2021-12")]  # no explanation yet
    assert m.employment_gaps(profile) == [("2021-08", "2021-12")]

    profile.gaps = []
    profile.education = [
        m.Education(institution="Uni", qualification="MSc", start="2021-09", end="2021-12")
    ]
    assert m.employment_gaps(profile) == []  # one uncovered month is under the threshold


def test_open_gap_up_to_today(today) -> None:
    profile = doctor_profile()
    profile.employment[1].current = False
    profile.employment[1].end = "2026-06"
    assert m.employment_gaps(profile)[-1] == ("2026-07", "2026-12")
    today("2026-07")
    assert m.employment_gaps(profile) == [("2021-08", "2021-12")]


def test_no_gaps_without_dated_jobs(today) -> None:
    assert m.employment_gaps(m.ApplicantProfile()) == []


def test_missing_items_lists_what_forms_need(today) -> None:
    paths = {item.path for item in m.missing_items(doctor_profile())}
    assert {
        "personal.phone",
        "personal.address",
        "right_to_work.status",
        "right_to_work.requires_sponsorship",
        "registrations",
        "gaps[2021-08..2021-12]",
        "driving_licence.holds_licence",
        "referees",
    } <= paths
    assert "personal.first_name" not in paths
    assert "employment[0].reason_for_leaving" not in paths  # given
    assert "employment[1].end" not in paths  # current post


def test_missing_items_for_listed_entries(today) -> None:
    profile = doctor_profile()
    profile.employment[0].reason_for_leaving = None
    profile.employment[0].end = "2021"
    profile.registrations = [m.Registration(body="GMC")]
    profile.referees = [
        m.Referee(name="Dr Ref One"),
        m.Referee(name="Dr Ref Two", email="r@x.test"),
    ]
    paths = {item.path for item in m.missing_items(profile)}
    assert {
        "employment[0].reason_for_leaving",
        "employment[0].end",
        "registrations[0].number",
        "registrations[0].status",
        "referees[0].email",
        "referees[0].can_contact_before_interview",
        "referees[1].phone",
    } <= paths
    assert "referees" not in paths
    assert "referees[1].email" not in paths


def test_driving_licence_question_is_optional(today) -> None:
    item = next(
        i for i in m.missing_items(doctor_profile()) if i.path == "driving_licence.holds_licence"
    )
    assert item.required is False


def test_save_and_load_keep_history(tmp_path) -> None:
    path = tmp_path / "profile" / "profile.json"
    assert m.load_profile(path) is None
    first = doctor_profile()
    assert m.save_profile(path, first) is None
    second = doctor_profile()
    second.skills = ["Ultrasound-guided cannulation"]
    backup = m.save_profile(path, second)
    assert backup is not None and backup.parent.name == "history"
    assert m.ApplicantProfile.model_validate_json(backup.read_text("utf-8")) == first
    assert m.load_profile(path) == second


def test_full_name_and_schema() -> None:
    profile = doctor_profile()
    assert profile.full_name == "Alex Example"
    schema = json.loads(m.schema_for_prompt())
    assert "employment" in schema["properties"]
