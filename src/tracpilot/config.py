"""Settings, stored as ``config.yaml`` in the data folder.

Secrets are never stored here: the Trac password, Anthropic API key and SMTP password live
in the OS keychain (see ``tracpilot.secrets``). Unknown keys are rejected, so a password
pasted into the file by mistake makes loading fail loudly instead of being kept.
"""

from __future__ import annotations

import re
from datetime import time
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from tracpilot.paths import atomic_write_text

SETTINGS_VERSION = 1

DEFAULT_DRAFTER_MODEL = "claude-sonnet-5-5"
DEFAULT_REVIEWER_MODEL = "claude-opus-5-5"

# Agenda for Change bands, lowest to highest.
AFC_BANDS: tuple[str, ...] = (
    "1", "2", "3", "4", "5", "6", "7", "8a", "8b", "8c", "8d", "9",
)  # fmt: skip

Backend = Literal["claude_code", "anthropic_api"]
ContractType = Literal["permanent", "fixed_term", "bank"]
Hours = Literal["full_time", "part_time", "any"]
Weekday = Literal["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

_SECRET_HINT = re.compile(r"(password|passwd|secret|api[_-]?key|token)", re.IGNORECASE)


class SettingsError(ValueError):
    """config.yaml exists but can't be used."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


def band_index(band: str) -> int:
    """Position of an AfC band in ``AFC_BANDS`` (case-insensitive, tolerates 'Band 5')."""
    cleaned = band.strip().lower().removeprefix("band").strip()
    try:
        return AFC_BANDS.index(cleaned)
    except ValueError:
        raise ValueError(f"unknown Agenda for Change band {band!r}") from None


class Location(_Model):
    place: str
    radius_miles: int = Field(default=10, ge=0, le=200)


class FilterSet(_Model):
    """One saved search. Searches run on HealthJobsUK, Trac's job board.

    ``sector``, ``occupation``, ``grades`` and each location's ``place`` are matched against
    the labels of HealthJobsUK's search drop-downs (for example sector "Medical & Dental",
    grade "Specialty Doctor", place "Herefordshire"). Each keyword, grade and place is a
    separate search; results are combined. ``radius_miles`` isn't offered by the site.
    """

    name: str = Field(min_length=1)
    sector: str | None = None
    occupation: str | None = None
    grades: list[str] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)
    excluded_keywords: list[str] = Field(default_factory=list)
    job_titles: list[str] = Field(default_factory=list)
    band_min: str | None = None
    band_max: str | None = None
    locations: list[Location] = Field(default_factory=list)
    contract_types: list[ContractType] = Field(default_factory=list)
    hours: Hours = "any"
    salary_floor: int | None = Field(default=None, ge=0)
    include_trusts: list[str] = Field(default_factory=list)
    exclude_trusts: list[str] = Field(default_factory=list)
    min_hours_before_closing: int = Field(default=24, ge=0)

    @field_validator("band_min", "band_max")
    @classmethod
    def _known_band(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return AFC_BANDS[band_index(v)]

    @model_validator(mode="after")
    def _band_order(self) -> FilterSet:
        if (
            self.band_min
            and self.band_max
            and band_index(self.band_min) > band_index(self.band_max)
        ):
            raise ValueError("band_min is higher than band_max")
        return self


class WritingPreferences(_Model):
    tone: str = "professional, warm and specific"
    statement_min_words: int = Field(default=500, ge=50)
    statement_max_words: int = Field(default=800, ge=50)
    respect_form_limits: bool = True
    uk_english: bool = True
    always_mention: list[str] = Field(default_factory=list)
    never_mention: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _range(self) -> WritingPreferences:
        if self.statement_min_words > self.statement_max_words:
            raise ValueError("statement_min_words is greater than statement_max_words")
        return self


class EmailDigest(_Model):
    """SMTP settings. The SMTP password is in the keychain, never here."""

    host: str
    port: int = Field(default=587, ge=1, le=65535)
    username: str
    from_address: str
    to_address: str
    use_starttls: bool = True


class Notifications(_Model):
    desktop: bool = True
    email: EmailDigest | None = None


class Schedule(_Model):
    enabled: bool = False
    times: list[str] = Field(
        default_factory=lambda: ["07:30", "11:30", "15:30", "19:30"], min_length=1, max_length=12
    )
    random_offset_minutes: int = Field(default=20, ge=0, le=120)
    run_if_missed: bool = True

    @model_validator(mode="before")
    @classmethod
    def _one_time(cls, data: object) -> object:
        """Settings saved before 2026-12-23 had one "daily_time", which nothing used yet."""
        if isinstance(data, dict) and "daily_time" in data:
            data = {k: v for k, v in data.items() if k != "daily_time"}
        return data

    @field_validator("times")
    @classmethod
    def _hhmm(cls, values: list[str]) -> list[str]:
        out = set()
        for v in values:
            m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", v)
            if not m or int(m[1]) > 23 or int(m[2]) > 59:
                raise ValueError("schedule times must be HH:MM (24-hour)")
            out.add(time(int(m[1]), int(m[2])).strftime("%H:%M"))
        return sorted(out)


class Limits(_Model):
    max_drafts_per_run: int = Field(default=10, ge=0, le=100)
    max_submissions_per_run: int = Field(default=10, ge=0, le=100)
    max_drafts_per_day: int = Field(default=10, ge=0, le=100)  # all runs together
    max_submissions_per_day: int = Field(default=10, ge=0, le=100)
    max_search_pages: int = Field(default=5, ge=1, le=50)  # result pages per search
    min_delay_seconds: float = Field(default=2.0, ge=0.5)
    max_delay_seconds: float = Field(default=6.0, ge=0.5)

    @model_validator(mode="after")
    def _delays(self) -> Limits:
        if self.min_delay_seconds > self.max_delay_seconds:
            raise ValueError("min_delay_seconds is greater than max_delay_seconds")
        return self


class ProfileSources(_Model):
    """Where the applicant's details come from (§8.7). At least one must be on."""

    past_applications: bool = True  # submitted applications on Trac
    recent_applications: int = Field(default=3, ge=1, le=10)  # how many build the profile
    documents: bool = True  # CV and documents in <data>/cv and <data>/context

    @model_validator(mode="after")
    def _one_source(self) -> ProfileSources:
        if not (self.past_applications or self.documents):
            raise ValueError("turn on at least one profile source")
        return self


class Models(_Model):
    drafter: str = DEFAULT_DRAFTER_MODEL
    reviewer: str = DEFAULT_REVIEWER_MODEL


class Insights(_Model):
    weekly_day: Weekday = "sunday"
    min_new_outcomes: int = Field(default=5, ge=1)
    critique_threshold: float = Field(default=3.5, ge=0, le=5)


class TracBrowser(_Model):
    """How runs drive Trac. A visible window lets the applicant complete a security check
    when one appears; the persistent profile then carries it over to later runs."""

    visible: bool = True
    security_check_wait_minutes: int = Field(default=30, ge=0, le=240)
    # On a page TracPilot doesn't know, Claude sees its headings and buttons and picks a click.
    claude_finds_way: bool = True


class Settings(_Model):
    version: int = SETTINGS_VERSION
    trac_base_url: str = "https://apps.trac.jobs"
    trac_browser: TracBrowser = Field(default_factory=TracBrowser)
    backend: Backend = "claude_code"
    fallback_backend: Backend | None = None
    claude_path: str | None = None
    monthly_spend_cap_usd: float | None = Field(default=None, ge=0)
    models: Models = Field(default_factory=Models)
    profile_sources: ProfileSources = Field(default_factory=ProfileSources)
    auto_submit: bool = False
    # The applicant agrees to the privacy notice every Trac application asks about (§6 step 6).
    trac_privacy_accepted: bool = False
    limits: Limits = Field(default_factory=Limits)
    filters: list[FilterSet] = Field(default_factory=list)
    writing: WritingPreferences = Field(default_factory=WritingPreferences)
    notifications: Notifications = Field(default_factory=Notifications)
    schedule: Schedule = Field(default_factory=Schedule)
    insights: Insights = Field(default_factory=Insights)

    @model_validator(mode="after")
    def _checks(self) -> Settings:
        if self.fallback_backend is not None and self.fallback_backend == self.backend:
            raise ValueError("fallback_backend must differ from backend")
        names = [f.name for f in self.filters]
        if len(names) != len(set(names)):
            raise ValueError("filter set names must be unique")
        return self


def _find_secret_like_keys(node: object, path: str = "") -> list[str]:
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            here = f"{path}.{key}" if path else str(key)
            if _SECRET_HINT.search(str(key)):
                found.append(here)
            found.extend(_find_secret_like_keys(value, here))
    elif isinstance(node, list):
        for i, item in enumerate(node):
            found.extend(_find_secret_like_keys(item, f"{path}[{i}]"))
    return found


def load_settings(path: Path) -> Settings:
    """Load settings, or return defaults if the file doesn't exist yet."""
    if not path.exists():
        return Settings()
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise SettingsError(f"{path} is not valid YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise SettingsError(f"{path} should contain a mapping of settings")
    secretish = _find_secret_like_keys(raw)
    if secretish:
        raise SettingsError(
            f"{path} contains {', '.join(secretish)}. Passwords and keys belong in the OS "
            "keychain, not in config.yaml: delete those lines and run `tracpilot setup`."
        )
    try:
        return Settings.model_validate(raw)
    except ValidationError as exc:
        raise SettingsError(f"{path} has invalid settings:\n{exc}") from exc


def save_settings(settings: Settings, path: Path) -> None:
    data = settings.model_dump(mode="json")
    header = (
        "# TracPilot settings. Edit with `tracpilot setup` where possible.\n"
        "# Passwords and API keys are kept in the OS keychain, never in this file.\n"
    )
    atomic_write_text(path, header + yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
