"""The daily pipeline with stand-ins for the job board, Trac and Claude."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from contextlib import contextmanager, nullcontext
from pathlib import Path

import pytest

from tests.browser import no_pause, offline_page
from tests.test_drafting import Model, critique, layout, output  # noqa: F401
from tests.test_start_application import NewJob
from tests.test_web import status
from tracpilot import applying, db, lock, paths
from tracpilot import run as pipeline
from tracpilot.config import FilterSet, Settings
from tracpilot.db import RunStatus
from tracpilot.drafting import drafter
from tracpilot.drafting.backends.base import BackendError, FailureKind
from tracpilot.profile import answers
from tracpilot.trac import job_page, search
from tracpilot.trac.session import BlockDetected, Navigator

GOOD = "I have treated acutely unwell adults since 2022."


class Stop(Model):
    """Claude's usage limit is reached once the prepared answers run out."""

    def generate_json(self, *args, **kwargs):
        if not self.outputs:
            raise BackendError(FailureKind.USAGE_LIMIT)
        return super().generate_json(*args, **kwargs)


class World:
    """One new job, 555, on the job board; its advert is what the layout fixture holds."""

    def __init__(self, layout, monkeypatch) -> None:
        self.layout, self.site = layout, NewJob()
        self.model = Stop(output(GOOD), critique(4))
        self.settings = Settings(
            trac_privacy_accepted=True, filters=[FilterSet(name="ED", keywords=["ED"])]
        )
        self.found = ["555"]
        self.blocked = False
        self.signed_in = 0
        self.told: list[tuple[str, str]] = []
        self.closing = "2099-01-01T23:59"
        folder = drafter.job_folder(layout, "555")
        (folder / "form_schema.json").unlink()
        self.kept = layout.root / "kept"
        shutil.move(folder, self.kept)
        answers.save(layout.answers_json, "Do you have Primary MRCEM?", "No")
        monkeypatch.setattr(search, "run_filter_set", self._search)
        monkeypatch.setattr(job_page, "fetch_job", self._fetch)

    def _search(self, _nav, fs, **_):
        jobs = [
            search.JobSummary(vacancy_id=r, title="Specialty Doctor", job_url=f"/job-advert/{r}")
            for r in self.found
        ]
        for job in jobs:
            job.filter_sets = [fs.name]
        return search.SearchOutcome(jobs, [], 1)

    def _fetch(self, _nav, layout, conn, url):
        ref = search.vacancy_id_from_url(url)
        folder = layout.applications / f"2026-12-23_wye_specialty-doctor_{ref}"
        shutil.copytree(self.kept, folder)
        db.upsert_job(conn, ref, title="Specialty Doctor", trust="Wye", closing_date=self.closing)
        return None, folder, []

    @contextmanager
    def trac(self):
        self.signed_in += 1
        if self.blocked:
            cause = BlockDetected.__new__(BlockDetected)
            raise pipeline.TracUnavailable("Trac asked for a passcode.") from cause
        with offline_page(self.site) as page:
            yield Navigator(page, pause=no_pause, cookie_wait_ms=0)

    def run(self, **options) -> pipeline.Report:
        def make(conn, say):
            return pipeline.Pipeline(
                self.layout, self.settings, conn, lambda: nullcontext(None), self.trac,
                self.model, say, section_wait=3, steady=0.2, **options,
            )  # fmt: skip

        def tell(title, report):
            self.told.append((title, report.full))
            return []

        self.said: list[str] = []
        return pipeline.run(
            self.layout, self.settings, make, self.said.append, tell,
            dry_run=options.get("dry_run", False),
        )  # fmt: skip

    def job(self) -> str:
        with db.open_db(self.layout.db_path) as conn:
            return conn.execute("SELECT status FROM jobs WHERE trac_ref = '555'").fetchone()[0]


@pytest.fixture
def world(layout, monkeypatch) -> World:
    return World(layout, monkeypatch)


def test_a_new_job_becomes_a_reviewed_draft(world, layout) -> None:
    report = world.run()
    assert (report.status, report.problems) == (RunStatus.SUCCESS, [])
    assert (report.found, report.drafted, report.sent, report.waiting) == (1, 1, 0, 1)
    folder = drafter.job_folder(layout, "555")
    assert drafter.load_draft(folder).review.overall == 4.0
    assert drafter.load_draft(folder).form_was_read
    assert json.loads((folder / "outcome.json").read_text("utf-8"))["job"]["trac_ref"] == "555"
    assert not world.site.sent and world.site.posts == []
    assert world.told[0][0] == "TracPilot: success" and "1 waiting for you" in world.told[0][1]
    with db.open_db(layout.db_path) as conn:
        last = db.last_run(conn)
        assert (last["status"], last["drafted"]) == ("success", 1)
        logged = Path(last["log_path"]).read_text("utf-8")
    assert "Finished: success" in logged

    # Nothing new: no sign-in, no second draft.
    again = world.run()
    assert (again.found, again.drafted, world.signed_in) == (0, 0, 1)
    assert "no sign-in is needed" in " ".join(world.said)


def test_an_employers_own_style_of_reference(world, layout) -> None:
    """From the advert to a sent application, with a reference that has no vacancy number."""
    data = json.loads((world.kept / "job.json").read_text("utf-8"))
    data["details"] = {"Job ref": "110-MD591-1226"}
    (world.kept / "job.json").write_text(json.dumps(data), "utf-8")
    world.site.reference = "110-MD591-1226"
    assert world.run().drafted == 1
    approve(layout)
    assert world.run().sent == 1 and world.site.sent


def test_another_jobs_form_is_refused_and_kept_to_look_at(world) -> None:
    world.site.reference = "110-MD591-1226"
    report = world.run()
    assert report.drafted == 0 and "different application" in report.problems[0]
    assert list(paths.site_changes_dir().glob("*-form-555/page.html"))


def test_a_draft_for_a_job_that_closed_early_is_set_aside(world, layout) -> None:
    assert world.run().waiting == 1
    (drafter.job_folder(layout, "555") / "form_schema.json").unlink()  # drafted from the advert
    world.site.closed = True
    world.site.closed_note = (
        '<p class="status-date"><strong>Closed for applications on:</strong> 24-Dec-2026 10:12</p>'
    )
    report = world.run()
    assert "closed on 24 December at 10:12" in report.problems[0] and report.waiting == 0
    assert status(layout) == "skipped"
    assert world.run().problems == []  # not tried again


def test_a_missed_passcode_keeps_the_job_for_next_time(world) -> None:
    world.blocked = True
    report = world.run()
    assert report.status is RunStatus.BLOCKED and "passcode" in report.summary
    assert report.found == 1 and world.job() == "new" and len(world.model.outputs) == 2
    world.blocked = False
    assert world.run().drafted == 1


def test_a_usage_limit_leaves_the_job_for_the_next_run(world) -> None:
    ready, world.model.outputs = world.model.outputs, []
    report = world.run()
    assert report.status is RunStatus.PARTIAL and world.job() == "new"
    assert "next run" in report.problems[-1]
    world.model.outputs = ready
    assert world.run().drafted == 1


def approve(layout) -> None:
    from tests.test_web import Browser
    from tests.test_web import approve as press

    browser = Browser(layout)
    browser.post(
        "/review/555/answers", {"n": "1", "question:1": "Any convictions?", "answer:1": "No"}
    )
    press(browser)
    assert status(layout) == "approved"


def test_approved_applications_are_sent_but_not_in_a_dry_run(world, layout) -> None:
    world.run()
    approve(layout)
    world.run(dry_run=True)
    assert not world.site.sent and status(layout) == "approved"
    report = world.run()
    assert report.sent == 1 and world.site.opened == 1 and status(layout) == "submitted"
    assert "Sent: Specialty Doctor, Wye" in report.news
    world.run()
    assert world.site.opened == 1


def test_auto_submit_only_sends_what_passes_every_check(world, layout) -> None:
    world.settings.auto_submit = True
    report = world.run()  # a question is still open
    assert report.sent == 0 and status(layout) == "needs_input"


def test_auto_submit_sends_a_complete_draft(world, layout) -> None:
    world.settings.auto_submit = True
    answers.save(layout.answers_json, "Any convictions?", "No")
    report = world.run()
    assert report.sent == 1 and world.signed_in == 2 and status(layout) == "submitted"


def test_auto_submit_is_ignored_in_a_dry_run(world, layout) -> None:
    world.settings.auto_submit = True
    answers.save(layout.answers_json, "Any convictions?", "No")
    world.run(dry_run=True)
    assert not world.site.sent and status(layout) == "drafted"


def test_closing_too_soon_and_limits(world) -> None:
    world.closing = "2020-01-01T23:59"
    assert world.run().drafted == 0 and world.job() == "closed" and world.signed_in == 0


def test_limit_zero_drafts_nothing(world) -> None:
    assert world.run(limit=0).drafted == 0 and world.job() == "new"


def test_only_one_job(world) -> None:
    world.settings.filters = []
    report = world.run(only="555")
    assert (report.drafted, report.found) == (1, 0)


def test_privacy_notice_stops_with_what_to_do(world) -> None:
    world.settings.trac_privacy_accepted = False
    report = world.run()
    assert report.problems == [f"Specialty Doctor, Wye: {applying.PRIVACY_NEEDED}"]
    assert not world.site.started and world.job() == "new"


def test_a_crash_is_recorded_without_personal_data(world, layout, monkeypatch) -> None:
    detail = "Alex's " + "secret"

    def crash(*_a, **_k):
        raise RuntimeError(detail)

    monkeypatch.setattr(applying, "read_job_form", crash)
    report = world.run()
    assert report.status is RunStatus.FAILED and "RuntimeError" in report.summary
    with db.open_db(layout.db_path) as conn:
        logged = Path(db.last_run(conn)["log_path"]).read_text("utf-8")
    assert (
        "Alex's secret" not in logged + world.told[0][1] and "read_job_form" not in report.summary
    )


def test_no_profile(world, layout) -> None:
    layout.profile_json.unlink()
    assert world.run().status is RunStatus.FAILED


def test_a_run_that_died_is_marked_failed(world, layout) -> None:
    with db.open_db(layout.db_path) as conn:
        db.start_run(conn, False)
    world.run()
    with db.open_db(layout.db_path) as conn:
        rows = [r[0] for r in conn.execute("SELECT status FROM runs ORDER BY id")]
    assert rows == ["failed", "success"]


# --------------------------------------------------------------------------- lock


def test_only_one_run_at_a_time(world) -> None:
    code = (
        "from tracpilot import lock\n"
        "try:\n    with lock.hold(): print('got it')\n"
        "except lock.AlreadyRunning: print('busy')"
    )

    def other() -> str:
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        return done.stdout.strip() or done.stderr

    with lock.hold(), lock.hold():
        assert other() == "busy"
        assert paths.lock_file().read_text("utf-8").isdigit()
    assert other() == "got it"
