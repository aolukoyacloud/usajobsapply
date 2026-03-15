#!/usr/bin/env python3
"""
USAJobs Auto-Applier
Pure Playwright browser automation — no API required.

Credentials are prompted once at runtime (never saved to disk).
Login flow: usajobs.gov → login.gov → auto-fill email+password → pause for SMS code.

Application flow (from real session capture):
  1. Load saved search  → /search/results/?ssid=XXXXX
  2. Click Apply        → /applicant/application/{id}/resumes/
  3. Select resume      → /applicant/application/{id}/documents/
  4. Select docs        → /applicant/application/{id}/review/
  5. Review package     → /applicant/application/{id}/demographicdetails/
  6. Demographics       → /applicant/application/{id}/survey/
  7. Survey (source)    → /applicant/application/{id}/continue/
  8. Certify & continue → apply.usastaffing.gov (agency system — user handles)
"""

import asyncio
import getpass
import json
import sys
import re
import contextvars
import contextlib
from dataclasses import dataclass
from pathlib import Path
from datetime import datetime, timezone
import argparse

from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeout

#  Config 

CONFIG_PATH = Path("usajobs_config.json")

DEFAULT_CONFIG = {
    "saved_search_url": "",         # https://www.usajobs.gov/search/results/?ssid=XXXXXXX
    "resume_keyword": "resume",     # keyword in your resume filename on USAJobs
    "document_keywords": [],        # e.g. ["CISSP", "AWS", "Security+", "Cloud"]
    "how_heard": "usajobs",         # matched against survey radio options
    "delay_between_apps_seconds": 3,
    "max_concurrent_browsers": 1,
    "max_detached_manual_windows": 2,
    "log_file": "usajobs_log.jsonl",
    "skip_already_applied": True,
    "session_file": "usajobs_session.json",  # saved browser session — skip login on reuse
}

#  Runtime credentials (prompted once, never written to disk) 

def get_credentials() -> dict:
    """
    Load login.gov credentials from .env file in the same directory as the script.
    Falls back to prompting if .env not found or vars not set.

    .env format:
        USAJOBS_EMAIL=you@example.com
        USAJOBS_PASSWORD=yourpassword
    """
    env_path = Path(__file__).parent / ".env"

    if env_path.exists():
        env_vars = {}
        for line in env_path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            env_vars[key.strip()] = val.strip()

        email    = env_vars.get("USAJOBS_EMAIL", "")
        password = env_vars.get("USAJOBS_PASSWORD", "")

        if email and password:
            print(f"  [CREDS] Credentials loaded from .env ({email})")
            return {"email": email, "password": password}
        else:
            print(f"  [WARN]  .env found but USAJOBS_EMAIL / USAJOBS_PASSWORD not set")
    else:
        print(f"  [INFO]  No .env file found at {env_path}")
        print(f"     Create one with:")
        print(f"       USAJOBS_EMAIL=you@example.com")
        print(f"       USAJOBS_PASSWORD=yourpassword")
        print()

    # Fallback: prompt
    email    = input("  login.gov email: ").strip()
    password = getpass.getpass("  login.gov password: ")
    print()
    return {"email": email, "password": password}

#  Config helpers 

def load_config() -> dict:
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH) as f:
            cfg = json.load(f)
        for k, v in DEFAULT_CONFIG.items():
            cfg.setdefault(k, v)
        return cfg
    return DEFAULT_CONFIG.copy()


def save_config(cfg: dict):
    with open(CONFIG_PATH, "w") as f:
        json.dump(cfg, f, indent=2)
    print(f"[OK]  Config saved to {CONFIG_PATH}")


def prompt_config():
    print("\n")
    print("  USAJobs Auto-Applier — Setup")
    print("\n")
    cfg = load_config()

    print("Paste your USAJobs saved search URL.")
    print("(Dashboard → Saved Searches → click the search → copy URL from browser)")
    cfg["saved_search_url"] = (
        input(f"Search URL [{cfg['saved_search_url'] or 'required'}]: ").strip()
        or cfg["saved_search_url"]
    )

    print("\nKeyword that appears in your resume filename on USAJobs (e.g. 'Olukoya' or 'resume').")
    cfg["resume_keyword"] = (
        input(f"Resume keyword [{cfg['resume_keyword']}]: ").strip()
        or cfg["resume_keyword"]
    )

    print("\nKeywords for extra documents to auto-check (comma-separated). Leave blank to skip.")
    print(f"  Current: {', '.join(cfg['document_keywords']) or 'none'}")
    print(f"  Example: CISSP, AWS, Security+, Cloud, CCSK")
    doc_raw = input("  Doc keywords: ").strip()
    if doc_raw:
        cfg["document_keywords"] = [d.strip() for d in doc_raw.split(",") if d.strip()]

    print("\nWhat to select on the 'how did you hear' survey step.")
    cfg["how_heard"] = (
        input(f"How heard keyword [{cfg['how_heard']}]: ").strip()
        or cfg["how_heard"]
    )

    d = input(f"Delay between applications in seconds [{cfg['delay_between_apps_seconds']}]: ").strip()
    if d.isdigit():
        cfg["delay_between_apps_seconds"] = int(d)

    b = input(f"Number of browsers to run at once [{cfg['max_concurrent_browsers']}]: ").strip()
    if b.isdigit() and int(b) > 0:
        cfg["max_concurrent_browsers"] = int(b)

    m = input(f"Max detached manual windows [{cfg['max_detached_manual_windows']}]: ").strip()
    if m.isdigit() and int(m) >= 0:
        cfg["max_detached_manual_windows"] = int(m)

    save_config(cfg)
    return cfg


def log_result(cfg: dict, title: str, url: str, status: str, notes: str = ""):
    entries = load_log(cfg)
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "title": title,
        "url": url,
        "status": status,
        "notes": notes,
    }

    # Canonical log model: keep only the latest entry per URL.
    by_url = {e.get("url", ""): e for e in entries if e.get("url")}
    by_url[url] = entry
    merged = sorted(by_url.values(), key=lambda e: e.get("timestamp", ""))

    with open(cfg["log_file"], "w") as f:
        for item in merged:
            f.write(json.dumps(item) + "\n")


def load_log(cfg: dict) -> list:
    log_path = Path(cfg["log_file"])
    if not log_path.exists():
        return []
    raw_entries = []
    for line in log_path.read_text().splitlines():
        if not line.strip():
            continue
        with contextlib.suppress(json.JSONDecodeError):
            raw_entries.append(json.loads(line))

    # Dedup for read-accuracy too: latest entry wins per URL.
    by_url = {}
    for entry in raw_entries:
        url = entry.get("url")
        if not url:
            continue
        current = by_url.get(url)
        if current is None or entry.get("timestamp", "") >= current.get("timestamp", ""):
            by_url[url] = entry

    return sorted(by_url.values(), key=lambda e: e.get("timestamp", ""))

#  Playwright helpers 

async def wait_for_url_fragment(page, fragment: str, timeout: int = 15000) -> bool:
    try:
        await page.wait_for_url(f"**{fragment}**", timeout=timeout)
        return True
    except PlaywrightTimeout:
        return False


async def click_first_visible(page, selectors: list, timeout: int = 4000) -> bool:
    """
    Try each selector and click the first match using JS dispatch_event
    so scroll position is irrelevant. Prefers visible elements first,
    then falls back to any element present in the DOM.
    """
    # Pass 1: visible elements only (preferred)
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if await loc.is_visible(timeout=timeout):
                try:
                    await loc.dispatch_event("click")
                except Exception:
                    await loc.click(force=True)
                return True
        except Exception:
            continue
    # Pass 2: any element in DOM (handles off-screen/scrolled-out elements)
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if await loc.count() > 0:
                try:
                    await loc.dispatch_event("click")
                except Exception:
                    await loc.click(force=True)
                return True
        except Exception:
            continue
    return False


@dataclass
class PromptRequest:
    worker_label: str
    prompt: str
    allow_skip: bool
    future: asyncio.Future


class PromptCoordinator:
    def __init__(self):
        self.queue: asyncio.Queue = asyncio.Queue()
        self._task = None
        self._pending = set()

    async def start(self):
        if self._task is None:
            self._task = asyncio.create_task(self._run_loop())

    async def stop(self):
        self._cancel_all_pending()
        if self._task is not None:
            await self.queue.put(None)
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None

    async def request(self, worker_label: str, prompt: str, allow_skip: bool = True) -> str:
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._pending.add(fut)
        await self.queue.put(PromptRequest(worker_label=worker_label, prompt=prompt, allow_skip=allow_skip, future=fut))
        try:
            return await fut
        finally:
            self._pending.discard(fut)

    def _cancel_all_pending(self):
        for fut in list(self._pending):
            if not fut.done():
                fut.cancel()

    async def _run_loop(self):
        try:
            while True:
                req = await self.queue.get()
                if req is None:
                    return
                if req.future.cancelled() or req.future.done():
                    continue

                suffix = " (press Enter to continue, or type 'skip'): " if req.allow_skip else " (press Enter): "
                message = f"\n  [{req.worker_label}] [PAUSE]  {req.prompt}{suffix}"
                try:
                    answer = await asyncio.to_thread(input, message)
                except KeyboardInterrupt:
                    self._cancel_all_pending()
                    if not req.future.done():
                        req.future.cancel()
                    raise
                except Exception as e:
                    if not req.future.done():
                        req.future.set_exception(e)
                    continue

                if not req.future.done():
                    req.future.set_result((answer or "").strip().lower())
        finally:
            self._cancel_all_pending()


async def pause_for_user(prompt: str, allow_skip: bool = True) -> str:
    """
    Print prompt in terminal and wait for user input.
    Returns 'skip' or '' (continue).
    The browser stays open and interactive while we wait.
    """
    label = WORKER_LABEL.get()
    coordinator = PROMPT_COORDINATOR.get()
    if coordinator is not None:
        return await coordinator.request(label, prompt, allow_skip=allow_skip)

    suffix = " (press Enter to continue, or type 'skip'): " if allow_skip else " (press Enter): "
    async with INPUT_LOCK:
        answer = input(f"\n  [{label}] [PAUSE]  {prompt}{suffix}").strip().lower()
    return answer


WORKER_LABEL = contextvars.ContextVar("worker_label", default="MAIN")
INPUT_LOCK = asyncio.Lock()
PROMPT_COORDINATOR = contextvars.ContextVar("prompt_coordinator", default=None)
AUTO_HANDOFF_MODE = contextvars.ContextVar("auto_handoff_mode", default=False)

#  Login flow 

async def login(page, creds: dict, debug: bool = False) -> bool:
    """
    Full login.gov SSO flow for USAJobs.
    Auto-fills email + password, pauses for SMS 2FA code.
    Returns True if login succeeded.
    """
    import time as _time
    _t = _time.time()
    def _elapsed(label):
        nonlocal _t
        now = _time.time()
        if debug:
            print(f"  [TIME] {label}: {now - _t:.1f}s")
        _t = now

    print("\n  [LOGIN] Starting login flow...")
    # Already logged in? (run() may have already navigated here)
    if "/applicant/" in page.url and "login" not in page.url.lower():
        print("  [OK] Already logged in.")
        return True

    # Navigate only if not already there
    if "usajobs.gov" not in page.url:
        await page.goto(
            "https://www.usajobs.gov/applicant/profile/dashboard/",
            wait_until="domcontentloaded",
            timeout=30000,
        )

    #  Step 1: USAJobs → click Sign In 
    clicked = await click_first_visible(page, [
        "a[href*='signin'][class*='button']",   # scoped to button-styled sign in links
        "a:has-text('Sign in')",
        "a:has-text('Log in')",
        "button:has-text('Sign in')",
    ])
    if not clicked:
        # May have been redirected to login.gov directly already
        if "login.gov" not in page.url and "login.usajobs.gov" not in page.url:
            print("  [WARN]  Could not find Sign In button.")
            ans = await pause_for_user("Click Sign In manually, then press Enter", allow_skip=False)

    _elapsed("Step 1: Sign In click")
    #  Step 2: login.usajobs.gov acknowledgement page 
    # Wait for redirect to login.usajobs.gov — use URL change event instead of polling
    try:
        await page.wait_for_url(lambda u: "login.usajobs.gov" in u, timeout=8000)
    except Exception:
        pass  # may already be there or went straight to login.gov

    if "login.usajobs.gov" in page.url:
        print("  [CLICK]  USAJobs acknowledgement page — clicking agree...")
        agreed = False

        # Strategy 1: get the href and navigate directly
        for sel in [
            "a.button-primary[href*='acknowledgement']",
            "a[href*='acknowledgement']",
            "a:has-text('Agree')",
        ]:
            try:
                el = page.locator(sel).first
                if await el.count() > 0:
                    href = await el.get_attribute("href")
                    if href:
                        if href.startswith("/"):
                            href = "https://login.usajobs.gov" + href
                        await page.goto(href, wait_until="domcontentloaded", timeout=15000)
                        agreed = True
                        print("  [OK] Agreed (navigated to href)")
                        break
            except Exception:
                continue

        # Strategy 2: JS click via evaluate
        if not agreed:
            try:
                result = await page.evaluate("""
                    const el = document.querySelector('a[href*="acknowledgement"], a.button-primary');
                    if (el) { el.click(); return el.href; }
                    return null;
                """)
                if result:
                    agreed = True
                    print(f"  [OK] Agreed (JS evaluate click)")
            except Exception:
                pass

        # Strategy 3: just navigate to the acknowledgement URL directly — skip the page entirely
        if not agreed:
            try:
                current = page.url
                # The acknowledgement URL is always the current page — just POST/navigate past it
                # by finding the wsfed returnurl and going straight to login.gov
                wsfed = await page.evaluate("""
                    const link = document.querySelector('a[href*="wsfed"], a[href*="ExternalLogin"]');
                    return link ? link.href : null;
                """)
                if wsfed:
                    await page.goto(wsfed, wait_until="domcontentloaded", timeout=15000)
                    agreed = True
                    print("  [OK] Agreed (navigated via wsfed link)")
            except Exception:
                pass

        if not agreed:
            print("  [WARN] Could not auto-click agree — continuing anyway")

        # Wait for navigation away from acknowledgement page
        try:
            await page.wait_for_url(lambda u: "login.usajobs.gov" not in u, timeout=6000)
        except Exception:
            pass

        # May have a second step — method selection (login.gov vs PIV)
        if "login.usajobs.gov" in page.url:
            await click_first_visible(page, [
                "a[href*='login.gov']",
                "a:has-text('Sign in with Login.gov')",
                "input[type='submit']",
                "button[type='submit']",
            ])
            try:
                await page.wait_for_url(lambda u: "login.usajobs.gov" not in u, timeout=6000)
            except Exception:
                pass

    _elapsed("Step 2: Agree page")
    #  Step 3: login.gov — fill email 
    # Wait for login.gov to load
    try:
        await page.wait_for_url(lambda u: "login.gov" in u, timeout=10000)
    except Exception:
        pass

    # Fill email — try selectors immediately, no long waits
    email_filled = False
    for sel in [
        "input[type='email']",
        "#user_email",
        "input[name='user[email]']",
        "input[autocomplete='email']",
        "input[name='email']",
    ]:
        try:
            el = page.locator(sel).first
            if await el.is_visible(timeout=1000):
                await el.fill(creds["email"])
                email_filled = True
                print(f"  [OK] Email filled")
                break
        except Exception:
            continue
    if not email_filled:
        print(f"  [WARN]  Could not auto-fill email")
        await pause_for_user("Fill in your email manually, then press Enter", allow_skip=False)

    # Submit email form — only target actual submit buttons, not FAQ accordions
    await click_first_visible(page, [
        "button[type='submit']",
        "input[type='submit']",
    ])
    await page.wait_for_load_state("domcontentloaded")

    _elapsed("Step 3: Email filled")
    #  Step 4: login.gov — fill password 
    try:
        pwd_field = page.locator(
            "input[type='password'], input[name='user[password]'], #user_password"
        ).first
        await pwd_field.wait_for(state="visible", timeout=8000)
        await pwd_field.fill(creds["password"])
        print(f"  [OK] Password filled")
    except Exception as e:
        print(f"  [WARN]  Could not auto-fill password ({e})")
        await pause_for_user("Fill in your password manually, then press Enter", allow_skip=False)

    # Submit login form
    await click_first_visible(page, [
        "button[type='submit']",
        "input[type='submit']",
    ])
    await page.wait_for_load_state("domcontentloaded")

    _elapsed("Step 4: Password filled")
    #  Step 5: SMS 2FA — user enters code 
    # Wait for either 2FA page or successful login
    try:
        await page.wait_for_url(
            lambda u: "login/two_factor" in u or "/applicant/" in u,
            timeout=10000
        )
    except Exception:
        pass
    body = (await page.inner_text("body")).lower()
    if any(kw in body for kw in ["one-time", "verification code", "enter your code"]):
        print("\n  [SMS] SMS code sent to your phone.")
        code = input("  ↳ Enter your 2FA code: ").strip()
        try:
            # login.gov uses a multi-box OTP component. The individual visible
            # inputs are inside a one-time-code-input component. We try several
            # selectors from most to least specific.
            code_field = None
            otp_selectors = [
                # login.gov's custom web component inner inputs
                "one-time-code-input input:not([type='hidden'])",
                "[data-otp-input]:not([type='hidden'])",
                # single visible numeric input
                "input[autocomplete='one-time-code']:not([type='hidden'])",
                "input[inputmode='numeric']:not([type='hidden'])",
                "input[type='number']:not([type='hidden'])",
                "input[type='tel']:not([type='hidden'])",
                # last resort: any visible text input on the page
                "input[type='text']:not([type='hidden'])",
            ]
            for sel in otp_selectors:
                try:
                    loc = page.locator(sel).first
                    if await loc.is_visible(timeout=1500):
                        code_field = loc
                        break
                except Exception:
                    continue

            if code_field:
                await code_field.fill(code)
                print("  [OK] 2FA code filled")
            else:
                # login.gov sometimes renders the OTP as separate single-char
                # inputs — fill them one character at a time
                char_inputs = await page.locator(
                    "input:not([type='hidden']):not([type='submit'])"
                ).all()
                visible_inputs = []
                for inp in char_inputs:
                    try:
                        if await inp.is_visible(timeout=500):
                            visible_inputs.append(inp)
                    except Exception:
                        continue
                if visible_inputs:
                    if len(visible_inputs) >= len(code):
                        # one box per digit
                        for idx, ch in enumerate(code):
                            await visible_inputs[idx].fill(ch)
                    else:
                        await visible_inputs[0].fill(code)
                    print("  [OK] 2FA code filled (character inputs)")
                else:
                    raise Exception("No visible OTP input found")

            await click_first_visible(page, [
                "button[type='submit']",
                "input[type='submit']",
                "button:has-text('Submit')",
                "button:has-text('Continue')",
            ])
            await asyncio.sleep(3)
            print("  [OK] 2FA code submitted")
        except Exception as e:
            print(f"  [WARN]  Could not auto-fill 2FA code ({e})")
            await pause_for_user("Enter the 2FA code manually in the browser, then press Enter", allow_skip=False)

    _elapsed("Step 5: 2FA submitted")
    #  Step 6: Confirm we're logged in 
    try:
        await page.wait_for_url(
            lambda u: "usajobs.gov" in u and "login" not in u.lower(),
            timeout=15000
        )
    except Exception:
        pass

    if "login" in page.url.lower():
        print("  [WARN]  May not be fully logged in yet.")
        await pause_for_user("Complete login manually if needed, then press Enter", allow_skip=False)

    _elapsed("Step 6: Logged in")
    print("  [OK] Login complete.\n")
    return True

#  Job scraping 

async def scrape_job_links(page, cfg: dict, debug: bool = False, page_num: int = 1) -> list:
    from urllib.parse import urlparse, parse_qs, urlencode, urlunparse
    base_url = cfg["saved_search_url"]

    # Strip any existing p= from the saved URL, then inject the correct page number
    parsed = urlparse(base_url)
    params = parse_qs(parsed.query, keep_blank_values=True)
    params.pop("p", None)          # remove whatever page was saved in config
    params["p"] = [str(page_num)]  # inject correct page
    new_query = urlencode(params, doseq=True)
    url = urlunparse(parsed._replace(query=new_query))

    print(f"  [SEARCH] Loading page {page_num}: {url}")
    await page.goto("about:blank", wait_until="domcontentloaded")
    await page.goto(url, wait_until="networkidle", timeout=30000)
    await asyncio.sleep(1)

    jobs = []
    log_entries     = load_log(cfg)
    already_applied = {e["url"] for e in log_entries if e["status"] == "applied"}
    already_skipped = {e["url"] for e in log_entries if e["status"] == "skipped"}
    already_seen    = already_applied | already_skipped

    # USAJobs renders all results in the DOM at once (SPA) — no real pagination.
    # Grab all job links in a single pass, up to max_jobs.
    seen = set()
    skipped_applied = 0
    skipped_no_apply = 0  # tracked separately during application, not here
    cards = await page.locator("a[href*='/job/']").all()
    total_on_page = 0

    for card in cards:
        try:
            href = await card.get_attribute("href") or ""
            text = (await card.inner_text()).strip()
            if "/job/" not in href:
                continue
            full_url = href if href.startswith("http") else f"https://www.usajobs.gov{href}"
            if full_url in seen:
                continue
            seen.add(full_url)
            total_on_page += 1
            if full_url in already_seen:
                skipped_applied += 1
                if debug:
                    label = "applied" if full_url in already_applied else "skipped"
                    print(f"     [SKIP]  Already {label}: {text[:60]}")
                continue
            jobs.append({"title": text or "Unknown", "url": full_url})
        except Exception:
            continue

    print(f"  Total found: {total_on_page} | Already seen: {skipped_applied} | Queued to apply: {len(jobs)}")
    return jobs, total_on_page

#  Application step handlers 

async def step_apply_button(page, job_url: str, debug: bool = False) -> tuple:
    try:
        await page.goto(job_url, wait_until="domcontentloaded", timeout=30000)
    except PlaywrightTimeout:
        return False, "no_apply_button"

    # Give client-side controls a brief moment to render on SPA job pages.
    await asyncio.sleep(0.6)

    body_text = ""
    with contextlib.suppress(Exception):
        body_text = (await page.inner_text("body")).lower()

    no_apply_signals = [
        "no longer accepting", "not accepting applications",
        "announcement closed", "this job is closed",
        "does not accept online applications", "apply by mail",
    ]
    has_no_apply_signal = any(s in body_text for s in no_apply_signals)

    # Prefer deterministic link targets over generic "Apply" text buttons.
    direct_apply_link = page.locator("a[href*='ApplyStart'], a[href*='/applicant/application/']").first
    has_direct_apply_link = False
    with contextlib.suppress(Exception):
        has_direct_apply_link = await direct_apply_link.count() > 0

    if has_no_apply_signal and not has_direct_apply_link:
        if debug:
            print("     [SKIP]  Job page indicates no online apply button")
        return False, "no_apply_button"

    apply_selectors = [
        "a[href*='ApplyStart']",            # real apply button: /Applicant/Application/ApplyStart/{id}
        "a[href*='applicant/application']",
        "a.button-accent-cool",             # class on the Apply button
        "a:has-text('Apply')",
        "button:has-text('Apply')",
        ".usajobs-joa-apply-button",
    ]

    has_any_apply_selector = False
    for sel in apply_selectors:
        with contextlib.suppress(Exception):
            if await page.locator(sel).count() > 0:
                has_any_apply_selector = True
                break

    if not has_direct_apply_link and not has_any_apply_selector:
        if debug:
            print("     [SKIP]  No apply selectors found on this posting")
        return False, "no_apply_button"

    clicked = False

    # Try direct known apply link first when present.
    if has_direct_apply_link:
        try:
            await direct_apply_link.click(force=True)
            clicked = True
        except Exception:
            clicked = False

    # Fall back to generic selectors only if direct link click failed.
    if not clicked:
        clicked = await click_first_visible(page, apply_selectors)

    if not clicked:
        if debug:
            print("     [SKIP]  No Apply button found — skipping")
        return False, "no_apply_button"

    arrived = await wait_for_url_fragment(page, "/applicant/application/", timeout=10000)
    if not arrived:
        # Also check for ApplyStart redirect which may take longer
        arrived = await wait_for_url_fragment(page, "ApplyStart", timeout=5000)
    if not arrived:
        print("     [SKIP]  Apply button missing/invalid for this posting — skipping")
        return False, "no_apply_button"

    m = re.search(r"/applicant/application/(\d+)/", page.url)
    return True, (m.group(1) if m else "")


async def step_select_resume(page, app_id: str, cfg: dict) -> bool:
    target = f"/applicant/application/{app_id}/resumes/"
    if target not in page.url:
        await page.goto(f"https://www.usajobs.gov{target}", wait_until="domcontentloaded", timeout=20000)

    kw = cfg["resume_keyword"].lower()
    selected = False

    # Buttons are "Select\n{name}" (not selected) or "Unselect\n{name}" (already selected)
    # First check if target resume is already selected
    for btn in await page.locator("button").all():
        try:
            txt = (await btn.inner_text()).strip()
            if txt.lower().startswith("unselect") and kw in txt.lower():
                name = txt.split("\n")[-1].strip()
                print(f"     [OK] Resume already selected: '{name}'")
                selected = True
                break
        except Exception:
            continue

    # Not selected yet — find and click the matching "Select\n{name}" button
    if not selected:
        for btn in await page.locator("button").all():
            try:
                txt = (await btn.inner_text()).strip()
                if txt.lower().startswith("select") and kw in txt.lower():
                    await btn.dispatch_event('click')
                    await asyncio.sleep(1)
                    name = txt.split("\n")[-1].strip()
                    print(f"     [OK] Selected resume: '{name}'")
                    selected = True
                    break
            except Exception:
                continue

    # Fallback: click first "Select\n..." button if keyword didn't match
    if not selected:
        for btn in await page.locator("button").all():
            try:
                txt = (await btn.inner_text()).strip()
                if txt.lower().startswith("select") and len(txt) > 8:
                    await btn.dispatch_event('click')
                    await asyncio.sleep(1)
                    name = txt.split("\n")[-1].strip()
                    print(f"     [WARN]  Keyword not matched — selected first: '{name}'")
                    selected = True
                    break
            except Exception:
                continue

    if not selected:
        ans = await pause_for_user("Select your resume manually, then press Enter")
        if ans == "skip":
            return False

    if not await click_first_visible(page, [
        "button:has-text('Save and continue')",
        "button:has-text('Save')", "button:has-text('Next')",
        "button:has-text('Continue')", "input[type='submit']",
    ]):
        ans = await pause_for_user("Click Save/Next on resume page, then press Enter")
        if ans == "skip":
            return False

    await wait_for_url_fragment(page, "/documents/", timeout=10000)
    return True


async def step_select_documents(page, app_id: str, cfg: dict) -> bool:
    target = f"/applicant/application/{app_id}/documents/"
    if target not in page.url:
        await page.goto(f"https://www.usajobs.gov{target}", wait_until="domcontentloaded", timeout=20000)
        await asyncio.sleep(2)

    # Labels say "Select\n{name}" or "Unselect\n{name}"
    # Checkboxes are hidden (opacity-0) — must click the label element itself
    # Select by configured keywords when possible; fallback to select-all.
    labels = await page.locator("label[for^='selectedDoc_']").all()
    selectable_labels = []

    for label in labels:
        try:
            txt = (await label.inner_text()).strip()
            name = txt.split("\n")[-1].strip()
            if txt.lower().startswith("select"):
                selectable_labels.append((label, name))
            else:
                print(f"       Already selected: '{name}'")
        except Exception:
            continue

    keywords = [str(k).strip().lower() for k in cfg.get("document_keywords", []) if str(k).strip()]
    labels_to_select = selectable_labels

    if keywords and selectable_labels:
        matched = []
        for label, name in selectable_labels:
            lname = name.lower()
            if any(kw in lname for kw in keywords):
                matched.append((label, name))

        if matched:
            labels_to_select = matched
            print(f"     [OK] Doc keyword match mode: selecting {len(matched)} matching document(s)")
        else:
            print("     [WARN]  No document keyword matches found — selecting all available documents")

    for label, name in labels_to_select:
        try:
            await label.dispatch_event('click')
            await asyncio.sleep(0.3)
            print(f"     [OK] Selected doc: '{name}'")
        except Exception:
            continue

    if not await click_first_visible(page, [
        "button:has-text('Save and continue')",
        "button:has-text('Save')", "button:has-text('Next')",
        "button:has-text('Continue')", "input[type='submit']",
    ]):
        ans = await pause_for_user("Click Save/Next on documents page, then press Enter")
        if ans == "skip":
            return False

    await wait_for_url_fragment(page, "/review/", timeout=10000)
    return True


async def step_review_package(page, app_id: str) -> bool:
    target = f"/applicant/application/{app_id}/review/"
    if target not in page.url:
        await page.goto(f"https://www.usajobs.gov{target}", wait_until="domcontentloaded", timeout=20000)

    if not await click_first_visible(page, [
        "button:has-text('Continue')", "button:has-text('Next')", "a:has-text('Continue')",
    ]):
        ans = await pause_for_user("Click Continue on Review page, then press Enter")
        if ans == "skip":
            return False

    await wait_for_url_fragment(page, "/demographicdetails/", timeout=10000)
    return True


async def step_demographic_details(page, app_id: str) -> bool:
    target = f"/applicant/application/{app_id}/demographicdetails/"
    if target not in page.url:
        await page.goto(f"https://www.usajobs.gov{target}", wait_until="domcontentloaded", timeout=20000)

    # Attempt to click "decline / do not wish" option
    await click_first_visible(page, [
        "label:has-text('do not wish')", "label:has-text('decline')",
        "label:has-text('prefer not')", "label:has-text('I choose not')",
    ], timeout=2000)
    await asyncio.sleep(1)

    if not await click_first_visible(page, [
        "button:has-text('Continue')", "button:has-text('Next')", "button:has-text('Save')",
    ]):
        ans = await pause_for_user("Handle demographics manually, then press Enter")
        if ans == "skip":
            return False

    await wait_for_url_fragment(page, "/survey/", timeout=10000)
    return True


async def step_survey(page, app_id: str, cfg: dict) -> bool:
    target = f"/applicant/application/{app_id}/survey/"
    if target not in page.url:
        await page.goto(f"https://www.usajobs.gov{target}", wait_until="domcontentloaded", timeout=20000)

    # Always select "Search on the USAJOBS website" regardless of radio ID/position.
    # Try multiple strategies to click the radio since inputs may be styled/hidden.
    selected = False
    target_text = "Search on the USAJOBS website"

    # Strategy 1: click the label directly by exact text (most reliable)
    try:
        label = page.locator(f"label:has-text('{target_text}')").first
        if await label.count() > 0:
            await label.dispatch_event("click")
            await asyncio.sleep(0.5)
            # also try force click in case dispatch didn't register
            radio_id = await label.get_attribute("for")
            if radio_id:
                radio = page.locator(f"input[id='{radio_id}']")
                if await radio.count() > 0:
                    await radio.click(force=True)
            selected = True
            print(f"     [OK] Survey: '{target_text}'")
    except Exception as e:
        print(f"     [WARN]  Strategy 1 failed: {e}")

    # Strategy 2: find by for attribute matching checked radio
    if not selected:
        try:
            for label in await page.locator("label").all():
                txt = (await label.inner_text()).strip()
                if target_text.lower() in txt.lower():
                    radio_id = await label.get_attribute("for")
                    if radio_id:
                        await page.evaluate(f"""
                            document.getElementById('{radio_id}').checked = true;
                            document.getElementById('{radio_id}').dispatchEvent(new Event('change', {{bubbles: true}}));
                            document.getElementById('{radio_id}').dispatchEvent(new Event('click', {{bubbles: true}}));
                        """)
                    selected = True
                    print(f"     [OK] Survey (JS): '{txt}'")
                    break
        except Exception as e:
            print(f"     [WARN]  Strategy 2 failed: {e}")

    if not selected:
        ans = await pause_for_user("Select 'Search on the USAJOBS website', then press Enter")
        if ans == "skip":
            return False

    # Submit — it's a type='submit' button with text "Save and continue"
    if not await click_first_visible(page, [
        "button[type='submit']",
        "button:has-text('Save and continue')",
        "button:has-text('Save')",
        "button:has-text('Continue')",
    ]):
        ans = await pause_for_user("Click Save and continue on survey page, then press Enter")
        if ans == "skip":
            return False

    await wait_for_url_fragment(page, "/continue/", timeout=10000)
    return True


async def step_certify_and_continue(page, app_id: str) -> bool:
    target = f"/applicant/application/{app_id}/continue/"
    if target not in page.url:
        await page.goto(f"https://www.usajobs.gov{target}", wait_until="domcontentloaded", timeout=20000)

    # Checkbox id='terms' must be checked first — the Continue button is
    # invisible (class includes 'invisible') until checkbox is checked,
    # then becomes visible via peer-checked/accepted:visible
    try:
        chk = page.locator("input#terms, input[name='terms'], input[type='checkbox']").first
        if await chk.count() > 0:
            is_checked = await chk.is_checked()
            if not is_checked:
                # Use JS to check it and fire change event so Tailwind peer class updates
                await page.evaluate("document.querySelector('input#terms') && (document.querySelector('input#terms').checked = true) && document.querySelector('input#terms').dispatchEvent(new Event('change', {bubbles:true})) && document.querySelector('input#terms').dispatchEvent(new Event('input', {bubbles:true}))")
                await asyncio.sleep(1)
                print(f"     [OK] Certification checkbox checked")
            else:
                print(f"     [OK] Certification checkbox already checked")
    except Exception as e:
        print(f"     [WARN]  Checkbox error: {e}")

    # Button becomes visible only after checkbox is checked
    await asyncio.sleep(1)
    if not await click_first_visible(page, [
        "button:has-text('Continue to agency site')",
        "button:has-text('Continue to Agency')",
        "button:has-text('Continue')",
        "a:has-text('Continue to agency')",
        "a:has-text('Continue')",
    ]):
        ans = await pause_for_user("Click 'Continue to agency site' manually, then press Enter")
        if ans == "skip":
            return False

    await asyncio.sleep(2)
    return True


async def step_agency_system(page) -> tuple:
    """
    Handles the USAStaffing application after redirect from USAJobs.

    Automates:
      - Page 1: Welcome/loading screen — waits for it to render, clicks Continue
      - Page 2: Biographic Information — already pre-filled, clicks Continue

    Then hands off to user for all remaining pages (questionnaires vary per job).
    For non-USAStaffing agencies, hands off immediately.
    """
    current = page.url
    auto_handoff = AUTO_HANDOFF_MODE.get()

    # Non-USAStaffing agency — hand off immediately
    if "usastaffing.gov" not in current:
        print(f"  [AGENCY]  External agency system: {current[:70]}")
        if auto_handoff:
            print("     [QUEUE] Manual handoff queued (detached window).")
            return "needs_manual", f"Manual handoff queued (external): {current[:55]}"
        print(f"     This is not USAStaffing — handing off to you.")
        ans = await pause_for_user(
            "Complete the application in the browser, press Enter when submitted (or 'skip')"
        )
        if ans == "skip":
            return "skipped", f"Skipped external agency: {current[:55]}"
        return "applied", f"Submitted via external agency ({current[:55]})"

    print(f"  [AGENCY]  USAStaffing — loading...")

    # Wait for Blazor WebAssembly to boot
    try:
        await page.wait_for_selector(
            ".navbar, nav, h1, main, .btn",
            timeout=35000,
        )
    except PlaywrightTimeout:
        pass
    await asyncio.sleep(1)

    # ── Page 1: Welcome/loading screen ────────────────────────────────────────
    # Detected by: no nav dropdown items, body says "Please wait" or "Welcome"
    # or URL is just /Application/{id} with no sub-path
    app_id_match = re.search(r"/Application/(\d+)$", page.url)
    if app_id_match or "Please wait" in (await page.inner_text("body")):
        print(f"     Page 1: Welcome screen — waiting for load...")
        # Wait for the Continue button to appear (page finishes loading data)
        try:
            await page.wait_for_selector(
                ".btn:has-text('Continue'), button:has-text('Continue')",
                timeout=20000
            )
        except PlaywrightTimeout:
            pass
        await asyncio.sleep(4)  # page 1 always buffers after Continue appears
        clicked = await click_first_visible(page, [
            "button.form-control:has-text('Continue')",
            "button:has-text('Continue')",
            ".btn:has-text('Continue')",
        ])
        if clicked:
            print(f"     Page 1: Continue clicked")
            await page.wait_for_load_state("domcontentloaded")
            await asyncio.sleep(1)
        else:
            print(f"     [WARN]  Could not click Continue on page 1")

    # ── Page 2: Biographic Information ────────────────────────────────────────
    # Detected by: URL contains /BiographicInformation/ or labels like "First Name"
    bio_url = "/Application/BiographicInformation/" in page.url
    bio_body = "First Name" in (await page.inner_text("body")) if not bio_url else True

    if bio_url or bio_body:
        print(f"     Page 2: Biographic info — clicking Continue (pre-filled)...")
        clicked = await click_first_visible(page, [
            "button.form-control:has-text('Continue')",
            "button:has-text('Continue')",
            ".btn:has-text('Continue')",
        ])
        if clicked:
            print(f"     Page 2: Continue clicked")
            await page.wait_for_load_state("domcontentloaded")
            await asyncio.sleep(1)
        else:
            print(f"     [WARN]  Could not click Continue on page 2")

    # ── Hand off to user for remaining pages ───────────────────────────────────
    print(f"\n  [AGENCY]  Handing off — complete the remaining questionnaire pages.")
    if auto_handoff:
        print("     [QUEUE] Manual handoff queued (detached window).")
        return "needs_manual", f"Manual handoff queued (USAStaffing): {page.url[:55]}"
    print(f"     Browser is yours. Come back and press Enter when you've submitted.")
    ans = await pause_for_user(
        "Press Enter once submitted (or 'skip' to move to next job)"
    )
    if ans == "skip":
        return "skipped", "User skipped agency questionnaire"
    return "applied", f"Submitted via USAStaffing ({page.url[:55]})"

#  Per-job orchestration 

async def apply_to_job(page, job: dict, cfg: dict, debug: bool = False) -> tuple:
    url   = job["url"]

    ok, app_id = await step_apply_button(page, url, debug=debug)
    if not ok:
        reason = app_id if app_id == "no_apply_button" else "Could not reach application"
        return "skipped", reason

    if not app_id:
        m = re.search(r"/applicant/application/(\d+)/", page.url)
        app_id = m.group(1) if m else ""

    if not app_id:
        ans = await pause_for_user("Can't detect app ID — navigate to resume step, then press Enter")
        if ans == "skip":
            return "skipped", "No application ID"
        m = re.search(r"/applicant/application/(\d+)/", page.url)
        app_id = m.group(1) if m else "unknown"

    print(f"     App ID: {app_id}")

    if not await step_select_resume(page, app_id, cfg):      return "skipped", "Skipped at resume"
    if not await step_select_documents(page, app_id, cfg):   return "skipped", "Skipped at documents"
    if not await step_review_package(page, app_id):          return "skipped", "Skipped at review"
    if not await step_demographic_details(page, app_id):     return "skipped", "Skipped at demographics"
    if not await step_survey(page, app_id, cfg):             return "skipped", "Skipped at survey"
    if not await step_certify_and_continue(page, app_id):    return "skipped", "Skipped at certify"

    if "usajobs.gov" not in page.url:
        return await step_agency_system(page)

    if AUTO_HANDOFF_MODE.get():
        return "needs_manual", f"Manual handoff queued (USAJobs): {page.url[:55]}"

    ans = await pause_for_user("Still on USAJobs — complete manually then press Enter")
    if ans == "skip":
        return "skipped", "Stayed on USAJobs after certify"
    return "applied", "Completed manually"

#  Main run loop 

async def apply_to_job_in_worker(
    p,
    cfg: dict,
    job: dict,
    session_path: Path,
    worker_id: int,
    prompt_coordinator: PromptCoordinator = None,
    auto_handoff_mode: bool = False,
    detached_sessions: list = None,
    max_detached_windows: int = 0,
    worker_gate: asyncio.Event = None,
    debug: bool = False,
    existing_browser=None,
    existing_context=None,
    existing_page=None,
) -> tuple:
    token = WORKER_LABEL.set(f"W{worker_id}")
    prompt_token = PROMPT_COORDINATOR.set(prompt_coordinator)
    handoff_token = AUTO_HANDOFF_MODE.set(auto_handoff_mode)
    browser = None
    context = None
    page = None
    owns_browser = False
    owns_context = False
    try:
        use_existing_page = existing_page is not None
        if use_existing_page:
            browser = existing_browser
            context = existing_context
            page = existing_page
            if page is None or page.is_closed():
                page = await context.new_page()
        else:
            browser = await p.chromium.launch(headless=False, slow_mo=80)
            owns_browser = True
            context_kwargs = {"viewport": {"width": 1280, "height": 900}}
            if session_path.exists():
                context_kwargs["storage_state"] = str(session_path)
            context = await browser.new_context(**context_kwargs)
            owns_context = True
            page = await context.new_page()

        status, notes = await apply_to_job(page, job, cfg, debug=debug)

        if status == "needs_manual":
            if worker_gate is not None:
                worker_gate.clear()
            detached_count = len(detached_sessions) if detached_sessions is not None else 0
            can_keep_detached = use_existing_page or detached_count < max_detached_windows
            if detached_sessions is not None and can_keep_detached:
                detached_sessions.append({
                    "worker": f"W{worker_id}",
                    "title": job.get("title", "Unknown"),
                    "url": page.url,
                    "job_url": job.get("url", ""),
                    "browser": browser,
                    "context": context,
                    "page": page,
                    "persistent": use_existing_page,
                })
                if not use_existing_page:
                    browser = None
                    context = None
                notes = f"{notes} [detached window kept open]"
            else:
                notes = f"{notes} [queued without detached window]"
        return status, notes
    except asyncio.CancelledError:
        return "skipped", "Worker cancelled"
    except Exception as e:
        return "error", str(e)
    finally:
        if context and owns_context:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.shield(context.close())
        if browser and owns_browser:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.shield(browser.close())
        AUTO_HANDOFF_MODE.reset(handoff_token)
        PROMPT_COORDINATOR.reset(prompt_token)
        WORKER_LABEL.reset(token)


async def apply_jobs_concurrently(
    p,
    cfg: dict,
    jobs: list,
    session_path: Path,
    max_browsers: int,
    debug: bool = False,
    primary_browser=None,
    primary_context=None,
    primary_page=None,
) -> list:
    prompt_coordinator = PromptCoordinator()
    detached_sessions = []
    max_detached_windows_cfg = max(0, int(cfg.get("max_detached_manual_windows", 2)))
    max_detached_windows = max(max_detached_windows_cfg, max_browsers)
    checkpoint_lock = asyncio.Lock()
    state_lock = asyncio.Lock()
    inflight_zero = asyncio.Event()
    inflight_zero.set()
    inflight_workers = 0
    worker_gate = asyncio.Event()
    worker_gate.set()
    await prompt_coordinator.start()

    if max_detached_windows != max_detached_windows_cfg:
        print(
            f"  [MANUAL] Raised detached window cap to {max_detached_windows} "
            f"to match active browsers ({max_browsers})."
        )

    async def resolve_manual_checkpoint_if_needed():
        async with checkpoint_lock:
            if not detached_sessions:
                return

            print(f"\n  [MANUAL] Detached manual windows open: {len(detached_sessions)}")
            for i, s in enumerate(detached_sessions, start=1):
                print(f"     [{i:02d}] {s['worker']}  {s['title'][:50]}  {s['url'][:70]}")

            await asyncio.to_thread(
                input,
                "\n  [MANUAL] Finish all detached manual applications in the open windows, then press Enter to continue: ",
            )

            # User confirmed completion for all open manual windows in this checkpoint.
            for s in detached_sessions:
                job_url = s.get("job_url", "")
                title = s.get("title", "Unknown")
                if job_url:
                    log_result(
                        cfg,
                        title,
                        job_url,
                        "applied",
                        "User confirmed completion at shared manual checkpoint",
                    )
                    print(f"  [OK] APPLIED — {title[:45]} — confirmed at shared checkpoint")

            for s in detached_sessions:
                if s.get("persistent"):
                    continue
                context = s.get("context")
                browser = s.get("browser")
                if context:
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await asyncio.shield(context.close())
                if browser:
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await asyncio.shield(browser.close())
            detached_sessions.clear()

    job_queue = asyncio.Queue()
    for i, job in enumerate(jobs):
        await job_queue.put((i, job))
    for _ in range(max_browsers):
        await job_queue.put(None)

    results = []

    async def mark_worker_start():
        nonlocal inflight_workers
        async with state_lock:
            inflight_workers += 1
            inflight_zero.clear()

    async def mark_worker_done():
        nonlocal inflight_workers
        async with state_lock:
            inflight_workers = max(0, inflight_workers - 1)
            if inflight_workers == 0:
                inflight_zero.set()

    async def worker_loop(worker_id: int):
        while True:
            await worker_gate.wait()
            async with checkpoint_lock:
                if not worker_gate.is_set():
                    continue
                item = await job_queue.get()
            if item is None:
                return

            index, job = item
            await mark_worker_start()
            print()
            print(f"  [W{worker_id}] Starting: {job['title'][:60]}")
            try:
                use_primary_worker = (
                    worker_id == 1
                    and primary_page is not None
                    and primary_context is not None
                )
                status, notes = await apply_to_job_in_worker(
                    p,
                    cfg,
                    job,
                    session_path,
                    worker_id=worker_id,
                    prompt_coordinator=prompt_coordinator,
                    auto_handoff_mode=True,
                    detached_sessions=detached_sessions,
                    max_detached_windows=max_detached_windows,
                    worker_gate=worker_gate,
                    debug=debug,
                    existing_browser=primary_browser if use_primary_worker else None,
                    existing_context=primary_context if use_primary_worker else None,
                    existing_page=primary_page if use_primary_worker else None,
                )
            except asyncio.CancelledError:
                status, notes = "skipped", "Worker cancelled"
            finally:
                await mark_worker_done()

            log_result(cfg, job["title"], job["url"], status, notes)
            icons = {"applied": "[OK]", "skipped": "[SKIP] ", "needs_manual": "[MANUAL]", "error": "[ERR]"}
            print(f"  {icons.get(status,'?')} {status.upper()} — {job['title'][:45]} — {notes}")
            results.append((index, status, notes))

            if status == "needs_manual" and detached_sessions:
                worker_gate.clear()
                try:
                    await inflight_zero.wait()
                    await resolve_manual_checkpoint_if_needed()
                finally:
                    worker_gate.set()

    tasks = [asyncio.create_task(worker_loop(i + 1)) for i in range(max_browsers)]
    try:
        await asyncio.gather(*tasks)
    except KeyboardInterrupt:
        print("\n  [INTERRUPT] Ctrl+C received — cancelling active workers...")
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    except Exception:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    finally:
        await prompt_coordinator.stop()

    if detached_sessions:
        await resolve_manual_checkpoint_if_needed()

    return sorted(results, key=lambda item: item[0])


async def run(cfg: dict, creds: dict, debug: bool = False):
    browser = None
    async with async_playwright() as p:
        print("\n  [START] Launching browser...")
        browser = await p.chromium.launch(headless=False, slow_mo=80)

        #  Load saved session if it exists 
        session_path = Path(cfg.get("session_file", "usajobs_session.json"))
        if session_path.exists():
            print("  [SESSION] Loading saved session...")
            context = await browser.new_context(
                storage_state=str(session_path),
                viewport={"width": 1280, "height": 900}
            )
        else:
            context = await browser.new_context(viewport={"width": 1280, "height": 900})

        page = await context.new_page()

        #  Check if session is still valid, log in if not 
        await page.goto("https://www.usajobs.gov/applicant/profile/dashboard/",
                        wait_until="networkidle", timeout=30000)

        if "/applicant/" in page.url and "login" not in page.url.lower():
            print("  [OK] Session valid — skipping login")
        else:
            print("  [LOGIN] Session expired or not found — logging in...")
            # Re-fetch credentials if session existed but has now expired
            if not creds.get("email") or not creds.get("password"):
                creds = get_credentials()
            await login(page, creds, debug=debug)
            # Save session after successful login
            await context.storage_state(path=str(session_path))
            print(f"  [SESSION] Session saved to {session_path}")

        #  Scrape and apply loop — paginate if user says no 
        applied = skipped = needs_manual = errors = 0
        total_jobs_seen = 0
        total_jobs_queued = 0
        total_jobs_already_seen = 0
        pages_visited = 0
        pages_auto_skipped = 0
        skip_reasons = {}
        error_reasons = {}
        run_filtered_urls = set()
        current_page = 1
        max_browsers = max(1, int(cfg.get("max_concurrent_browsers", 1)))
        stop_reason = "Completed all available pages"

        def track_outcome(status: str, notes: str):
            nonlocal applied, skipped, needs_manual, errors
            reason = (notes or "").strip() or "unspecified"
            if status == "applied":
                applied += 1
                return
            if status == "skipped":
                skipped += 1
                skip_reasons[reason] = skip_reasons.get(reason, 0) + 1
                return
            if status == "needs_manual":
                needs_manual += 1
                return
            errors += 1
            error_reasons[reason] = error_reasons.get(reason, 0) + 1

        try:
            while True:
                jobs, total_on_page = await scrape_job_links(page, cfg, debug=debug, page_num=current_page)
                pages_visited += 1
                total_jobs_seen += total_on_page
                total_jobs_already_seen += max(0, total_on_page - len(jobs))

                if not jobs:
                    if total_on_page == 0:
                        # Truly no results on this page at all
                        if current_page == 1:
                            print("  No jobs found. Check your saved_search_url in config.")
                            stop_reason = "No jobs found on first page"
                        else:
                            print(f"  No more jobs on page {current_page}. Done.")
                            stop_reason = f"Reached end of results at page {current_page}"
                        break
                    else:
                        # Results exist but all already applied/skipped
                        pages_auto_skipped += 1
                        print(
                            f"  [SKIP] Page {current_page} auto-skipped: all {total_on_page} job(s) already seen "
                            "(applied/skipped)."
                        )
                        current_page += 1
                        await asyncio.sleep(0.5)
                        continue

                total_jobs_queued += len(jobs)
                for job in jobs:
                    run_filtered_urls.add(job["url"])

                #  Confirm before applying 
                print(f"\n{''*60}")
                for i, j in enumerate(jobs):
                    print(f"  [{i+1:02d}] {j['title'][:65]}")
                print(f"{''*60}")
                answer = input(f"\n  Page {current_page} — Apply to {len(jobs)} job(s)? [y/N]: ").strip().lower()
                if answer != "y":
                    # Peek at next page
                    next_jobs, _ = await scrape_job_links(page, cfg, debug=debug, page_num=current_page + 1)
                    if not next_jobs:
                        print("\n  No more pages. Exiting.")
                        stop_reason = f"User skipped page {current_page}; no jobs on next page"
                        break
                    print(f"  Page {current_page + 1} has {len(next_jobs)} job(s).")
                    current_page += 1
                    continue

                #  Apply this page 
                if max_browsers > 1:
                    print(f"\n  [MODE] Parallel mode enabled: {max_browsers} total browser window(s) including the search window")
                    try:
                        results = await apply_jobs_concurrently(
                            p,
                            cfg,
                            jobs,
                            session_path,
                            max_browsers=max_browsers,
                            debug=debug,
                            primary_browser=browser,
                            primary_context=context,
                            primary_page=page,
                        )
                    except KeyboardInterrupt:
                        print("\n\n  Interrupted — stopped parallel workers cleanly.")
                        stop_reason = "Interrupted by user"
                        break
                    for _, status, notes in results:
                        track_outcome(status, notes)
                else:
                    for i, job in enumerate(jobs):
                        print(f"\n{''*60}")
                        print(f"  Job {i+1}/{len(jobs)}: {job['title'][:60]}")
                        print(f"{''*60}")
                        try:
                            status, notes = await apply_to_job(page, job, cfg, debug=debug)
                        except KeyboardInterrupt:
                            print("\n\n  Interrupted — stopping after current job.")
                            stop_reason = "Interrupted by user"
                            break
                        except Exception as e:
                            status, notes = "error", str(e)
                            print(f"  [ERR] Unexpected error: {e}")

                        log_result(cfg, job["title"], job["url"], status, notes)
                        icons = {"applied": "[OK]", "skipped": "[SKIP] ", "needs_manual": "[MANUAL]", "error": "[ERR]"}
                        print(f"  {icons.get(status,'?')} {status.upper()} — {notes}")

                        track_outcome(status, notes)

                        if i < len(jobs) - 1:
                            d = cfg["delay_between_apps_seconds"]
                            print(f"\n  [WAIT] Waiting {d}s before next job...")
                            await asyncio.sleep(d)

                if stop_reason == "Interrupted by user":
                    break

                # After finishing this page, move to next
                current_page += 1
        except KeyboardInterrupt:
            stop_reason = "Interrupted by user"
            print("\n\n  Interrupted — printing final summary...")
        finally:
            if browser:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await asyncio.shield(browser.close())

    canonical_entries = load_log(cfg)
    status_by_url = {e.get("url", ""): e.get("status", "") for e in canonical_entries}
    applied_in_filtered = sum(1 for u in run_filtered_urls if status_by_url.get(u) == "applied")
    remaining_to_apply = max(0, len(run_filtered_urls) - applied_in_filtered)
    attempts_this_run = applied + skipped + needs_manual + errors

    print(f"\n{''*60}")
    print("  [DONE] Run summary")
    print(f"  Reason ended: {stop_reason}")
    print(f"  Pages visited: {pages_visited} (auto-skipped: {pages_auto_skipped})")
    print(f"  Jobs seen by filters: {total_jobs_seen}")
    print(f"  Jobs already seen in log: {total_jobs_already_seen}")
    print(f"  Jobs queued this run: {total_jobs_queued}")
    print(f"  Jobs attempted this run: {attempts_this_run}")
    print(f"  Applied this run: {applied}")
    print(f"  Remaining to apply (filtered-not-applied): {remaining_to_apply}")
    print(f"  Skipped this run: {skipped} | Needs manual: {needs_manual} | Errors: {errors}")
    if skip_reasons:
        print("  Skip breakdown:")
        for reason, count in sorted(skip_reasons.items(), key=lambda item: item[1], reverse=True):
            print(f"    - {count}: {reason}")
    if error_reasons:
        print("  Error breakdown:")
        for reason, count in sorted(error_reasons.items(), key=lambda item: item[1], reverse=True):
            print(f"    - {count}: {reason}")
    print(f"  [RESUME] Log: {cfg['log_file']}")
    print(f"{''*60}\n")

#  CLI entry point 

def main():
    parser = argparse.ArgumentParser(
        description="USAJobs Auto-Applier — Playwright, no API key required"
    )
    parser.add_argument("--setup",         action="store_true", help="Run interactive config setup")
    parser.add_argument("--log",           action="store_true", help="Print application log")
    parser.add_argument("--config",        type=str,            help="Path to a custom config JSON file")
    parser.add_argument("--browsers",      type=int,            help="Override max concurrent browsers for this run")
    parser.add_argument("--clear-session", action="store_true", help="Delete saved session and force fresh login")
    parser.add_argument("--debug",         action="store_true", help="Show verbose debug output")
    args = parser.parse_args()

    global CONFIG_PATH
    if args.config:
        CONFIG_PATH = Path(args.config)

    #  Clear session if requested 
    if args.clear_session:
        cfg = load_config()
        session_path = Path(cfg.get("session_file", "usajobs_session.json"))
        if session_path.exists():
            session_path.unlink()
            print(f"  [DELETE]  Session cleared ({session_path}). You'll be prompted to log in next run.")
        else:
            print("  No saved session found.")
        return

    #  Show log and exit 
    if args.log:
        cfg = load_config()
        entries = load_log(cfg)
        if not entries:
            print("No log entries yet.")
            return
        for e in entries:
            icon = {"applied": "[OK]", "skipped": "[SKIP] ", "needs_manual": "[MANUAL]", "error": "[ERR]"}.get(e["status"], "?")
            print(f"{icon} [{e['timestamp'][:19]}] {e['status'].upper():8s}  {e['title'][:55]}")
            if e.get("notes"):
                print(f"              {e['notes']}")
        return

    #  Setup or load config 
    if args.setup or not CONFIG_PATH.exists():
        cfg = prompt_config()
    else:
        cfg = load_config()

    if args.browsers is not None:
        if args.browsers < 1:
            print("[ERR] --browsers must be >= 1")
            sys.exit(1)
        cfg["max_concurrent_browsers"] = args.browsers

    try:
        cfg["max_concurrent_browsers"] = max(1, int(cfg.get("max_concurrent_browsers", 1)))
    except (TypeError, ValueError):
        cfg["max_concurrent_browsers"] = 1

    try:
        cfg["max_detached_manual_windows"] = max(0, int(cfg.get("max_detached_manual_windows", 2)))
    except (TypeError, ValueError):
        cfg["max_detached_manual_windows"] = 2

    # Prompt each run so concurrency can be adjusted without editing config.
    if args.browsers is None:
        prompt = f"Number of browsers to open at once [{cfg['max_concurrent_browsers']}]: "
        raw = input(prompt).strip()
        if raw:
            if raw.isdigit() and int(raw) >= 1:
                cfg["max_concurrent_browsers"] = int(raw)
            else:
                print("[WARN] Invalid browser count. Using configured value.")

    if not cfg.get("saved_search_url"):
        print("[ERR] No saved_search_url set. Run with --setup.")
        sys.exit(1)

    #  Load credentials (Keychain or prompt) 
    session_path = Path(cfg.get("session_file", "usajobs_session.json"))
    if session_path.exists():
        print(f"  [SESSION] Found saved session — will skip login if still valid.")
        print(f"     Run with --clear-session to force fresh login.")
        creds = {"email": "", "password": ""}  # won't be needed if session valid
    else:
        creds = get_credentials()

    try:
        asyncio.run(run(cfg, creds, debug=args.debug))
    except KeyboardInterrupt:
        print("\n\n  Interrupted. Exiting cleanly.")


if __name__ == "__main__":
    main()
