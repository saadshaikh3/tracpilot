from __future__ import annotations

import pytest

from tracpilot import paths
from tracpilot.drafting.backends.base import Generation
from tracpilot.profile import builder
from tracpilot.profile import models as m
from tracpilot.profile.sources import Source


def base_profile() -> m.ApplicantProfile:
    return m.ApplicantProfile(
        personal=m.PersonalDetails(first_name="Alex", last_name="Example", phone="07700 900123"),
        registrations=[m.Registration(body="GMC", number="7654321", status="Full")],
        employment=[
            m.Employment(
                employer="Town Hospital",
                role="SHO",
                start="2022-01",
                current=True,
                duties=["Resus"],
            ),
            m.Employment(employer="City Hospital", role="FY1", start="2020-08", end="2021-07"),
        ],
        courses=[m.Course(name="ALS", completed="2023")],
        skills=["Ultrasound"],
        referees=[m.Referee(name="Dr Sam Senior", email="sam@nhs.test")],
    )


def test_merge_adds_new_items_and_fills_gaps() -> None:
    incoming = m.ApplicantProfile(
        personal=m.PersonalDetails(postcode="LS1 4AB", first_name="alex"),
        employment=[
            m.Employment(
                employer="Town Hospital",
                role="Senior House Officer",
                start="2022-01",
                duties=["resus", "Teaching juniors"],
                grade="Specialty Doctor",
            ),
        ],
        courses=[m.Course(name="ATLS", completed="2026-11")],
        skills=["ultrasound", "Sedation"],
    )
    merged, applied, pending = builder.merge(base_profile(), incoming, "new application")
    assert merged.personal.postcode == "LS1 4AB"
    assert merged.personal.first_name == "Alex"  # same value, different case: no change
    job = merged.employment[0]
    assert job.grade == "Specialty Doctor" and job.duties == ["Resus", "Teaching juniors"]
    assert job.current is True  # incoming default False says nothing
    assert [c.name for c in merged.courses] == ["ALS", "ATLS"]
    assert merged.skills == ["Ultrasound", "Sedation"]
    # The role differs ("SHO" vs "Senior House Officer"): that's a change for the applicant.
    assert [(c.section, c.field, c.proposed) for c in pending] == [
        ("employment", "role", "Senior House Officer")
    ]
    assert any("ATLS" in line for line in applied)


def test_merge_never_overwrites_existing_values() -> None:
    incoming = m.ApplicantProfile(
        personal=m.PersonalDetails(phone="07000 000000"),
        registrations=[m.Registration(body="GMC", status="Full with licence to practise")],
        courses=[m.Course(name="ALS", completed="2026-10")],
    )
    current = base_profile()
    merged, _applied, pending = builder.merge(current, incoming, "src")
    assert merged.personal.phone == "07700 900123"
    assert merged.courses[0].completed == "2023"
    assert {(c.section, c.item, c.field) for c in pending} == {
        ("personal", None, "phone"),
        ("registrations", "GMC", "status"),
        ("courses", "ALS", "completed"),
    }
    assert current.personal.phone == "07700 900123"  # the input isn't modified


def test_new_post_ends_the_current_one() -> None:
    incoming = m.ApplicantProfile(
        employment=[
            m.Employment(
                employer="General Infirmary", role="Specialty Doctor", start="2026-08", current=True
            ),
            m.Employment(employer="Town Hospital", role="SHO", start="2022-01", end="2026-07"),
        ]
    )
    merged, _applied, pending = builder.merge(base_profile(), incoming, "src")
    by_employer = {e.employer: e for e in merged.employment}
    assert by_employer["Town Hospital"].current is False
    assert by_employer["Town Hospital"].end == "2026-07"
    assert by_employer["General Infirmary"].current is True
    assert pending == []


def test_apply_change_and_pending_store(tmp_path) -> None:
    layout = paths.DataLayout(tmp_path / "data").ensure()
    profile = base_profile()
    change = builder.Change("courses", "ALS", "completed", "2023", "2026-10", "src")
    builder.add_pending(layout, [change])
    builder.add_pending(
        layout, [builder.Change("courses", "ALS", "completed", "2023", "2026-11", "newer")]
    )
    [stored] = builder.load_pending(layout)
    assert stored.proposed == "2026-11"  # replaced, not duplicated
    assert builder.apply_change(profile, stored)
    assert profile.courses[0].completed == "2026-11"
    assert not builder.apply_change(
        profile, builder.Change("courses", "BLS", "completed", None, "2024", "x")
    )
    builder.save_pending(layout, [])
    assert builder.load_pending(layout) == []


class SourceBackend:
    """Returns a profile per call, recording the prompts."""

    name = "fake"

    def __init__(self, *profiles: dict) -> None:
        self.profiles = list(profiles)
        self.prompts: list[str] = []

    def generate_json(self, system, user, schema, *, model=None):
        self.prompts.append(user)
        return Generation(data=self.profiles.pop(0), backend="fake", model="m")


def src(n: int, date: str, text: str) -> Source:
    return Source("trac_application", f"Application {n}", date, str(n), text)


def test_extract_profile_lists_sources_newest_first() -> None:
    backend = SourceBackend(
        {
            "personal": {"first_name": "Alex"},
            "equal_opportunities": [{"question": "Gender", "answer": "x"}],
        }
    )
    profile = builder.extract_profile(
        backend, [src(2, "2026-12-01", "newer"), src(1, "2026-01-01", "older")]
    )
    assert profile.equal_opportunities == []
    prompt = backend.prompts[0]
    assert prompt.index("newer") < prompt.index("older")
    assert 'date="2026-12-01"' in prompt
    with pytest.raises(ValueError):
        builder.extract_profile(backend, [])


def test_system_prompt_rules() -> None:
    text = builder.SYSTEM_PROMPT
    assert "Never invent" in text and "newest source" in text
    assert "equal_opportunities empty" in text


def test_flagged_paths_checks_all_sources() -> None:
    profile = m.ApplicantProfile(
        personal=m.PersonalDetails(first_name="Alex"),
        registrations=[m.Registration(body="GMC", number="7654321")],
    )
    assert (
        builder.flagged_paths(profile, [src(1, None, "Alex"), src(2, None, "GMC 7654321")]) == set()
    )
    assert builder.flagged_paths(profile, [src(1, None, "Alex")]) == {"registrations[0].number"}


def test_refresh_applies_additions_and_queues_changes(tmp_path) -> None:
    layout = paths.DataLayout(tmp_path / "data").ensure()
    current = base_profile()
    m.save_profile(layout.profile_json, current)
    backend = SourceBackend(
        {"courses": [{"name": "ATLS", "completed": "2026-11"}]},  # older new source
        {"personal": {"phone": "07000 000000"}},  # newest
    )
    result = builder.refresh_from_sources(
        backend,
        layout,
        current,
        [src(9, "2026-12-20", "newest"), src(8, "2026-12-10", "older new")],
    )
    assert backend.prompts[0].count("older new") == 1  # oldest processed first
    assert [c.name for c in result.profile.courses] == ["ALS", "ATLS"]
    assert m.load_profile(layout.profile_json).courses[-1].name == "ATLS"
    assert [(c.section, c.field) for c in result.pending] == [("personal", "phone")]
    assert builder.load_pending(layout)[0].source == "Application 9"
