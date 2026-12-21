# TracPilot

TracPilot finds new NHS jobs on Trac each day, drafts tailored applications from your CV
for you to review and approve, and keeps every application and its status in one folder on
your own computer.

> **Status: in development (Phase 1 of 10).** Only the skeleton works so far: the data
> folder, settings, the local database, `tracpilot doctor`, `status`, `outcome` and
> `export`. The full end-user guide (install, setup, daily use, uninstall) will be written
> in Phase 10.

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

## Your responsibilities

Every application TracPilot submits is submitted in your name and includes a declaration
that its content is true. Check every draft before approving it.
