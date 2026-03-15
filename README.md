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
python3 usajobs_apply.py --setup
```

This creates `usajobs_config.json` and asks for your search URL, resume keyword, and optional document keywords.

### 4. Start applying

```bash
python3 usajobs_apply.py
```

## Command Reference

| Command | Purpose |
|---|---|
| `python3 usajobs_apply.py` | Normal run |
| `python3 usajobs_apply.py --setup` | Rebuild or edit local config interactively |
| `python3 usajobs_apply.py --debug` | Verbose diagnostics for selector and flow issues |
| `python3 usajobs_apply.py --log` | Print application history from `usajobs_log.jsonl` |
| `python3 usajobs_apply.py --clear-session` | Remove saved browser session and force fresh sign-in |
| `python3 usajobs_apply.py --config other.json` | Use an alternate config file |
| `python3 usajobs_apply.py --browsers 3` | Override concurrent browser count for this run |

## How The Job Flow Works (Plain-English)

This section explains exactly what you will see and when you need to act.

1. The script opens a browser and goes to your USAJobs dashboard.
2. If you are not already signed in, it goes through login.gov.
3. You enter your SMS code when prompted in the terminal.
4. After login, your session is saved so later runs can often skip sign-in.
5. The script opens your `saved_search_url` from config and reads the job cards on that page.
6. It prints a numbered list of job titles in the terminal.
7. It asks: `Apply to X job(s)? [y/N]`.
8. If all jobs on a page are already in your log (`applied`/`skipped`), that page is auto-skipped and the script moves to the next page.
9. If you type `y`, it starts processing jobs on that page.
10. If you type anything else, it checks the next results page and asks again.
11. For each selected job, it clicks Apply and starts the USAJobs application steps.
12. It tries to select your resume using `resume_keyword`.
13. It tries to select supporting documents using `document_keywords`.
14. Document selection uses case-insensitive keyword matching first; if no keyword matches are found, it falls back to selecting all available documents.
15. It clicks through review, demographics, survey, and certification screens.
16. If the flow opens a non-USAJobs agency portal, control is immediately handed to you.
17. If the flow stays on USAJobs, control is handed to you at the first questionnaire screen.
18. At handoff, the browser stays open and you finish the rest manually.
19. In single-browser mode, when you are done (or want to skip), go back to the terminal and press Enter (or type `skip`).
20. In multi-browser mode, each handoff is queued as `needs_manual` and a detached window is kept open.
21. Before showing the shared Enter checkpoint, the script waits for all in-flight workers to finish their current job.
22. It then prints all detached windows in one checkpoint, you finish them, press Enter once, and all queued items in that checkpoint are logged as applied.
23. At the end of the run, a summary is printed (jobs seen, queued, applied, remaining-to-apply, skipped breakdown, errors).
24. The script moves on to the next available jobs/page.

Important boundary:

- Automation stops at handoff and does not attempt to complete pages after that point.

## What You Need To Do During A Run

- Keep the browser visible.
- Watch the terminal for prompts.
- Enter SMS code when asked.
- Decide page by page whether to apply (`y`) or move on.
- Complete the questionnaire yourself after handoff.
- In multi-browser mode, complete all detached manual windows listed at the shared checkpoint, then press Enter once.

## Config Guide

Use `usajobs_config.example.json` as a reference for all supported keys.

Core values:

- `saved_search_url`: Full USAJobs saved-search URL. The script handles page number (`p=`) automatically.
- `resume_keyword`: Unique text that identifies your resume option.
- `document_keywords`: Optional list for cert/supporting document auto-selection. Matching is case-insensitive substring against document names.
- `delay_between_apps_seconds`: Pause between applications.
- `max_concurrent_browsers`: Number of browser windows to run at once. Set to `1` for current single-browser behavior.
- `max_detached_manual_windows`: In multi-browser mode, how many manual handoff windows stay open while automation continues (auto-raised to at least active browser count).
- `skip_already_applied`: Avoid duplicate submissions by checking your prior log entries.

Parallel mode note:

- If `max_concurrent_browsers` is greater than `1`, the script uses the search window as Worker 1 and opens only the additional windows needed to reach your selected total.
- Example: if set to `2`, you get exactly 2 windows total during apply (search window + 1 additional worker window).
- Jobs that reach manual handoff are marked as `needs_manual` and workers continue to next jobs without waiting for Enter.
- Detached manual windows are kept open up to `max_detached_manual_windows` (or active browser count, whichever is higher) so each worker handoff can stay open.
- When a manual checkpoint is triggered, workers stop picking up new jobs and the script waits for all in-flight workers to finish their current job first.
- After in-flight workers drain, the script shows one shared checkpoint prompt with all detached windows. Press Enter once after finishing all open manual windows, then workers resume and those detached windows are closed.
- On normal runs, the script prompts for browser count before it starts applying jobs; press Enter to keep the configured default.

## Runtime Files

These files are created/used during normal operation:

- `.env`: credentials loaded at startup
- `usajobs_config.json`: local runtime config
- `usajobs_session.json`: cached browser auth/session state
- `usajobs_log.jsonl`: canonical application outcomes and notes (latest entry per job URL)

## Run Summary Metrics

At the end of each run, the script prints:

- reason the run ended
- pages visited and auto-skipped page count
- total jobs seen by filters
- jobs already seen in log
- jobs queued and attempted this run
- jobs applied this run
- remaining to apply (filtered-not-applied)
- skipped / needs_manual / error totals
- skip and error breakdowns by reason when present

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

- Inspect history with `python3 usajobs_apply.py --log`.
- Retry with `--debug` for more detailed reason output.

### A job with no Apply button keeps hanging

- Jobs with no valid online apply target are automatically marked `no_apply_button` and skipped.
- In parallel mode, Worker 1 (search window) now recovers its page if it was closed and continues to the next queued job.
- Run with `--debug` to see no-apply detection details (`No apply selectors found` / `No online apply button`).

### I pressed Ctrl+C but still want a summary

- Ctrl+C now stops the run and still prints the final run summary before exit.
- The summary includes the end reason (`Interrupted by user`) plus the latest counters and breakdowns.

## Reporting Bugs

If something breaks, please open a GitHub issue and include:

1. What command you ran.
2. What you expected to happen.
3. What actually happened.
4. The last 30-50 lines from your terminal output.
5. Whether you were on USAJobs or an external agency portal when it failed.

Helpful commands before reporting:

```bash
python3 usajobs_apply.py --debug
python3 usajobs_apply.py --log
```

Do not include your password, session file, or full `.env` contents in bug reports.

## Best Practices

- Run a small batch first to confirm your filters and resume matching.
- Keep delays conservative to reduce anti-bot friction.
- Re-run `--setup` when resume names or supporting documents change.
