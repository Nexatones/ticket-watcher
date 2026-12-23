#!/usr/bin/env python3
"""
Málaga CF ticket watcher: Málaga CF vs Real Madrid (17 Jan 2027).

Opens https://entradas.malagacf.com/?idioma=EN&act=1 in a headless browser,
waits through the Koobin virtual queue like a normal visitor, then scans the
event list for the Real Madrid match and judges whether tickets can be bought.

Raises a macOS notification (plus optional Telegram) when the match appears or
its status changes. Run it on a schedule (see install.sh / launchd plist).

Usage:
    python3 check_tickets.py            # normal scheduled check (respects pacing)
    python3 check_tickets.py --force    # check now, ignore pacing
    python3 check_tickets.py --show     # visible browser window (debugging)
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import unicodedata
import urllib.parse
import urllib.request
from datetime import datetime, date, timedelta
from pathlib import Path

# ---------------------------------------------------------------- config ----
URL = "https://entradas.malagacf.com/?idioma=EN&act=1"
OPPONENT = "Real Madrid"
MATCH_DATE = date(2027, 1, 17)
START_DATE = date(2026, 12, 20)                          # no checks before this
SALE_EXPECTED = MATCH_DATE - timedelta(weeks=3)          # 27 Dec 2026
# Before this date check rarely; from here until the match check every run.
INTENSIVE_FROM = SALE_EXPECTED - timedelta(days=3)       # 24 Dec 2026
RELAXED_INTERVAL = timedelta(hours=6)
QUEUE_TIMEOUT_S = 25 * 60   # how long we are willing to sit in the queue

BASE = Path(__file__).resolve().parent
STATE_FILE = BASE / "state.json"
SNAP_DIR = BASE / "snapshots"
LOG_FILE = BASE / "watcher.log"

# Optional Telegram alerts: put these in a .env file next to this script.
ENV_FILE = BASE / ".env"

SOLD_OUT_WORDS = ["sold out", "agotad", "no disponible", "not available",
                  "completo", "unavailable"]
SOON_WORDS = ["coming soon", "proximamente", "soon", "en breve",
              "a la venta el", "on sale from", "venta a partir"]
BUY_WORDS = ["buy", "comprar", "tickets", "entradas", "select", "seleccionar"]

log = logging.getLogger("malaga")


# --------------------------------------------------------------- helpers ----
def norm(s: str) -> str:
    """Lowercase and strip accents so 'Málaga' == 'malaga'."""
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(c for c in s if not unicodedata.combining(c)).lower()


def load_env() -> None:
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"\''))


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False))


def notify(title: str, message: str, open_url: str = URL) -> bool:
    """Send alerts. Returns False if Telegram is set up but delivery failed."""
    log.info("NOTIFY: %s | %s", title, message)
    # macOS notification with sound (skipped on Linux / GitHub Actions)
    script = ('display notification {} with title {} sound name "Glass"'
              .format(json.dumps(message, ensure_ascii=False),
                      json.dumps(title, ensure_ascii=False)))
    if shutil.which("osascript"):
        subprocess.run(["osascript", "-e", script], check=False)
    # Telegram (optional)
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if token and chat:
        try:
            data = urllib.parse.urlencode(
                {"chat_id": chat, "text": f"{title}\n{message}\n{open_url}"}).encode()
            urllib.request.urlopen(
                f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=20)
        except Exception as e:  # never let alerting crash the check
            log.warning("Telegram failed: %s", e)
            return False
    return True


def due(state: dict, force: bool) -> bool:
    if force:
        return True
    today = date.today()
    if today > MATCH_DATE:
        log.info("Match date has passed; nothing to do. Uninstall the job.")
        return False
    if today < START_DATE:
        return False  # watcher sleeps until START_DATE (silent, no browser)
    if today >= INTENSIVE_FROM:
        return True
    last = state.get("last_check")
    if not last:
        return True
    return datetime.now() - datetime.fromisoformat(last) >= RELAXED_INTERVAL


# ------------------------------------------------------------- browsing ----
def pass_queue(page) -> bool:
    """Wait in the Koobin virtual queue until we land on the ticket site."""
    deadline = datetime.now() + timedelta(seconds=QUEUE_TIMEOUT_S)
    while datetime.now() < deadline:
        host = urllib.parse.urlparse(page.url).netloc
        if "koobin" not in host or "waitingq" not in host:
            return True
        # When it's our turn the page shows a "BUY TICKETS / COMPRAR ENTRADAS"
        # button that calls enter_event_site(); click it as a visitor would.
        btn = page.locator("a[href*='enter_event_site'], #btn_return_uri").first
        try:
            if btn.count() and btn.is_visible():
                log.info("Queue turn reached, entering site")
                btn.click()
                page.wait_for_load_state("domcontentloaded", timeout=60_000)
                continue
        except Exception:
            pass
        page.wait_for_timeout(10_000)
    return False


def find_match_blocks(page) -> list[str]:
    """Return text of the smallest page blocks that mention the opponent."""
    return page.evaluate(
        """(opp) => {
        const n = s => s.normalize('NFD').replace(/[\\u0300-\\u036f]/g,'').toLowerCase();
        const target = n(opp);
        const hits = [];
        document.querySelectorAll('body *').forEach(el => {
          const t = n(el.innerText || '');
          if (!t.includes(target)) return;
          // keep the element if no child also contains the text -> leaf-ish,
          // then climb to a container that looks like an event card/row.
          if ([...el.children].some(c => n(c.innerText||'').includes(target))) return;
          let card = el;
          for (let i = 0; i < 6 && card.parentElement; i++) {
            const p = card.parentElement;
            if ((p.innerText||'').length > 600) break;
            card = p;
          }
          const links = [...card.querySelectorAll('a,button')]
             .map(a => (a.innerText||a.value||'').trim() + ' -> ' + (a.href||''));
          hits.push(card.innerText.trim() + '\\n[LINKS] ' + links.join(' | '));
        });
        return [...new Set(hits)];
      }""",
        OPPONENT,
    )


def classify(block: str) -> str:
    t = norm(block)
    if any(w in t for w in SOLD_OUT_WORDS):
        return "SOLD_OUT"
    if any(w in t for w in SOON_WORDS):
        return "LISTED_NOT_ON_SALE"
    links = t.split("[links]", 1)[1] if "[links]" in t else ""
    if links.strip() and any(w in links for w in BUY_WORDS):
        return "ON_SALE"
    return "LISTED_UNKNOWN"


def run_check(show: bool) -> dict:
    from playwright.sync_api import sync_playwright

    SNAP_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not show)
        ctx = browser.new_context(
            locale="en-GB",
            user_agent=("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/131.0 Safari/537.36"),
            viewport={"width": 1366, "height": 900},
        )
        page = ctx.new_page()
        page.goto(URL, wait_until="domcontentloaded", timeout=90_000)
        if not pass_queue(page):
            page.screenshot(path=str(SNAP_DIR / f"{stamp}-queue-timeout.png"))
            browser.close()
            return {"status": "QUEUE_TIMEOUT", "detail": ""}
        try:
            page.wait_for_load_state("networkidle", timeout=45_000)
        except Exception:
            pass
        page.wait_for_timeout(3_000)

        body = page.inner_text("body")
        blocks = find_match_blocks(page)
        page.screenshot(path=str(SNAP_DIR / f"{stamp}.png"), full_page=True)
        (SNAP_DIR / f"{stamp}.txt").write_text(body)
        final_url = page.url
        browser.close()

    if not blocks:
        # Sanity check: did we actually get an event list?
        looks_ok = len(body) > 200
        return {"status": "NOT_LISTED" if looks_ok else "PAGE_EMPTY",
                "detail": body[:500], "url": final_url}
    statuses = [classify(b) for b in blocks]
    order = ["ON_SALE", "LISTED_UNKNOWN", "LISTED_NOT_ON_SALE", "SOLD_OUT"]
    best = min(statuses, key=order.index)
    return {"status": best, "detail": blocks[statuses.index(best)][:800],
            "url": final_url}


# ------------------------------------------------------------------ main ----
MESSAGES = {
    "ON_SALE": "🎟️ Tickets look ON SALE — go buy now!",
    "LISTED_UNKNOWN": "Match is listed on the site — check if you can buy.",
    "LISTED_NOT_ON_SALE": "Match is listed but not on sale yet.",
    "SOLD_OUT": "Match is listed but appears SOLD OUT.",
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="ignore pacing")
    ap.add_argument("--show", action="store_true", help="visible browser")
    ap.add_argument("--report", action="store_true",
                    help="always send the result of this check")
    ap.add_argument("--test-notify", action="store_true",
                    help="send a test notification and exit")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(LOG_FILE), logging.StreamHandler()])
    load_env()

    if args.test_notify:
        ok = notify("Málaga ticket watcher", "Test notification — alerts work.")
        return 0 if ok else 1

    state = load_state()
    if not due(state, args.force):
        return 0

    try:
        result = run_check(args.show)
    except Exception as e:
        log.exception("Check failed")
        result = {"status": "ERROR", "detail": str(e)}

    prev = state.get("status")
    status = result["status"]
    log.info("Status: %s (previous: %s)", status, prev)
    if result.get("detail") and status not in ("NOT_LISTED", "PAGE_EMPTY"):
        log.info("Detail: %s", result["detail"].replace("\n", " / "))

    delivered = True
    if args.report:
        delivered = notify(f"Málaga CF vs {OPPONENT}", "Manual check: " + MESSAGES.get(
            status, "not listed yet." if status == "NOT_LISTED"
            else f"the check failed ({status})."), result.get("url", URL))
    elif status in MESSAGES and status != prev:
        delivered = notify(f"Málaga CF vs {OPPONENT}", MESSAGES[status], result.get("url", URL))
    elif status == "ON_SALE":
        # keep nagging every run while it's on sale and not acknowledged
        if not (BASE / "ACK").exists():
            notify(f"Málaga CF vs {OPPONENT}", MESSAGES[status] +
                   " (create file ACK to silence)", result.get("url", URL))

    # repeated technical failures -> tell the user once
    fails = state.get("consecutive_failures", 0)
    fails = fails + 1 if status in ("ERROR", "QUEUE_TIMEOUT", "PAGE_EMPTY") else 0
    if fails == 3:
        notify("Málaga ticket watcher", f"3 failed checks in a row ({status}). See watcher.log.")

    # If the alert was not delivered, keep the old status so the next run retries.
    if delivered and status not in ("ERROR", "QUEUE_TIMEOUT", "PAGE_EMPTY"):
        state["status"] = status
    state.update(last_check=datetime.now().isoformat(timespec="seconds"),
                 last_result=status, consecutive_failures=fails)
    save_state(state)
    return 0 if delivered else 1


if __name__ == "__main__":
    sys.exit(main())
