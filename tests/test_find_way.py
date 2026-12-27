"""Claude choosing clicks on pages TracPilot doesn't know, and what it can never do."""

from __future__ import annotations

import json

import pytest

from tests.browser import no_pause, offline_page
from tests.test_drafting import Model
from tracpilot import cli, paths
from tracpilot.config import Settings
from tracpilot.drafting.backends.base import BackendError, FailureKind
from tracpilot.profile.models import ApplicantProfile, PersonalDetails
from tracpilot.trac import find_way, form_filler
from tracpilot.trac.session import Navigator

HOME = "https://apps.trac.jobs/application/42?CandidateTask=DraftApplicationTask"
FORM = """<div class="application-header"><div class="desktop-status">
<span class="status">Application status: Draft</span></div>
<span class="reference">Ref: 229-MED-555</span><span class="reference">Application ID: 42</span>
</div><div class="list-group-item"><span class="field-caption">Details</span>
<input type="button" id="b.Edit_Fieldset_details" value="Open"></div>"""
NOTICE = """<title>News | Trac</title><h1>Changes to your account, Alex Example</h1>
<p class="alert">Write to alex@example.com</p>
<div class="fieldset-answers"><h3>Secret answer</h3></div>
<input type="button" id="go" value="Not now" onclick="document.body.innerHTML = window.form">
<a href="/sign-out">Leave</a> <a href="https://example.org/x">Elsewhere</a>
<a href="/applicationlist">Applications</a>
<input type="button" id="b.SubmitEntireApp" value="Go on">
<form action="/x" method="post"><input name="answer" value="typed by me">
<button type="button">Next</button></form>
<form action="/y" method="post"><button>Continue</button></form>"""


def click(control: int) -> dict:
    return {"action": "click", "control": control, "why": "It closes the notice."}


STOP = {"action": "stop", "control": None, "why": "A person has to decide."}


def site(body: str = NOTICE, requests: list | None = None):
    def handler(request):
        if requests is not None:
            requests.append((request.method, request.url))
        return 200, f"{body}<script>window.form = {json.dumps(FORM)}</script>"

    return handler


def navigator(page, *choices: dict) -> tuple[Navigator, Model]:
    model = Model(*choices)
    profile = ApplicantProfile(personal=PersonalDetails(first_name="Alex", last_name="Example"))
    guide = find_way.Guide(model, private=find_way.private_words(profile))
    return Navigator(page, pause=no_pause, cookie_wait_ms=0, guide=guide), model


def test_a_notice_in_the_way_is_closed(isolated_home) -> None:
    with offline_page(site()) as page:
        nav, model = navigator(page, click(1))
        form_filler._open_application(nav, HOME, "42", "555")
    shown = model.asked[0]
    controls = shown.partition("<controls>")[2].partition("</controls>")[0]
    assert controls.split("\n")[1:-1] == [
        "1. button: Not now",
        "2. link: Applications -> /applicationlist",
    ]  # nothing that submits, signs out, leaves Trac or belongs to a form with questions
    for private in ("Alex", "Example", "alex@", "Secret answer", "typed by me"):
        assert private not in shown
    kept = next(paths.site_changes_dir().glob("*-find-way"))
    assert (kept / "01.html").exists() and "Not now" in (kept / "steps.json").read_text("utf-8")


@pytest.mark.parametrize("choice", [STOP, click(99)])
def test_stopping_is_reported_as_before(choice, isolated_home) -> None:
    with offline_page(site()) as page:
        nav, _ = navigator(page, choice)
        with pytest.raises(form_filler.FormNotShown, match="another page"):
            form_filler._open_application(nav, HOME, "42", "555")


def test_the_guide_is_made_from_the_settings(data_dir, isolated_home) -> None:
    layout = paths.DataLayout(data_dir).ensure()
    settings = Settings()
    guide = cli._guide(settings, layout, print)
    assert guide.model == settings.models.drafter and guide.private == []
    settings.trac_browser.claude_finds_way = False
    assert cli._guide(settings, layout, print) is None


def test_only_a_few_clicks(isolated_home) -> None:
    with offline_page(site()) as page:
        nav, model = navigator(page, *[click(2)] * 9)
        nav.goto(HOME)
        assert not nav.find_way("The form is open.", lambda: False)
    assert len(model.asked) == find_way.MAX_CLICKS


def test_claude_being_unavailable_changes_nothing(isolated_home) -> None:
    class Down:
        name = "down"

        def generate_json(self, *args, **kwargs):
            raise BackendError(FailureKind.USAGE_LIMIT)

    with offline_page(site()) as page:
        nav = Navigator(page, pause=no_pause, cookie_wait_ms=0, guide=find_way.Guide(Down()))
        nav.goto(HOME)
        assert not nav.find_way("The form is open.", lambda: False)


def test_password_pages_are_never_shown_to_claude(isolated_home) -> None:
    with offline_page(site('<h1>Hello</h1><input type="password">' + NOTICE)) as page:
        nav, model = navigator(page, click(1))
        page.goto(HOME)
        assert not nav.find_way("The form is open.", lambda: False)
    assert model.asked == []


@pytest.mark.parametrize(
    "script",
    [
        "fetch('/application/42', {method: 'POST', body: 'SubmitApplication_Submit=Yes'})",
        "fetch('/application/42', {method: 'POST', body: 'b_ApplicationForm_SubmitEntireApp=1'})",
        "location = '/sign-out'",
        "location = '/application/42/withdraw'",
    ],
)
def test_a_harmless_looking_button_still_cant_submit(script, isolated_home) -> None:
    """Whatever a button says, the request behind it is stopped in the browser."""
    requests: list = []
    sent: list = []
    body = f'<h1>Hi</h1><button onclick="{script}">Carry on</button>'
    with offline_page(site(body, requests)) as page:
        page.context.on("requestfinished", lambda r: sent.append(r.url + (r.post_data or "")))
        nav, model = navigator(page, click(1), STOP)
        nav.goto(HOME)
        assert not nav.find_way("The form is open.", lambda: False)
        assert "Carry on" in model.asked[0]
    assert len(requests) == 1 and not [s for s in sent if "ubmit" in s or "out" in s]


@pytest.mark.parametrize(
    ("text", "id_", "href", "ok"),
    [
        ("Close", "", "", True),
        ("Edit section", "b.Edit_Section_All", "", True),
        ("Yes, I have checked my answers", "", "", False),
        ("Submit application", "", "", False),
        ("Delete draft", "", "", False),
        ("OK", "b.ApplicationHeaderDeleteDraftButton", "", False),
        ("Mark section as complete", "", "", False),
        ("Use a recent application", "", "", False),
        ("Manage", "", "/application/42", True),
        ("Manage", "", "/sign-out?x=1", False),
        ("Manage", "", "javascript:go()", False),
        ("Manage", "", "https://apps.trac.jobs.example.org/", False),
    ],
)
def test_what_may_be_chosen(text: str, id_: str, href: str, ok: bool) -> None:
    control = {
        "ready": True, "text": text, "id": id_, "href": href, "name": "", "label": "",
        "target": "", "asks": False, "in_form": False, "type": "button",
        "tag": "a" if href else "button",
    }  # fmt: skip
    assert find_way.allowed(control, HOME) is ok
