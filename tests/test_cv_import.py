from __future__ import annotations

from datetime import date
from pathlib import Path

import docx
import pytest

from tracpilot.drafting.backends.base import Generation
from tracpilot.profile import cv_import
from tracpilot.profile import models as m

CV_TEXT = """\
Dr Alex Example
alex.example@mail.test | 07700 900123 | Leeds LS1 4AB

GMC number: 7654321 (full registration with a licence to practise)

EMPLOYMENT
Senior House Officer, Emergency Medicine - Town Hospital NHS Trust, Jan 2022 - present
Foundation Year 1 - City Hospital, Aug 2020 - Jul 2021

EDUCATION
MBChB, University of Leeds, 2020

COURSES
ALS (Resuscitation Council UK), 2023

REFEREES
Dr Sam Senior, Consultant, Town Hospital NHS Trust, sam.senior@nhs.test
"""


def test_txt_extraction(tmp_path: Path) -> None:
    path = tmp_path / "cv.txt"
    path.write_text(CV_TEXT.replace("\n", "\r\n") + "\n\n\n\n", encoding="utf-8")
    text = cv_import.extract_text(path)
    assert "\r" not in text and "\n\n\n" not in text
    assert text.startswith("Dr Alex Example")


def test_docx_extraction_includes_tables(tmp_path: Path) -> None:
    document = docx.Document()
    for line in CV_TEXT.splitlines():
        document.add_paragraph(line)
    table = document.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text = "BLS"
    table.rows[0].cells[1].text = "2024"
    path = tmp_path / "cv.docx"
    document.save(str(path))
    text = cv_import.extract_text(path)
    assert "GMC number: 7654321" in text
    assert "BLS | 2024" in text


def test_pdf_extraction(tmp_path: Path) -> None:
    path = tmp_path / "cv.pdf"
    path.write_bytes(_tiny_pdf(["Dr Alex Example", "GMC number 7654321"] + ["Clinical work"] * 20))
    text = cv_import.extract_text(path)
    assert "GMC number 7654321" in text


@pytest.mark.parametrize("name", ["cv.doc", "cv.odt", "cv.png"])
def test_unsupported_formats(tmp_path: Path, name: str) -> None:
    path = tmp_path / name
    path.write_bytes(b"x")
    with pytest.raises(cv_import.CVReadError, match="PDF, DOCX"):
        cv_import.extract_text(path)


def test_too_little_text(tmp_path: Path) -> None:
    path = tmp_path / "cv.txt"
    path.write_text("Scanned page", encoding="utf-8")
    with pytest.raises(cv_import.CVReadError, match="scanned"):
        cv_import.extract_text(path)


def test_store_cv_keeps_dated_versions(tmp_path: Path) -> None:
    source = tmp_path / "My CV.pdf"
    source.write_bytes(b"one")
    cv_dir = tmp_path / "data" / "cv"
    day = date(2026, 12, 21)
    first = cv_import.store_cv(cv_dir, source, day)
    assert first.name == "2026-12-21_My CV.pdf"
    assert cv_import.store_cv(cv_dir, source, day) == first  # same file: not copied twice
    source.write_bytes(b"two")
    second = cv_import.store_cv(cv_dir, source, day)
    assert second.name == "2026-12-21_My CV-2.pdf"
    assert first.read_bytes() == b"one"


class FakeBackend:
    name = "fake"

    def __init__(self, data: dict) -> None:
        self.data = data
        self.calls: list[tuple[str, str]] = []

    def generate_json(self, system, user, schema, *, model=None):
        self.calls.append((system, user))
        return Generation(data=self.data, backend="fake", model="m")


def test_profile_from_cv_prompt_and_equal_opportunities_dropped() -> None:
    backend = FakeBackend(
        {
            "personal": {"first_name": "Alex", "last_name": "Example"},
            "equal_opportunities": [{"question": "Gender", "answer": "guessed"}],
        }
    )
    profile = cv_import.profile_from_cv(backend, CV_TEXT)
    assert profile.personal.first_name == "Alex"
    assert profile.equal_opportunities == []
    system, user = backend.calls[0]
    assert "Never invent" in system
    assert CV_TEXT in user


def test_unverified_facts() -> None:
    profile = m.ApplicantProfile(
        personal=m.PersonalDetails(
            first_name="Alex",
            last_name="Example",
            email="alex.example@mail.test",
            phone="+44 7700 900123",
        ),
        registrations=[
            m.Registration(body="GMC", number="7654321"),
            m.Registration(body="NMC", number="99Z9999Z"),
        ],
        employment=[
            m.Employment(employer="Town Hospital NHS Trust", role="Senior House Officer"),
            m.Employment(employer="General Infirmary", role="Registrar"),
        ],
        referees=[m.Referee(name="Dr Sam Senior", email="sam.senior@nhs.test")],
    )
    flagged = {u.path for u in cv_import.unverified_facts(profile, CV_TEXT)}
    assert flagged == {
        "personal.phone",  # +44 form isn't in the CV
        "registrations[1].number",
        "employment[1].employer",
        "employment[1].role",
    }


def _tiny_pdf(lines: list[str]) -> bytes:
    """A minimal one-page PDF with real text (so pypdf can extract it)."""
    stream = "BT /F1 10 Tf 50 780 Td 12 TL " + " ".join(f"({t}) '" for t in lines) + " ET"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R "
        "/Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = b"%PDF-1.4\n"
    offsets = []
    for i, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{body}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    return out


def test_a_name_split_over_two_form_fields_is_found() -> None:
    form = "Referee's first name(s)\nSam Lee\nReferee's surname\nExample\nJob title"
    profile = m.ApplicantProfile(referees=[m.Referee(name="Dr Sam Lee Example")])
    assert cv_import.unverified_facts(profile, form) == []
    profile.referees[0].name = "Dr Sam Lee Other"
    assert [u.path for u in cv_import.unverified_facts(profile, form)] == ["referees[0].name"]
