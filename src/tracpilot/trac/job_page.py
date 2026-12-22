"""Read a job advert: details, description, person specification and documents (§6 step 5).

The same advert is shown on healthjobsuk.com (where jobs are found) and apps.trac.jobs (where
they are applied for), with the same headings, so one parser reads both.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urljoin, urlparse

from bs4 import BeautifulSoup, Tag

from tracpilot import paths
from tracpilot.storage.archive import application_folder_name
from tracpilot.trac.search import vacancy_id_from_url
from tracpilot.trac.selectors import ADVERT

if TYPE_CHECKING:
    import sqlite3

    from tracpilot.paths import DataLayout
    from tracpilot.trac.session import Navigator


@dataclass(frozen=True)
class Criterion:
    group: str  # "Training and Experience"
    essential: bool
    text: str


@dataclass(frozen=True)
class AdvertDocument:
    url: str
    label: str


@dataclass
class JobAdvert:
    vacancy_id: str | None
    title: str
    employer: str | None
    details: dict[str, str] = field(default_factory=dict)  # "Contract" -> "Permanent"
    sections: dict[str, str] = field(default_factory=dict)  # heading -> text
    criteria: list[Criterion] = field(default_factory=list)
    documents: list[AdvertDocument] = field(default_factory=list)

    @property
    def closing_date(self) -> str | None:
        """'27/12/2026 23:59' -> '2026-12-27T23:59' (shown on healthjobsuk.com)."""
        match = re.match(
            r"(\d{2})/(\d{2})/(\d{4})(?: (\d{2}:\d{2}))?", self.details.get("Closing", "")
        )
        if not match:
            return None
        day, month, year, time = match.groups()
        return f"{year}-{month}-{day}" + (f"T{time}" if time else "")

    @property
    def description_text(self) -> str:
        return "\n\n".join(
            f"## {name}\n\n{text}"
            for name, text in self.sections.items()
            if name != ADVERT.person_spec_heading
        )

    @property
    def person_spec_text(self) -> str:
        lines: list[str] = []
        last = None
        for c in self.criteria:
            heading = f"{c.group} ({'essential' if c.essential else 'desirable'})"
            if heading != last:
                lines += ["", f"### {heading}", ""]
                last = heading
            lines.append(f"- {c.text}")
        return "\n".join(lines).strip() or self.sections.get(ADVERT.person_spec_heading, "")

    def to_markdown(self) -> str:
        facts = "\n".join(f"- {k}: {v}" for k, v in self.details.items())
        spec = (
            f"## Person specification\n\n{self.person_spec_text}" if self.person_spec_text else ""
        )
        parts = [f"# {self.title}", self.employer or "", facts, self.description_text, spec]
        return "\n\n".join(p for p in parts if p) + "\n"


class NotAnAdvert(ValueError):
    """The page isn't a readable job advert (removed, closed or changed)."""


def _clean(text: str) -> str:
    return " ".join(text.replace("\xa0", " ").split())


def _block_text(node: Tag) -> str:
    """Readable text: a line per paragraph, "- " before list items."""
    copy = BeautifulSoup(str(node), "html.parser")
    for tag in copy.find_all(["script", "style", "button", "form", "h3"]):
        tag.decompose()
    for br in copy.find_all("br"):
        br.replace_with("\n")
    for item in copy.find_all("li"):
        item.insert(0, "- ")
    for tag in copy.find_all(["p", "li", "div", "tr", "h4", "h5", "h6", "ul", "ol"]):
        tag.append("\n")
    lines = [_clean(line) for line in copy.get_text().split("\n")]
    return "\n".join(line for line in lines if line and line != "-")


def _details(root: Tag) -> dict[str, str]:
    out: dict[str, str] = {}
    for dl in root.find_all("dl"):
        if set(dl.get("class") or []) & {"address", "contact-us"}:
            continue
        for dt in dl.find_all("dt"):
            dd = dt.find_next_sibling("dd")
            name = _clean(dt.get_text(" ")).rstrip(":")
            if dd is not None and name and _clean(dd.get_text(" ")):
                out.setdefault(name, _clean(dd.get_text(" ")))
    return out


def _criteria(section: Tag) -> list[Criterion]:
    out: list[Criterion] = []
    for heading in section.find_all("h5"):
        kind = heading.get_text().lower()
        if "essential" not in kind and "desirable" not in kind:
            continue
        group = heading.find_previous("h4")
        items = heading.parent.find_all("li")
        texts = [_clean(li.get_text(" ")) for li in items] or _block_text(heading.parent).split(
            "\n"
        )
        for text in texts:
            if text and text != _clean(heading.get_text()):
                out.append(
                    Criterion(_clean(group.get_text()) if group else "", "essential" in kind, text)
                )
    return out


def parse_advert(html: str, url: str) -> JobAdvert:
    soup = BeautifulSoup(html, "html.parser")
    title = next((t for css in ADVERT.titles if (t := soup.select_one(css))), None)
    headings = {
        _clean(h.get_text()): h
        for h in soup.find_all("h3")
        if _clean(h.get_text()) in ADVERT.section_headings
    }
    if title is None or not headings:
        raise NotAnAdvert("this page doesn't show a job advert")
    employer = soup.select_one(ADVERT.employer)
    root = soup.select_one("main, #main-content") or soup
    advert = JobAdvert(
        vacancy_id=vacancy_id_from_url(url),
        title=_clean(title.get_text(" ")),
        employer=_clean(employer.get_text(" ")) if employer else None,
        details=_details(root),
    )
    advert.employer = advert.details.get("Employer") or advert.employer
    for name, heading in headings.items():
        text = _block_text(heading.parent)
        if text:
            advert.sections[name] = text
    if ADVERT.person_spec_heading in headings:
        advert.criteria = _criteria(headings[ADVERT.person_spec_heading].parent)
    for link in soup.select(ADVERT.document_link):
        full = urljoin(url, link["href"])
        # "vdoc" belongs to this vacancy; "edoc" is the employer's general paperwork.
        if "vdoc" in parse_qs(urlparse(full).query):
            document = AdvertDocument(full, _clean(link.get_text(" ")))
            if document.url not in {d.url for d in advert.documents}:
                advert.documents.append(document)
    return advert


def fetch_job(
    nav: Navigator, layout: DataLayout, conn: sqlite3.Connection, url: str
) -> tuple[JobAdvert, Path, list[str]]:
    """Open an advert, save it and its documents, and update the job. Returns
    (advert, folder, documents that couldn't be downloaded)."""
    from tracpilot import db
    from tracpilot.trac.past_applications import save_document

    nav.goto(url)
    advert = parse_advert(nav.page.content(), nav.page.url)
    vacancy_id = advert.vacancy_id or vacancy_id_from_url(url)
    if vacancy_id is None:
        raise NotAnAdvert("couldn't find the vacancy number in the address")
    suffix = f"_{vacancy_id}"
    folder = next(
        (p for p in layout.applications.glob(f"*{suffix}") if (p / "job.json").exists()),
        layout.applications
        / application_folder_name(None, advert.employer, advert.title, vacancy_id),
    )
    attachments = folder / "attachments"
    saved: list[str] = []
    failed: list[str] = []
    for index, document in enumerate(advert.documents, 1):
        name = save_document(nav, document.url, attachments, index)
        if name:
            saved.append(name)
        else:
            failed.append(document.label)
    folder.mkdir(parents=True, exist_ok=True)
    paths.atomic_write_text(folder / "advert.md", advert.to_markdown())
    paths.atomic_write_text(
        folder / "job.json",
        json.dumps(
            asdict(advert) | {"advert_url": url, "attachments": saved, "not_downloaded": failed},
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
    )
    relative = [(attachments / n).relative_to(layout.root).as_posix() for n in saved]
    known = {"closing_date": advert.closing_date} if advert.closing_date else {}
    db.upsert_job(
        conn,
        vacancy_id,
        **known,
        title=advert.title,
        trust=advert.employer,
        contract_type=advert.details.get("Contract"),
        hours=advert.details.get("Hours"),
        site=advert.details.get("Site"),
        description_text=advert.description_text,
        person_spec_text=advert.person_spec_text,
        attachments_json=json.dumps(relative),
    )
    return advert, folder, failed
