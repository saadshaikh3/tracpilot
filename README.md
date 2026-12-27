# TracPilot

TracPilot finds new NHS jobs on Trac, writes an application for each one from your own past
applications or CV, and shows it to you. When you approve it, TracPilot fills in the form on
Trac and sends it. Everything it knows about you stays in one folder on your computer.

> **Early version.** It has sent its first real application on Trac, from Windows. Employers' forms
> differ, so check on Trac that each of your first applications shows as submitted. The Mac and
> Linux versions haven't been tried on real computers yet.

## What you need

- A Windows, Mac or Linux computer, and your own Trac account.
- A paid Claude subscription, such as Pro or Max ([see the plans](https://claude.com/pricing)).
  The free plan doesn't work. Instead of a subscription you can use an API key from
  console.anthropic.com, which is billed separately.
- At least one application you have already sent through Trac, or a CV.

## Step 1: install Claude Code and sign in

TracPilot uses Claude through Claude Code, a free program from Anthropic. The Claude website or
chat app alone isn't enough. Skip this step if you use an API key.

1. **Windows:** press Start, type "PowerShell" and open it. Paste this and press Enter:

   ```powershell
   irm https://claude.ai/install.ps1 | iex
   ```

   **Mac or Linux:** open Terminal, paste this and press Enter:

   ```sh
   curl -fsSL https://claude.ai/install.sh | bash
   ```

2. Close that window and open a new one. Type `claude` and press Enter.
3. Your browser opens. Sign in with the account that has your Claude subscription.
4. When Claude Code says you are signed in, close the window.

If Windows doesn't recognise `claude`, do step 2 first, then open a new window and try again.
For anything else, see [Anthropic's instructions](https://code.claude.com/docs/en/setup).

## Step 2: install TracPilot

**Windows:** open PowerShell again, paste this and press Enter:

```powershell
irm https://raw.githubusercontent.com/saadshaikh3/tracpilot/main/install.ps1 | iex
```

**Mac or Linux:** open Terminal, paste this and press Enter:

```sh
curl -LsSf https://raw.githubusercontent.com/saadshaikh3/tracpilot/main/install.sh | sh
```

You don't need an administrator password. Setup starts when the installation has finished.

## Step 3: answer the setup questions

Setup takes about 20 minutes. You can stop at any point and run `tracpilot setup` again; press
Enter to keep what you entered before. It asks for:

1. **A folder for your data.** The suggested one is fine.
2. **Claude.** Your subscription or an API key.
3. **Your Trac email and password.** They are kept in your computer's own password store.
4. **Privacy notices.** Whether TracPilot may accept each employer's notice for you. It can't
   start applications without this.
5. **Your profile.** TracPilot reads your past applications or CV and shows you what it found.
   Check it carefully: only what is in it is used in applications.
6. **Job searches.** The jobs you want: keywords, grades, places.
7. **Writing, notifications and the times it should run.**
8. **Sending.** By default nothing is sent until you approve it.

To change one part later, run for example `tracpilot setup --only filters`. The parts are
`data`, `claude`, `trac`, `privacy`, `profile`, `filters`, `writing`, `notifications`,
`schedule` and `submission`.

## Every day

TracPilot runs at the times you chose, while you are signed in to your computer. You'll see a
browser window open and work by itself. Afterwards a notification says what it found and what
is waiting for you.

To read your drafts, run:

```sh
tracpilot review
```

A page opens in your browser. Only you can see it. For each draft:

1. **Answer the questions.** TracPilot asks what it can't find in your profile or your past
   applications. It remembers your answers. Questions about whether AI helped to write the
   application are always asked again, and only you can answer them.
2. **Read all of it.** Edit anything, or ask for a new version and say what should change.
3. **Approve it.** The next run sends it, or press "Send this application" to send it now. You
   don't need to be there. If you change it later, it needs a new approval.

The same page has a dashboard of all your applications and their results. Under **Insights** is
a short list of what TracPilot has learned from them, which you can change.

To start a run yourself, use `tracpilot run`. Add `--dry-run` to be sure nothing is sent.

## If something needs you

**Trac asks for a code.** Trac sometimes emails you a passcode, often about once a day. Type it
in the window TracPilot opened. It waits 30 minutes. If you miss it, the run ends as "blocked"
and the next one tries again. New jobs are still found, but nothing can be sent until a code
has been entered.

**It says "blocked".** Run `tracpilot login --headed`, and sign in or complete the check in the
window. TracPilot never tries to get around these checks.

**Trac's last step isn't one TracPilot knows.** It asks you to finish it in the window, and
your application stays filled in and approved.

**Anything else.** `tracpilot doctor` checks everything and says how to fix what's wrong.
`tracpilot status` shows the last run and the next one.

## Pause, update, back up, remove

- Pause the daily runs: `tracpilot schedule off`. Start them again: `tracpilot schedule on`.
- Update: `tracpilot self-update`
- Back up all your data to one file: `tracpilot export`
- Remove TracPilot, on Windows:

```powershell
irm https://raw.githubusercontent.com/saadshaikh3/tracpilot/main/uninstall.ps1 | iex
```

On Mac or Linux:

```sh
curl -LsSf https://raw.githubusercontent.com/saadshaikh3/tracpilot/main/uninstall.sh | sh
```

It asks before deleting your applications and profile, and offers to save a copy first.

## Your information

Your data stays on your computer. TracPilot connects only to:

- Trac and its job board.
- Claude, which receives your profile, past applications and the job adverts to write drafts.
  If Trac shows a page TracPilot doesn't know, Claude also gets its headings and button names,
  to choose where to click. It never gets your password or answers that way, and can't submit,
  delete or sign out. To turn this off, set `claude_finds_way: false` under `trac_browser` in
  `config.yaml`.
- Your own mail server, if you turn on email summaries.
- GitHub, when you install or update.

## Your responsibilities

Every application is sent in your name and declares that its content is true. TracPilot can
make mistakes. Check every draft before you approve it, including answers it reused from an
earlier application, because they may have changed since.

You can choose to have applications sent without reading them first. You are then still
responsible for everything in them.

## For developers

```sh
uv sync
uv run tracpilot --help
uv run pytest
uv run ruff check .
```

Set `TRACPILOT_HOME` to a folder to try TracPilot without touching your real setup.
[CLAUDE.md](CLAUDE.md) holds the specification.

## Licence

[MIT](LICENSE). It comes with no warranty.
