"""Download the applicant's submitted applications from Trac into the data folder (§8.7).

Read-only: TracPilot opens each submitted application, saves what it shows and downloads the
documents attached to it. It never edits, withdraws or resubmits anything here.

Trac offers the submitted form as a file ("Download application"). Applications that were
started but never submitted are listed too, as "Deadline passed"; they are skipped, because
the applicant never declared what they contain.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from tracpilot import paths
from tracpilot.reconcile.status_sync import (
    TracApplication,
    parse_application_list,
    parse_trac_date,
)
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
        if "downloadapp" in href.lower():  # the application itself, saved separately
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
    submission_date: str | None = None  # YYYY-MM-DD


class DownloadFailed(RuntimeError):
    """Trac didn't return the submitted application."""


def submission_date(summary_html: str) -> str | None:
    """When the application was submitted, or None if it never was."""
    soup = BeautifulSoup(summary_html, "html.parser")
    text = " ".join((soup.select_one(APPLICATION_PAGE.content) or soup).get_text(" ").split())
    match = re.search(APPLICATION_PAGE.submission_date_pattern, text)
    return parse_trac_date(match.group(1)) if match else None


def _summary_text(html: str) -> str:
    """The applicant's part of the summary page, without the employer's "About" text."""
    header = parse_application_header(html)
    lines = []
    if header:
        lines = [f"# {header.title}", f"Ref: {header.job_ref}", f"Status: {header.status_text}"]
    _, found, history = page_to_text(html).partition("## Application history")
    return "\n\n".join([*lines, f"{found}{history}".strip()]).strip() + "\n"


def _save_application_copy(
    copy_dir: Path, url: str, headers: dict[str, str], body: bytes, status: int
) -> str:
    """Save the submitted form as application.<type> and return its text."""
    from tracpilot.profile.cv_import import read_document_text
    from tracpilot.trac.session import detect_block, has_login_form

    kind = (headers.get("content-type") or "").lower()
    if body.startswith(b"%PDF"):
        suffix = ".pdf"
    elif body.startswith(b"PK") and "html" not in kind:
        suffix = ".docx"
    elif "html" in kind or body.lstrip()[:1] == b"<":
        html = body.decode("utf-8", errors="replace")
        if has_login_form(html) or detect_block(html, status=status):
            raise DownloadFailed("Trac showed a sign-in or security page instead of the file")
        paths.atomic_write_text(copy_dir / "application.html", html)
        return page_to_text(html)
    else:
        name = _filename_from(headers.get("content-disposition"), url, 1)
        suffix = Path(name).suffix.lower() or ".bin"
    path = copy_dir / f"application{suffix}"
    path.write_bytes(body)
    return read_document_text(path) or ""


def import_application(
    nav: Navigator, row: TracApplication, layout: DataLayout, folder: Path | None = None
) -> ImportedApplication | None:
    """Save one submitted application and its documents. Overwrites an earlier copy.

    Returns None, saving nothing, if the application was never submitted.
    """
    nav.goto(
        row.manage_url or APPLICATION_PAGE.url_template.format(application_id=row.application_id)
    )
    page_url, summary_html = nav.page.url, nav.page.content()
    soup = BeautifulSoup(summary_html, "html.parser")
    link = soup.select_one(APPLICATION_PAGE.download_link)
    submitted_on = submission_date(summary_html)
    if link is None and submitted_on is None:
        if parse_application_header(summary_html) is None:
            raise DownloadFailed("Trac didn't show the application summary page")
        return None

    form = None
    if link is not None:  # before creating the folder, so a failure leaves nothing behind
        form_url = urljoin(page_url, link["href"])
        nav.pause()
        status, headers, body = _fetch(nav, form_url)
        if not 200 <= status < 300 or not body:
            raise DownloadFailed(f"Trac answered with status {status}")
        form = (form_url, headers, body, status)

    folder = folder or layout.applications / application_folder_name(
        submitted_on or row.status_date, row.employer, row.title, row.job_ref or row.application_id
    )
    copy_dir = folder / COPY_DIR
    copy_dir.mkdir(parents=True, exist_ok=True)
    paths.atomic_write_text(copy_dir / "summary.html", summary_html)
    form_text = ""
    if form is not None:
        form_text = _save_application_copy(copy_dir, *form)
    paths.atomic_write_text(
        copy_dir / "application.md", _summary_text(summary_html) + "\n" + form_text
    )

    documents = _download_documents(nav, [(page_url, summary_html)], folder / ATTACHMENTS_DIR)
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
        text_chars=len(form_text),
        submission_date=submitted_on,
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


def _fetch(nav: Navigator, url: str) -> tuple[int, dict[str, str], bytes]:
    """Open a link in the browser window and return the file (or page) it leads to.

    It has to be the browser: Trac refuses requests made outside it (403, 2026-12-22).
    """
    from playwright.sync_api import Error as BrowserError

    page = nav.page
    start = page.url
    downloads: list = []
    page.on("download", downloads.append)
    try:
        try:
            response = page.goto(url, wait_until="load", referer=page.url, timeout=60_000)
        except BrowserError as exc:
            # How the browser reports that the link is a file rather than a page.
            if "Download is starting" not in str(exc) and "ERR_ABORTED" not in str(exc):
                raise
            deadline = time.monotonic() + 10
            while not downloads and time.monotonic() < deadline:
                page.wait_for_timeout(100)
            if not downloads:
                raise
            download = downloads[0]
            path = download.path()  # waits until it has finished; raises if it failed
            body = Path(path).read_bytes()
            download.delete()
            name = safe_filename(download.suggested_filename)
            return 200, {"content-disposition": f'attachment; filename="{name}"'}, body
    finally:
        page.remove_listener("download", downloads.append)
    status = response.status if response else 0
    kind = (response.headers.get("content-type") or "").lower() if response else ""
    if 200 <= status < 300 and kind and "html" not in kind:
        return _save_shown_file(page, start, url, kind)
    nav.settle(status, paused=True)  # a security check waits for the applicant, or raises
    return status, {"content-type": "text/html"}, page.content().encode()


def _save_shown_file(page, start: str, url: str, kind: str) -> tuple[int, dict[str, str], bytes]:
    """Download a file the browser displayed (a visible window opens PDFs in its viewer)."""
    page.goto(start, wait_until="load")
    with page.expect_download(timeout=60_000) as waiting:
        page.evaluate(
            """url => { const a = document.createElement('a'); a.href = url; a.download = '';
                document.body.append(a); a.click(); a.remove(); }""",
            url,
        )
    download = waiting.value
    body = Path(download.path()).read_bytes()
    name = safe_filename(download.suggested_filename)
    download.delete()
    headers = {"content-type": kind, "content-disposition": f'attachment; filename="{name}"'}
    return 200, headers, body


def save_document(nav: Navigator, url: str, target: Path, index: int) -> str | None:
    """Download one document into ``target``. Returns its file name, or None if it failed."""
    from tracpilot.trac.session import BlockDetected

    nav.pause()
    try:
        status, headers, body = _fetch(nav, url)
    except BlockDetected:
        raise
    except Exception:  # a broken link shouldn't stop the rest
        return None
    if not 200 <= status < 300 or not body or len(body) > MAX_DOCUMENT_BYTES:
        return None
    if "text/html" in (headers.get("content-type") or "").lower():
        return None  # a page, not a document
    name = _filename_from(headers.get("content-disposition"), url, index)
    target.mkdir(parents=True, exist_ok=True)
    path = target / name
    n = 2
    while path.exists() and path.read_bytes() != body:
        path = target / f"{Path(name).stem}-{n}{Path(name).suffix}"
        n += 1
    path.write_bytes(body)
    return path.name


def _download_documents(nav: Navigator, pages: list[tuple[str, str]], target: Path) -> list[str]:
    links: list[DocumentLink] = []
    for url, html in pages:
        for link in document_links(html, url):
            if link.url not in {x.url for x in links}:
                links.append(link)
    saved: list[str] = []
    for index, link in enumerate(links[:MAX_DOCUMENTS], 1):
        name = save_document(nav, link.url, target, index)
        if name and name not in saved:
            saved.append(name)
    return saved


MAX_FAILURES_IN_A_ROW = 3


def read_meta(layout: DataLayout, archive_dir: str) -> dict | None:
    """meta.json of an imported application, or None if it has no usable copy."""
    path = layout.root / archive_dir / COPY_DIR / "meta.json"
    if not archive_dir or not path.exists():
        return None
    meta = json.loads(path.read_text(encoding="utf-8"))
    # Copies from before 2026-12-22 have no submission date and no form: import them again.
    if "submission_date" not in meta:
        return None
    summary = path.with_name("summary.html")
    if meta["submission_date"] is None and summary.exists():
        meta["submission_date"] = submission_date(summary.read_text(encoding="utf-8"))
    return meta


def import_submitted_applications(
    nav: Navigator,
    layout: DataLayout,
    conn: sqlite3.Connection,
    *,
    reimport: bool = False,
    limit: int | None = None,
    progress: Callable[[str], None] | None = None,
) -> list[ImportedApplication]:
    """Import every submitted application not imported before (or all, with ``reimport``).

    Each one is recorded as soon as it is saved, so an interrupted import carries on where
    it stopped. One that can't be downloaded is reported and tried again next time.
    """
    from playwright.sync_api import Error as BrowserError

    from tracpilot import db

    say = progress or (lambda _msg: None)
    rows = [r for r in list_applications(nav) if is_submitted(r)]
    done = {
        r["application_id"]
        for r in db.all_imports(conn)
        if not r["archive_dir"] or read_meta(layout, r["archive_dir"])
    }
    todo = [r for r in rows if reimport or r.application_id not in done]
    if limit is not None:
        todo = todo[:limit]
    imported: list[ImportedApplication] = []
    failures = 0
    for i, row in enumerate(todo, 1):
        say(f"({i}/{len(todo)}) {row.title}, {row.employer}")
        existing = db.import_folder(conn, row.application_id)
        usable = existing and read_meta(layout, existing)
        try:
            result = import_application(
                nav, row, layout, folder=layout.root / existing if usable else None
            )
        except (BrowserError, DownloadFailed, OSError) as exc:
            failures += 1
            if nav.page.is_closed() or failures >= MAX_FAILURES_IN_A_ROW:
                raise
            say(f"    couldn't be downloaded, will try next time ({str(exc).splitlines()[0]})")
            continue
        failures = 0
        if result is None:
            say("    started but never submitted, so it's skipped")
            db.record_import(  # no folder: remembered so it isn't opened every day
                conn,
                ImportedApplication(
                    application_id=row.application_id,
                    job_ref=row.job_ref,
                    title=row.title,
                    employer=row.employer,
                    status_text=row.status_text,
                    status_date=row.status_date,
                    folder="",
                ),
            )
            continue
        db.record_import(conn, result)
        imported.append(result)
    return imported
