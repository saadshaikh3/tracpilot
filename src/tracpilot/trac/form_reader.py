"""Read any Trac form into a FormSchema (§8.3).

Trac builds every form (start questions, "Getting started", the application itself) from the
same block: ``.form-widget-container`` holding a label and one or more inputs. Reading those
blocks works for every trust, so no form layout is hard-coded.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Literal

from bs4 import BeautifulSoup, Tag
from pydantic import BaseModel, Field

from tracpilot.trac.selectors import APPLICATION_FORM, FORM

if TYPE_CHECKING:
    from tracpilot.trac.session import Navigator

FieldType = Literal[
    "text", "textarea", "select", "radio", "checkbox", "date", "file", "email", "tel", "number"
]
_IGNORED = {"hidden", "submit", "button", "image", "reset", "password"}
_LIMIT = re.compile(
    r"(?:max(?:imum)?(?: of)?|up to|no more than|limit(?:ed)?(?: to| of)?|within)\s*:?\s*"
    r"(\d[\d,]*)\s*(words?|characters?|chars?)|"
    r"(\d[\d,]*)\s*(words?|characters?|chars?)\s*(?:max|limit|or (?:less|fewer))",
    re.IGNORECASE,
)


class FieldOption(BaseModel):
    value: str
    label: str


class FieldLimit(BaseModel):
    kind: Literal["words", "characters"]
    value: int


class DatePart(BaseModel):
    """Trac asks for a date with one list each for day (sometimes), month and year."""

    name: Literal["day", "month", "year"]
    locator: str
    values: list[str]


class FormField(BaseModel):
    id: str  # Trac's name for the block, e.g. "PreAppQuestions.PreScreeningquestion-17008"
    label: str
    type: FieldType
    required: bool = False
    options: list[FieldOption] = Field(default_factory=list)
    limit: FieldLimit | None = None
    help: str | None = None
    locator: str  # CSS selector for the input (for radio groups: all its buttons)
    # Already filled in on Trac: text, option value (several joined by commas), YYYY-MM[-DD].
    value: str | None = None
    parts: list[DatePart] = Field(default_factory=list)  # for dates
    visible: bool = True  # Trac hides questions that depend on another answer

    @property
    def is_declaration(self) -> bool:
        """The applicant's agreement. Trac copies the tick from the last application, but only
        the applicant's approval of this one counts, so a copied tick means nothing."""
        return self.type == "checkbox" and bool(
            re.search(r"declaration|\bi (agree|confirm|declare|consent)\b", self.label, re.I)
        )

    @property
    def prefilled(self) -> bool:
        return bool(self.value) and not self.is_declaration

    def option(self, label: str) -> FieldOption | None:
        wanted = _clean(label).casefold()
        return next((o for o in self.options if o.label.casefold() == wanted), None)


class FormSection(BaseModel):
    title: str
    fields: list[FormField] = Field(default_factory=list)


class FormSchema(BaseModel):
    application_id: str | None = None  # the draft on Trac this was read from
    sections: list[FormSection] = Field(default_factory=list)

    @property
    def fields(self) -> list[FormField]:
        return [f for s in self.sections for f in s.fields]


def _clean(text: str) -> str:
    return " ".join(text.split())


def _label_text(node: Tag | None) -> str:
    if node is None:
        return ""
    copy = BeautifulSoup(str(node), "html.parser")
    for extra in copy.select(FORM.required_mark):
        extra.decompose()
    text = _clean(copy.get_text(" "))
    return re.sub(r" Help for .*Close help$", "", text).removesuffix("*").strip()


def _attr(name: str, value: str) -> str:
    return f'[{name}="{value}"]'


def _limit(control: Tag, text: str) -> FieldLimit | None:
    match = _LIMIT.search(text)
    if match:
        number, unit = match.group(1) or match.group(3), match.group(2) or match.group(4)
        kind = "words" if unit.lower().startswith("word") else "characters"
        return FieldLimit(kind=kind, value=int(number.replace(",", "")))
    longest = str(control.get("maxlength") or "")
    return FieldLimit(kind="characters", value=int(longest)) if longest.isdigit() else None


def _hidden(node: Tag) -> bool:
    return any(
        "display:none" in str(n.get("style") or "").replace(" ", "").lower()
        for n in [node, *node.parents]
        if isinstance(n, Tag)
    )


_NOTHING = {None, "", "Null"}  # the values of "Please select..."


def _chosen(select: Tag) -> str | None:
    option = select.find("option", selected=True)
    value = option.get("value") if option else None
    return None if value in _NOTHING else value


def _date_parts(block: Tag) -> list[DatePart]:
    if FORM.date_class not in (block.get("class") or []):
        return []
    out = []
    for select in block.find_all("select"):
        name = str(select.get("id") or "").rpartition(".")[2]
        if name in ("day", "month", "year"):
            values = [o.get("value") for o in select.find_all("option")]
            out.append(
                DatePart(
                    name=name,
                    locator=_attr("id", str(select["id"])),
                    values=[v for v in values if v not in _NOTHING],
                )
            )
    return out


def read_field(block: Tag) -> FormField | None:
    """One block, or None if there is nothing in it to answer."""
    controls = [
        c
        for c in block.select("input, select, textarea")
        if not (c.name == "input" and (c.get("type") or "text").lower() in _IGNORED)
    ]
    if not controls:
        return None
    first = controls[0]
    kind = first.name if first.name != "input" else (first.get("type") or "text").lower()
    help_text = _clean(" ".join(n.get_text(" ") for n in block.select(FORM.help))) or None
    label = _label_text(block.select_one(FORM.label))
    options: list[FieldOption] = []
    value: str | None = None
    parts = _date_parts(block)
    if parts:
        kind = "date"
        chosen = {p.name: _chosen(block.select_one(p.locator)) for p in parts}
        if all(chosen.values()):
            order = [n for n in ("year", "month", "day") if n in chosen]
            value = "-".join(chosen[n].zfill(2) for n in order)
    elif kind == "select":
        entries = first.find_all("option")
        options = [
            FieldOption(value=o["value"], label=_clean(o.get_text()))
            for o in entries
            if o.get("value") not in _NOTHING
        ]
        value = _chosen(first)
    elif kind in ("radio", "checkbox"):
        for control in controls:
            own = block.find("label", attrs={"for": control.get("id")})
            options.append(FieldOption(value=control.get("value") or "on", label=_label_text(own)))
            if control.has_attr("checked"):
                ticked = control.get("value") or "on"
                value = f"{value},{ticked}" if value else ticked
        if not label and options:  # a single tick box is labelled by its own text
            label = options[0].label
    elif kind == "textarea":
        value = first.get_text().strip() or None
    else:
        kind = kind if kind in ("date", "file", "email", "tel", "number") else "text"
        value = (first.get("value") or "").strip() or None
    name = str(first.get("name") or "")
    by_name = kind in ("radio", "checkbox") and name
    return FormField(
        id=str(block.get("id") or first.get("id") or name).removesuffix("_container"),
        label=label,
        type=kind,
        required=block.select_one(FORM.required_mark) is not None
        or any(c.has_attr("required") or c.get("aria-required") == "true" for c in controls),
        options=options,
        limit=_limit(first, f"{label} {help_text or ''}") if kind in ("text", "textarea") else None,
        help=help_text,
        locator=f"{first.name}{_attr('name', name)}"
        if by_name
        else _attr("id", str(first["id"]))
        if first.get("id")
        else f"{first.name}{_attr('name', name)}",
        value=value,
        parts=parts,
        visible=not _hidden(block),
    )


def read_form(html: str, form: str | None = None) -> FormSchema:
    """Every section and field of a page, or of the one form matching ``form``."""
    soup = BeautifulSoup(html, "html.parser")
    root = soup.select_one(form) if form else (soup.select_one(FORM.content) or soup)
    schema = FormSchema()
    if root is None:
        return schema
    title = ""
    for node in root.find_all(True):
        if node.name in ("h2", "h3", "h4", "legend"):
            title = _clean(node.get_text(" ")) or title
        elif FORM.block_class in (node.get("class") or []):
            if node.select_one(f".{FORM.block_class}"):
                continue  # a group: its inner blocks are read on their own
            field = read_field(node)
            if field is None:
                continue
            if not schema.sections or schema.sections[-1].title != title:
                schema.sections.append(FormSection(title=title))
            schema.sections[-1].fields.append(field)
    return schema


# --------------------------------------------------------------------------- the whole form


class FormNotShown(RuntimeError):
    """Trac didn't show an application form that can be filled in."""


# Changes when a section opens. "busy" while the page is still fetching something.
_PAGE_STATE = """() => {
    const busy = window.jQuery && window.jQuery.active > 0;
    const seen = [...document.querySelectorAll('input, select, textarea')]
        .filter(e => e.type !== 'hidden' && e.getClientRects().length)
        .map(e => e.id || e.name);
    return busy ? 'busy' : seen.join('|') + '#' + document.body.innerText.length;
}"""


def page_state(page) -> str:
    return page.evaluate(_PAGE_STATE)


def section_names(html: str) -> list[tuple[str, str]]:
    """(Trac's name, title) of each section on the application form's overview."""
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for button in soup.select(APPLICATION_FORM.open_button):
        name = str(button["id"]).rpartition(".Edit_Fieldset_")[2]
        row = button.find_parent(class_=APPLICATION_FORM.row.removeprefix("."))
        caption = row.select_one(APPLICATION_FORM.row_caption) if row else None
        out.append((name, _clean(caption.get_text(" ")) if caption else name))
    return out


def wait_until_open(page, before: str, seconds: float, steady: float) -> bool:
    deadline = time.monotonic() + seconds
    last, since = before, time.monotonic()
    while time.monotonic() < deadline:
        page.wait_for_timeout(150)
        now = page_state(page)
        if now != last:
            last, since = now, time.monotonic()
        elif now not in (before, "busy") and time.monotonic() - since >= steady:
            return True
    return False


def walk_application(
    nav: Navigator,
    application_id: str,
    on_section: Callable[[str, str, int], None] | None = None,
    *,
    wait_seconds: float = 20,
    steady_seconds: float = 1.5,
) -> tuple[FormSchema, list[str]]:
    """Open every section of a draft application and read its fields. Returns the schema and
    the titles of sections that didn't open.

    Only the "Open" buttons are pressed. Nothing is typed, saved, marked complete or submitted:
    the page is loaded afresh before each section, which drops whatever was open.
    """
    url = APPLICATION_FORM.url_template.format(application_id=application_id)
    nav.goto(url)
    if not section_names(nav.page.content()):
        nav.find_way(
            f"The draft application with ID {application_id} is open and lists its sections, each"
            " with a button to open it.",
            lambda: application_id in nav.page.url and bool(section_names(nav.page.content())),
        )
    sections = section_names(nav.page.content())
    if not sections:
        raise FormNotShown(
            "Trac didn't show a form to fill in. Is this a draft whose application was launched?"
        )
    schema, failed = FormSchema(application_id=application_id), []
    for index, (name, title) in enumerate(sections):
        if index:
            nav.goto(url)
        known = {f.id for f in read_form(nav.page.content()).fields}
        before = page_state(nav.page)
        nav.pause()
        nav.page.locator(APPLICATION_FORM.open_button_for.format(name=name)).click()
        if not wait_until_open(nav.page, before, wait_seconds, steady_seconds):
            failed.append(title)
            continue
        nav.settle(paused=True)
        fields = [f for f in read_form(nav.page.content()).fields if f.id not in known]
        schema.sections.append(FormSection(title=title, fields=fields))
        if on_section:
            on_section(name, title, len(fields))
    return schema, failed
