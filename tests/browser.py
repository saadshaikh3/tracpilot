"""Offline browser for tests: a real headless Chromium whose requests are answered locally.

Every request goes through ``route``; anything a test doesn't serve is aborted, so tests
never touch the network.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"

Handler = Callable[[object], tuple[int, str] | None]  # request -> (status, html) or None


def fixture_html(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@contextmanager
def offline_page(handler: Handler) -> Iterator[object]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:  # pragma: no cover
        pytest.skip("playwright not installed")
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True)
        except Exception as exc:  # pragma: no cover - browser not downloaded
            pytest.skip(f"Chromium not available: {exc}")
        context = browser.new_context()

        def route(route_, request) -> None:
            if request.resource_type != "document":
                route_.abort()
                return
            answer = handler(request)
            if answer is None:
                route_.abort()
                return
            status, html = answer
            route_.fulfill(status=status, body=html, content_type="text/html; charset=utf-8")

        context.route("**/*", route)
        page = context.new_page()
        try:
            yield page
        finally:
            context.close()
            browser.close()


def no_pause(_a: float, _b: float) -> None:
    return None
