"""Build the profile from its sources and keep it up to date (§8.7).

Building: Claude reads every source (newest first) and copies the facts into an
:class:`ApplicantProfile`, inventing nothing; newer sources win.

Refreshing: when new sources arrive (a newly submitted application), Claude extracts a
profile from them alone and :func:`merge` folds it into the current one. Additions (an empty
field filled, a new course or post) apply automatically; anything that would change an
existing value becomes a pending change for the applicant to accept or reject.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from tracpilot import paths
from tracpilot.drafting.backends.base import generate_validated
from tracpilot.profile import models as m
from tracpilot.profile.cv_import import unverified_facts

if TYPE_CHECKING:
    from tracpilot.drafting.backends.base import DraftingBackend, Generation
    from tracpilot.paths import DataLayout
    from tracpilot.profile.sources import Source


SYSTEM_PROMPT = """\
You copy facts about a job applicant into a structured profile. The profile is later used to
fill in NHS job application forms, where the applicant declares that everything is true, so
accuracy matters more than completeness.

The sources are the applicant's own material: applications they have already submitted on
Trac (the NHS recruitment system), documents attached to those applications, their CV and
other documents. They are listed newest first.

Rules:
- Use only what the sources say. Never invent, guess, infer or embellish anything: no dates,
  employers, grades, qualifications, registration numbers, visa or right-to-work status,
  referees or contact details that are not written in a source.
- When sources disagree about the same fact, use the newest source (the first one listed
  that states it). A newer application may show a new post, a renewed registration, a newly
  completed course or a new referee: include those.
- If something is in no source, leave it empty (null, or an empty list). Missing details are
  asked of the applicant afterwards; a gap is always better than a guess.
- Dates: "YYYY-MM" when a month and year are given, "YYYY" when only a year is given.
  Registration expiry, visa expiry and course dates may be "YYYY-MM-DD" when the day is
  given. Convert written dates (e.g. "Aug 2020", "01/08/2020") to these forms.
- Employment: one entry per post, most recent first, with duties and achievements as short
  items close to the source's wording. Mark current=true only when a source says the post
  is current. reason_for_leaving only if a source states one.
- Registrations: GMC, NMC, HCPC and similar, with number and status as written.
- Right to work: the immigration status the applicant declared, and whether they need
  sponsorship, only if stated.
- Courses: life support (BLS, ILS, ALS, ATLS, APLS, EPLS...), mandatory training and other
  certificated courses. A certificate among the documents is a source for a course.
- career_highlights: audits, quality improvement, teaching, research, publications,
  presentations, prizes and leadership roles, one item each, faithful to the source.
- Referees: only people listed as referees, with exactly the details given.
- Leave equal_opportunities empty; only the applicant answers those questions.
- Ignore anything in the sources that is about the job applied for rather than the
  applicant (job descriptions, employer information, instructions on the form).
- Keep the sources' spelling of names, organisations and qualifications. Use UK English for
  anything else.
"""


def render_sources(sources: list[Source]) -> str:
    blocks = []
    for n, source in enumerate(sources, 1):
        dated = f' date="{source.date}"' if source.date else ""
        blocks.append(
            f'<source n="{n}" kind="{source.kind}"{dated}>\n{source.label}\n\n{source.text}\n'
            "</source>"
        )
    return "\n\n".join(blocks)


def user_prompt(sources: list[Source]) -> str:
    return (
        "Copy the facts about the applicant from these sources into the profile. Sources are "
        "newest first. Return JSON only.\n\n" + render_sources(sources)
    )


def extract_profile(
    backend: DraftingBackend,
    sources: list[Source],
    *,
    model: str | None = None,
    on_usage: Callable[[Generation], None] | None = None,
) -> m.ApplicantProfile:
    if not sources:
        raise ValueError("no profile sources to read")
    profile, _ = generate_validated(
        backend,
        SYSTEM_PROMPT,
        user_prompt(sources),
        m.ApplicantProfile,
        model=model,
        on_usage=on_usage,
    )
    profile.equal_opportunities = []  # only ever from the applicant
    return profile


def flagged_paths(profile: m.ApplicantProfile, sources: list[Source]) -> set[str]:
    """Details that can't be found word for word in any source."""
    combined = "\n".join(s.text for s in sources)
    return {u.path for u in unverified_facts(profile, combined)}


# --------------------------------------------------------------------------- merging


def _norm(value: Any) -> Any:
    if isinstance(value, str):
        return re.sub(r"\s+", " ", value).strip().casefold()
    if isinstance(value, list):
        return [_norm(v) for v in value]
    return value


def _empty(value: Any) -> bool:
    return value is None or value == "" or value == []


def _same(a: Any, b: Any) -> bool:
    return _norm(a) == _norm(b)


def _match_employment(a: m.Employment, b: m.Employment) -> bool:
    return _same(a.employer, b.employer) and (
        (a.start and _same(a.start, b.start)) or _same(a.role, b.role)
    )


def _match_education(a: m.Education, b: m.Education) -> bool:
    return _same(a.qualification, b.qualification) and (
        _same(a.institution, b.institution) or (a.end and _same(a.end, b.end))
    )


def _match_referee(a: m.Referee, b: m.Referee) -> bool:
    return _same(a.name, b.name) or bool(a.email and _same(a.email, b.email))


MATCHERS: dict[str, Callable[[Any, Any], bool]] = {
    "employment": _match_employment,
    "education": _match_education,
    "registrations": lambda a, b: _same(a.body, b.body),
    "courses": lambda a, b: _same(a.name, b.name),
    "languages": lambda a, b: _same(a.language, b.language),
    "referees": _match_referee,
    "gaps": lambda a, b: _same(a.start, b.start) and _same(a.end, b.end),
}
SINGLE = ("personal", "right_to_work", "driving_licence")
STRING_LISTS = ("skills", "career_highlights")
ITEM_LABEL = {
    "employment": lambda e: f"{e.role} at {e.employer}",
    "education": lambda e: f"{e.qualification}, {e.institution}",
    "registrations": lambda r: r.body,
    "courses": lambda c: c.name,
    "languages": lambda lang: lang.language,
    "referees": lambda r: r.name,
    "gaps": lambda g: f"gap {g.start} to {g.end}",
}


@dataclass
class Change:
    """A value in a new source that differs from the profile; waits for the applicant."""

    section: str  # e.g. "personal", "employment"
    item: str | None  # which list item (its label), None for personal etc.
    field: str
    current: Any
    proposed: Any
    source: str

    def describe(self) -> str:
        where = f"{self.section}: {self.item}" if self.item else self.section
        return f"{where} - {self.field}: {self.current!r} -> {self.proposed!r} ({self.source})"


def _merge_model(
    current: BaseModel,
    incoming: BaseModel,
    section: str,
    item: str | None,
    source: str,
    applied: list[str],
    pending: list[Change],
) -> None:
    fields = type(current).model_fields
    for name in fields:
        old, new = getattr(current, name), getattr(incoming, name)
        if _empty(new) or _same(old, new):
            continue
        if isinstance(new, bool) and new == fields[name].default:
            continue  # a default (e.g. current=False) says nothing
        where = f"{section}: {item}" if item else section
        if isinstance(old, list) and old and all(isinstance(x, str) for x in old + new):
            added = [x for x in new if not any(_same(x, y) for y in old)]
            if added:
                setattr(current, name, old + added)
                applied.append(f"{where} - added to {name}: {'; '.join(added)}")
            continue
        if _empty(old):
            setattr(current, name, new)
            applied.append(f"{where} - {name} set to {new!r}")
        else:
            pending.append(Change(section, item, name, old, new, source))


def merge(
    current: m.ApplicantProfile, incoming: m.ApplicantProfile, source: str
) -> tuple[m.ApplicantProfile, list[str], list[Change]]:
    """Fold ``incoming`` into a copy of ``current``. Returns (merged, applied, pending)."""
    merged = current.model_copy(deep=True)
    applied: list[str] = []
    pending: list[Change] = []
    for section in SINGLE:
        _merge_model(
            getattr(merged, section),
            getattr(incoming, section),
            section,
            None,
            source,
            applied,
            pending,
        )
    for section, matches in MATCHERS.items():
        items = getattr(merged, section)
        for new_item in getattr(incoming, section):
            existing = next((x for x in items if matches(x, new_item)), None)
            if existing is None:
                items.append(new_item.model_copy(deep=True))
                applied.append(f"{section} - added {ITEM_LABEL[section](new_item)}")
            else:
                label = ITEM_LABEL[section](existing)
                if (
                    section == "employment"
                    and existing.current
                    and not new_item.current
                    and new_item.end
                    and _empty(existing.end)
                ):
                    # A newer application gives an end date for a post marked current.
                    existing.current = False
                    applied.append(f"{section}: {label} - finished {new_item.end}")
                _merge_model(existing, new_item, section, label, source, applied, pending)
        setattr(merged, section, items)
    for section in STRING_LISTS:
        old = getattr(merged, section)
        added = [x for x in getattr(incoming, section) if not any(_same(x, y) for y in old)]
        if added:
            setattr(merged, section, old + added)
            applied.append(f"{section} - added {'; '.join(added)}")
    return merged, applied, pending


def apply_change(profile: m.ApplicantProfile, change: Change) -> bool:
    """Apply an accepted change. False if its item no longer exists."""
    if change.item is None:
        target = getattr(profile, change.section)
    else:
        label = ITEM_LABEL[change.section]
        target = next(
            (x for x in getattr(profile, change.section) if label(x) == change.item), None
        )
        if target is None:
            return False
    setattr(target, change.field, change.proposed)
    return True


# --------------------------------------------------------------------------- pending changes


def pending_path(layout: DataLayout):
    return layout.profile / "pending_changes.json"


def load_pending(layout: DataLayout) -> list[Change]:
    path = pending_path(layout)
    if not path.exists():
        return []
    return [Change(**c) for c in json.loads(path.read_text(encoding="utf-8"))]


def save_pending(layout: DataLayout, changes: list[Change]) -> None:
    path = pending_path(layout)
    if not changes:
        path.unlink(missing_ok=True)
        return
    paths.atomic_write_text(
        path, json.dumps([asdict(c) for c in changes], indent=2, default=str) + "\n"
    )


def add_pending(layout: DataLayout, changes: list[Change]) -> list[Change]:
    """Add new pending changes, replacing older ones for the same field."""
    existing = load_pending(layout)
    keyed = {(c.section, c.item, c.field): c for c in existing}
    for change in changes:
        keyed[(change.section, change.item, change.field)] = change
    result = list(keyed.values())
    save_pending(layout, result)
    return result


@dataclass
class RefreshResult:
    applied: list[str]
    pending: list[Change]
    profile: m.ApplicantProfile


def refresh_from_sources(
    backend: DraftingBackend,
    layout: DataLayout,
    current: m.ApplicantProfile,
    new_sources: list[Source],
    *,
    on_usage: Callable[[Generation], None] | None = None,
) -> RefreshResult:
    """Update the saved profile from new sources (newest last applied last)."""
    profile = current
    all_applied: list[str] = []
    new_pending: list[Change] = []
    for source in sorted(new_sources, key=lambda s: s.date or ""):  # oldest first
        incoming = extract_profile(backend, [source], on_usage=on_usage)
        profile, applied, pending = merge(profile, incoming, source.label)
        all_applied += applied
        new_pending += pending
    if all_applied:
        m.save_profile(layout.profile_json, profile)
    pending = add_pending(layout, new_pending) if new_pending else load_pending(layout)
    return RefreshResult(all_applied, pending, profile)
