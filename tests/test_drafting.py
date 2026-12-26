from __future__ import annotations

import json
from datetime import date

import pytest

from tracpilot import db, paths
from tracpilot.config import Settings, WritingPreferences
from tracpilot.drafting import drafter, edit, past_answers, prompts, questions, retrieval, validate
from tracpilot.drafting.backends.base import Generation
from tracpilot.drafting.models import ApplicationDraft, Claim, MissingInfo
from tracpilot.profile import answers
from tracpilot.profile import models as m
from tracpilot.trac.form_reader import FieldLimit, FieldOption, FormField, FormSchema, FormSection

YES_NO = [FieldOption(value="1", label="Yes"), FieldOption(value="2", label="No")]


def field(id_: str, label: str, type_: str = "text", **extra) -> FormField:
    return FormField(id=id_, label=label, type=type_, locator=f"#{id_}", **extra)


def form() -> FormSchema:
    fields = [
        field("town", "Town", value="Leeds", required=True),
        field(
            "conv", "Do you have any criminal convictions?", "select", options=YES_NO, required=True
        ),
        field(
            "ftp",
            "Are you subject to a fitness to practise investigation?",
            "select",
            options=YES_NO,
            required=True,
        ),
        field("ftp2", "If yes, please give details", "textarea", required=True),
        field(
            "spec",
            "Please state your specialty",
            required=True,
            limit=FieldLimit(kind="characters", value=40),
        ),
        field("ai", "Did you use AI to write this application?", "select", options=YES_NO),
        field("tel", "Telephone"),
        field(
            "supp",
            "Supporting information",
            "textarea",
            required=True,
            limit=FieldLimit(kind="words", value=60),
        ),
        field("agree", "I agree to the above declaration", "checkbox", required=True, value="1"),
    ]
    return FormSchema(sections=[FormSection(title="Form", fields=fields)])


@pytest.fixture
def layout(tmp_path) -> paths.DataLayout:
    out = paths.DataLayout(tmp_path / "data").ensure()
    m.save_profile(
        out.profile_json,
        m.ApplicantProfile(
            personal=m.PersonalDetails(first_name="Alex", email="alex@example.com"),
            employment=[
                m.Employment(
                    employer="Town Hospital",
                    role="Senior House Officer",
                    specialty="Emergency Medicine",
                    start="2022-09",
                    duties=["Assessed and treated acutely unwell adults"],
                )
            ],
        ),
    )
    folder = out.applications / "2026-12-23_wye_specialty-doctor_555"
    folder.mkdir()
    (folder / "advert.md").write_text("# Specialty Doctor\n\nBand 4 PAs, 24 hours", "utf-8")
    criteria = [{"group": "Experience", "essential": True, "text": "Emergency medicine"}]
    (folder / "job.json").write_text(
        json.dumps({"title": "Specialty Doctor", "employer": "Wye", "criteria": criteria}), "utf-8"
    )
    (folder / "form_schema.json").write_text(form().model_dump_json(), "utf-8")
    return out


class Model:
    name = "fake"

    def __init__(self, *outputs: dict) -> None:
        self.outputs, self.asked = list(outputs), []

    def generate_json(self, system, user, schema, *, model=None):
        self.asked.append(user)
        return Generation(self.outputs.pop(0), "fake", model or "m", 100, 10)


def output(statement: str, quote: str = "treated acutely unwell adults", **extra) -> dict:
    return {
        "supporting_statement": statement,
        "answers": [{"field_id": "spec", "value": "Emergency Medicine"}],
        "criteria_coverage": [
            {"criterion": "Emergency medicine", "essential": True, "status": "met", "evidence": "x"}
        ],
        "missing_info": [],
        "claims": [{"text": "Treated adults", "source": "employment[0].duties[0]", "quote": quote}],
    } | extra


def critique(score: int, unsupported: list[dict] | None = None) -> dict:
    names = ("clarity", "specificity", "nhs_values", "structure", "length")
    return {
        "criteria": [{"criterion": "Emergency medicine", "score": score, "comment": "x"}],
        "quality": dict.fromkeys(names, score),
        "issues": [{"problem": "The opening is generic.", "fix": "Start with an example."}],
        "unsupported": unsupported or [],
    }


def draft(layout, model):
    with db.open_db(layout.db_path) as conn:
        result = drafter.draft_application(model, layout, conn, Settings(), "555")
        folder = drafter.save_draft(layout, conn, result)
        status = conn.execute("SELECT status FROM applications").fetchall()
    return result, folder, [s[0] for s in status]


def test_draft_with_questions_only_the_applicant_can_answer(layout) -> None:
    model = Model(output("I have treated acutely unwell adults since 2022."))
    result, folder, status = draft(layout, model)
    values = {v.field_id: (v.value, v.origin) for v in result.values}
    assert values["town"] == ("Leeds", "trac")
    assert values["spec"] == ("Emergency Medicine", "drafted")
    assert values["supp"][0].startswith("I have treated")
    assert "agree" not in values and "tel" not in values
    assert [q.field_id for q in result.missing_info] == ["conv", "ftp", "ftp2", "ai"]
    assert result.problems == [] and result.needs_input
    assert status == ["needs_input"] and len(model.asked) == 1
    prompt = model.asked[0]
    assert "employment[0].duties[0]: Assessed and treated" in prompt
    assert "alex@example.com" not in prompt  # not needed to write a statement
    assert "convictions" not in prompt and "39 to 55 words" in prompt
    assert "Questions for you" in (folder / "draft.md").read_text("utf-8")


def test_saved_answers_complete_the_draft(layout) -> None:
    for question, answer in (
        ("Do you have any criminal convictions?", "No"),
        ("Are you subject to a fitness to practise investigation?", "No"),
    ):
        answers.save(layout.answers_json, question, answer)
    result, _, status = draft(layout, Model(output("I treated unwell adults.")))
    values = {v.field_id: v for v in result.values}
    assert (values["ftp"].value, values["ftp"].shown) == ("2", "No")
    assert values["ftp2"].value == "Not applicable"
    # Even a saved answer isn't used for how the application was written.
    answers.save(layout.answers_json, "Did you use AI to write this application?", "No")
    result, _, status = draft(layout, Model(output("I treated unwell adults.")))
    assert [q.field_id for q in result.missing_info] == ["ai"]
    assert status == ["needs_input"]  # the same application, not a second one


def test_problems_get_one_rewrite_then_stay_flagged(layout) -> None:
    bad = output("I led 350 resuscitations [TBC].", quote="led resuscitations")
    good = output("I treated acutely unwell adults.\u200b")
    model = Model(bad, good)
    result, _, _ = draft(layout, model)
    assert result.problems == [] and "\u200b" not in result.supporting_statement
    assert "350 isn't in the profile or the job" in model.asked[1]
    assert "doesn't say this" in model.asked[1] and "placeholder" in model.asked[1]
    result, _, status = draft(layout, Model(bad, bad))
    assert {p.kind for p in result.problems} == {"number", "placeholder", "claim"}
    assert result.needs_input and status == ["needs_input"]


def test_a_submitted_application_is_never_redrafted(layout) -> None:
    draft(layout, Model(output("I treated adults.")))
    with db.open_db(layout.db_path) as conn:
        db.set_application_status(conn, 1, db.AppStatus.SUBMITTED, db.StatusSource.PIPELINE)
    with pytest.raises(drafter.CannotDraft, match="already submitted"):
        draft(layout, Model(output("I treated adults.")))


def test_text_checks() -> None:
    def kinds(text: str, limit=None) -> list[str]:
        return [p.kind for p in validate.check_text("x", text, limit, "born 2022-09, 24/7")]

    assert kinds("I supervised healthcare assistants and a physician's assistant in 2022.") == []
    assert kinds("As an AI assistant I can help") == ["wording"]
    title = "employment[0].role: Assistant Anesthetist"
    assert validate.attribution_words("I work as Assistant Anaesthetist in ICU", title) == []
    assert validate.attribution_words("I work as Assistant Anaesthetist in ICU") != []
    assert validate.attribution_words("Your assistant wrote this", title) == ["Your assistant"]
    assert kinds("Claude wrote this") == ["wording"]
    assert kinds("a\u200bb") == ["invisible"]
    assert kinds("From 9 to 24/7") == []
    assert kinds("In 2019") == ["number"]
    assert kinds("one two three", FieldLimit(kind="words", value=2)) == ["limit"]
    assert validate.count("a\nb", "characters") == 4
    facts = "duties: Assessed and treated patients"
    ok = Claim(text="t", source="s", quote="treated  Patients")
    empty = Claim(text="t", source="s", quote=" ")
    assert [p.kind for p in validate.check_claims([ok, empty], facts)] == ["claim"]


def test_statement_from_a_submitted_copy() -> None:
    copy = """Supporting information
Reason for leaving
Supporting information
In this section you need to demonstrate how you meet the
criteria.
Please DO NOT include personal details.
I am a doctor.
Application: 123 [Vacancy: 456] Page 13 of 20
I treat patients.
Pre-screening questions
No"""
    assert retrieval.statement_from_copy(copy) == "I am a doctor.\nI treat patients."
    assert retrieval.statement_from_copy("nothing") == ""


def test_examples_leave_out_unsuccessful_applications(layout) -> None:
    text = "Supporting information\n" + "emergency medicine resuscitation care " * 40
    with db.open_db(layout.db_path) as conn:
        for n, status in enumerate(["Interview", "Unsuccessful", "Submitted"], 1):
            folder = layout.applications / f"old{n}"
            (folder / "trac_copy").mkdir(parents=True)
            (folder / "trac_copy" / "application.md").write_text(text, "utf-8")
            conn.execute(
                "INSERT INTO trac_imports (application_id, title, status_raw, archive_dir,"
                " imported_at) VALUES (?, 'Clinical Fellow', ?, ?, 'x')",
                (str(n), status, f"applications/old{n}"),
            )
        found = retrieval.choose_examples(layout, conn, "Specialty Doctor", "Emergency medicine")
    assert [e.outcome for e in found] == ["interview", "submitted"]


def test_similar_text_scores_higher() -> None:
    near, far = retrieval.similarities("emergency doctor", ["emergency care doctor", "accounts"])
    assert near > far == 0


def test_length_rule() -> None:
    writing = WritingPreferences()
    assert prompts.length_rule(None, writing) == "500 to 800 words"
    assert prompts.length_rule(FieldLimit(kind="words", value=1500), writing).startswith("975 to")


def test_ai_questions() -> None:
    assert questions.is_ai_question(field("a", "Have you used ChatGPT?"))
    assert not questions.is_ai_question(field("a", "Did you say you had paid leave?"))


def test_draft_command(layout, monkeypatch) -> None:
    from typer.testing import CliRunner

    from tracpilot.cli import app
    from tracpilot.drafting.backends import base

    paths.write_data_dir(layout.root)
    monkeypatch.setattr(
        base,
        "make_backend",
        lambda *_a, **_k: Model(output("I treated unwell adults."), critique(4)),
    )
    result = CliRunner().invoke(app, ["dev-draft", "555"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert "4 questions for you, 0 points to check" in result.output
    result = CliRunner().invoke(app, ["dev-draft", "999"])
    assert result.exit_code == 1 and "hasn't been read" in result.output


# --------------------------------------------------------------------------- past applications


def past(layout, day: str, text: str) -> None:
    copy = layout.applications / f"{day}_trust_job_1" / "trac_copy"
    copy.mkdir(parents=True)
    (copy / "application.md").write_text(text, "utf-8")


def lookup(layout, *extra: FormField) -> dict[str, tuple[str, str]]:
    schema = form()
    schema.sections[0].fields += extra
    found = past_answers.find(layout, schema, date(2026, 12, 26))
    return {k: (v.answer, v.given.isoformat()) for k, v in found.items()}


CONVICTIONS = "Do you have any criminal\nconvictions?\n"


def test_newest_answer_to_the_same_question_is_reused(layout) -> None:
    past(layout, "2026-05-01", CONVICTIONS + "Yes\n")
    past(layout, "2026-10-01", "Page 3\n" + CONVICTIONS + "No\nNext question?\nYes\n")
    past(layout, "2026-11-01", "Do you have any criminal convictions? or cautions\nYes\n")
    assert lookup(layout) == {"conv": ("No", "2026-10-01")}


def test_past_answers_that_are_not_certain_are_left_to_the_applicant(layout) -> None:
    ftp = "Are you subject to a fitness to practise investigation?\n"
    past(layout, "2026-10-01", CONVICTIONS + "No\n" + CONVICTIONS + "Yes\n" + ftp + "Pending\n")
    past(layout, "2025-10-01", ftp + "No\n")  # over a year old
    past(
        layout,
        "2026-09-01",
        "Did you use AI to write this application?\nNo\n"
        "Are you related to anyone at this trust?\nNo\nDo you consent to health checks?\nYes\n",
    )
    asked = [
        field("rel", "Are you related to anyone at this trust?", "select", options=YES_NO),
        field("con", "Do you consent to health checks?", "select", options=YES_NO),
    ]
    assert lookup(layout, *asked) == {}


def test_a_corrected_past_answer_is_the_one_used_later(layout) -> None:
    past(layout, "2026-10-01", CONVICTIONS + "No\n")
    result, _, _ = draft(layout, Model(output("I treated acutely unwell adults.")))
    value = next(v for v in result.values if v.field_id == "conv")
    assert (value.shown, value.origin, str(value.given)) == (
        "No",
        "past_application",
        "2026-10-01",
    )
    assert "conv" not in [q.field_id for q in result.missing_info]
    with db.open_db(layout.db_path) as conn:
        space = edit.open_draft(layout, conn, "555")
        edit.set_value(space, "conv", "Yes")
        space.save()
        assert answers.load(layout.answers_json)[answers.key(value.label)] == "Yes"


GOOD = "I treated acutely unwell adults."


def optional(*asked: str) -> list[dict]:
    return [{"field_id": None, "question": q} for q in asked]


def test_optional_questions_are_asked_in_one_short_round(layout) -> None:
    for question in ("Do you have any criminal convictions?", "Are you subject to a fitness to "
                     "practise investigation?"):  # fmt: skip
        answers.save(layout.answers_json, question, "No")
    _, folder, _ = draft(
        layout, Model(output(GOOD, missing_info=optional("One?", "Two?", "Three?", "Four?")))
    )
    first = drafter.load_draft(folder)
    assert [m.question for m in first.optional_questions] == ["One?", "Two?", "Three?"]
    # A later version may not add any, whatever the model returns.
    model = Model(output(GOOD, missing_info=optional("Five?")))
    second, _, _ = draft(layout, model)
    assert [m.question for m in second.optional_questions] == ["One?", "Two?", "Three?"]
    assert "<no_more_questions>" in model.asked[0]


def test_optional_questions_dont_hold_up_an_application() -> None:
    made = ApplicationDraft(vacancy_id="1", job_title="x", missing_info=optional("One?"))
    assert not made.needs_input
    made.missing_info.append(MissingInfo(field_id="conv", question="Convictions?"))
    assert made.needs_input


def test_a_question_from_another_application_isnt_asked_again(layout) -> None:
    other = layout.applications / "x_777"
    other.mkdir()
    was = ApplicationDraft(
        vacancy_id="777", job_title="x", missing_info=optional("One?"), dismissed=["Two?"]
    )
    (other / "draft.json").write_text(was.model_dump_json(), "utf-8")
    model = Model(output(GOOD, missing_info=optional("One?", "two", "Three?")))
    result, _, _ = draft(layout, model)
    assert [m.question for m in result.optional_questions] == ["Three?"]
    assert "- One?\n- Two?" in model.asked[0] or "- Two?\n- One?" in model.asked[0]
    assert "<no_more_questions>" not in model.asked[0]
