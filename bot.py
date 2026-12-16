#!/usr/bin/env python3
"""
CIEE Connect watcher -> Telegram.

Logs in to beacon.ciee.org, opens Connect > Find a Host, and sends a Telegram
message (with the employer's full profile text) whenever a new host appears.

Settings come from environment variables (or a .env file next to this script):
  BEACON_USERNAME, BEACON_PASSWORD, BEACON_PARTICIPANT_ID,
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
Optional:
  CHECK_INTERVAL_MIN (default 5)   minutes between checks
  RUN_FOR_MIN        (default 0)   stop after N minutes (0 = run forever)
  SEND_EXISTING      (default 0)   1 = on the very first run, send full details
                                   of hosts that are already listed
  HEARTBEAT_HOURS    (default 24)  "still alive" message every N hours (0 = off)
  STATE_FILE         (default state.json)

Usage:
  python bot.py              run the watcher
  python bot.py --once       one check, then exit (good for testing)
  python bot.py --chat-id    print the chat id of whoever messaged your bot
"""
from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent
log = logging.getLogger("ciee-bot")


# ----------------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------------
def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        val = val.strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), val)


load_dotenv(HERE / ".env")

BASE = os.environ.get("BEACON_BASE", "https://beacon.ciee.org").rstrip("/")
TG_API = os.environ.get("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/")


def need(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        sys.exit(f"Missing setting {name}. Add it to .env (or GitHub secrets).")
    return val


def intenv(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


# ----------------------------------------------------------------------------
# Telegram
# ----------------------------------------------------------------------------
class Telegram:
    LIMIT = 4000  # Telegram max is 4096 chars per message

    def __init__(self, token: str, chat_id: str):
        self.url = f"{TG_API}/bot{token}"
        self.chat_id = str(chat_id)

    def send(self, text: str) -> None:
        for chunk in split_message(text, self.LIMIT):
            for attempt in range(3):
                try:
                    r = requests.post(
                        f"{self.url}/sendMessage",
                        json={
                            "chat_id": self.chat_id,
                            "text": chunk,
                            "parse_mode": "HTML",
                            "disable_web_page_preview": True,
                        },
                        timeout=30,
                    )
                    if r.status_code == 429:  # rate limited
                        wait = r.json().get("parameters", {}).get("retry_after", 5)
                        time.sleep(int(wait) + 1)
                        continue
                    if not r.ok:
                        log.error("Telegram error %s: %s", r.status_code, r.text[:300])
                    break
                except requests.RequestException as e:
                    log.warning("Telegram send failed (%s), retrying", e)
                    time.sleep(3)
            time.sleep(0.5)

    def send_photo(self, png: bytes, caption: str) -> None:
        try:
            r = requests.post(
                f"{self.url}/sendPhoto",
                data={"chat_id": self.chat_id, "caption": caption[:1000]},
                files={"photo": ("page.png", png, "image/png")},
                timeout=60,
            )
            if not r.ok:
                log.error("Telegram photo error %s: %s", r.status_code, r.text[:300])
        except requests.RequestException as e:
            log.warning("Telegram photo failed: %s", e)

    def updates(self, offset: int, timeout: int) -> list[dict]:
        try:
            r = requests.get(
                f"{self.url}/getUpdates",
                params={"offset": offset, "timeout": timeout},
                timeout=timeout + 15,
            )
            if r.ok:
                return r.json().get("result", [])
        except requests.RequestException as e:
            log.debug("getUpdates failed: %s", e)
        return []


def split_message(text: str, limit: int) -> list[str]:
    if len(text) <= limit:
        return [text]
    parts, cur = [], ""
    for line in text.split("\n"):
        while len(line) > limit:  # very long single line
            if cur:
                parts.append(cur)
                cur = ""
            parts.append(line[:limit])
            line = line[limit:]
        if len(cur) + len(line) + 1 > limit:
            parts.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        parts.append(cur)
    return parts


def esc(s: str) -> str:
    return html.escape(s or "", quote=False)


# ----------------------------------------------------------------------------
# State
# ----------------------------------------------------------------------------
def load_state(path: Path) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            log.warning("state file unreadable, starting fresh")
    return {"initialized": False, "seen": {}, "tg_offset": 0, "last_heartbeat": 0}


def save_state(path: Path, state: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


# ----------------------------------------------------------------------------
# Parsing a host profile page
# ----------------------------------------------------------------------------
SECTION_NAMES = [
    "CULTURAL OPPORTUNITIES",
    "HOUSING",
    "PROVIDED HOUSING COST",
    "TRANSPORTATION",
    "ABOUT THE COMMUNITY",
    "AVAILABLE JOB INFORMATION",
]


def main_text(page_text: str) -> str:
    """Cut the site header/footer off a profile page's text."""
    t = page_text
    m = re.search(r"save for later", t, re.I)
    if m:
        t = t[m.end():]
    m = re.search(r"\n\s*contact ciee\s*\n", t, re.I)
    if m:
        t = t[: m.start()]
    lines = [ln.rstrip() for ln in t.splitlines()]
    # collapse runs of blank lines
    out, blank = [], False
    for ln in lines:
        if not ln.strip():
            if not blank and out:
                out.append("")
            blank = True
        else:
            out.append(ln.strip())
            blank = False
    return "\n".join(out).strip()


def split_sections(text: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {"_intro": []}
    cur = "_intro"
    for ln in text.splitlines():
        key = ln.strip().upper()
        if key in SECTION_NAMES:
            cur = key
            sections.setdefault(cur, [])
            continue
        if ln.strip():
            sections.setdefault(cur, []).append(ln.strip())
    return sections


def format_jobs(lines: list[str]) -> list[str]:
    """['Kitchen help', '$11/hour', ...] -> ['Kitchen help — $11/hour', ...]"""
    out, i = [], 0
    while i < len(lines):
        title = lines[i]
        if i + 1 < len(lines) and lines[i + 1].lstrip().startswith("$"):
            out.append(f"{title} — {lines[i + 1].strip()}")
            i += 2
        else:
            out.append(title)
            i += 1
    return out


def build_messages(host: dict, profile_text: str, url: str, header: str) -> list[str]:
    body = main_text(profile_text)
    sec = split_sections(body)
    name = host.get("name") or "New host"
    location = host.get("location") or ""

    summary = [f"<b>{esc(header)}</b>", "", f"🏢 <b>{esc(name)}</b>"]
    if location:
        summary.append(f"📍 {esc(location)}")

    jobs = format_jobs(sec.get("AVAILABLE JOB INFORMATION", []))
    if jobs:
        summary += ["", "💼 <b>Jobs</b>"] + [f"• {esc(j)}" for j in jobs]

    housing = sec.get("HOUSING", []) + sec.get("PROVIDED HOUSING COST", [])
    if housing:
        summary += ["", "🏠 <b>Housing</b>"] + [f"• {esc(h)}" for h in housing]

    transport = sec.get("TRANSPORTATION", [])
    if transport:
        summary += ["", "🚶 <b>Transportation</b>"] + [f"• {esc(t)}" for t in transport]

    summary += ["", f'🔗 <a href="{esc(url)}">Open on CIEE Connect</a>']

    msgs = ["\n".join(summary)]
    if body:
        msgs.append(f"📄 <b>Full employer text — {esc(name)}</b>\n\n{esc(body)}")
    return msgs


# ----------------------------------------------------------------------------
# Browser work
# ----------------------------------------------------------------------------
class LoginError(Exception):
    pass


class Beacon:
    def __init__(self, page, username: str, password: str, participant_id: str):
        self.page = page
        self.username = username
        self.password = password
        self.find_url = f"{BASE}/participant/{participant_id}/connect/find-a-host"

    # -- helpers -------------------------------------------------------------
    def _on_login_page(self) -> bool:
        return "/login" in self.page.url

    def _dismiss_popups(self) -> None:
        for name in ("Agree and Dismiss", "Ok"):
            try:
                btn = self.page.get_by_role("button", name=name, exact=True)
                if btn.count() and btn.first.is_visible():
                    btn.first.click(timeout=2000)
            except Exception:
                pass
        try:
            link = self.page.get_by_text("Agree and Dismiss", exact=True)
            if link.count() and link.first.is_visible():
                link.first.click(timeout=2000)
        except Exception:
            pass

    def login(self) -> None:
        p = self.page
        log.info("Logging in")
        p.goto(f"{BASE}/login/", wait_until="domcontentloaded")
        pw = p.locator('input[type="password"]').first
        pw.wait_for(state="visible", timeout=45000)
        self._dismiss_popups()
        user = p.locator(
            'input[type="text"]:visible, input[type="email"]:visible, input:not([type]):visible'
        ).first
        user.fill(self.username)
        pw.fill(self.password)
        btn = p.get_by_role("button", name=re.compile(r"log\s*in", re.I))
        if btn.count():
            btn.first.click()
        else:
            pw.press("Enter")
        try:
            p.wait_for_function(
                "() => !location.pathname.startsWith('/login')", timeout=45000
            )
        except Exception:
            raise LoginError(
                "Could not log in to CIEE Beacon. Check BEACON_USERNAME / BEACON_PASSWORD."
            )
        log.info("Logged in")

    def _goto_authed(self, url: str, ready_js: str) -> None:
        """Open url; if the site bounces us to /login, log in and retry once."""
        p = self.page
        for attempt in range(2):
            p.goto(url, wait_until="domcontentloaded")
            js = f"() => location.pathname.startsWith('/login') || ({ready_js})"
            p.wait_for_function(js, timeout=60000)
            if self._on_login_page():
                if attempt == 0:
                    self.login()
                    continue
                raise LoginError("Still on the login page after logging in.")
            self._dismiss_popups()
            return

    def debug_snapshot(self) -> tuple[bytes | None, str, str]:
        """What the browser sees right now: screenshot, address, start of the text."""
        p = self.page
        png, url, text = None, "", ""
        try:
            url = p.url
            text = p.inner_text("body", timeout=5000)
        except Exception:
            pass
        try:
            png = p.screenshot(full_page=False, timeout=15000)
        except Exception:
            pass
        text = re.sub(r"\n\s*\n+", "\n", text).strip()
        return png, url, text[:600]

    # -- the two pages we read -----------------------------------------------
    def list_hosts(self) -> list[dict]:
        p = self.page
        self._goto_authed(
            self.find_url,
            "document.querySelector('a[href*=\"/host-profile/\"]') || "
            "/\\(\\s*\\d+\\s+match/i.test(document.body.innerText)",
        )
        # The match count can render before the cards do; wait for the cards.
        try:
            p.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        m = re.search(r"\(\s*(\d+)\s+match", p.inner_text("body"), re.I)
        expected = int(m.group(1)) if m else 0
        if expected:
            try:
                p.wait_for_function(
                    f"() => document.querySelectorAll('a[href*=\"/host-profile/\"]').length >= {expected}",
                    timeout=20000,
                )
            except Exception:
                log.warning("Expected %s hosts but fewer rendered", expected)
        p.wait_for_timeout(1500)

        raw = p.eval_on_selector_all(
            'a[href*="/host-profile/"]',
            "els => els.map(a => ({href: a.getAttribute('href'), text: a.innerText}))",
        )
        hosts: dict[str, dict] = {}
        for item in raw:
            mm = re.search(r"/host-profile/(\d+)", item.get("href") or "")
            if not mm:
                continue
            hid = mm.group(1)
            lines = [l.strip() for l in (item.get("text") or "").splitlines() if l.strip()]
            entry = hosts.setdefault(hid, {"id": hid, "href": item["href"], "name": "", "location": ""})
            if lines and not entry["name"]:
                entry["name"] = lines[0]
                entry["location"] = lines[1] if len(lines) > 1 else ""
        log.info("Found %d host(s) (page says %s matches)", len(hosts), expected or "?")
        return list(hosts.values())

    def host_profile_text(self, href: str) -> tuple[str, str]:
        url = href if href.startswith("http") else BASE + href
        self._goto_authed(
            url,
            "/available job information|housing|transportation/i.test(document.body.innerText)",
        )
        try:
            self.page.wait_for_load_state("networkidle", timeout=10000)
        except Exception:
            pass
        self.page.wait_for_timeout(1000)
        return url, self.page.inner_text("body")


# ----------------------------------------------------------------------------
# Main logic
# ----------------------------------------------------------------------------
def now_ts() -> int:
    return int(time.time())


def check_once(beacon: Beacon, tg: Telegram, state: dict, state_path: Path) -> None:
    hosts = beacon.list_hosts()
    seen: dict = state["seen"]

    if not state.get("initialized"):
        send_existing = os.environ.get("SEND_EXISTING", "0") == "1"
        lines = [
            "✅ <b>CIEE Connect bot is running</b>",
            f"Right now there are {len(hosts)} host(s) on your Find a Host page:",
        ] + [f"• {esc(h['name'])} — {esc(h['location'])}" for h in hosts]
        lines.append("\nI'll message you as soon as a new one appears.")
        tg.send("\n".join(lines))
        for h in hosts:
            if send_existing:
                url, text = beacon.host_profile_text(h["href"])
                for msg in build_messages(h, text, url, "Current offer on CIEE Connect"):
                    tg.send(msg)
            seen[h["id"]] = {"name": h["name"], "location": h["location"], "first_seen": now_ts()}
        state["initialized"] = True
        save_state(state_path, state)
        return

    new = [h for h in hosts if h["id"] not in seen]
    for h in new:
        log.info("NEW host %s: %s", h["id"], h["name"])
        try:
            url, text = beacon.host_profile_text(h["href"])
        except LoginError:
            raise
        except Exception as e:
            log.warning("Could not open profile %s: %s", h["id"], e)
            url, text = BASE + h["href"], ""
        for msg in build_messages(h, text, url, "🆕 New offer on CIEE Connect!"):
            tg.send(msg)
        seen[h["id"]] = {"name": h["name"], "location": h["location"], "first_seen": now_ts()}
        save_state(state_path, state)  # save after each so a crash never re-sends

    state["last_count"] = len(hosts)
    state["last_check"] = now_ts()
    save_state(state_path, state)


def handle_commands(tg: Telegram, state: dict, wait_s: int) -> None:
    """Long-poll Telegram while waiting, answering /status and /list."""
    updates = tg.updates(state.get("tg_offset", 0), timeout=max(1, min(wait_s, 50)))
    for u in updates:
        state["tg_offset"] = u["update_id"] + 1
        msg = u.get("message") or {}
        if str(msg.get("chat", {}).get("id")) != tg.chat_id:
            continue  # ignore strangers
        cmd = (msg.get("text") or "").strip().split("@")[0].lower()
        if cmd in ("/status", "/start"):
            last = state.get("last_check")
            when = (
                datetime.fromtimestamp(last, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                if last else "not yet"
            )
            tg.send(
                f"🟢 Watching CIEE Connect.\nLast check: {when}\n"
                f"Hosts on the page: {state.get('last_count', '?')}\n"
                f"Hosts seen in total: {len(state.get('seen', {}))}\n\n"
                "Commands: /status, /list"
            )
        elif cmd == "/list":
            seen = state.get("seen", {})
            if not seen:
                tg.send("No hosts seen yet.")
            else:
                rows = sorted(seen.values(), key=lambda x: x.get("first_seen", 0))
                tg.send("📋 <b>Hosts seen so far</b>\n" + "\n".join(
                    f"• {esc(r['name'])} — {esc(r['location'])}" for r in rows))


def run(once: bool) -> None:
    from playwright.sync_api import sync_playwright

    username = need("BEACON_USERNAME")
    password = need("BEACON_PASSWORD")
    pid = need("BEACON_PARTICIPANT_ID")
    tg = Telegram(need("TELEGRAM_BOT_TOKEN"), need("TELEGRAM_CHAT_ID"))
    interval = max(1, intenv("CHECK_INTERVAL_MIN", 5)) * 60
    run_for = intenv("RUN_FOR_MIN", 0) * 60
    heartbeat = intenv("HEARTBEAT_HOURS", 24) * 3600
    state_path = Path(os.environ.get("STATE_FILE", HERE / "state.json"))
    state = load_state(state_path)
    save_state(state_path, state)
    started = time.time()
    failures = 0
    warned = False
    login_failed = False
    diag_sent = False

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=True, executable_path=os.environ.get("CHROME_PATH") or None
        )

        def new_session():
            ctx = browser.new_context(viewport={"width": 1280, "height": 900}, locale="en-US")
            ctx.set_default_timeout(45000)
            return ctx, Beacon(ctx.new_page(), username, password, pid)

        ctx, beacon = new_session()
        while True:
            try:
                check_once(beacon, tg, state, state_path)
                if warned:
                    tg.send("✅ CIEE bot is working again.")
                failures, warned, login_failed = 0, False, False
            except LoginError as e:
                failures += 1
                login_failed = True
                log.error("%s", e)
                if not warned:
                    tg.send(f"⚠️ CIEE bot: {esc(str(e))}")
                    warned = True
            except Exception as e:
                failures += 1
                log.exception("Check failed")
                if not diag_sent:  # once per run: show the user what the bot saw
                    diag_sent = True
                    png, url, text = beacon.debug_snapshot()
                    log.info("Page at failure: %s\n%s", url, text)
                    caption = (
                        f"🔍 CIEE bot couldn't read the page.\nAddress: {url}\n"
                        f"Error: {str(e).splitlines()[0][:200]}\n\nPage text:\n{text[:500]}"
                    )
                    if png:
                        tg.send_photo(png, caption)
                    else:
                        tg.send(esc(caption))
                if failures >= 3 and not warned:
                    tg.send(
                        "⚠️ CIEE bot has failed 3 checks in a row "
                        f"(site down or changed?).\n<code>{esc(str(e))[:500]}</code>"
                    )
                    warned = True
                try:  # fresh browser session after an error
                    ctx.close()
                except Exception:
                    pass
                ctx, beacon = new_session()

            if heartbeat and state.get("initialized") and now_ts() - state.get("last_heartbeat", 0) >= heartbeat:
                if state.get("last_heartbeat"):
                    tg.send(f"💤 Still watching. {state.get('last_count', '?')} host(s) on the page, nothing new.")
                state["last_heartbeat"] = now_ts()
                save_state(state_path, state)

            if once:
                break
            # back off after errors; wait 30 min after a failed login so the
            # account is not locked by repeated wrong-password attempts
            if login_failed:
                delay = max(interval, 30 * 60)
            else:
                delay = interval * (2 if failures >= 3 else 1)
            next_check = time.time() + delay
            if run_for and next_check - started > run_for:
                log.info("RUN_FOR_MIN reached, exiting")
                break
            while (left := next_check - time.time()) > 1:
                t0 = time.time()
                handle_commands(tg, state, int(left))
                save_state(state_path, state)
                if time.time() - t0 < 2:  # Telegram unreachable: don't spin
                    time.sleep(min(10, max(0, next_check - time.time())))

        try:
            ctx.close()
        finally:
            browser.close()


def print_chat_ids() -> None:
    token = need("TELEGRAM_BOT_TOKEN")
    r = requests.get(f"{TG_API}/bot{token}/getUpdates", timeout=30)
    data = r.json()
    if not data.get("ok"):
        sys.exit(f"Telegram said: {data}")
    chats = {}
    for u in data.get("result", []):
        chat = (u.get("message") or {}).get("chat")
        if chat:
            chats[chat["id"]] = chat.get("username") or chat.get("first_name") or ""
    if not chats:
        print("No messages yet. Open your bot in Telegram, press Start (or send 'hi'), then run this again.")
    for cid, name in chats.items():
        print(f"TELEGRAM_CHAT_ID={cid}   ({name})")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--once", action="store_true", help="run one check and exit")
    ap.add_argument("--chat-id", action="store_true", help="show your Telegram chat id")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(
        level=logging.DEBUG if a.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    if a.chat_id:
        print_chat_ids()
    else:
        run(a.once)


if __name__ == "__main__":
    main()
