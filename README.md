# TracPilot

TracPilot finds new NHS jobs on Trac each day, drafts tailored applications from your CV
for you to review and approve, and keeps every application and its status in one folder on
your own computer.

> **Status: in development (Phase 7 of 10).** Setup, sign-in, search, importing past
> applications, building the profile, reading jobs and forms, drafting, reviewing in the
> browser and filling in the form on Trac work. Scheduled runs don't yet. The full end-user guide (install,
> setup, daily use, uninstall) will be written in Phase 10.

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
you approved. You press Trac's final button yourself. `--fill-only` fills in the form without
going to that last step.

`tracpilot sync-status` updates the dashboard from your Trac account.

## Your responsibilities

Every application TracPilot submits is submitted in your name and includes a declaration
that its content is true. Check every draft before approving it.
