"""Turn the applicant's CV into a structured profile (§5 step 2).

1. Extract the CV's text (PDF, DOCX, TXT or Markdown) locally.
2. Ask Claude to copy the facts into :class:`ApplicantProfile`, inventing nothing.
3. Check every name, number and contact detail Claude returned against the CV text and
   flag any that can't be found, so the applicant looks at those first.
"""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

from tracpilot.drafting.backends.base import generate_validated
from tracpilot.profile.models import ApplicantProfile

if TYPE_CHECKING:
    from collections.abc import Callable

    from tracpilot.drafting.backends.base import DraftingBackend, Generation

SUPPORTED = {".pdf", ".docx", ".txt", ".md"}
MIN_TEXT_CHARS = 200


class CVReadError(ValueError):
    """The CV couldn't be read as text."""


def extract_text(path: Path, min_chars: int = MIN_TEXT_CHARS) -> str:
    suffix = path.suffix.lower()
    if suffix not in SUPPORTED:
        raise CVReadError(
            f"{path.name}: TracPilot reads PDF, DOCX, TXT or MD files. Save your CV in one of "
            "those formats (for an old .doc file, open it in Word and save as .docx)."
        )
    if not path.is_file():
        raise CVReadError(f"{path} doesn't exist.")
    if suffix == ".pdf":
        text = _pdf_text(path)
    elif suffix == ".docx":
        text = _docx_text(path)
    else:
        text = path.read_text(encoding="utf-8", errors="replace")
    text = _tidy(text)
    if len(text) < min_chars:
        raise CVReadError(
            f"Couldn't find enough text in {path.name}. If it's a scanned PDF, please use a "
            "Word (.docx) or text version of your CV instead."
        )
    return text


def read_document_text(path: Path) -> str | None:
    """Text of any supported document, or None (unsupported, unreadable or empty)."""
    if path.suffix.lower() not in SUPPORTED:
        return None
    try:
        stat = path.stat()
    except OSError:
        return None
    return _document_text(path, stat.st_mtime_ns, stat.st_size)


@lru_cache(maxsize=128)
def _document_text(path: Path, _changed: int, _size: int) -> str | None:
    """Reading a long PDF takes seconds, so the text is kept while the file is unchanged."""
    try:
        return extract_text(path, min_chars=1)
    except CVReadError:
        return None


def _pdf_text(path: Path) -> str:
    from pypdf import PdfReader

    try:
        reader = PdfReader(str(path))
        return "\n".join((page.extract_text() or "") for page in reader.pages)
    except Exception as exc:
        raise CVReadError(f"Couldn't read {path.name} as a PDF: {exc}") from exc


def _docx_text(path: Path) -> str:
    import docx

    try:
        document = docx.Document(str(path))
    except Exception as exc:
        raise CVReadError(f"Couldn't read {path.name} as a Word document: {exc}") from exc
    lines = [p.text for p in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            cells = []
            for cell in row.cells:
                text = cell.text.strip()
                if text and (not cells or cells[-1] != text):  # merged cells repeat
                    cells.append(text)
            lines.append(" | ".join(cells))
    return "\n".join(lines)


def _tidy(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def store_cv(cv_dir: Path, source: Path, today: date | None = None) -> Path:
    """Copy the CV into the data folder, keeping every version (dated)."""
    cv_dir.mkdir(parents=True, exist_ok=True)
    stamp = (today or date.today()).isoformat()
    target = cv_dir / f"{stamp}_{source.name}"
    n = 2
    while target.exists():
        if target.read_bytes() == source.read_bytes():
            return target
        target = cv_dir / f"{stamp}_{source.stem}-{n}{source.suffix}"
        n += 1
    shutil.copy2(source, target)
    return target


# --------------------------------------------------------------------------- Claude


SYSTEM_PROMPT = """\
You copy facts from a job applicant's CV into a structured profile. The profile is later used
to fill in NHS job application forms, where the applicant declares that everything is true,
so accuracy matters more than completeness.

Rules:
- Use only what the CV text says. Never invent, guess, infer or embellish anything: no
  dates, employers, grades, qualifications, registration numbers, visa or right-to-work
  status, referees or contact details that are not written in the CV.
- If something is not in the CV, leave it empty (null, or an empty list). Missing details are
  asked of the applicant afterwards; a gap is always better than a guess.
- Dates: "YYYY-MM" when the CV gives a month and year, "YYYY" when it gives only a year.
  Registration expiry, visa expiry and course dates may be "YYYY-MM-DD" when the CV gives
  the day.
- Employment: one entry per post, most recent first. Mark current=true only when the CV says
  the post is current ("present", "to date", "current"). Keep duties and achievements as
  short items close to the CV's own wording; don't merge posts or reword facts.
- reason_for_leaving: only if the CV states one.
- Registrations: GMC, NMC, HCPC and similar, with the number and status exactly as written.
- Courses: life support (BLS, ILS, ALS, ATLS, APLS, EPLS...), mandatory training and other
  certificated courses.
- career_highlights: audits, quality improvement, teaching, research, publications,
  presentations, prizes and leadership roles, one item each, faithful to the CV.
- Right to work and driving licence: only if the CV states them explicitly.
- Referees: only people the CV lists as referees, with exactly the details given.
- Leave equal_opportunities empty; only the applicant answers those questions.
- Keep the CV's spelling of names, organisations and qualifications. Use UK English for
  anything else.
"""


def user_prompt(cv_text: str) -> str:
    return (
        "Copy the facts from this CV into the profile. Return JSON only.\n\n"
        "<cv>\n" + cv_text + "\n</cv>"
    )


def profile_from_cv(
    backend: DraftingBackend,
    cv_text: str,
    *,
    model: str | None = None,
    on_usage: Callable[[Generation], None] | None = None,
) -> ApplicantProfile:
    profile, _gen = generate_validated(
        backend,
        SYSTEM_PROMPT,
        user_prompt(cv_text),
        ApplicantProfile,
        model=model,
        on_usage=on_usage,
    )
    # Equal-opportunities answers only ever come from the applicant (§5).
    profile.equal_opportunities = []
    return profile


# --------------------------------------------------------------------------- verification


@dataclass(frozen=True)
class Unverified:
    path: str
    value: str


_TITLES = {"dr", "mr", "mrs", "ms", "miss", "mx", "prof", "professor", "sir"}


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9@+]+", " ", text.lower()).strip()


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def unverified_facts(profile: ApplicantProfile, cv_text: str) -> list[Unverified]:
    """Names, numbers and contact details in the profile that don't appear in the CV text.

    A second line of defence for truthfulness (§1.2): anything listed here was either
    reworded by Claude or doesn't come from the CV, so the applicant checks it first.
    """
    haystack = f" {_norm(cv_text)} "
    digits = _digits(cv_text)
    out: list[Unverified] = []

    def text_check(path: str, value: str | None) -> None:
        if value and f" {_norm(value)} " not in haystack:
            out.append(Unverified(path, value))

    def number_check(path: str, value: str | None) -> None:
        if value and _digits(value) and _digits(value) not in digits:
            out.append(Unverified(path, value))

    def name_check(path: str, value: str | None) -> None:
        # Forms ask for first name and surname separately, so allow a few words in between.
        words = [w for w in _norm(value or "").split() if w not in _TITLES]
        pattern = r"(?: \S+){0,6}? ".join(map(re.escape, words))
        if words and not re.search(rf" {pattern} ", haystack):
            out.append(Unverified(path, value))

    p = profile.personal
    text_check("personal.first_name", p.first_name)
    text_check("personal.last_name", p.last_name)
    text_check("personal.email", p.email)
    number_check("personal.phone", p.phone)
    text_check("personal.postcode", p.postcode)
    for i, reg in enumerate(profile.registrations):
        number_check(f"registrations[{i}].number", reg.number)
    for i, job in enumerate(profile.employment):
        text_check(f"employment[{i}].employer", job.employer)
        text_check(f"employment[{i}].role", job.role)
    for i, edu in enumerate(profile.education):
        text_check(f"education[{i}].institution", edu.institution)
        text_check(f"education[{i}].qualification", edu.qualification)
    for i, ref in enumerate(profile.referees):
        name_check(f"referees[{i}].name", ref.name)
        text_check(f"referees[{i}].email", ref.email)
        number_check(f"referees[{i}].phone", ref.phone)
    return out
