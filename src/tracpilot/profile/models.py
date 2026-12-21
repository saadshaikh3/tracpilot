"""The applicant's structured profile (§8.1): the only source of facts for drafting.

Everything here is something the applicant said, or something their CV says. Unknown values
are left empty (None or []), never guessed; :func:`missing_items` turns the gaps into
questions for the applicant.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator

from tracpilot import paths

PROFILE_VERSION = 1
_MONTH = re.compile(r"^\d{4}(-(0[1-9]|1[0-2]))?$")  # YYYY-MM, or YYYY when the month is unknown
_DAY = re.compile(r"^\d{4}(-(0[1-9]|1[0-2])(-(0[1-9]|[12]\d|3[01]))?)?$")


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


def _check(value: str | None, pattern: re.Pattern[str], what: str) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if not value:
        return None
    if not pattern.match(value):
        raise ValueError(f"{what} must look like {pattern.pattern}, got {value!r}")
    return value


class PersonalDetails(_Model):
    title: str | None = None  # Dr, Mr, Ms ...
    first_name: str | None = None
    last_name: str | None = None
    preferred_name: str | None = None
    email: str | None = None
    phone: str | None = None
    address_lines: list[str] = Field(default_factory=list)
    town: str | None = None
    postcode: str | None = None
    country: str | None = None
    nationality: str | None = None


class RightToWork(_Model):
    status: str | None = None  # e.g. "British citizen", "Skilled Worker visa", "Graduate visa"
    requires_sponsorship: bool | None = None
    visa_type: str | None = None
    visa_expiry: str | None = None  # YYYY-MM-DD or YYYY-MM

    @field_validator("visa_expiry")
    @classmethod
    def _date(cls, v: str | None) -> str | None:
        return _check(v, _DAY, "visa_expiry")


class Registration(_Model):
    body: str  # GMC, NMC, HCPC, GDC, GPhC ...
    number: str | None = None
    status: str | None = None  # e.g. "Full registration with a licence to practise"
    expiry: str | None = None  # YYYY-MM-DD or YYYY-MM
    specialist_register: str | None = None  # e.g. "Emergency Medicine (CESR)"

    @field_validator("expiry")
    @classmethod
    def _date(cls, v: str | None) -> str | None:
        return _check(v, _DAY, "expiry")


class Employment(_Model):
    employer: str
    role: str
    grade: str | None = None  # band or medical grade, as the applicant describes it
    specialty: str | None = None
    location: str | None = None
    start: str | None = None  # YYYY-MM
    end: str | None = None  # YYYY-MM; None with current=True
    current: bool = False
    duties: list[str] = Field(default_factory=list)
    achievements: list[str] = Field(default_factory=list)
    reason_for_leaving: str | None = None

    @field_validator("start", "end")
    @classmethod
    def _month(cls, v: str | None) -> str | None:
        return _check(v, _MONTH, "start/end")


class EmploymentGap(_Model):
    start: str  # YYYY-MM
    end: str  # YYYY-MM
    explanation: str | None = None

    @field_validator("start", "end")
    @classmethod
    def _month(cls, v: str | None) -> str | None:
        return _check(v, _MONTH, "start/end")


class Education(_Model):
    institution: str
    qualification: str  # MBBS, BSc, MRCEM Primary ...
    subject: str | None = None
    country: str | None = None
    start: str | None = None
    end: str | None = None  # completion month
    result: str | None = None

    @field_validator("start", "end")
    @classmethod
    def _month(cls, v: str | None) -> str | None:
        return _check(v, _MONTH, "start/end")


class Course(_Model):
    """Mandatory training, life-support and other certificated courses (ALS, ATLS ...)."""

    name: str
    provider: str | None = None
    completed: str | None = None  # YYYY-MM or YYYY-MM-DD
    expiry: str | None = None

    @field_validator("completed", "expiry")
    @classmethod
    def _date(cls, v: str | None) -> str | None:
        return _check(v, _DAY, "date")


class Language(_Model):
    language: str
    level: str | None = None  # e.g. "native", "fluent", "IELTS 8.0", "OET B"


class DrivingLicence(_Model):
    holds_licence: bool | None = None
    licence_type: str | None = None  # e.g. "Full UK", "International"
    has_car: bool | None = None


class Referee(_Model):
    name: str
    role: str | None = None
    organisation: str | None = None
    email: str | None = None
    phone: str | None = None
    relationship: str | None = None  # e.g. "Clinical supervisor"
    can_contact_before_interview: bool | None = None


class EqualOpportunityAnswer(_Model):
    question: str  # e.g. "Ethnic origin"
    answer: str


class ApplicantProfile(_Model):
    version: int = PROFILE_VERSION
    personal: PersonalDetails = Field(default_factory=PersonalDetails)
    right_to_work: RightToWork = Field(default_factory=RightToWork)
    registrations: list[Registration] = Field(default_factory=list)
    employment: list[Employment] = Field(default_factory=list)
    gaps: list[EmploymentGap] = Field(default_factory=list)
    education: list[Education] = Field(default_factory=list)
    courses: list[Course] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    languages: list[Language] = Field(default_factory=list)
    driving_licence: DrivingLicence = Field(default_factory=DrivingLicence)
    referees: list[Referee] = Field(default_factory=list)
    # Audits, quality improvement, teaching, research, publications, prizes.
    career_highlights: list[str] = Field(default_factory=list)
    # Optional; stored only if the applicant gives them. Missing means "prefer not to say".
    # Never taken from a CV: only the applicant answers these.
    equal_opportunities: list[EqualOpportunityAnswer] = Field(default_factory=list)

    @property
    def full_name(self) -> str:
        p = self.personal
        return " ".join(x for x in (p.first_name, p.last_name) if x)


# --------------------------------------------------------------------------- gaps in the data


@dataclass(frozen=True)
class MissingItem:
    """Something Trac forms usually need that the profile doesn't have yet."""

    path: str  # where the answer goes, e.g. "employment[2].reason_for_leaving"
    question: str
    required: bool = True


def _months(value: str) -> int | None:
    if not value or len(value) < 7:
        return None
    return int(value[:4]) * 12 + int(value[5:7]) - 1


def employment_gaps(profile: ApplicantProfile, min_months: int = 2) -> list[tuple[str, str]]:
    """Unexplained gaps of ``min_months`` or more since the first job (YYYY-MM pairs).

    Jobs, education and explained gaps all count as accounted-for time. Dates without a
    month are ignored here (they are asked about separately).
    """
    first_job = min(
        (m for j in profile.employment if (m := _months(j.start or "")) is not None),
        default=None,
    )
    if first_job is None:
        return []
    now = _today_months()
    periods: list[tuple[int, int]] = []
    for job in profile.employment:
        start, end = _months(job.start or ""), now if job.current else _months(job.end or "")
        if start is not None and end is not None:
            periods.append((start, end))
    for edu in profile.education:
        start, end = _months(edu.start or ""), _months(edu.end or "")
        if start is not None and end is not None:
            periods.append((start, end))
    for gap in profile.gaps:
        start, end = _months(gap.start), _months(gap.end)
        if gap.explanation and start is not None and end is not None:
            periods.append((start, end))

    out: list[tuple[str, str]] = []
    covered_to: int | None = None
    for start, end in sorted(periods):
        if end < first_job:
            continue  # before working life began
        start = max(start, first_job)
        if covered_to is not None and start - covered_to - 1 >= min_months:
            out.append((_fmt(covered_to + 1), _fmt(start - 1)))
        covered_to = end if covered_to is None else max(covered_to, end)
    if covered_to is not None and now - covered_to >= min_months:
        out.append((_fmt(covered_to + 1), _fmt(now)))
    return out


def _today_months() -> int:
    today = date.today()
    return today.year * 12 + today.month - 1


def _fmt(months: int) -> str:
    return f"{months // 12:04d}-{months % 12 + 1:02d}"


def missing_items(profile: ApplicantProfile) -> list[MissingItem]:
    """Questions for facts Trac forms usually ask for that the profile lacks (§5 step 2)."""
    out: list[MissingItem] = []
    p = profile.personal
    for field_name, label in (
        ("first_name", "your first name"),
        ("last_name", "your last name"),
        ("email", "your email address"),
        ("phone", "your phone number"),
    ):
        if not getattr(p, field_name):
            out.append(MissingItem(f"personal.{field_name}", f"What is {label}?"))
    if not p.address_lines or not p.postcode:
        out.append(MissingItem("personal.address", "What is your postal address and postcode?"))

    rtw = profile.right_to_work
    if not rtw.status:
        out.append(
            MissingItem(
                "right_to_work.status",
                "What is your right to work in the UK (for example British citizen, "
                "settled status, Skilled Worker visa)?",
            )
        )
    if rtw.requires_sponsorship is None:
        out.append(
            MissingItem(
                "right_to_work.requires_sponsorship", "Will you need visa sponsorship to work?"
            )
        )

    if not profile.registrations:
        out.append(
            MissingItem(
                "registrations",
                "Do you hold a professional registration (GMC, NMC, HCPC ...)? If so, which "
                "body, your number, its status and its expiry or revalidation date.",
            )
        )
    for i, reg in enumerate(profile.registrations):
        if not reg.number:
            out.append(MissingItem(f"registrations[{i}].number", f"Your {reg.body} number?"))
        if not reg.status:
            out.append(
                MissingItem(
                    f"registrations[{i}].status",
                    f"What is the status of your {reg.body} registration (for example full "
                    "registration with a licence to practise)?",
                )
            )

    for i, job in enumerate(profile.employment):
        name = f"{job.role} at {job.employer}"
        if not job.start or len(job.start) < 7:
            out.append(
                MissingItem(f"employment[{i}].start", f"When did you start as {name}? (month)")
            )
        if not job.current and (not job.end or len(job.end) < 7):
            out.append(
                MissingItem(f"employment[{i}].end", f"When did you finish as {name}? (month)")
            )
        if not job.current and not job.reason_for_leaving:
            out.append(
                MissingItem(f"employment[{i}].reason_for_leaving", f"Why did you leave {name}?")
            )

    for start, end in employment_gaps(profile):
        out.append(
            MissingItem(
                f"gaps[{start}..{end}]",
                f"Your history has a gap from {start} to {end}. What were you doing then?",
            )
        )

    if profile.driving_licence.holds_licence is None:
        out.append(
            MissingItem(
                "driving_licence.holds_licence", "Do you hold a driving licence?", required=False
            )
        )

    if len(profile.referees) < 2:
        out.append(
            MissingItem(
                "referees",
                "Trac forms usually ask for at least two referees, one being your current or "
                "most recent employer. Please add their details.",
            )
        )
    for i, ref in enumerate(profile.referees):
        for field_name, label in (
            ("email", "email address"),
            ("phone", "phone number"),
            ("relationship", "relationship to you"),
            ("organisation", "organisation"),
        ):
            if not getattr(ref, field_name):
                out.append(MissingItem(f"referees[{i}].{field_name}", f"{ref.name}'s {label}?"))
        if ref.can_contact_before_interview is None:
            out.append(
                MissingItem(
                    f"referees[{i}].can_contact_before_interview",
                    f"May employers contact {ref.name} before an interview?",
                )
            )
    return out


# --------------------------------------------------------------------------- storage


def load_profile(path: Path) -> ApplicantProfile | None:
    if not path.exists():
        return None
    return ApplicantProfile.model_validate_json(path.read_text(encoding="utf-8"))


def save_profile(path: Path, profile: ApplicantProfile) -> Path | None:
    """Write profile.json, keeping the previous version in profile/history/. Returns the
    backup path, if there was a previous version."""
    backup = None
    if path.exists():
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        backup = path.parent / "history" / f"profile-{stamp}.json"
        backup.parent.mkdir(parents=True, exist_ok=True)
        backup.write_bytes(path.read_bytes())
    paths.atomic_write_text(path, profile.model_dump_json(indent=2) + "\n")
    return backup


def schema_for_prompt() -> str:
    """The profile's JSON schema, compact, for prompts that ask Claude for a profile."""
    return json.dumps(ApplicantProfile.model_json_schema(), separators=(",", ":"))
