"""Discovery capture: record every page the applicant visits in a visible browser.

Used in Phase 2 and 4 to find selectors on the real site. The applicant drives the browser
(completing any security check and logging in themselves); TracPilot only watches and
saves, for each page load: the HTML (password values blanked), the accessibility snapshot
and a masked screenshot. It never clicks, types or submits anything.

Captures contain personal data (pre-filled forms, account pages). They go to a git-ignored
folder and must be scrubbed before any of them become committed test fixtures.
"""

from __future__ import annotations

import contextlib
import json
import re
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from tracpilot.trac import saved_login, session
from tracpilot.trac import selectors as sel
from tracpilot.trac.form_reader import page_state

if TYPE_CHECKING:
    from playwright.sync_api import BrowserContext, Frame, Page

_SLUG = re.compile(r"[^a-z0-9]+")


def slug_for(url: str, limit: int = 60) -> str:
    path = re.sub(r"^https?://[^/]+", "", url).split("?")[0].split("#")[0]
    s = _SLUG.sub("-", path.lower()).strip("-")
    return (s or "home")[:limit]


@dataclass
class CaptureSession:
    out_dir: Path
    count: int = 0
    _queue: deque[Page] = field(default_factory=deque)
    _last: dict[int, str] = field(default_factory=dict)
    _state: dict[int, str] = field(default_factory=dict)  # at the last capture
    _changed: dict[int, str] = field(default_factory=dict)  # seen once since then

    def watch(self, context: BrowserContext) -> None:
        for page in context.pages:
            self._watch_page(page)
        context.on("page", self._watch_page)

    def _watch_page(self, page: Page) -> None:
        def on_nav(frame: Frame) -> None:
            if frame == page.main_frame:
                self._queue.append(page)

        page.on("framenavigated", on_nav)
        page.on("load", lambda _p: self._queue.append(page))

    def pump(self) -> None:
        """Capture queued pages. Call from the main loop (never from event handlers)."""
        while self._queue:
            # One page load fires both "framenavigated" and "load": capture it once.
            pending: dict[int, Page] = {}
            while self._queue:
                page = self._queue.popleft()
                pending.setdefault(id(page), page)
            for page in pending.values():
                if page.is_closed():
                    continue
                try:
                    page.wait_for_load_state("load", timeout=15000)
                    page.wait_for_timeout(1200)  # let client-side rendering settle
                    # Waiting pumps events; drop repeats queued for this same page.
                    self._queue = deque(p for p in self._queue if p is not page)
                    self.capture(page)
                except Exception as exc:  # page closed or navigated mid-capture
                    print(f"  (skipped a page: {type(exc).__name__})")

    def notice_changes(self, page: Page) -> None:
        """Capture a page that changed without loading, as Trac's form sections do."""
        try:
            now = page_state(page)
        except Exception:  # navigating or closed
            return
        key = id(page)
        if now == "busy" or key not in self._state or now == self._state[key]:
            self._changed.pop(key, None)
        elif self._changed.get(key) == now:  # the same twice: it has settled
            self.capture(page)
        else:
            self._changed[key] = now

    def capture(self, page: Page) -> Path | None:
        html = session.strip_password_values(page.content())
        key = id(page)
        with contextlib.suppress(Exception):
            self._state[key] = page_state(page)
        fingerprint = f"{page.url}|{len(html)}"
        if self._last.get(key) == fingerprint:
            return None  # same page reported twice (navigated + load)
        self._last[key] = fingerprint
        self.count += 1
        stem = self.out_dir / f"{self.count:03d}-{slug_for(page.url)}"
        stem.parent.mkdir(parents=True, exist_ok=True)
        stem.with_suffix(".html").write_text(html, encoding="utf-8")
        try:
            aria = page.locator("body").aria_snapshot(timeout=10000)
        except Exception:
            aria = ""
        stem.with_suffix(".aria.yaml").write_text(aria, encoding="utf-8")
        with contextlib.suppress(Exception):
            page.screenshot(
                path=str(stem.with_suffix(".png")),
                full_page=True,
                mask=session.mask_locators(page),
            )
        block = session.detect_block(html, page.title())
        record = {
            "n": self.count,
            "at": datetime.now().isoformat(timespec="seconds"),
            "url": page.url,
            "title": page.title(),
            "block": block.value if block else None,
            "file": stem.name,
        }
        with (self.out_dir / "index.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
        note = f" [{block.value}]" if block else ""
        print(f"  captured {stem.name}{note}")
        return stem


def run_capture(out_dir: Path, start_url: str = sel.BASE_URL) -> int:
    """Open a visible browser at ``start_url`` and capture until every window is closed."""
    out_dir.mkdir(parents=True, exist_ok=True)
    cap = CaptureSession(out_dir)
    with session.open_context(headed=True) as context:
        saved_login.restore(context)  # so no new passcode is needed
        cap.watch(context)
        page = session.first_page(context)
        page.goto(start_url, wait_until="domcontentloaded")
        closed = {"done": False}
        context.on("close", lambda _c: closed.update(done=True))
        while not closed["done"]:
            pages = [p for p in context.pages if not p.is_closed()]
            if not pages:
                break
            cap.pump()
            for open_page in pages:
                cap.notice_changes(open_page)
            try:
                pages[0].wait_for_timeout(400)
            except Exception:
                break
        cap.pump()
    return cap.count
