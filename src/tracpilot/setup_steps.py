"""Setup wizard steps for searches, writing, notifications, the schedule and submission (§5).

Each step changes the settings it is given; the caller saves them. Questions go through an
``Asker``, so the steps can be tested without a terminal.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from pydantic import ValidationError

from tracpilot.config import AFC_BANDS, EmailDigest, FilterSet, Location, Schedule, Settings
from tracpilot.trac import selectors as sel
from tracpilot.trac.search import (
    SearchOptionNotFound,
    SearchOutcome,
    match_label,
    run_filter_set,
    sector_links,
)

if TYPE_CHECKING:
    from tracpilot.profile.review import Asker
    from tracpilot.trac.session import Navigator

UNDERSTAND = "I UNDERSTAND"


def _items(text: str) -> list[str]:
    return [x.strip() for x in text.split(";") if x.strip()]


def _why(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return str(exc.errors()[0]["msg"]).removeprefix("Value error, ")
    return str(exc)


def ask_list(asker: Asker, label: str, current: list[str]) -> list[str]:
    """Items separated by ';'. A single '-' empties the list."""
    hint = "separate with ';'" + (", '-' for none" if current else ", Enter for none")
    answer = asker.text(f"{label} ({hint})", "; ".join(current))
    return [] if answer.strip() == "-" else _items(answer)


# --------------------------------------------------------------------------- job searches


@dataclass
class Choices:
    """What the job board offers. Empty lists mean it couldn't be asked."""

    sectors: list[str] = field(default_factory=list)
    grades: list[str] = field(default_factory=list)
    places: list[str] = field(default_factory=list)


def read_sectors(nav: Navigator) -> dict[str, str]:
    nav.goto(sel.SEARCH_HOME_URL)
    return sector_links(nav.page.content())


def read_choices(nav: Navigator, sector_url: str) -> tuple[list[str], list[str]]:
    """The grades and places on a sector's search form."""
    page, s = nav.page, sel.SEARCH
    nav.goto(sector_url)

    def options(css: str) -> list[str]:
        found = page.locator(css).evaluate("el => [...el.options].map(o => o.textContent.trim())")
        return [o for o in found if o and not o.startswith("-")]

    grades = options(s.grade)
    page.locator(s.region).select_option(label=s.region_uk_label)
    page.wait_for_function(
        "css => (document.querySelector(css)?.options.length || 0) > 1", arg=s.location
    )
    return grades, options(s.location)


def pick(asker: Asker, what: str, offered: list[str], current: list[str], *, one: bool = False):
    """Names from the job board's own list. '?' shows the list."""
    label = f"{what}{' (one)' if one else ''}, or ? to see the choices"
    while True:
        if one:
            answers = _items(asker.text(label, current[0] if current else ""))
        else:
            answers = ask_list(asker, label, current)
        if answers == ["?"]:
            asker.say("  " + ("; ".join(offered) if offered else "The list couldn't be read."))
            continue
        if one and len(answers) != 1:
            asker.say("  Choose one.")
            continue
        if not offered:
            return answers
        try:
            return [match_label(what, a, offered) for a in answers]
        except SearchOptionNotFound as exc:
            near = [o for o in offered if exc.wanted.casefold() in o.casefold()]
            asker.say(
                f"  '{exc.wanted}' "
                + (
                    f"could be: {'; '.join(near)}"
                    if near
                    else "isn't on the list. Type ? to see it"
                )
            )


def edit_filter(
    asker: Asker, old: FilterSet | None, choices: Choices, load: Callable[[str], None]
) -> FilterSet:
    """Ask for one saved search. ``load`` fills in the grades and places of a sector."""
    f = old.model_copy(deep=True) if old else FilterSet(name="My search")
    f.name = asker.text("A name for this search", f.name).strip() or f.name
    f.sector = pick(asker, "Sector", choices.sectors, [f.sector] if f.sector else [], one=True)[0]
    load(f.sector)
    asker.say("Leave anything empty that doesn't matter to you.")
    f.keywords = ask_list(asker, "Keywords, each searched separately", f.keywords)
    f.grades = pick(asker, "Grades", choices.grades, f.grades)
    known = {loc.place: loc for loc in f.locations}
    places = pick(asker, "Places (none means the whole UK)", choices.places, list(known))
    f.locations = [known.get(p) or Location(place=p) for p in places]
    f.excluded_keywords = ask_list(asker, "Skip jobs that mention", f.excluded_keywords)
    if not asker.confirm("Set more limits (job title, band, salary, trusts)?", False):
        return f
    f.job_titles = ask_list(asker, "Only job titles that contain", f.job_titles)
    f.include_trusts = ask_list(asker, "Only these trusts", f.include_trusts)
    f.exclude_trusts = ask_list(asker, "Never these trusts", f.exclude_trusts)
    while True:
        low = asker.text(f"Lowest band ({AFC_BANDS[0]} to {AFC_BANDS[-1]}, '-' for any)",
                         f.band_min or "-").strip()  # fmt: skip
        high = asker.text("Highest band", f.band_max or "-").strip()
        salary = asker.text("Lowest salary in pounds", str(f.salary_floor or "-")).strip()
        hours = asker.text("Skip jobs closing within how many hours?",
                           str(f.min_hours_before_closing)).strip()  # fmt: skip
        try:
            return FilterSet.model_validate(
                f.model_dump()
                | {
                    "band_min": None if low in ("", "-") else low,
                    "band_max": None if high in ("", "-") else high,
                    "salary_floor": None
                    if salary in ("", "-")
                    else int(re.sub(r"[£,\s]", "", salary)),
                    "min_hours_before_closing": int(hours),
                }
            )
        except ValueError as exc:
            asker.say(f"  {_why(exc)}. Please try again.")


def _describe(f: FilterSet) -> str:
    parts = [f.sector or "no sector", *f.keywords, *f.grades, *(x.place for x in f.locations)]
    return ", ".join(parts)


def step_filters(
    asker: Asker,
    settings: Settings,
    browser: Callable[[], AbstractContextManager[Navigator]],
    problems: tuple[type[Exception], ...],
) -> None:
    """Add, change or delete saved searches, then try them."""
    asker.say("TracPilot searches the Trac job board (healthjobsuk.com) for each saved search.")
    filters = {f.name: f for f in settings.filters}
    choices, urls, loaded = Choices(), {}, {}

    def ask_board(work: Callable[[Navigator], None]) -> None:
        try:
            with browser() as nav:
                work(nav)
        except problems as exc:
            asker.say(f"  The job board couldn't be read ({str(exc).splitlines()[0]}). Type the"
                      " names exactly as healthjobsuk.com shows them.")  # fmt: skip

    def load(sector: str) -> None:
        if sector in urls and sector not in loaded:
            asker.say("Reading the grades and places it offers...")
            ask_board(lambda nav: loaded.update({sector: read_choices(nav, urls[sector])}))
        choices.grades, choices.places = loaded.get(sector, ([], []))

    while True:
        for f in filters.values():
            asker.say(f"  - {f.name}: {_describe(f)}")
        actions = ["add", "change", "delete", "done"] if filters else ["add", "done"]
        action = asker.choice("Saved searches", actions, "done" if filters else "add")
        if action == "done":
            break
        name = None
        if action != "add":
            name = asker.choice("Which one?", list(filters), next(iter(filters)))
        if action == "delete":
            del filters[name]
            continue
        if not urls:
            asker.say("Opening the job board to see what it offers...")
            ask_board(lambda nav: urls.update(read_sectors(nav)))
            choices.sectors = list(urls)
        made = edit_filter(asker, filters.get(name), choices, load)
        if name and name != made.name:
            del filters[name]
        filters[made.name] = made
    settings.filters = list(filters.values())
    if not settings.filters or not asker.confirm("Try these searches now?", True):
        return

    def show(nav: Navigator) -> None:
        for f in settings.filters:
            try:
                found: SearchOutcome = run_filter_set(nav, f, max_pages=1, progress=asker.say)
            except ValueError as exc:
                asker.say(f"  {f.name}: {exc}")
                continue
            asker.say(f"{f.name}: {len(found.jobs)} jobs on the first pages. For example:")
            for job in found.jobs[:10]:
                asker.say(f"  - {job.title}, {job.employer or '?'} ({job.grade or '?'})")

    ask_board(show)


# --------------------------------------------------------------------------- writing


def step_writing(asker: Asker, settings: Settings) -> None:
    w = settings.writing
    w.tone = asker.text("Tone of the supporting statement", w.tone).strip() or w.tone
    while True:
        text = asker.text(
            "Length in words when the form sets no limit",
            f"{w.statement_min_words} to {w.statement_max_words}",
        )
        numbers = [int(n) for n in re.findall(r"\d+", text)]
        try:
            low, high = numbers
            settings.writing = w = type(w).model_validate(
                w.model_dump() | {"statement_min_words": low, "statement_max_words": high}
            )
            break
        except ValueError:
            asker.say("  Give two numbers, the smaller first, for example: 500 to 800.")
    w.always_mention = ask_list(asker, "Always mention, where it fits and is true",
                                w.always_mention)  # fmt: skip
    w.never_mention = ask_list(asker, "Never mention", w.never_mention)


# --------------------------------------------------------------------------- notifications


def step_notifications(
    asker: Asker, settings: Settings, store_password: Callable[[], bool], test: Callable[[], str]
) -> None:
    """``store_password`` asks for the mail password and puts it in the keychain."""
    n = settings.notifications
    n.desktop = asker.confirm("Show a desktop notification after each run?", n.desktop)
    if not asker.confirm("Also email you a summary, through your own mail account?", bool(n.email)):
        n.email = None
        return
    old = n.email
    while True:
        host = asker.text("Mail server (SMTP), for example smtp.gmail.com", old.host if old else "")
        port = asker.text("Port", str(old.port) if old else "587")
        user = asker.text("Username, usually your email address", old.username if old else "")
        to = asker.text("Send the summary to", old.to_address if old else user)
        try:
            if not host.strip() or "@" not in to:
                raise ValueError("A mail server and an email address are needed")
            sender = user if "@" in user else to
            n.email = EmailDigest(
                host=host.strip(), port=int(port), username=user.strip(),
                from_address=sender.strip(), to_address=to.strip(),
                use_starttls=int(port) != 465,
            )  # fmt: skip
            break
        except ValueError as exc:
            asker.say(f"  {_why(exc)}. Please try again.")
    asker.say("Many mail services, such as Gmail, need an app password here, not your normal one.")
    if store_password() and asker.confirm("Send a test email now?", True):
        asker.say(test())


# --------------------------------------------------------------------------- schedule


def step_schedule(asker: Asker, settings: Settings) -> bool:
    """Choose the times. Returns whether to install the schedule."""
    s = settings.schedule
    asker.say(
        "TracPilot can run by itself while you're signed in to this computer. A few runs a day"
        " means a missed Trac passcode only costs a few hours."
    )
    if not asker.confirm("Run every day?", True):
        return False
    while True:
        times = ask_list(asker, "Times, 24-hour", s.times)
        try:
            settings.schedule = Schedule.model_validate(s.model_dump() | {"times": times})
            break
        except ValueError as exc:
            asker.say(f"  {_why(exc)}.")
    settings.schedule.run_if_missed = asker.confirm(
        "If the computer was off or asleep, run as soon as it's back?", s.run_if_missed
    )
    return True


# --------------------------------------------------------------------------- submission


def step_submission(asker: Asker, settings: Settings) -> None:
    asker.say(
        "Every application includes a declaration that it is true, made in your name.\n"
        "  review: nothing is sent until you approve it. Approved applications are then sent by"
        " themselves. (recommended)\n"
        "  auto: drafts that pass every check are sent without you reading them."
    )
    chosen = asker.choice("How should applications be sent?", ["review", "auto"],
                          "auto" if settings.auto_submit else "review")  # fmt: skip
    if chosen == "auto" and not settings.auto_submit:
        asker.say(
            "[bold red]Warning:[/] TracPilot will declare in your name that applications you"
            " haven't read are true. A wrong statement can cost you a job offer or your"
            " registration, and a sent application can't be changed."
        )
        if asker.text(f"Type {UNDERSTAND} to turn this on").strip() != UNDERSTAND:
            asker.say("Not turned on. You approve each application first.")
            chosen = "review"
    settings.auto_submit = chosen == "auto"
