#!/usr/bin/env python3
"""
Runs once inside GitHub Actions: opens Axon, presses «ایجاد جلسه جدید», reads the room link and
writes it ENCRYPTED to result/result.bin. The workflow uploads that file as an artifact and
WordPress downloads it, so GitHub never needs to connect to the website.

Environment: SESSION_ID, REQUEST_ID, KNOL_SECRET (required);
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
import struct
import tempfile
import time
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright


def env(name, default=""):
    value = os.environ.get(name, "")
    return value if value.strip() else default


SESSION_ID = env("SESSION_ID")
REQUEST_ID = env("REQUEST_ID")
SECRET = env("KNOL_SECRET")
AXON_URL = env("AXON_URL", "https://meet.axon.me/")
BUTTON_TEXT = env("CREATE_BUTTON_TEXT", "ایجاد جلسه جدید|جلسه جدید|ساخت جلسه|Create new meeting|New meeting|Start a meeting")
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


LOOSE_JS = r"""() => {
  const norm = s => (s || '').replace(/\u064a/g, '\u06cc').replace(/\u0643/g, '\u06a9').replace(/[\u200c\s]+/g, ' ').trim();
  const items = [...document.querySelectorAll('button,a,[role=button],input[type=button],input[type=submit]')]
    .filter(e => e.offsetParent !== null);
  const hit = items.find(e => { const t = norm(e.innerText || e.value || e.getAttribute('aria-label'));
    return t.length < 40 && /(ایجاد|ساخت|شروع).*(جلسه|اتاق)|(جلسه|اتاق) ?(ی )?جدید/.test(t); });
  if (hit) hit.click();
  return !!hit;
}"""


def click_loose(page):
    """Matches Persian labels despite Arabic ي/ك, half-spaces or slightly different wording."""
    for frame in page.frames:
        try:
            if frame.evaluate(LOOSE_JS):
                return True
        except Exception:
            continue
    return False


def visible_buttons(page):
    try:
        texts = page.eval_on_selector_all("button,a,[role=button]", "els => els.map(e => (e.innerText || e.getAttribute('aria-label') || '').trim()).filter(Boolean)")
        return " / ".join(texts[:20])
    except Exception:
        return ""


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
            extra_http_headers={"Accept-Language": "fa-IR,fa;q=0.9,en;q=0.6"},
            storage_state=storage_path,
            permissions=["clipboard-read", "clipboard-write", "camera", "microphone"],
        )
        page = context.new_page()
        page.set_default_timeout(TIMEOUT * 1000)
        try:
            page.goto(AXON_URL, wait_until="domcontentloaded")
            try:
                page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass
            labels = [t.strip() for t in BUTTON_TEXT.split("|") if t.strip()]
            clicked = False
            end_wait = time.time() + TIMEOUT
            while time.time() < end_wait and not clicked:  # single-page apps render late: keep looking
                for label in labels:
                    for locator in (
                        page.get_by_role("button", name=label),
                        page.get_by_role("link", name=label),
                        page.get_by_text(label, exact=False),
                    ):
                        try:
                            if locator.count() and locator.first.is_visible():
                                locator.first.click()
                                clicked = True
                                break
                        except Exception:
                            continue
                    if clicked:
                        break
                if not clicked:
                    clicked = click_loose(page)
                if not clicked:
                    page.wait_for_timeout(700)
            if not clicked:
                raise RuntimeError("دکمهٔ ساخت جلسه پیدا نشد. صفحه: %s | عنوان: %s | دکمه‌ها: %s | متن: %s" % (page.url, page.title(), visible_buttons(page), " ".join((page.inner_text("body") or "").split())[:300]))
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


def encrypt(plain, secret):
    enc = hmac.new(secret, b"knol-enc", hashlib.sha256).digest()
    mac = hmac.new(secret, b"knol-mac", hashlib.sha256).digest()
    nonce = os.urandom(16)
    out = bytearray()
    for i in range(0, len(plain), 32):
        block = hmac.new(enc, nonce + struct.pack(">I", i // 32), hashlib.sha256).digest()
        out.extend(a ^ b for a, b in zip(plain[i:i + 32], block))
    body = b"KNR1" + nonce + bytes(out)
    return body + hmac.new(mac, body, hashlib.sha256).digest()


def report(url="", meeting_id="", error=""):
    data = {"session_id": int(SESSION_ID), "request_id": REQUEST_ID, "url": url, "meeting_id": meeting_id, "error": error, "ts": int(time.time())}
    os.makedirs("result", exist_ok=True)
    with open(os.path.join("result", "result.bin"), "wb") as fh:
        fh.write(encrypt(json.dumps(data).encode(), SECRET.encode()))


def main():
    if not (SESSION_ID and REQUEST_ID and SECRET):
        sys.exit("SESSION_ID, REQUEST_ID and the KNOL_SECRET secret are required.")
    try:
        url, mid = create_meeting()
    except Exception as exc:
        print("creation failed:", str(exc)[:900], flush=True)
        report(error=str(exc)[:600])
        sys.exit(1)
    report(url=url, meeting_id=mid)
    print("room created (the link is not logged; it is in the encrypted result)")


if __name__ == "__main__":
    main()
