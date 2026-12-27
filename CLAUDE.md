# NHS Trac Job Application Assistant — Build Spec

You are building **TracPilot**: a cross-platform desktop tool that, once a day, finds new NHS jobs on Trac (apps.trac.jobs) matching the applicant's filters, drafts tailored applications from their CV and past applications using Claude, lets the applicant review and approve them, submits the approved ones, and stores everything in one local data folder the applicant chooses, so each application improves the next. A local web app shows a dashboard of everything applied for and its latest status (reconciled from the applicant's Trac account), and a second Claude model reviews drafts and outcomes to produce improvement guidance that the drafting model reads next time: an end-to-end improvement loop.

It must be shareable: anyone should be able to install it with **one command**, run a setup wizard, and have it work daily without supervision on their own computer, using their own Trac account and their own Claude access: either their Claude subscription through Claude Code, or an Anthropic API key (§7.0). Anyone must also be able to remove it completely with **one command** (§11).

Read this whole file before writing code. Build in the phases in §12, and check with the user at the end of each phase.

---

## 1. Principles (non-negotiable)

1. **Human approval before submission by default.** Submitting an application includes a declaration that the content is true. Drafts go to a review queue, and nothing is submitted until the applicant approves it. Auto-submit exists only as an opt-in setting (`auto_submit: true`) with a clear warning in the setup wizard, and even then it only applies to jobs whose draft passed every validation check (§7.4).
2. **Truthfulness.** Generated text may use only facts that appear in the applicant's CV, profile or past applications. Claude must never invent qualifications, dates, employers, registrations (NMC/HCPC/GMC), right-to-work status or referees. Missing information is flagged for the applicant, never filled in with guesses.
3. **Credentials never touch disk in plain text.** The Trac password, the saved Trac login (§1.5), Anthropic API key and SMTP password live in the OS keychain (Python `keyring`). They are never stored in config files, logs, screenshots, commits or error messages. The applicant types them into the setup wizard themselves.
4. **Be a polite client.** Run a few times a day (default 4, §5 step 9), never more than 12. Add a randomised delay of 2 to 6 seconds between page actions, cap applications per run and per day (default 10 each), and stop at the first sign of a block.
5. **Never bypass bot checks.** If a CAPTCHA, MFA prompt, "unusual activity" page or unknown login step appears, stop the run, save a screenshot, notify the applicant and exit cleanly. Don't try to solve or get around it. Offer a `tracpilot login --headed` command so the applicant can complete it themselves; the session cookies are then reused.
   - **Decided 2026-12-21:** Trac puts a Cloudflare security check in front of every page. Runs use a **visible browser** with the persistent profile by default (`trac_browser.visible: true`), so a check the applicant has completed, and the Trac login, carry over to later runs for as long as Trac allows. When a CAPTCHA or MFA prompt appears in a visible run, the run notifies the applicant and **waits** (default 30 minutes, `trac_browser.security_check_wait_minutes`) for them to complete it in that window, then carries on. If they don't, the run ends as `blocked`. "Unusual activity" pages never wait: stop at once. An expired Trac login is renewed automatically with the keychain credentials. TracPilot never disguises the browser (no user-agent spoofing or stealth patches) and never changes a cookie's contents or expiry; how long a check or login lasts is Trac's setting. Every check and login is recorded, so `tracpilot status` shows how long sessions really last.
   - **Found 2026-12-22:** after the email and password, Trac can email the applicant a one time passcode. It appears in place of the sign-in form without a page load, so sign-in waits for Trac's actual answer, not for a page load. (The sign-in page also shows "You must be signed in to view the page" before anything is submitted; that is not an answer.) A visible run waits for the applicant to type the code (same wait as above); TracPilot never reads, asks for or types it.
   - **Decided 2026-12-22:** Trac's login cookie disappears when the browser closes, and every new sign-in needs a passcode, so the applicant would be needed for every run. After a successful sign-in TracPilot therefore keeps that cookie in the OS keychain (never in a file or log), puts it back at the start of the next run and refreshes it at the end. Trac decides how long it is accepted. When Trac refuses it, it is deleted and TracPilot signs in again, waiting for the applicant's passcode. It is also deleted when the Trac account is changed and on uninstall. `tracpilot status` shows how long it has lasted.
   - **Found 2026-12-27:** when the account has been idle, Trac keeps the login but shows "Password required" in place of any page. TracPilot enters the keychain password there once, only on Trac's own address, then opens the page again. A refused password stops the run.
6. **Fail loudly, never silently.** Every run ends with a status (success, partial, failed, blocked) that is written to the log, shown in `tracpilot status`, and included in the notification.
7. **Local first.** All data stays on the applicant's machine, in one data folder they choose (§8.6); no cloud sync. The only outbound calls are to Trac, the Anthropic API and (optionally) the applicant's own SMTP server.
8. **No AI or vendor attribution anywhere in what is submitted or shared.** Application text, form answers, generated documents (including file metadata such as author, creator and producer), file names, the screenshots and archive copies of submitted forms, and the dashboard's exports must never mention Anthropic, Claude, Opus, Sonnet, AI, "generated", "assistant", "co-authored" or similar, and must not contain watermarks, hidden text, invisible Unicode characters or signature lines added by the tool. The applicant is the author once they approve. Enforced by §7.4 and §7.5.
   - **Exception (honesty):** if an application form asks whether AI was used, or asks for a declaration about how the application was written, the tool must **not** answer it. It leaves the field empty, marks the draft `needs_input`, and shows the question to the applicant in the review UI so they answer it themselves. The playbook and drafter must never steer around such questions.
---

## 2. Tech stack

- **Python 3.11+**, managed with **uv** (fast, cross-platform, handles the Python install itself).
- **Playwright (Chromium)** for browser automation. Use a persistent browser context per user profile so sessions survive between runs.
- **Two interchangeable drafting backends** behind one interface (§7.0): the **Claude Code CLI** (`claude -p`, uses the applicant's Claude subscription) and the **Anthropic Python SDK** (uses an API key). Default model `claude-sonnet-5-5`, configurable.
- **Typer** for the CLI, **Rich** for terminal output.
- **FastAPI + Jinja2 + HTMX** for the local web app (review, dashboard, insights), bound to `127.0.0.1` only, on a random free port, protected by a one-time token in the URL.
- **SQLite** (via `sqlite3` or SQLModel) for the job/application index; JSON + Markdown files for the human-readable application archive.
- **Chart.js**, bundled locally (no CDN), for dashboard charts.
- **pydantic** for config and data models; **keyring** for secrets; **platformdirs** only for the small app config file that records where the data folder is, and for the browser profile and logs.
- **pypdf** and **python-docx** to import CVs; **plyer** (or OS-native fallbacks) for desktop notifications.
- **pytest** + **pytest-playwright**, with saved HTML fixtures for offline tests.
- **ruff** for linting and formatting.

---

## 3. Repository layout

```
tracpilot/
├── CLAUDE.md                  # this file
├── README.md                  # end-user guide (install, setup, daily use, uninstall)
├── pyproject.toml
├── install.sh                 # macOS/Linux one-command installer
├── install.ps1                # Windows one-command installer
├── uninstall.sh               # macOS/Linux one-command full removal
├── uninstall.ps1              # Windows one-command full removal
├── src/tracpilot/
│   ├── cli.py                 # Typer app: all commands in §4
│   ├── config.py              # pydantic settings, load/save config.yaml
│   ├── secrets.py             # keyring wrapper (get/set/delete, service name "tracpilot")
│   ├── paths.py               # data folder (§8.6) + platformdirs for config/logs/browser profile
│   ├── db.py                  # SQLite schema + queries
│   ├── profile/
│   │   ├── cv_import.py       # PDF/DOCX/TXT → text; CV-only extraction
│   │   ├── sources.py         # gather profile sources: CV, documents folder, past Trac applications (§8.7)
│   │   ├── builder.py         # build / refresh the profile from sources; pending changes (§8.7)
│   │   └── models.py          # ApplicantProfile, Employment, Education, Registration, Referee
│   ├── trac/
│   │   ├── selectors.py       # ALL CSS/ARIA selectors in one place
│   │   ├── session.py         # login, session reuse, block detection
│   │   ├── search.py          # run saved filters, parse results
│   │   ├── job_page.py        # parse advert, job description, person spec (+ attached PDFs)
│   │   ├── past_applications.py # download submitted applications and their documents (§8.7)
│   │   ├── form_reader.py     # discover the application form's sections and fields
│   │   └── form_filler.py     # fill and submit; screenshot every page
│   ├── drafting/
│   │   ├── backends/
│   │   │   ├── base.py        # DraftingBackend protocol: generate_json(system, user, schema) -> dict
│   │   │   ├── claude_code.py # runs the local `claude -p` CLI as a subprocess
│   │   │   └── anthropic_api.py # Anthropic SDK with an API key from the keychain
│   │   ├── prompts.py         # system + user prompt templates
│   │   ├── retrieval.py       # choose best past applications as examples
│   │   ├── drafter.py         # calls Anthropic API, returns ApplicationDraft
│   │   └── validate.py        # checks in §7.4
│   ├── web/
│   │   ├── server.py          # FastAPI app: review, dashboard, insights (§10)
│   │   ├── analytics.py       # metrics queries for the dashboard
│   │   ├── static/            # bundled Chart.js, CSS
│   │   └── templates/
│   ├── reconcile/
│   │   └── status_sync.py     # read Trac "My applications" and update statuses (§10.3)
│   ├── insights/
│   │   ├── critic.py          # pre-submission review by the reviewer model (§10.4)
│   │   ├── analyst.py         # periodic outcome analysis → playbook (§10.4)
│   │   └── playbook.py        # load/save/version the playbook
│   ├── storage/
│   │   └── archive.py         # write JSON + Markdown + screenshots per application
│   ├── notify.py              # desktop notification + optional email digest
│   ├── scheduler/
│   │   ├── windows.py         # Task Scheduler (schtasks)
│   │   ├── macos.py           # launchd plist
│   │   └── linux.py           # systemd user timer, cron fallback
│   └── run.py                 # the daily pipeline (§6)
└── tests/
    ├── fixtures/              # saved Trac HTML pages (scrubbed of personal data)
    └── ...
```

---

## 4. CLI commands

| Command | What it does |
|---|---|
| `tracpilot setup` | Interactive wizard (§5). Safe to rerun; it edits existing settings. |
| `tracpilot run` | Runs the daily pipeline now. Flags: `--dry-run` (search and draft, never submit), `--headed`, `--limit N`. |
| `tracpilot review` | Opens the local web app (review queue, dashboard, insights) in the default browser. Alias: `tracpilot dashboard`. |
| `tracpilot import-applications` | Downloads submitted applications (and their documents) from the Trac account into the data folder and refreshes the profile from them (§8.7). `--all` re-imports everything; `--no-profile` only downloads. |
| `tracpilot sync-status` | Reconciles application statuses from the Trac account now (§10.3). |
| `tracpilot insights` | Runs the outcome analysis now and updates the playbook (§10.4). |
| `tracpilot submit` | Submits all approved drafts. `--id` submits one. |
| `tracpilot status` | Last run result, queue counts (new/drafted/approved/submitted/failed), next scheduled run. |
| `tracpilot outcome <id> <shortlisted\|interview\|offer\|rejected\|withdrawn>` | Records the outcome; this feeds §7.2. Also editable in the web app. Statuses found on Trac are filled in automatically (§10.3); manual entries win over automatic ones. |
| `tracpilot login --headed` | Opens a visible browser so the applicant can log in or clear MFA/CAPTCHA; saves the session. |
| `tracpilot schedule on\|off\|show` | Installs, removes or shows the OS schedule. |
| `tracpilot doctor` | Checks Python, Playwright browser, keyring access, API key validity, Trac login, schedule, disk paths. Prints fixes. |
| `tracpilot export` | Zips the whole data folder for backup. |
| `tracpilot uninstall` | Full cleanup (§11.2). Flags: `--keep-data` (keep the data folder), `--yes` (no prompts, for scripted removal). |

---

## 5. Setup wizard (`tracpilot setup`)

Steps, each skippable on reruns:

1. **Welcome and consent.** Explain what the tool does and the approval-before-submit default. Explain that the applicant is responsible for everything submitted in their name.
2. **Profile sources.** Ask where the applicant's details should come from (§8.7): **past applications on Trac** (recommended for anyone who has applied through Trac before; needs the Trac account step first), **a CV or a folder of documents** (CV, certificates, notes), or **both**. Neither is required on its own, but at least one source must exist. Extract the text from every source, then send it to Claude to produce a structured `ApplicantProfile` (§8.1). Show the result field by field and let the applicant correct it. Ask explicitly for anything Trac forms usually need that CVs often lack: full employment dates (month/year), reasons for leaving, gaps in employment with explanations, professional registration numbers and expiry, right to work in the UK, driving licence, referees (name, role, organisation, email, phone, relationship, whether they can be contacted before interview), equal-opportunities answers (optional, stored only if given; default "prefer not to say").
3. **Trac account.** Ask for the Trac email address and password (masked input) and store both in the keychain. Then test the login in a headless browser. If MFA or a CAPTCHA appears, tell the applicant to run `tracpilot login --headed`.
4. **Claude access.** Offer the two backends from §7.0:
   - **Claude subscription via Claude Code** (recommended if they have Pro or Max). Check that `claude` is on PATH; if it isn't, offer to install Claude Code with Anthropic's official installer. Then have them run `claude` once and sign in in their browser (the wizard waits and rechecks). Validate with a tiny `claude -p` test call. Explain that scheduled use draws on their plan's monthly allowance for non-interactive use, and that a run will pause the remaining drafts if that allowance runs out.
   - **Anthropic API key.** Explain that keys come from console.anthropic.com and are billed separately from a Claude subscription. Masked input, stored in the keychain, validated with a tiny test call. Show the expected cost per application (an estimate based on token counts from the first draft).
   Optionally set the other one as a fallback.
5. **Job filters.** Collect keywords, excluded keywords, job titles, Agenda for Change bands (min/max), locations with radius, contract type (permanent/fixed term/bank), hours (full/part time), salary floor, specific trusts to include or exclude, and closing-date minimum (default: skip jobs closing within 24 hours). Save several named filter sets. Offer to do a test search and show the first 10 results.
6. **Writing preferences.** Tone, word limit for supporting statements (default: respect the form's limit; otherwise 500 to 800 words), UK English, and anything they always want mentioned or never want mentioned.
7. **Data folder.** Ask where to keep all TracPilot data (default: `~/TracPilot` or `Documents\TracPilot` on Windows). Create the structure in §8.6 and copy the CV into it. If the folder already holds TracPilot data (for example moved from another computer), reuse it.
8. **Notifications.** Desktop notifications on by default. Optional daily email digest via SMTP (host, port, username; password stored in the keychain) or skip.
9. **Schedule.** Pick the daily times (default 07:30, 11:30, 15:30 and 19:30 local, each with a random offset of up to 20 minutes). Install it with the OS scheduler. Offer "run when the computer wakes if a run was missed" where the OS supports it.
10. **Submission mode.** Review first (default) or auto-submit (show the warning from §1.1 and require typing `I UNDERSTAND`).
11. **Summary.** Show the settings, then run `tracpilot doctor`.

---

## 6. The daily pipeline (`run.py`)

1. **Lock.** Acquire a file lock so two runs never overlap.
2. **Preflight.** Check the network and keychain entries. Open the persistent browser context.
3. **Session.** Reuse saved cookies; if they've expired, log in with keychain credentials. Detect block pages (§9) and stop if one appears.
3a. **Refresh the profile.** Check My applications for submitted applications not yet in the data folder (made by TracPilot or by the applicant outside it), download them and their documents, and update the profile from them (§8.7). This is how a new certification or post declared in a recent application reaches later applications.
4. **Search.** For each filter set, run the search on Trac, paginate, and parse every result into a `Job` (§8.2). Upsert into SQLite keyed on Trac's job reference; skip jobs already seen, applied to, or closing too soon. Apply local filters as a second pass (excluded keywords, salary floor, trusts).
5. **Fetch details.** For each new job, open the advert, extract the full description, person specification and any attached job description / person spec PDFs (download them into the job's archive folder and extract text).
6. **Read the form.** Click "Apply" (or the equivalent). Trac first asks short eligibility questions on the advert page ("Start your application": current employee, immigration status, NHS experience, registration status, exam passes, privacy notice); answer them only from profile facts, and stop with `needs_input` if one can't be answered truthfully from the profile (the privacy-notice box is ticked only when the applicant has accepted it in setup). This creates a draft application on Trac with a "Getting started" choice: pick **Use a recent application** (the most recent submitted one, so Trac copies the latest declared details itself; Trac's list also shows, first, applications that were started but never submitted, which must not be used), or **Use online CV** / **Blank form** if there is no submitted application. Then walk the application form **without submitting**, recording every section, field label, field type, required flag, options and character/word limits into a `FormSchema` (§8.3). Save the draft on Trac if the form supports it. Many trusts use different forms, so never hard-code a form layout.
7. **Draft.** Call the drafter (§7) with profile + job + form schema + retrieved past examples. Validate the draft (§7.4).
8. **Queue.** Store the draft as `drafted` (or `needs_input` if validation found missing facts). In auto-submit mode, drafts that pass every check move straight to `approved`.
9. **Submit approved.** For every `approved` draft (including ones approved through the review UI since the last run), fill in the form, screenshot each page before moving on, submit, then capture the confirmation page and the reference number. Mark as `submitted`. On any error, mark as `failed` with the reason and a screenshot, and continue with the next one.
10. **Archive.** Write the application folder (§8.5) into the data folder.
10a. **Reconcile statuses.** Run the status sync (§10.3).
10b. **Insights.** If it's the weekly insights day, or 5+ new outcomes have arrived since the last analysis, run the analyst (§10.4).
11. **Notify.** Send a summary: N new jobs, N drafts waiting for review (with a link to run `tracpilot review`), N submitted, N failed or needing input, plus the run status.
12. **Close.** Save the session, release the lock and write the run log entry.

Hard limits per run and per day: maximum jobs drafted (default 10) and maximum submissions (default 10), all configurable.

**Several runs a day (decided 2026-12-23).** Trac refused a saved login after about a day, so a sign-in needs the applicant's passcode from time to time. Every run tries by itself first: the saved login, then the keychain credentials. If Trac asks for a passcode, the run notifies the applicant and waits 30 minutes in the open window. If nobody enters it, the run closes with status `blocked` and the next scheduled run tries again, until the applicant enters it once; later runs then reuse that login while Trac accepts it. Work that needs no sign-in (searching, reading adverts and documents) is done **before** signing in, so a missed passcode never stops new jobs being found, and a run signs in only if it has something to do on Trac. Approved applications are submitted by whichever run next gets a working login; approval itself still follows §1.1.

---

## 7. Drafting with Claude

### 7.0 Backends
All Claude calls (CV import, drafting, regeneration) go through one `DraftingBackend` interface, chosen in config (`backend: claude_code | anthropic_api`, plus optional `fallback_backend`).

**`claude_code` backend**
- Runs the applicant's own installed Claude Code CLI as a subprocess: `claude -p --output-format json --model <model> --max-turns 1` with the prompt on stdin. Give it no tools (`--allowedTools ""` or the current equivalent; check `claude --help`), and run it from an empty temporary working directory so it can't read or change anything else.
- Pass the JSON schema in the prompt, parse the `result` field, validate with pydantic, and retry once with the validation error if parsing fails.
- Authentication is whatever the applicant's Claude Code login is. **Never read, copy, extract or store Claude Code's OAuth tokens or credential files**, and never call Anthropic's API directly with them; always go through the official `claude` executable.
- Map the CLI's error categories (authentication failed, rate limit, billing/usage limit) to clear messages. On a usage limit, keep the jobs as `new` for the next run and say so in the notification; don't fail the whole run.
- Scheduled runs must find `claude`: store its absolute path in config during setup.

- **Found 2026-12-27:** without `--effort`, Claude Code uses its own default and one draft ran past ten minutes. TracPilot always passes `--effort medium` (the same draft took about a minute) and allows 20 minutes per request.

**`anthropic_api` backend**
- Anthropic Python SDK, key read from the keychain at call time, structured output via tool use / JSON schema, prompt caching on the profile and examples to keep costs down, and a configurable monthly spend cap tracked from token counts.

`tracpilot doctor` tests whichever backend(s) are configured.

### 7.1 Inputs
- The applicant profile (structured JSON) and the source text it was built from (CV, documents, past applications; §8.7).
- The job: title, band, trust, location, the full advert, the job description and the person specification text.
- The form schema: every free-text field with its label and limit.
- 2 or 3 past applications chosen by §7.2.
- The applicant's writing preferences.
- Extra material from `<data>/context/` and saved answers from `<data>/profile/answers.json`.
- The current playbook from `<data>/learning/playbook.md` (§10.4), as guidance below the truthfulness rules.

### 7.2 Retrieval of past examples (the "dataset")
Score each archived application by:
- similarity of job title and person spec (use TF-IDF cosine similarity; no external vector database needed),
- outcome weight: offer > interview > shortlisted > no outcome > rejected,
- recency.

Use the top 2 or 3 as style and content examples. Rejected applications are never used as positive examples.

### 7.3 Output (structured)
Ask Claude for JSON matching `ApplicationDraft` (§8.4): a value for every form field that needs free text, plus a supporting statement that addresses the person specification's essential and desirable criteria one by one, using concrete examples from the profile. Also ask for:
- `criteria_coverage`: each person-spec criterion → met / partly met / not evidenced, with the profile facts used;
- `missing_info`: questions for the applicant where the form needs a fact the profile doesn't have;
- `claims`: every factual claim in the statement, with the source field in the profile it came from.

System prompt must say, in substance: use UK English and NHS terminology; write in the first person as the applicant; use only facts from the provided profile, CV and past applications; never invent anything; when a required fact is missing, leave the field empty and add a question to `missing_info`; respect the word or character limit for each field exactly; don't copy past applications word for word, adapt them to this job.

**Decided 2026-12-27:** the drafter is the applicant's advocate. It makes the strongest honest case: it uses the person specification's own terms (for shortlisters and screening software), connects related experience to each criterion, and leads with the nearest real evidence where there is a gap. Facts are never invented or enlarged (§1.2); a criterion with nothing close is left out of the statement and shown to the applicant as not evidenced. Optional questions (those not on the form) come in one round of at most 3, in the first version only; later versions add none, and a question raised in one application isn't raised in another. They never stop approval. The form's own required questions still do. The limits are enforced in code. The reviewer suggests what the writer can fix now, never "ask the applicant". A revision edits the earlier version, and if unsupported statements remain after it, one more pass corrects only those.

### 7.4 Validation (before a draft can be approved)
- Every required form field has a value or is listed in `missing_info`.
- Each field is within its limit (count words and characters the same way the form does).
- Every item in `claims` maps to a real profile field. Flag any that don't.
- No placeholder text (`[`, `TBC`, `lorem`, `XXX`).
- Dates and registration numbers in the draft exactly match the profile.
- Essential criteria coverage: warn if any essential criterion is "not evidenced".

- **Attribution scan (hard check):** reject any field containing (case-insensitive) Anthropic, Claude, Opus, Sonnet, Haiku, "as an AI", "language model", "AI-generated", "generated by", "co-authored", "assistant", or any zero-width / invisible Unicode characters. Strip invisible characters automatically; for words, send the draft back to the drafter once with instructions to remove them, then flag for the applicant if any remain.
- **AI-declaration questions:** any form field whose label mentions AI, artificial intelligence, ChatGPT, generative tools or "how this application was prepared" is never filled automatically (see §1.8).

Drafts that fail any hard check get the status `needs_input` and can't be auto-submitted.

### 7.5 Clean output
- Prompts tell both models to write as the applicant, in the first person, with no meta-commentary, no sign-offs mentioning tools, and no notes to the reader.
- Generated files (DOCX/PDF of statements, exported CSVs) set author/creator metadata to the applicant's name or leave it empty; never the tool, library or model name.
- Internal records (critiques, playbook, reports, `draft.json` model/token fields) may record which model was used, because they're the applicant's private working files and never submitted. They're excluded from anything exported "for sharing" unless the applicant chooses otherwise.

---

## 8. Data models

### 8.1 ApplicantProfile
Personal details (name, contact, address), right to work, professional registrations (body, number, expiry), employment history (employer, role, band, start/end month-year, duties, achievements, reason for leaving), gaps with explanations, education and training (with dates), skills, mandatory training, languages, driving licence, referees, equal-opportunities answers (optional), and free-form "career highlights" the applicant wants to reuse.

### 8.2 Job
`trac_ref`, title, trust, site, location, band, salary range, contract type, hours, closing date, advert URL, application URL, description text, person spec text, attachment paths, filter set matched, first seen at, status.

### 8.3 FormSchema
List of sections → fields: label, type (text, textarea, select, radio, checkbox, date, file), required, options, limit (type + value), the Playwright locator to use, and whether the field is pre-filled (from the Trac account profile, or copied by Trac from the recent application chosen in "Getting started"); a pre-filled value is kept unless it is empty or contradicts the profile, in which case the draft is flagged for the applicant rather than silently changed. **Declarations are the exception (found 2026-12-23):** Trac copies the "I agree to the above declaration" tick from the previous application. A copied tick is never the applicant's agreement to this one: it counts only once the applicant has approved this application.

Found on the real form (2026-12-23): one page lists the sections; each section's "Open" button loads its questions into the same page without changing the address, with Save, Save & next and Cancel. Dates are separate day/month/year lists. Education, training, employment and referees are repeated rows. The supporting information limit was 1500 words.

### 8.4 ApplicationDraft
Field values keyed by field id, supporting statement, criteria coverage, missing info, claims, model used, token counts, created at, edited by the applicant (bool), approved at.

### 8.5 Archive folder per application
```
<data>/applications/<YYYY-MM-DD>_<trust-slug>_<job-title-slug>_<trac-ref>/
├── job.json
├── advert.md
├── attachments/            # JD and person spec PDFs
├── form_schema.json
├── draft.json
├── application.md          # human-readable final submitted version
├── screenshots/            # one per form page + confirmation
└── outcome.json
```
Applications imported from Trac (§8.7) use the same folder name pattern (date submitted) and contain `trac_copy/` (the submitted form as `application.html` and readable `application.md`, plus `meta.json` with Trac's application ID, reference, status and dates) and `attachments/` (documents attached to that application).

Keep it human-readable so the applicant can open it in any file browser.

### 8.6 Data folder (single source of truth)
Everything the applicant owns lives under one folder chosen at setup; its path is the only thing stored in the app config. Moving or backing up this folder moves or backs up everything.
```
<data>/
├── cv/                     # original CV files (every version, dated); optional
├── profile/
│   ├── profile.json        # ApplicantProfile (§8.1)
│   ├── sources.json        # which sources the profile was built from (§8.7)
│   ├── pending_changes.json # changes found in new sources, waiting for the applicant (§8.7)
│   ├── history/            # every previous profile.json
│   └── answers.json        # answers to missing_info questions, reused automatically
├── context/                # anything else the applicant wants used: certificates text, notes, career highlights (.md/.txt/.pdf)
├── applications/           # one folder per application (§8.5), including ones imported from Trac (§8.7)
├── learning/
│   ├── playbook.md         # current improvement guidance (§10.4)
│   ├── playbook_history/   # every previous version, dated
│   ├── critiques/          # reviewer-model critique per draft (JSON)
│   └── reports/            # analyst reports (Markdown)
├── exports/
└── tracpilot.db            # SQLite index of jobs, applications, statuses, runs, metrics
```
The SQLite database is an index: it must be rebuildable from the files (`tracpilot doctor --rebuild-index`).

### 8.7 Profile sources (decided 2026-12-22)
Many applicants have no up-to-date CV in a folder but have already submitted many applications on Trac, and those applications hold everything later applications need: personal details, right to work, registration, employment and education history with dates, courses, referees, supporting statements and attached documents. So the profile can be built from any of these sources, and the applicant chooses which in setup:
1. **Past applications on Trac** (default when the applicant has submitted ones). TracPilot opens My applications, and for each submitted application (status other than Draft) opens it read-only, saves the submitted form and downloads its attached documents into the data folder (§8.5). It never edits, withdraws or resubmits a past application.
2. **A CV and/or a documents folder** chosen by the applicant (CV, certificates, course records, notes), copied into `<data>/cv/` and `<data>/context/`.

Rules:
- **Newest wins.** Sources are given to Claude newest first. A fact in a more recent submitted application supersedes the same fact in an older one (for example a new post, a renewed registration, a newly completed course). Only the most recent few submitted applications (default 3, `profile_sources.recent_applications`) are used to build the profile, because Trac copies each application from the previous one; older ones are kept for retrieval (§7.2).
- **Truthfulness still applies (§1.2).** Facts come only from the sources; every name, number and date in the profile must be findable in a source, and anything that isn't is flagged for the applicant. Submitted applications count as the applicant's own declarations, but the applicant still reviews the profile in setup.
- **Answers to form questions (decided 2026-12-26).** Personal and legal questions with fixed choices (convictions, fitness to practise and similar) are answered from the newest submitted application of the last 12 months that asked exactly the same question. The review page shows which application each came from. Consent, questions about one employer or job, and AI questions are never reused this way; a corrected answer is saved and wins from then on.
- **What an answer belongs to (found 2026-12-27).** Trac uses the same words for every job or course ("Contract type") and for follow-ups ("If yes, give details"). A saved answer is therefore kept with the job, course or question it is about, and is never reused where that can't be told apart (`questions.names`).
- **Refreshing.** Each run (pipeline step 3a) imports newly submitted applications. Facts that fill an empty field or add a new list item (a new course, a new post) are applied automatically and listed in the run notification. Facts that would change a value already in the profile are saved to `profile/pending_changes.json` and shown to the applicant (`tracpilot status`, the notification and the web app) to accept or reject; the profile is never silently overwritten, and values the applicant corrected by hand are never replaced automatically.
- **Retrieval.** Imported applications become examples for §7.2 with their Trac outcome (Interview → interview, Unsuccessful → rejected, so never a positive example). Their supporting statements are adapted, never copied word for word (§7.3).
- **Drafting on Trac.** When starting a new application, choose "Use a recent application" so Trac copies the latest declared details itself (§6 step 6); TracPilot then only fills empty fields and writes the job-specific text.
- **What Trac offers (found 2026-12-22).** The summary page of a submitted application has a "Download application" link that returns the form as a file; the importer saves that. It must be downloaded in the browser window: Trac refuses (403) requests made outside it. "Submission date" in its history decides which application is newer. An application listed as "Deadline passed" without a submission date was started but never submitted, so it is skipped.
- **Selectors.** The read-only view of a submitted application and its document links must be discovered on the real site like everything else (§9); until then the importer saves the whole page and every linked document it finds, so the first real import provides the fixtures.

---

## 9. Trac automation details

- **Discover the selectors on the real site with the user, never guess.** In Phase 2, run Playwright headed against apps.trac.jobs, and use Playwright's codegen or the accessibility snapshot to find stable selectors. Prefer role and label-based locators (`get_by_role`, `get_by_label`) over CSS classes. Keep every selector in `trac/selectors.py` so a site change means editing one file.
- **Login flow:** email → password → possible extra step. Detect the result by URL and page content: dashboard (success), error message (wrong credentials, so notify and stop, don't retry), CAPTCHA/MFA/"unusual activity" (block: stop, screenshot, notify, tell them to run `tracpilot login --headed`).
- **Jobs on NHS Jobs (jobs.nhs.uk) that redirect to Trac** are fine to follow; only handle the Trac side of the application. Jobs whose application isn't on Trac are recorded as `external` and listed in the digest with their link, but not drafted.
- **Session reuse:** a persistent Playwright context per profile, stored in the app data folder with file permissions limited to the current user. Scheduled runs open it in a visible window by default (see §1.5).
- **Unknown pages (decided 2026-12-27):** where TracPilot can't find the application, its sections or the sign-in form, Claude gets the page's title, headings, notices and the names of harmless links and buttons, and picks one click towards the goal, at most 4 times (`trac/find_way.py`). The limits are in code: it can't choose anything that submits, confirms, saves, starts, deletes, withdraws, signs out or belongs to a form with questions; it can't type; pages asking for a password or passcode and security checks never go to it; and requests that submit, delete or sign out are stopped in the browser while it chooses. The applicant's name, contact details and answers are left out. The usual code checks the page it reaches before doing anything there. Every step is kept in `logs/site-changes/*-find-way`, so the page can be added to `selectors.py`. Off with `trac_browser.claude_finds_way: false`.
- **Job references (found 2026-12-27):** each employer writes them its own way (`229-MED-8443194`, `259-MED8523768NUH-HEE`, `110-MD591-1226`). To check that Trac opened the right application, compare with the reference saved from the advert, never with a pattern.
- **Pacing:** random human-like delays; never run searches in parallel.
- **Screenshots:** mask password fields and any field containing the applicant's National Insurance number before saving.
- **Robustness:** retry transient network errors up to 2 times with backoff; never retry a submit click (check for a confirmation page instead, to avoid double submissions).
- **Change detection:** if an expected selector isn't found, save the page HTML and a screenshot into `logs/site-changes/` and fail that step with a clear message for the developer.

---

## 10. Local web app: review, dashboard and insights

### 10.1 Review queue

- `tracpilot review` starts the local server and opens the browser.
- **Queue page:** cards for each draft with the job title, trust, band, closing date (highlight under 48 hours), status, criteria coverage summary, and any missing info.
- **Detail page:** the advert and person spec on the left; the editable draft on the right with live word/character counts against each limit; the claims list with any unverified claims highlighted; answer boxes for `missing_info` that save back into the profile (so the same question is never asked twice).
- Buttons: **Approve**, **Approve and submit now**, **Regenerate** (with an optional note to Claude), **Skip job**, **Reject draft**.
- Outcome tracking for submitted applications.
- No external CDN assets; everything is served locally.
- The reviewer model's critique (§10.4) is shown beside each draft: scores, issues and suggested fixes, with a button to apply a suggested fix.

**Sending, built 2026-12-23 (Phase 7):** each section is opened and compared with what was approved; only missing answers are filled in, and anything else that differs withdraws the approval and goes back to the review page. "Submit application" opens a window on Trac, "Confirm submission of application", whose button says "Yes, I have checked my answers" (seen 2026-12-27). The form itself always contains "thank you for applying", so that wording is no sign that it was sent. **Decided 2026-12-26:** the applicant may be away, so TracPilot presses the last button on that step itself, once, for approved applications. It does so only when exactly one button clearly sends the application and the step asks nothing new; otherwise it notifies the applicant and waits for a person to finish it. The application counts as sent only when Trac's summary page says so. **Confirmed live 2026-12-27:** Trac answered "You have submitted your application" and "Application status: Submitted".

**Complete sections (found 2026-12-27):** once sections are marked complete, Trac hides their "Open" buttons and shows the answers to read. If every one matches what the applicant approved, TracPilot goes straight to sending; otherwise it presses "Edit section" and fills them in as usual (that button's effect has only been tried on a stand-in).

**Starting an application, built 2026-12-26:** `trac/start_application.py` answers Trac's start questions from the profile and saved answers, then picks "Use a recent application" with the newest *submitted* one (or the online CV). Start questions only the applicant can answer are saved in `start_form.json` and asked on the review page first; nothing is started until they are answered. The privacy tick needs `setup --only privacy`. Only tried against saved pages so far, not on the live site.

**Built 2026-12-23:** the link works once and is exchanged for a strict same-site cookie; every request is checked for the right address, cookie and origin. A draft can be approved only when its form was read from Trac, no question is open, no hard check fails, every unsupported claim was confirmed or removed, and the applicant ticks that it is all true (this includes the form's own declaration). Any later change withdraws the approval. The critique comes with Phase 8.

### 10.2 Dashboard
A home page the applicant actually wants to open:
- **Today:** jobs found, drafted, waiting for review, submitted, failed or blocked, with links.
- **All applications table:** date applied, job title, trust, band, location, closing date, status, last status change, link to the archived application and to the advert. Search, filter (status, band, trust, date range) and CSV export.
- **Funnel:** applied → shortlisted → interview → offer, with conversion rates.
- **Trends:** applications per week; shortlist rate over time; average reviewer score over time.
- **Breakdowns:** shortlist rate by band, by trust, by job family/keyword, and by statement length.
- **Upcoming:** closing dates of drafts awaiting review, and interview dates found by the status sync.
- **Insights panel:** the latest playbook highlights and analyst report summary (§10.4).
- Show sample sizes on every rate and grey out any rate based on fewer than 5 applications, so the applicant isn't misled by small numbers.

### 10.3 Status reconciliation
- Daily (and on `tracpilot sync-status`), log in to Trac, open **My applications**, and parse each application's current status and any dates (interview invitations, outcome dates). Discover the selectors on the real page in Phase 2, like everything else.
- Match rows to local applications by Trac reference, falling back to job title + trust + date applied. Unmatched rows (applications made outside TracPilot) are imported as `external_applied` so the dashboard is complete. If the applicant chose past applications as a profile source (§8.7), their submitted applications are downloaded and used as examples (rejected ones never as positive examples); otherwise they're not used as learning examples unless the applicant marks them as such.
- Map Trac's wording to TracPilot statuses (`submitted`, `under_review`, `shortlisted`, `interview`, `offer`, `rejected`, `withdrawn`, `closed_no_response`) in one mapping table; unknown wording is stored raw and shown for the applicant to map once.
- Keep a status history (timestamp, old → new, source = trac | manual). Status changes to shortlisted, interview or offer trigger a notification.
- Applications Trac deletes after its retention period keep their local record.
- Don't parse email inboxes in this version.

### 10.4 Improvement loop (two models)
Two roles, each configurable to any model on either backend:
- **Drafter** (default `claude-sonnet-5-5`): writes applications (§7).
- **Reviewer** (default `claude-opus-5-5`; must differ from the drafter by default): critiques and analyses, never writes final application text itself.

**A. Pre-submission critique (every draft).** After drafting and validation, the reviewer scores the draft against the person specification (0 to 5 per essential criterion, plus clarity, specificity, NHS values, structure and length), lists concrete issues ("criterion E3 has no example", "generic opening paragraph"), and suggests fixes. If the overall score is below a threshold (default 3.5) the drafter gets one revision pass with the critique. The critique is saved to `learning/critiques/` and shown in the review UI. The reviewer must also check every claim against the profile, as a second line of defence for truthfulness.

**B. Outcome analysis (weekly, or after 5+ new outcomes).** The analyst (reviewer model) receives: applications with outcomes, their critiques, the applicant's edits to drafts (diff between draft and submitted text, which shows what the applicant cares about), and dashboard metrics. It writes a report to `learning/reports/` and proposes an updated **playbook**: a short list (max ~25 items) of specific, evidence-backed guidance, for example "shortlisted statements open with a patient-facing example", "keep statements for Band 5 roles under 700 words", "always mention the applicant's IV certification for ward roles". Each playbook item records the evidence (which applications, how many) and a confidence level.

**C. Feeding it back.** The drafter's prompt includes the current playbook as guidance, below the truthfulness rules. The playbook can only change style, structure, emphasis and which true facts to foreground; it can never introduce facts or override §1.2.

**Built 2026-12-26 (Phase 8):** the overall score is worked out in code from the reviewer's marks. A draft gets its one revision when it scores under the threshold or the reviewer finds an unsupported statement; the better version is kept, and an unsupported statement blocks approval until the applicant confirms or removes it. The reviewer's comments are guidance to the drafter, never facts. The playbook's master copy is `learning/playbook.json`; `playbook.md` is the readable one. The limits on evidence (3 applications, 10 outcomes) are enforced in code, not left to the model.

**Guardrails for the loop:**
- Every playbook version is saved in `playbook_history/`; the web app shows a diff between versions and lets the applicant edit, pin, delete or roll back items. Applicant edits are never overwritten by the analyst; it can only suggest changes to pinned items.
- With fewer than 10 outcomes, the analyst only uses critique patterns and the applicant's edits, and says outcome-based conclusions aren't possible yet. Items need evidence from at least 3 applications to be added.
- Remember that outcomes depend on many things besides the statement (competition, eligibility, timing); the analyst must say so in reports and avoid overclaiming causes.
- Track whether things improve: compare average critique scores and shortlist rates before and after each playbook version, and show this on the dashboard.

---

## 11. Installer and distribution

### 11.1 One-command install
- macOS/Linux: `curl -LsSf https://raw.githubusercontent.com/<owner>/tracpilot/main/install.sh | sh`
- Windows (PowerShell): `irm https://raw.githubusercontent.com/<owner>/tracpilot/main/install.ps1 | iex`

Each installer must:
1. Install **uv** if it's missing (using the official uv installer).
2. Run `uv tool install` for TracPilot from the GitHub repo (pinned to the latest release tag).
3. Run `playwright install chromium` through uv.
4. Print a short success message and start `tracpilot setup`.
5. Be safe to rerun (it upgrades in place) and never require admin/sudo.

Ask the user for the GitHub owner/repo name before writing the final URLs. Also provide `tracpilot self-update` (wraps `uv tool upgrade tracpilot`).

### 11.2 One-command uninstall
- macOS/Linux: `curl -LsSf https://raw.githubusercontent.com/<owner>/tracpilot/main/uninstall.sh | sh`
- Windows (PowerShell): `irm https://raw.githubusercontent.com/<owner>/tracpilot/main/uninstall.ps1 | iex`

The uninstall scripts call `tracpilot uninstall` if it's still installed, then clean up anything left over even if the CLI is broken. Removal must cover everything TracPilot created:
1. **Schedule:** the Task Scheduler task, launchd agent (unload, then delete the plist) or systemd user timer/service (disable, delete, `daemon-reload`) and any crontab line.
2. **Running processes:** stop any running TracPilot run or review server (use the lock file's PID).
3. **Keychain:** delete every entry under the `tracpilot` service (Trac email/password, saved Trac login, API key, SMTP password).
4. **Browser data:** the persistent Playwright profile and saved session cookies.
5. **App data, config, logs and cache:** every platformdirs folder TracPilot uses.
6. **Data folder** (CV, profile, applications, learning material, database): ask first, and offer to export a zip to the Desktop before deleting. `--keep-data` keeps it. `--yes` without `--keep-data` still keeps it unless `--delete-data` is also passed, because it holds the applicant's history.
7. **The tool itself:** `uv tool uninstall tracpilot`, then Playwright's Chromium (`playwright uninstall` or remove its cache folder) only if no other tool uses it.
8. **Leave alone:** uv itself and Claude Code, because other tools may use them. Mention how to remove them if wanted.
9. Finish with a checklist of what was removed and anything that couldn't be (with the path), and exit non-zero if something failed.

Test uninstall right after install on a clean account, then check that nothing is left (no scheduled task, no keychain entries, no app folders).

**Built 2026-12-26 (Phase 10):** the installers download GitHub's zip of the latest release (or of `main` while there is no release), so git isn't needed. A running program can't delete or replace itself on Windows, so the scripts, or a helper window that waits for TracPilot to end, do that part; `self-update` runs the installer again without setup. Uninstall deletes only TracPilot's own files from the data folder, in case the applicant chose a folder with other things in it. Options for `uninstall.ps1` go in `$env:TRACPILOT_UNINSTALL`. Install, reinstall, uninstall and uninstall of a broken copy were tested on Windows in separate folders; the Mac and Linux scripts have only been syntax-checked.

### 11.3 Scheduling per OS
- **Windows:** `schtasks` task running as the current user, "run as soon as possible after a missed start" enabled, only when the user is logged on (keychain access needs the user session).
- **macOS:** a launchd agent in `~/Library/LaunchAgents/` with `StartCalendarInterval`. launchd runs missed jobs when the Mac wakes.
- **Linux:** a systemd user timer with `Persistent=true`; fall back to a crontab entry if systemd isn't available.
- The scheduled command is the absolute path to the `tracpilot` executable with `run`, and its output goes to the log file.

**Built 2026-12-26 (Phase 9):** one OS file lock covers runs and every command that opens the Trac browser. Each run has a log in `logs/runs/`. `tracpilot run --job <vacancy number>` handles a single job. `outcome.json` in each application folder holds its status history, so `doctor --rebuild-index` can rebuild the database.

### 11.4 README
Write the README for a non-technical applicant: what it does, the install command, what the setup wizard asks, how the daily email/notification works, how to review and approve, what to do if it says "blocked", how to pause it, and how to uninstall. Include a short "Your responsibilities" section: they must check every application before approving it, because they are declaring it is true.

---

## 12. Build phases (stop and check with the user after each)

1. **Skeleton.** Repo layout, pyproject, config, paths, keyring wrapper, SQLite schema, CLI stubs, `doctor`. Tests pass, ruff clean.
2. **Trac discovery (with the user, headed browser).** Log in with the user's own account (they type the password into the wizard or keyring prompt, never into the chat), find selectors for login, search, results, advert and the application form. Save scrubbed HTML fixtures. Write `selectors.py`, `session.py` and `search.py` with tests against the fixtures.
3. **Profile import.** Profile sources (§8.7): past Trac applications and/or a CV or documents folder, the structured profile, the correction flow in the wizard, and the refresh with pending changes.
4. **Job details + form reading.** Advert parsing, attachment download, the "Start your application" eligibility questions and "Getting started" choice, `FormSchema` discovery on at least 3 different trusts' forms, and confirming the selectors for viewing a submitted application (§8.7).
5. **Drafting.** Prompts, retrieval, structured output, validation. Show the user 2 sample drafts for real jobs before moving on.
6. **Local web app:** review queue, then the dashboard with status reconciliation.
7. **Submission.** Form filling with screenshots. First test end-to-end on a real job **with the user watching in headed mode**, and only submit if the user says to for that specific job.
8. **Archive, data folder, notifications, and the improvement loop** (critique first, then outcome analysis and playbook).
9. **Scheduler + full pipeline + lock + run log.**
10. **Installers, uninstallers, README, self-update.** Test install → setup → run → uninstall on a clean user account on the user's OS, and confirm nothing is left behind.

---

## 13. Things Claude Code must not do while building

- **No attribution in the repository.** Before the first commit, turn off Claude Code's commit and pull-request attribution in the project's `.claude/settings.json` (check the current setting name in Claude Code's settings documentation). No `Co-Authored-By` trailers, "Generated with Claude Code" lines or similar in commits, PR descriptions, code comments, the README, installer output or the app's UI. If a commit slips through with one, tell the user and fix it before pushing.

- Don't ask for or accept passwords or API keys in the chat. Use the wizard or the keyring prompt.
- Don't submit a real application during development unless the user explicitly says to submit that specific application.
- Don't try to solve or bypass CAPTCHAs or MFA.
- Don't commit fixtures, screenshots, logs, the profile or anything from the data folder. Add them to `.gitignore`, and scrub personal data from any HTML fixture that is committed.
- Don't add telemetry or any network calls beyond Trac, Claude (through the `claude` CLI or the Anthropic API) and the user's SMTP server.
- Don't touch Claude Code's own credential files or tokens; only invoke the `claude` executable.
