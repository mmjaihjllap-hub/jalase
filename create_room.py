#!/usr/bin/env python3
"""
Runs once inside GitHub Actions: opens Axon, presses «ایجاد جلسه جدید», reads the room link and
sends it to WordPress (signed with HMAC-SHA256 so nobody else can post links).

Environment: SESSION_ID, CALLBACK_URL, KNOL_SECRET (required);
AXON_URL, CREATE_BUTTON_TEXT, ROOM_URL_REGEX, BASE_PATHS_IGNORED, AXON_STORAGE_STATE_B64,
HEADLESS, SHOT_DIR, TIMEOUT_SECONDS (optional).
"""
import base64
import hashlib
import hmac
import json
import os
import re
import sys
import tempfile
import time
import urllib.request
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright


def env(name, default=""):
    value = os.environ.get(name, "")
    return value if value.strip() else default


SESSION_ID = env("SESSION_ID")
CALLBACK = env("CALLBACK_URL")
SECRET = env("KNOL_SECRET")
AXON_URL = env("AXON_URL", "https://meet.axon.me/")
BUTTON_TEXT = env("CREATE_BUTTON_TEXT", "ایجاد جلسه جدید")
ROOM_RE = re.compile(env("ROOM_URL_REGEX", r"^https://meet\.axon\.me/.+"))
IGNORED = [p.strip() for p in env("BASE_PATHS_IGNORED").split(",") if p.strip()]
HEADLESS = env("HEADLESS", "1") != "0"
SHOT_DIR = env("SHOT_DIR", "shots")
TIMEOUT = int(env("TIMEOUT_SECONDS", "40"))


def is_room(url):
    if not url or url.rstrip("/") == AXON_URL.rstrip("/") or not ROOM_RE.match(url):
        return False
    path = urlparse(url).path or "/"
    return path != "/" and path not in IGNORED


def find_room_link(page):
    if is_room(page.url):
        return page.url.split("#")[0]
    found = page.evaluate(
        """(re) => {
            const rx = new RegExp(re.replace(/^\\^/, ''), 'i');
            const grab = (s) => (s || '').match(/https?:\\/\\/[^\\s"'<>]+/g) || [];
            const pool = [];
            document.querySelectorAll('input,textarea').forEach(e => pool.push(...grab(e.value)));
            document.querySelectorAll('a[href]').forEach(a => pool.push(a.href));
            pool.push(...grab(document.body.innerText));
            return pool.filter(u => rx.test(u));
        }""",
        ROOM_RE.pattern,
    )
    for candidate in found or []:
        if is_room(candidate):
            return candidate.split("#")[0]
    return None


def read_clipboard_link(page):
    for label in ("کپی لینک", "کپی", "Copy link", "Copy"):
        btn = page.get_by_role("button", name=re.compile(label)).first
        try:
            if btn.count() and btn.is_visible():
                btn.click(timeout=2000)
                text = page.evaluate("navigator.clipboard.readText()")
                m = re.search(r"https?://\S+", text or "")
                if m and is_room(m.group(0)):
                    return m.group(0).split("#")[0]
        except Exception:
            continue
    return None


def create_meeting():
    storage_path = None
    b64 = env("AXON_STORAGE_STATE_B64")
    if b64:
        fd, storage_path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "wb") as fh:
            fh.write(base64.b64decode(b64))
    os.makedirs(SHOT_DIR, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=HEADLESS)
        context = browser.new_context(
            locale="fa-IR",
            storage_state=storage_path,
            permissions=["clipboard-read", "clipboard-write", "camera", "microphone"],
        )
        page = context.new_page()
        page.set_default_timeout(TIMEOUT * 1000)
        try:
            page.goto(AXON_URL, wait_until="domcontentloaded")
            clicked = False
            for locator in (
                page.get_by_role("button", name=BUTTON_TEXT),
                page.get_by_role("link", name=BUTTON_TEXT),
                page.get_by_text(BUTTON_TEXT, exact=False),
            ):
                try:
                    if locator.count():
                        locator.first.click()
                        clicked = True
                        break
                except Exception:
                    continue
            if not clicked:
                raise RuntimeError("دکمهٔ «%s» در صفحهٔ آکسون پیدا نشد." % BUTTON_TEXT)
            deadline = time.time() + TIMEOUT
            link = None
            while time.time() < deadline and not link:
                page.wait_for_timeout(500)
                link = find_room_link(page)
            link = link or read_clipboard_link(page)
            if not link:
                raise RuntimeError("پس از ساخت جلسه، لینک اتاق پیدا نشد.")
            tail = [x for x in urlparse(link).path.split("/") if x]
            return link, (tail[-1] if tail else "")
        except Exception:
            try:
                page.screenshot(path=os.path.join(SHOT_DIR, "fail-%d.png" % int(time.time())), full_page=True)
            except Exception:
                pass
            raise
        finally:
            context.close()
            browser.close()
            if storage_path:
                os.unlink(storage_path)


def report(url="", meeting_id="", error=""):
    ts = int(time.time())
    message = "%s|%s|%s|%d" % (SESSION_ID, url, error, ts)
    sig = hmac.new(SECRET.encode(), message.encode(), hashlib.sha256).hexdigest()
    body = json.dumps({"session_id": int(SESSION_ID), "url": url, "meeting_id": meeting_id, "error": error, "ts": ts, "sig": sig}).encode()
    last = None
    for attempt in range(4):
        try:
            req = urllib.request.Request(CALLBACK, data=body, headers={"Content-Type": "application/json", "User-Agent": "knol-axon-action"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                print("WordPress answered", resp.status)
                return
        except Exception as exc:  # retry: shared hosts can be slow or briefly unavailable
            last = exc
            print("callback attempt %d failed: %s" % (attempt + 1, exc))
            time.sleep(5 * (attempt + 1))
    raise SystemExit("Could not reach WordPress: %s" % last)


def main():
    if not (SESSION_ID and CALLBACK and SECRET):
        sys.exit("SESSION_ID, CALLBACK_URL and KNOL_SECRET are required.")
    try:
        url, mid = create_meeting()
    except Exception as exc:
        print("creation failed:", str(exc)[:200])
        report(error=str(exc)[:250])
        sys.exit(1)
    print("room created (link is not logged; it was sent to WordPress)")
    report(url=url, meeting_id=mid)


if __name__ == "__main__":
    main()
