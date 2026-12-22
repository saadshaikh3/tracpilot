from __future__ import annotations

import pytest

from tracpilot.profile import models as m
from tracpilot.profile import review


class ScriptedAsker:
    """Answers prompts from a queue; an empty answer means 'keep the default'."""

    def __init__(self, *answers) -> None:
        self.answers = list(answers)
        self.asked: list[str] = []
        self.said: list[str] = []

    def _next(self, label: str, default):
        self.asked.append(label)
        if not self.answers:
            return default
        answer = self.answers.pop(0)
        return default if answer is None else answer

    def text(self, label, default=""):
        return self._next(label, default)

    def confirm(self, label, default=True):
        return self._next(label, default)

    def choice(self, label, choices, default):
        answer = self._next(label, default)
        assert answer in choices
        return answer

    def say(self, message):
        self.said.append(message)

    def table(self, title, rows):
        self.said.append(f"{title}: {rows}")


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m, "_today_months", lambda: 2026 * 12 + 11)


def test_ask_field_keeps_and_changes_values() -> None:
    p = m.PersonalDetails(first_name="Alex", phone=None)
    review.ask_field(ScriptedAsker(None), p, "first_name")
    assert p.first_name == "Alex"
    review.ask_field(ScriptedAsker("07700 900123"), p, "phone")
    assert p.phone == "07700 900123"


def test_invalid_date_is_asked_again() -> None:
    job = m.Employment(employer="E", role="R")
    asker = ScriptedAsker("Jan 2022", "2022-01")
    review.ask_field(asker, job, "start")
    assert job.start == "2022-01"
    assert any("try again" in s for s in asker.said)


def test_bools_and_lists() -> None:
    rtw = m.RightToWork()
    review.ask_field(ScriptedAsker("no"), rtw, "requires_sponsorship")
    assert rtw.requires_sponsorship is False
    review.ask_field(ScriptedAsker(review.UNSURE), rtw, "requires_sponsorship")
    assert rtw.requires_sponsorship is None

    profile = m.ApplicantProfile()
    review.ask_field(ScriptedAsker("Ultrasound; ; Teaching "), profile, "skills")
    assert profile.skills == ["Ultrasound", "Teaching"]


def test_edit_list_add_edit_delete() -> None:
    profile = m.ApplicantProfile()
    asker = ScriptedAsker(
        "add",
        "BLS",
        "Resus Council",
        "2024-05",
        "",  # add a course: name, provider, done, expiry
        "add",
        "ALS",
        "",
        "",
        "",
        "edit",
        "2",
        None,
        "RCUK",
        "2023-06",
        None,  # edit course 2: provider and completed
        "delete",
        "1",
        "done",
    )
    review.edit_list(asker, profile, "courses", m.Course)
    assert profile.courses == [m.Course(name="ALS", provider="RCUK", completed="2023-06")]


def test_new_item_requires_required_fields() -> None:
    # six text fields left blank, then the yes/no; name is required, so it asks to fix it
    asker = ScriptedAsker("", "", "", "", "", "", review.UNSURE, True, "Dr Sam Senior")
    item = review.new_item(asker, m.Referee)
    assert isinstance(item, m.Referee) and item.name == "Dr Sam Senior"


def test_review_profile_only_edits_rejected_sections() -> None:
    profile = m.ApplicantProfile(personal=m.PersonalDetails(first_name="Alx"))
    # "no" to personal details, keep the title, correct the first name, keep the rest
    asker = ScriptedAsker(False, None, "Alex")
    review.review_profile(asker, profile)
    assert profile.personal.first_name == "Alex"


def test_flagged_facts_are_marked() -> None:
    profile = m.ApplicantProfile(registrations=[m.Registration(body="GMC", number="1")])
    rows = review.section_rows(profile, "registrations", {"registrations[0].number"})
    assert "[!]" in rows[0][1]


def test_answer_missing_fills_profile() -> None:
    profile = m.ApplicantProfile(
        personal=m.PersonalDetails(
            first_name="Alex",
            last_name="Example",
            email="a@x.test",
            phone="0",
            address_lines=["1 Road"],
            postcode="LS1 4AB",
        ),
        right_to_work=m.RightToWork(status="British citizen", requires_sponsorship=False),
        registrations=[m.Registration(body="GMC", number="7654321", status="Full")],
        employment=[
            m.Employment(
                employer="City",
                role="FY1",
                start="2020-08",
                end="2021-07",
                reason_for_leaving="End of rotation",
            ),
            m.Employment(employer="Town", role="SHO", start="2022-01", current=True),
        ],
        driving_licence=m.DrivingLicence(holds_licence=True),
        referees=[
            m.Referee(
                name="A",
                email="a@x",
                phone="1",
                relationship="Supervisor",
                organisation="Town",
                can_contact_before_interview=True,
            ),
            m.Referee(
                name="B",
                email="b@x",
                phone="2",
                relationship="Supervisor",
                organisation="City",
                can_contact_before_interview=True,
            ),
        ],
    )
    asker = ScriptedAsker("Clinical attachment and exams")
    remaining = review.answer_missing(asker, profile)
    assert remaining == 0
    assert profile.gaps == [
        m.EmploymentGap(start="2021-08", end="2021-12", explanation="Clinical attachment and exams")
    ]


def test_skipping_leaves_items_missing() -> None:
    profile = m.ApplicantProfile()
    asker = ScriptedAsker()  # Enter at every prompt
    assert review.answer_missing(asker, profile) > 0
    assert profile.referees == []


def test_equal_opportunities_are_opt_in() -> None:
    profile = m.ApplicantProfile()
    review.ask_equal_opportunities(ScriptedAsker(False), profile)
    assert profile.equal_opportunities == []
    review.ask_equal_opportunities(
        ScriptedAsker(True, "Female", None, None, None, None, None), profile
    )
    assert profile.equal_opportunities == [
        m.EqualOpportunityAnswer(question="Gender", answer="Female")
    ]


def test_a_sentence_is_not_a_registration_number() -> None:
    reg = m.Registration(body="Other Council")
    asker = ScriptedAsker("Previous question: yes. For this one: skip", "ab-123")
    review._ask_and_set(asker, reg, "number")
    assert reg.number == "ab-123"
    assert any("registration number" in line for line in asker.said)


def test_typing_skip_skips() -> None:
    profile = m.ApplicantProfile(registrations=[m.Registration(body="Other Council")])
    review._ask_and_set(ScriptedAsker("Skip"), profile.registrations[0], "number")
    gap = m.MissingItem(path="gaps[2021-04..2021-09]", question="What were you doing?")
    review._answer(ScriptedAsker("skip"), profile, gap)
    assert profile.registrations[0].number is None
    assert profile.gaps == []
