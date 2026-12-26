"""Answer Trac's "Start your application" questions, and choose what to start from (§6 step 6).

Only facts in the profile, or answers the applicant has given before, are used. Anything else
becomes a question for the applicant: a wrong answer here is a false declaration.
"""

from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass, field

from tracpilot.profile import answers as saved
from tracpilot.profile.models import ApplicantProfile
from tracpilot.trac.form_reader import FormField, FormSchema, read_form
from tracpilot.trac.selectors import GETTING_STARTED, START_APPLICATION

_WORDS_OF_EMPLOYERS = re.compile(r"\b(nhs|foundation|trust|the|university|health|board|of|and)\b")


@dataclass
class StartAnswers:
    values: dict[str, str] = field(default_factory=dict)  # field id -> option value or text
    questions: list[FormField] = field(default_factory=list)  # for the applicant

    @property
    def complete(self) -> bool:
        return not self.questions


def _employer_key(name: str) -> str:
    return " ".join(_WORDS_OF_EMPLOYERS.sub(" ", saved.key(name)).split())


def _from_profile(item: FormField, profile: ApplicantProfile) -> str | None:
    """The label of the option the profile supports, or None."""
    question = item.label.lower()
    employer = re.search(r"currently an employee of (.+?)\??$", item.label, re.IGNORECASE)
    if employer and profile.employment:
        wanted = _employer_key(employer.group(1))
        current = {_employer_key(j.employer) for j in profile.employment if not j.end}
        if wanted in current:
            return "Yes"
        # A similar name could be the same employer: let the applicant say.
        return None if any(set(wanted.split()) & set(c.split()) for c in current) else "No"
    if item.options and "immigration status" in question:
        return profile.right_to_work.status
    if re.search(r"\b(hold|have) (a )?gmc registration\b", question):
        held = [
            r
            for r in profile.registrations
            if r.number and re.search(r"\bgmc\b|general medical council", r.body, re.IGNORECASE)
        ]
        return "Yes" if held else None
    return None


def answer(
    form: FormSchema,
    profile: ApplicantProfile,
    given: dict[str, str],
    *,
    privacy_accepted: bool,
    own: dict[str, str] | None = None,
) -> StartAnswers:
    """``given`` is what the applicant answered before (profile/answers.json); ``own`` their
    answers for this job, as Trac's values by field ID."""
    from tracpilot.drafting.questions import is_ai_question

    out = StartAnswers()
    for item in form.fields:
        if not item.visible:
            continue
        if item.type == "checkbox" and START_APPLICATION.privacy_field in item.id:
            if privacy_accepted:
                out.values[item.id] = item.options[0].value
            else:
                out.questions.append(item)
            continue
        mine = (own or {}).get(item.id)
        if mine and (not item.options or mine in {o.value for o in item.options}):
            out.values[item.id] = mine
            continue
        if is_ai_question(item):  # §1.8: only ever the applicant's answer for this job
            out.questions.append(item)
            continue
        text = given.get(saved.key(item.label)) or _from_profile(item, profile)
        if item.options:
            option = item.option(text) if text else None
            if option:
                out.values[item.id] = option.value
                continue
        elif text:
            out.values[item.id] = text
            continue
        if item.required:
            out.questions.append(item)
    return out


def read_start_form(html: str) -> FormSchema:
    return read_form(html, START_APPLICATION.form)


def choose_source(html: str, submitted_ids: Collection[str]) -> tuple[str, str | None]:
    """What to start the application from: (radio value, application ID or None).

    Trac lists the newest application first, including ones that were started but never
    submitted. Only a submitted one holds details the applicant has declared, so the newest
    of ``submitted_ids`` is used, and the applicant's online CV if there is none.
    """
    form = read_form(html, GETTING_STARTED.form)
    previous = next((f for f in form.fields if f.id.endswith(".PreviousAppID")), None)
    for option in previous.options if previous else []:
        if option.value in submitted_ids:
            return GETTING_STARTED.source_recent_application, option.value
    return GETTING_STARTED.source_online_cv, None
