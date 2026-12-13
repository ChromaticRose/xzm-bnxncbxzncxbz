"""
Watches the Rooster Teeth "Official News" forum and posts new entries to Discord.

Uses Playwright (headless Chromium) because the site sits behind a JavaScript
bot-challenge that plain HTTP clients (requests/curl) cannot pass.

Also acts as its own watchdog:
- Retries transient fetch errors with backoff.
- Sends a heartbeat to Discord every HEARTBEAT_DAYS during quiet periods.
- Sends a warning if the page can't be parsed, with debug info in the log.

Run manually or via GitHub Actions (see .github/workflows/forum-check.yml).
State is kept in posts_state.json, which the workflow commits back to the repo.
"""

import datetime as dt
import json
import os
import sys
import time

from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

FORUM_URL = "https://roosterteeth.com/community/forum/rt-official-news?sort=new"
SITE = "https://roosterteeth.com"
FORUM_PATH = "/community/forum/rt-official-news"
STATE_FILE = "posts_state.json"
DEBUG_FILE = "debug_last_page.html"   # written on failure to aid diagnosis
MAX_STORED_POSTS = 100
EMBED_COLOR = 0x6D4AFF  # purple

# Fetch behavior
FETCH_ATTEMPTS = 3           # tries before declaring failure
PAGE_LOAD_TIMEOUT_MS = 45000 # per-attempt page load timeout
WAIT_AFTER_LOAD_MS = 5000    # extra settle time for JS/rendering
BASE_BACKOFF_SECONDS = 15    # waits grow: 15s, 30s...

# Send a "still alive" message after this many days with no new posts,
# and again every HEARTBEAT_DAYS after that.
HEARTBEAT_DAYS = 14

WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()

# A realistic desktop browser profile. Playwright's Chromium already sends
# normal browser headers; the UA mainly matters for consistency.
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

SKIP_TITLES = {"news", "rules", "policies", "contact", "discover", "what's happening?!"}


def utcnow():
    return dt.datetime.now(dt.timezone.utc)


def iso(d):
    return d.strftime("%Y-%m-%d")


def days_between(later_iso, earlier_iso):
    try:
        a = dt.date.fromisoformat(later_iso)
        b = dt.date.fromisoformat(earlier_iso)
    except ValueError:
        return None
    return (a - b).days


def clean_title(text, limit=140):
    return " ".join(text.split())[:limit]


def fetch_page_html():
    """Load the forum in headless Chromium and return its rendered HTML."""
    last_exc = None
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    headless=True,
                    args=["--disable-blink-features=AutomationControlled"],
                )
                context = browser.new_context(
                    user_agent=USER_AGENT,
                    viewport={"width": 1366, "height": 900},
                    locale="en-US",
                )
                page = context.new_page()
                page.goto(FORUM_URL, wait_until="domcontentloaded",
                          timeout=PAGE_LOAD_TIMEOUT_MS)
                # Give the challenge (if any) and the app time to finish
                try:
                    page.wait_for_load_state("networkidle", timeout=30000)
                except Exception:
                    pass  # networkidle is best-effort; some sites never settle
                page.wait_for_timeout(WAIT_AFTER_LOAD_MS)
                html = page.content()
                final_url = page.url
                page_title = page.title()
                browser.close()

            print(f"Fetched OK: url={final_url} title={page_title!r} bytes={len(html)}")

            # Detect a stuck challenge page: it's tiny and has no real content
            if "vercel" in html[:2000].lower() and len(html) < 6000:
                raise RuntimeError("Got what looks like a challenge page, not the forum")
            return html

        except Exception as e:
            last_exc = e
            print(f"Attempt {attempt} failed: {e}")
            if attempt < FETCH_ATTEMPTS:
                wait = BASE_BACKOFF_SECONDS * (2 ** (attempt - 1))
                print(f"Waiting {wait}s before retry...")
                time.sleep(wait)
    raise last_exc


def extract_posts(html):
    """Return an ordered list of {"title": ..., "url": ...} dicts, newest first."""
    soup = BeautifulSoup(html, "html.parser")
    posts = []
    seen = set()

    def add(title, url):
        title = clean_title(title)
        key = title.casefold()
        if len(title) < 8 or title.casefold() in SKIP_TITLES or key in seen:
            return
        seen.add(key)
        posts.append({"title": title, "url": url})

    # Strategy 1: anchors that point at a specific post/thread inside this forum
    for a in soup.find_all("a", href=True):
        href = a.get("href", "")
        is_post_link = (
            href.startswith(FORUM_PATH + "/")
            or href.startswith(SITE + FORUM_PATH + "/")
            or href.startswith("/post/")
            or href.startswith(SITE + "/post/")
        )
        if not is_post_link or "?" in href:
            continue

        # Prefer a heading inside the link (the post title); fall back to link text
        heading = a.find(["h1", "h2", "h3", "h4", "h5"])
        title = heading.get_text(" ", strip=True) if heading else a.get_text(" ", strip=True)

        url = href if href.startswith("http") else SITE + href
        add(title, url)

    # Strategy 2 (fallback): if the site's markup changed and no links matched,
    # at least track the headline texts of the page.
    if not posts:
        for h in soup.find_all(["h2", "h3", "h4"]):
            add(h.get_text(" ", strip=True), FORUM_URL)

    return posts


def send_discord(payload):
    if not WEBHOOK_URL:
        print("No DISCORD_WEBHOOK_URL set. Would have sent:", payload)
        return
    import requests
    r = requests.post(WEBHOOK_URL, json=payload, timeout=30)
    r.raise_for_status()


def notify_new_posts(new_posts):
    for i in range(0, len(new_posts), 10):  # Discord allows max 10 embeds/message
        chunk = new_posts[i : i + 10]
        embeds = [
            {
                "title": p["title"][:250],
                "url": p["url"],
                "color": EMBED_COLOR,
                "footer": {"text": "RT Official News watcher"},
            }
            for p in chunk
        ]
        payload = {"embeds": embeds}
        if i == 0:
            payload["content"] = f"<@&658555028432355348> {len(new_posts)} new post(s) in the RT Official News forum"
        send_discord(payload)


def notify_heartbeat(days_idle, checked_at):
    send_discord({
        "content": (
            f" **Watcher heartbeat** — still running. "
            f"No new posts in the last {days_idle} day(s). "
            f"Last successful check: {checked_at} UTC.\n"
            f"_If you ever stop receiving these every ~{HEARTBEAT_DAYS} days during a quiet "
            f"stretch, something broke — check the repo's Actions tab._"
        )
    })


def load_state():
    """Returns (state_dict_or_None). Handles missing or old-format files."""
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE) as f:
            state = json.load(f)
    except (json.JSONDecodeError, OSError):
        return None
    if not isinstance(state, dict) or "posts" not in state:
        return None  # old format (bare list) — treat as corrupt, rebuild baseline
    return state


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)
        f.write("\n")


def dump_debug(html, text_sample_limit=600):
    """Write the full page to debug_last_page.html and print a sample to the log."""
    try:
        with open(DEBUG_FILE, "w") as f:
            f.write(html)
        print(f"Debug: full page saved to {DEBUG_FILE} ({len(html)} bytes)")
    except OSError as e:
        print(f"Debug: could not save debug file: {e}")

    soup = BeautifulSoup(html, "html.parser")
    print(f"Debug: page <title> = {soup.title.string if soup.title else None!r}")
    print(f"Debug: number of <a> links on page = {len(soup.find_all('a'))}")
    headings = [" ".join(h.get_text().split())[:60] for h in soup.find_all(["h1", "h2", "h3", "h4"])][:20]
    print(f"Debug: first headings: {headings}")
    text_sample = " ".join(soup.get_text(" ", strip=True).split())[:text_sample_limit]
    print(f"Debug: first {text_sample_limit} chars of text: {text_sample!r}")


def main():
    html = fetch_page_html()
    current = extract_posts(html)
    now = utcnow()
    today = iso(now)

    if not current:
        msg = ("Could not extract any posts — the page layout may have changed, "
               "or the bot-challenge blocked us.")
        print(msg)
        dump_debug(html)  # show what we actually received
        send_discord({"content": f" {msg}\n(check the run log for debug details)"})
        sys.exit(1)

    state = load_state()
    is_first_run = state is None
    if is_first_run:
        state = {"posts": [], "last_new_post_at": today, "last_heartbeat_at": today}

    known_titles = {p["title"].casefold() for p in state["posts"]}
    new_posts = [p for p in current if p["title"].casefold() not in known_titles]

    if new_posts:
        state["last_new_post_at"] = today
        state["last_heartbeat_at"] = today  # real news replaces any pending heartbeat
    else:
        idle_days = days_between(today, state.get("last_new_post_at", today)) or 0
        since_hb = days_between(today, state.get("last_heartbeat_at", today)) or 0
        if idle_days >= HEARTBEAT_DAYS and since_hb >= HEARTBEAT_DAYS:
            print(f"Sending heartbeat (no new posts in {idle_days} days).")
            notify_heartbeat(idle_days, now.strftime("%Y-%m-%d %H:%M"))
            state["last_heartbeat_at"] = today

    # Persist the freshest snapshot
    state["posts"] = current[:MAX_STORED_POSTS]
    save_state(state)

    if is_first_run:
        print(f"First run: stored {len(current)} posts as baseline. No notification sent.")
        return
    if not new_posts:
        print(f"No new posts ({len(current)} checked).")
        return

    print(f"{len(new_posts)} new post(s):")
    for p in new_posts:
        print(" -", p["title"])
    notify_new_posts(list(reversed(new_posts)))  # oldest first in Discord


if __name__ == "__main__":
    main()
