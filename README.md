# USAJobs Auto-Applier

This tool helps you apply to USAJobs postings using browser automation with Playwright. It signs in through login.gov, opens your saved search, and moves through the USAJobs steps until it hands control back to you.

## Quick Start

### 1. Install dependencies

```bash
python3 -m pip install playwright
python3 -m playwright install chromium
```

### 2. Add credentials

Copy `.env.example` to `.env`, then enter your login.gov email and password:

```bash
cp .env.example .env
```

Required `.env` keys:

```text
USAJOBS_EMAIL=you@example.com
USAJOBS_PASSWORD=your-password
```

### 3. Run setup

```bash
python3 v2_usajobs_apply.py --setup
```

This creates `usajobs_config.json` and asks for your search URL, resume keyword, and optional document keywords.

### 4. Start applying

```bash
python3 v2_usajobs_apply.py
```

## Command Reference

| Command | Purpose |
|---|---|
| `python3 v2_usajobs_apply.py` | Normal run |
| `python3 v2_usajobs_apply.py --setup` | Rebuild or edit local config interactively |
| `python3 v2_usajobs_apply.py --debug` | Verbose diagnostics for selector and flow issues |
| `python3 v2_usajobs_apply.py --log` | Print application history from `usajobs_log.jsonl` |
| `python3 v2_usajobs_apply.py --clear-session` | Remove saved browser session and force fresh sign-in |
| `python3 v2_usajobs_apply.py --config other.json` | Use an alternate config file |

## How The Job Flow Works (Plain-English)

This section explains exactly what you will see and when you need to act.

1. The script opens a browser and goes to your USAJobs dashboard.
2. If you are not already signed in, it goes through login.gov.
3. You enter your SMS code when prompted in the terminal.
4. After login, your session is saved so later runs can often skip sign-in.
5. The script opens your `saved_search_url` from config and reads the job cards on that page.
6. It prints a numbered list of job titles in the terminal.
7. It asks: `Apply to X job(s)? [y/N]`.
8. If you type `y`, it starts processing jobs on that page one at a time.
9. If you type anything else, it checks the next results page and asks again.
10. For each selected job, it clicks Apply and starts the USAJobs application steps.
11. It tries to select your resume using `resume_keyword`.
12. It tries to select supporting documents using `document_keywords`.
13. It clicks through review, demographics, survey, and certification screens.
14. If the flow opens a non-USAJobs agency portal, control is immediately handed to you.
15. If the flow stays on USAJobs, control is handed to you at the first questionnaire screen.
16. At handoff, the browser stays open and you finish the rest manually.
17. When you are done (or want to skip), go back to the terminal and press Enter (or type `skip`).
18. The script saves the result and moves to the next job.

Important boundary:

- Automation stops at handoff and does not attempt to complete pages after that point.

## What You Need To Do During A Run

- Keep the browser visible.
- Watch the terminal for prompts.
- Enter SMS code when asked.
- Decide page by page whether to apply (`y`) or move on.
- Complete the questionnaire yourself after handoff.
- Return to terminal and press Enter so the script can continue.

## Config Guide

Use `usajobs_config.example.json` as a reference for all supported keys.

Core values:

- `saved_search_url`: Full USAJobs saved-search URL. The script handles page number (`p=`) automatically.
- `resume_keyword`: Unique text that identifies your resume option.
- `document_keywords`: Optional list for cert/supporting document auto-selection.
- `delay_between_apps_seconds`: Pause between applications.
- `skip_already_applied`: Avoid duplicate submissions by checking your prior log entries.

## Runtime Files

These files are created/used during normal operation:

- `.env`: credentials loaded at startup
- `usajobs_config.json`: local runtime config
- `usajobs_session.json`: cached browser auth/session state
- `usajobs_log.jsonl`: application outcomes and notes

## Troubleshooting

### Login did not auto-complete

- Run with `--clear-session`, then run again normally.
- Use `--debug` to see where login is getting stuck.
- Keep browser visible during login and 2FA steps.

### No jobs found

- Run setup again and paste the exact saved search URL from USAJobs.
- Confirm your filters still return active listings in browser.

### Resume/documents not selected

- Tighten `resume_keyword` to a unique phrase.
- Add or adjust `document_keywords` with `--setup`.

### A job should not have been skipped

- Inspect history with `python3 v2_usajobs_apply.py --log`.
- Retry with `--debug` for more detailed reason output.

## Reporting Bugs

If something breaks, please open a GitHub issue and include:

1. What command you ran.
2. What you expected to happen.
3. What actually happened.
4. The last 30-50 lines from your terminal output.
5. Whether you were on USAJobs or an external agency portal when it failed.

Helpful commands before reporting:

```bash
python3 v2_usajobs_apply.py --debug
python3 v2_usajobs_apply.py --log
```

Do not include your password, session file, or full `.env` contents in bug reports.

## Best Practices

- Run a small batch first to confirm your filters and resume matching.
- Keep delays conservative to reduce anti-bot friction.
- Re-run `--setup` when resume names or supporting documents change.
