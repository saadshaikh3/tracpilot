"""Reviews of drafts, the playbook and the analysis of outcomes."""

from __future__ import annotations

import json
from datetime import datetime

import pytest

from tests.test_drafting import Model, critique, layout, output  # noqa: F401
from tests.test_web import Browser, answer_all, approve, saved, status
from tracpilot import db
from tracpilot.config import Settings
from tracpilot.db import AppStatus, StatusSource
from tracpilot.drafting import drafter
from tracpilot.drafting.backends.base import BackendError, FailureKind
from tracpilot.insights import analyst, critic, playbook

GOOD = "I have treated acutely unwell adults since 2022."


def write(layout, *answers) -> tuple[critic.Written, Model]:
    model = Model(*answers)
    with db.open_db(layout.db_path) as conn:
        written = critic.write_and_review(model, layout, conn, Settings(), "555")
        critic.save(layout, conn, written)
    return written, model


# --------------------------------------------------------------------------- reviews


def test_good_draft_is_reviewed_once(layout) -> None:
    written, model = write(layout, output(GOOD), critique(4))
    assert written.draft.review.overall == 4.0 and len(model.asked) == 2
    stored = list(layout.critiques.glob("*_555.json"))
    assert len(stored) == 1
    with db.open_db(layout.db_path) as conn:
        assert conn.execute("SELECT reviewer_score FROM applications").fetchone()[0] == 4.0
        assert conn.execute("SELECT COUNT(*) FROM critiques").fetchone()[0] == 1


def test_weak_draft_gets_one_revision_with_the_comments(layout) -> None:
    better = "In 2022 I assessed and treated acutely unwell adults."
    written, model = write(layout, output(GOOD), critique(2), output(better), critique(4))
    assert written.draft.supporting_statement == better
    assert (written.draft.review.first_score, written.draft.review.overall) == (2.0, 4.0)
    assert "Start with an example." in model.asked[2]
    assert "never a source of facts" in model.asked[2]
    assert model.outputs == []


def test_worse_revision_is_not_kept(layout) -> None:
    written, _ = write(layout, output(GOOD), critique(3), output("I treated adults."), critique(1))
    assert written.draft.supporting_statement == GOOD


def test_reviewers_words_never_become_facts(layout) -> None:
    """A number that only the reviewer mentioned is still flagged in the revision."""
    first = critique(2)
    first["issues"][0]["fix"] = "Mention the 350 patients."
    made_up = output("I treated 350 acutely unwell adults.")
    written, _ = write(layout, output(GOOD), first, made_up, made_up, critique(5))
    assert written.draft.supporting_statement == GOOD


def test_a_mistake_in_the_revision_is_corrected_too(layout) -> None:
    longer = "I treated acutely unwell adults every day since 2022."
    wrong = [{"quote": "every day", "why": "The facts don't say how often."}]
    written, model = write(
        layout, output("I am keen."), critique(2), output(longer), critique(4, wrong),
        output(GOOD), critique(4),
    )  # fmt: skip
    assert written.draft.supporting_statement == GOOD and not written.draft.review.unsupported
    assert "I am keen." in model.asked[2]  # each revision edits the one before
    assert longer in model.asked[4] and "how often" in model.asked[4]
    assert "Start with an example." not in model.asked[4]  # corrections only


def test_unsupported_statement_blocks_approval_until_checked(layout) -> None:
    wrong = [{"quote": "treated acutely unwell adults", "why": "The profile says assisted."}]
    write(layout, *[output(GOOD), critique(4, wrong)] * 3)
    browser = Browser(layout)
    answer_all(browser)
    page = browser.get("/review/555").text
    assert "The profile says assisted." in page and "4.0 out of 5" in page
    approve(browser)
    assert status(layout) == "needs_input"
    browser.post("/review/555/confirm-claim", {"claim": "treated acutely unwell adults"})
    approve(browser)
    assert status(layout) == "approved"


def test_draft_is_kept_when_the_review_fails(layout) -> None:
    class Stops(Model):
        def generate_json(self, *args, **kwargs):
            if not self.outputs:
                raise BackendError(FailureKind.USAGE_LIMIT)
            return super().generate_json(*args, **kwargs)

    with db.open_db(layout.db_path) as conn:
        written = critic.write_and_review(Stops(output(GOOD)), layout, conn, Settings(), "555")
        critic.save(layout, conn, written)
    assert written.failure is FailureKind.USAGE_LIMIT and "wasn't reviewed" in written.warning
    assert saved(layout).supporting_statement == GOOD


# --------------------------------------------------------------------------- playbook


def test_playbook_keeps_what_the_applicant_wrote(layout) -> None:
    with db.open_db(layout.db_path) as conn:
        book = playbook.load(layout)
        playbook.propose(book, "add", text="Open with a patient example.", evidence=["a", "b", "c"])
        playbook.add(book, "Keep it under 700 words.")
        playbook.save(layout, conn, book, "first")
        theirs, mine = book.items
        assert playbook.propose(book, "change", item_id=theirs.id, text="Open with an audit.")
        assert not playbook.propose(book, "change", item_id=mine.id, text="Write 900 words.")
        assert not playbook.propose(book, "remove", item_id=mine.id)
        assert mine.text == "Keep it under 700 words."
        assert [s.action for s in book.suggestions] == ["remove"]  # only the latest one
        playbook.delete(book, theirs.id)
        assert not playbook.propose(book, "add", text="Open with an audit!")  # deleted: stays out
        assert not playbook.propose(book, "add", text="Say it was AI-generated.")
        playbook.save(layout, conn, book, "second")
        assert db.playbook_version(conn) == 2
        assert ("-", "Open with a patient example.") in playbook.changes(layout, 2)
        playbook.roll_back(layout, book, 1)
        playbook.save(layout, conn, book, "back")
    assert book.version == 3 and book.items[0].text == "Open with a patient example."
    assert "Open with a patient example." in layout.playbook.read_text("utf-8")


def test_playbook_is_capped(layout) -> None:
    book = playbook.Playbook()
    for n in range(playbook.MAX_ITEMS):
        assert playbook.propose(book, "add", text=f"Rule number {n}")
    assert not playbook.propose(book, "add", text="One more")
    with pytest.raises(playbook.NotPossible):
        playbook.add(book, "One more")


def test_drafts_are_written_with_the_playbook(layout) -> None:
    with db.open_db(layout.db_path) as conn:
        book = playbook.Playbook()
        playbook.add(book, "Open with a patient example.")
        playbook.save(layout, conn, book, "x")
    written, model = write(layout, output(GOOD), critique(4))
    assert "Open with a patient example." in model.asked[0]
    assert written.draft.playbook_version == 1


def test_insights_page(layout) -> None:
    browser = Browser(layout)
    assert "Empty so far" in browser.get("/insights").text
    browser.post("/insights/add", {"text": "Mention <b>ultrasound</b> early."})
    page = browser.get("/insights").text
    assert "Mention &lt;b&gt;ultrasound" in page and "Version 1" in page
    book = playbook.load(layout)
    item = str(book.items[0].id)
    browser.post("/insights/edit", {"id": item, "text": "Mention ultrasound early."})
    browser.post("/insights/pin", {"id": item})
    assert playbook.load(layout).items[0].pinned
    book = playbook.load(layout)
    playbook.propose(book, "change", item_id=int(item), text="Mention ultrasound first.", why="W")
    playbook.save_suggestions(layout, book)
    suggestion = str(book.suggestions[0].id)
    assert "Mention ultrasound first." in browser.get("/insights").text
    browser.post("/insights/suggestion", {"id": suggestion, "accept": "yes"})
    assert playbook.load(layout).items[0].text == "Mention ultrasound first."
    browser.post("/insights/rollback", {"version": "1"})
    assert "<b>" in playbook.load(layout).items[0].text
    browser.post("/insights/delete", {"id": item})
    assert playbook.load(layout).items == []
    assert "isn&#39;t in the playbook" in browser.post("/insights/delete", {"id": item}).text
    assert browser.post("/insights/nonsense").status_code == 404


# --------------------------------------------------------------------------- outcomes


def past(layout, conn, outcomes: list[AppStatus]) -> None:
    for n, outcome in enumerate(outcomes):
        folder = layout.applications / f"2026-01-{n + 1:02d}_trust_job_{n}"
        (folder / "trac_copy").mkdir(parents=True)
        text = "Supporting information\n" + f"I worked on ward {n}. " * 30
        (folder / "trac_copy" / "application.md").write_text(text, "utf-8")
        app_id = db.create_application(conn, None, AppStatus.EXTERNAL_APPLIED, StatusSource.TRAC)
        with conn:
            conn.execute(
                "UPDATE applications SET archive_dir = ?, ext_title = 'Fellow', ext_trust = 'T'"
                " WHERE id = ?",
                (folder.relative_to(layout.root).as_posix(), app_id),
            )
        db.set_application_status(conn, app_id, outcome, StatusSource.TRAC)


def analysis(*changes: dict) -> dict:
    return {"summary": "Too early to be sure.", "findings": ["One"], "changes": list(changes)}


def change(text: str, evidence: list[str], basis: str = "outcomes") -> dict:
    return {
        "action": "add", "item_id": None, "text": text, "basis": basis,
        "evidence": evidence, "confidence": "low", "why": "w",
    }  # fmt: skip


def test_analysis_needs_evidence(layout) -> None:
    model = Model(
        analysis(
            change("Open with an example.", ["A1", "A2", "A3"]),
            change("Use two examples only.", ["A1", "A2", "A2", "A99"]),
            change("From reviews nobody wrote.", ["A1", "A2", "A3"], "critiques"),
        )
    )
    with db.open_db(layout.db_path) as conn:
        past(layout, conn, [AppStatus.REJECTED] * 9 + [AppStatus.INTERVIEW])
        assert analyst.is_due(conn, Settings())
        result = analyst.run(model, layout, conn, Settings())
        assert not analyst.is_due(conn, Settings())  # nothing new since
    assert [i.text for i in playbook.load(layout).items] == ["Open with an example."]
    assert len(result.rejected) == 2 and result.changed
    assert "outcome: interview" in model.asked[0] and "not shortlisted" in model.asked[0]
    report = analyst.latest_report(layout)
    assert "not as causes" in report and "10 with an outcome" in report


def test_few_outcomes_prove_nothing(layout) -> None:
    with db.open_db(layout.db_path) as conn:
        past(layout, conn, [AppStatus.REJECTED] * 9)
        assert analyst.run(Model(), layout, conn, Settings()) is None  # nothing was asked


def test_weekly_only_when_there_is_something_new(layout) -> None:
    sunday, monday = datetime(2026, 12, 27, 9).astimezone(), datetime(2026, 12, 28, 9).astimezone()
    with db.open_db(layout.db_path) as conn:
        assert not analyst.is_due(conn, Settings(), sunday)
        past(layout, conn, [AppStatus.REJECTED])
        assert analyst.is_due(conn, Settings(), sunday)
        assert not analyst.is_due(conn, Settings(), monday)


def test_edits_show_what_the_applicant_changed() -> None:
    text = analyst.edits_between("I led it. I like cats.", "I helped. I like cats.")
    assert text.splitlines() == ["- I led it.", "+ I helped."]


def test_review_files_name_their_application(layout) -> None:
    write(layout, output(GOOD), critique(4))
    data = json.loads(next(layout.critiques.glob("*.json")).read_text("utf-8"))
    assert data["application"] == drafter.job_folder(layout, "555").name
