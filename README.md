# TracPilot

TracPilot finds new NHS jobs on Trac each day, drafts tailored applications from your CV
for you to review and approve, and keeps every application and its status in one folder on
your own computer.

> **Status: in development (Phase 9 of 10).** The daily run, reviewing in the browser, sending
> and the schedule are built. Starting and sending an application haven't been tried on the
> real Trac site yet. The installers and the full end-user guide come in Phase 10.

## Developer quick start (Windows PowerShell)

```powershell
uv sync
uv run tracpilot --help
uv run tracpilot setup
uv run tracpilot doctor
uv run pytest
uv run ruff check .
uv run ruff format --check .
```

## The daily run

`tracpilot run` looks for new jobs, reads their adverts, opens their forms on Trac, writes and
reviews drafts, and sends the ones you approved. It ends with a notification that says what
happened.

- `tracpilot run --dry-run` never sends anything. `--job <vacancy number>` does one job.
- `tracpilot schedule on` runs it every day at the times in your settings; `schedule off` stops it.
- If Trac asks for a passcode, enter it in the window TracPilot opened. If nobody does, the run
  ends as "blocked" and the next one tries again.
- The first time Trac needs it, run `tracpilot setup --only privacy` to accept the employers'
  privacy notices.

## Insights

Each draft is reviewed by a second model, and its comments are shown beside the draft. Once
applications have outcomes, `tracpilot insights` (also part of the daily run) looks for patterns
and keeps a short playbook that shapes later drafts. You can edit, pin, delete or roll back
anything in it on the Insights page.

## Reviewing drafts

`tracpilot review` opens a page in your browser with the drafts waiting for you, a dashboard
and a list of all your applications. Only the browser it opens can see it, and it closes when
you press Ctrl+C.

- Answer the questions TracPilot couldn't answer from your profile. Most answers are saved and
  reused; questions about how the application was written are asked every time.
- Edit anything, or ask for a new version and say what should change.
- Approve only when you have read all of it. A later change needs a new approval.

## Sending an application

"Send this application" on an approved draft (or `tracpilot submit --id <vacancy number>`)
opens Trac in a window, fills in the form and saves it. It stops if anything on Trac isn't what
you approved. It then sends the application by itself, so you don't need to be there. If Trac's last step
isn't one TracPilot knows, it asks you to finish it in the window. `--fill-only` fills in the form without
going to that last step.

`tracpilot sync-status` updates the dashboard from your Trac account.

## Your responsibilities

Every application TracPilot submits is submitted in your name and includes a declaration
that its content is true. Check every draft before approving it.
