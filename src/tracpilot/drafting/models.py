"""What a drafted application holds (§8.4)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class _Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---- what the drafting model returns


class FieldText(_Answer):
    field_id: str
    value: str = Field(description="The text to enter, or for a list the exact option label")


class CriterionCoverage(_Answer):
    criterion: str
    essential: bool
    status: Literal["met", "partly met", "not evidenced"]
    evidence: str = Field(description="The facts used, or why there is no evidence")


class Claim(_Answer):
    text: str = Field(description="The factual claim as made in the application")
    source: str = Field(description='Where it comes from, e.g. "employment[0].duties[2]"')
    quote: str = Field(description="The words that support it, copied exactly from that source")


class MissingInfo(_Answer):
    field_id: str | None = None
    question: str


class DraftOutput(_Answer):
    supporting_statement: str
    answers: list[FieldText] = Field(default_factory=list)
    criteria_coverage: list[CriterionCoverage] = Field(default_factory=list)
    missing_info: list[MissingInfo] = Field(default_factory=list)
    claims: list[Claim] = Field(default_factory=list)


# ---- what is stored and shown to the applicant


class FieldValue(BaseModel):
    field_id: str
    label: str
    value: str  # what Trac expects: text, or the option's value
    shown: str  # what the applicant reads
    origin: Literal["trac", "saved_answer", "drafted", "not_applicable", "applicant"]


class Problem(BaseModel):
    """Something validation found. A hard problem stops approval (§7.4)."""

    kind: str
    message: str
    hard: bool = True


class ApplicationDraft(BaseModel):
    vacancy_id: str
    job_title: str
    employer: str | None = None
    form_was_read: bool = True
    values: list[FieldValue] = Field(default_factory=list)
    supporting_statement: str = ""
    criteria_coverage: list[CriterionCoverage] = Field(default_factory=list)
    missing_info: list[MissingInfo] = Field(default_factory=list)
    claims: list[Claim] = Field(default_factory=list)
    problems: list[Problem] = Field(default_factory=list)
    dismissed: list[str] = Field(default_factory=list)  # questions that don't apply
    confirmed_claims: list[str] = Field(default_factory=list)  # checked by the applicant
    examples_used: list[str] = Field(default_factory=list)
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    created_at: str = ""
    edited_by_applicant: bool = False
    approved_at: str | None = None

    @property
    def statement_words(self) -> int:
        return len(self.supporting_statement.split())

    @property
    def needs_input(self) -> bool:
        return bool(self.missing_info) or any(p.hard for p in self.problems)
