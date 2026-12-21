"""Download the applicant's submitted applications from Trac into the data folder (§8.7).

Read-only: TracPilot opens each submitted application, saves what it shows and downloads the
documents attached to it. It never edits, withdraws or resubmits anything here.

The read-only view of a submitted application hasn't been confirmed on the real site yet, so
the importer saves the whole summary page (and a "view application" page, if one of the
expected links is there) plus every linked document. The first real import therefore also
provides the fixtures for confirming the selectors.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from tracpilot import paths
from tracpilot.reconcile.status_sync import TracApplication, parse_application_list
from tracpilot.storage.archive import application_folder_name, safe_filename
from tracpilot.trac.selectors import APPLICATION_PAGE, BASE_URL, MY_APPLICATIONS

if TYPE_CHECKING:
    import sqlite3

    from tracpilot.paths import DataLayout
    from tracpilot.trac.session import Navigator

MAX_DOCUMENTS = 25
MAX_DOCUMENT_BYTES = 25 * 1024 * 1024
MAX_LIST_PAGES = 30
COPY_DIR = "trac_copy"
ATTACHMENTS_DIR = "attachments"


# --------------------------------------------------------------------------- parsing


@dataclass(frozen=True)
class ApplicationHeader:
    application_id: str | None
    job_ref: str | None
    title: str | None
    status_text: str | None
    status_date: str | None


def _text(node) -> str | None:
    if node is None:
        return None
    value = " ".join(node.get_text(" ").split())
    return value or None


def parse_application_header(html: str) -> ApplicationHeader | None:
    """Status, references and title from an Application summary page."""
    soup = BeautifulSoup(html, "html.parser")
    header = soup.select_one(APPLICATION_PAGE.header)
    if header is None:
        return None
    status_node = soup.select_one(APPLICATION_PAGE.status)
    status = None
    if status_node is not None:
        for hidden in status_node.select(".visually-hidden"):
            hidden.decompose()
        status = _text(status_node)
    job_ref = app_id = None
    for ref in soup.select(APPLICATION_PAGE.reference):
        label = (ref.get_text(" ") or "").lower()
        value = _text(ref.select_one(APPLICATION_PAGE.reference_value))
        if "application id" in label:
            app_id = value
        elif "ref" in label:
            job_ref = value
    date_node = soup.select_one(APPLICATION_PAGE.status_date)
    return ApplicationHeader(
        application_id=app_id,
        job_ref=job_ref,
        title=_text(soup.select_one(APPLICATION_PAGE.title)),
        status_text=status,
        status_date=_text(date_node),
    )


_SKIP_INPUT_TYPES = {"hidden", "submit", "button", "image", "reset", "file", "password"}


def page_to_text(html: str) -> str:
    """The readable content of a Trac page, with form answers written out in place.

    Headings become Markdown headings; inputs, selects and text areas are replaced by their
    values; unticked options and their labels are dropped. Good enough for Claude to read a
    submitted application whatever the trust's form looks like.
    """
    soup = BeautifulSoup(html, "html.parser")
    root = soup.select_one(APPLICATION_PAGE.content) or soup.body or soup
    for tag in root.find_all(["script", "style", "noscript", "svg", "button", "template"]):
        tag.decompose()
    for tag in root.select("nav, footer, .visually-hidden, [aria-hidden='true']"):
        tag.decompose()
    # "Question:" before its answer, so the two end up on one line.
    for label in root.find_all("label", attrs={"for": True}):
        target = root.find(id=label["for"])
        kind = (target.get("type") or "text").lower() if target is not None else ""
        if target is not None and (
            target.name in ("select", "textarea")
            or (target.name == "input" and kind not in _SKIP_INPUT_TYPES | {"radio", "checkbox"})
        ):
            text = " ".join(label.get_text(" ").split()).rstrip(":")
            label.string = f"{text}:"
        elif target is not None and target.name == "input" and kind in _SKIP_INPUT_TYPES:
            label.decompose()
    for dt in root.find_all("dt"):
        dt.string = " ".join(dt.get_text(" ").split()).rstrip(":") + ":"
    for inp in root.find_all("input"):
        kind = (inp.get("type") or "text").lower()
        if kind in _SKIP_INPUT_TYPES:
            inp.decompose()
        elif kind in ("radio", "checkbox"):
            if inp.has_attr("checked"):
                inp.replace_with(" [x] ")
            else:
                if inp.get("id"):
                    for label in root.find_all("label", attrs={"for": inp["id"]}):
                        label.decompose()
                inp.decompose()
        else:
            inp.replace_with(f" {inp.get('value', '')} ")
    for sel in root.find_all("select"):
        chosen = sel.find("option", selected=True)
        value = chosen.get_text(" ", strip=True) if chosen and chosen.get("value") else ""
        sel.replace_with(f" {value} ")
    for area in root.find_all("textarea"):
        area.replace_with("\n" + area.get_text() + "\n")
    for heading in root.find_all(re.compile(r"^h[1-6]$")):
        level = int(heading.name[1])
        heading.insert_before("\n\n" + "#" * level + " ")
        heading.insert_after("\n")
    for row in root.find_all("tr"):
        cells = [" ".join(c.get_text(" ").split()) for c in row.find_all(["td", "th"])]
        row.replace_with("\n" + " | ".join(cells) + "\n")

    def waiting(previous: str) -> bool:
        # A question, a tick or a heading marker that its text should follow on one line.
        return len(previous) < 160 and (
            previous.endswith(":") or previous == "[x]" or bool(re.fullmatch(r"#+", previous))
        )

    lines: list[str] = []
    for raw in root.get_text("\n").splitlines():
        line = " ".join(raw.split())
        if not line:
            if lines and lines[-1] != "" and not waiting(lines[-1]):
                lines.append("")
            continue
        if lines and waiting(lines[-1]):
            lines[-1] = f"{lines[-1]} {line}"
        else:
            lines.append(line)
    return "\n".join(lines).strip() + "\n"


@dataclass(frozen=True)
class DocumentLink:
    url: str
    text: str


def document_links(html: str, base_url: str) -> list[DocumentLink]:
    """Links on the page that look like documents attached to the application."""
    soup = BeautifulSoup(html, "html.parser")
    root = soup.select_one(APPLICATION_PAGE.content) or soup
    pattern = re.compile(APPLICATION_PAGE.document_href_pattern, re.IGNORECASE)
    base_host = urlparse(BASE_URL).netloc
    seen: set[str] = set()
    out: list[DocumentLink] = []
    for a in root.find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith(("mailto:", "tel:", "#", "javascript:")):
            continue
        url = urljoin(base_url, href)
        if urlparse(url).netloc != base_host:  # only Trac's own files
            continue
        if not pattern.search(href) or url in seen:
            continue
        seen.add(url)
        out.append(DocumentLink(url, " ".join(a.get_text(" ").split())))
    return out


def is_submitted(row: TracApplication) -> bool:
    return row.status_text.strip().lower() != "draft"


# --------------------------------------------------------------------------- browsing


def list_applications(nav: Navigator, max_pages: int = MAX_LIST_PAGES) -> list[TracApplication]:
    """Every application on My applications (all pages), newest first as Trac lists them."""
    rows: list[TracApplication] = []
    url: str | None = MY_APPLICATIONS.url
    for _ in range(max_pages):
        if url is None:
            break
        nav.goto(url)
        page_rows, url = parse_application_list(nav.page.content())
        rows.extend(page_rows)
    return rows


@dataclass
class ImportedApplication:
    application_id: str
    job_ref: str | None
    title: str
    employer: str | None
    status_text: str
    status_date: str | None
    folder: str  # relative to the data folder
    documents: list[str] = field(default_factory=list)  # file names in attachments/
    text_chars: int = 0
    view_page_found: bool = False


def import_application(
    nav: Navigator, row: TracApplication, layout: DataLayout, folder: Path | None = None
) -> ImportedApplication:
    """Save one submitted application and its documents. Overwrites an earlier copy."""
    folder = folder or layout.applications / application_folder_name(
        row.status_date, row.employer, row.title, row.job_ref or row.application_id
    )
    copy_dir = folder / COPY_DIR
    copy_dir.mkdir(parents=True, exist_ok=True)

    nav.goto(
        row.manage_url or APPLICATION_PAGE.url_template.format(application_id=row.application_id)
    )
    summary_html = nav.page.content()
    paths.atomic_write_text(copy_dir / "summary.html", summary_html)
    pages = [(nav.page.url, summary_html)]

    view_found = False
    for name in APPLICATION_PAGE.view_link_names:
        link = nav.page.get_by_role("link", name=name, exact=False)
        if link.count() == 0:
            continue
        href = link.first.get_attribute("href")
        if href and not href.startswith(("#", "javascript:")):
            target = urljoin(nav.page.url, href)
            if not re.search(r"\.(pdf|docx?)(\?|$)", target, re.IGNORECASE):
                nav.goto(target)
                view_html = nav.page.content()
                paths.atomic_write_text(copy_dir / "application.html", view_html)
                pages.append((nav.page.url, view_html))
                view_found = True
        break

    text = "\n\n".join(page_to_text(html) for _, html in pages)
    paths.atomic_write_text(copy_dir / "application.md", text)

    documents = _download_documents(nav, pages, folder / ATTACHMENTS_DIR)
    header = parse_application_header(summary_html)
    imported = ImportedApplication(
        application_id=row.application_id,
        job_ref=row.job_ref or (header.job_ref if header else None),
        title=row.title,
        employer=row.employer,
        status_text=row.status_text,
        status_date=row.status_date,
        folder=folder.relative_to(layout.root).as_posix(),
        documents=documents,
        text_chars=len(text),
        view_page_found=view_found,
    )
    meta = asdict(imported) | {"imported_at": date.today().isoformat(), "details": row.details}
    paths.atomic_write_text(copy_dir / "meta.json", json.dumps(meta, indent=2) + "\n")
    return imported


def _filename_from(disposition: str | None, url: str, index: int) -> str:
    if disposition:
        match = re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)\"?", disposition, re.IGNORECASE)
        if match:
            return safe_filename(match.group(1))
    tail = urlparse(url).path.rsplit("/", 1)[-1]
    return safe_filename(tail or f"document-{index}", default=f"document-{index}")


def _fetch(page, url: str) -> tuple[int, dict[str, str], bytes]:
    """GET a file with the browser's Trac session cookies."""
    response = page.context.request.get(url, timeout=60_000)
    return response.status, dict(response.headers), response.body()


def _download_documents(nav: Navigator, pages: list[tuple[str, str]], target: Path) -> list[str]:
    links: list[DocumentLink] = []
    for url, html in pages:
        for link in document_links(html, url):
            if link.url not in {x.url for x in links}:
                links.append(link)
    saved: list[str] = []
    for index, link in enumerate(links[:MAX_DOCUMENTS], 1):
        nav.pause()
        try:
            status, headers, body = _fetch(nav.page, link.url)
        except Exception:  # a broken link shouldn't stop the import
            continue
        if not 200 <= status < 300:
            continue
        if "text/html" in (headers.get("content-type") or "").lower():
            continue  # a page, not a document
        if not body or len(body) > MAX_DOCUMENT_BYTES:
            continue
        name = _filename_from(headers.get("content-disposition"), link.url, index)
        target.mkdir(parents=True, exist_ok=True)
        path = target / name
        n = 2
        while path.exists() and path.read_bytes() != body:
            path = target / f"{Path(name).stem}-{n}{Path(name).suffix}"
            n += 1
        path.write_bytes(body)
        if path.name not in saved:
            saved.append(path.name)
    return saved


def import_submitted_applications(
    nav: Navigator,
    layout: DataLayout,
    conn: sqlite3.Connection,
    *,
    reimport: bool = False,
    limit: int | None = None,
    progress: Callable[[str], None] | None = None,
) -> list[ImportedApplication]:
    """Import every submitted application not imported before (or all, with ``reimport``)."""
    from tracpilot import db

    rows = [r for r in list_applications(nav) if is_submitted(r)]
    done = db.imported_application_ids(conn)
    todo = [r for r in rows if reimport or r.application_id not in done]
    if limit is not None:
        todo = todo[:limit]
    imported: list[ImportedApplication] = []
    for i, row in enumerate(todo, 1):
        if progress:
            progress(f"({i}/{len(todo)}) {row.title}, {row.employer}")
        existing = db.import_folder(conn, row.application_id)
        result = import_application(
            nav, row, layout, folder=layout.root / existing if existing else None
        )
        db.record_import(conn, result)
        imported.append(result)
    return imported
