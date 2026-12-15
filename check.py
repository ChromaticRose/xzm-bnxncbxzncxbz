"""
Watches the Rooster Teeth "Official News" forum AND the RT Store for updates,
posting new entries to Discord.

- Forum is fetched via Playwright (headless Chromium) because the site sits
  behind a JavaScript bot-challenge that plain HTTP clients cannot pass.
- Store is a normal Shopify collection page, fetched with plain requests.

Items on both sources are identified by URL. Run manually or via GitHub Actions
(see .github/workflows/forum-check.yml). State is kept in posts_state.json,
which the workflow commits back to the repo.
"""

import datetime as dt
import json
import os
import re
import sys
import time

import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

# --- Sources -----------------------------------------------------------
FORUM_URL = "https://roosterteeth.com/community/forum/rt-official-news?sort=new"
SITE = "https://roosterteeth.com"
FORUM_PATH = "/community/forum/rt-official-news"
STORE_URL = "https://store.roosterteeth.com/collections/all?sort_by=created-descending"
STORE_SITE = "https://store.roosterteeth.com"
STORE_PRODUCT_PATH = "/products/"

STATE_FILE = "posts_state.json"
DEBUG_FILE = "debug_last_page.html"
MAX_STORED_POSTS = 100
MAX_STORED_PRODUCTS = 200
EMBED_COLOR = 0x6D4AFF  # purple

# --- Fetch behavior ----------------------------------------------------
FETCH_ATTEMPTS = 3
PAGE_LOAD_TIMEOUT_MS = 45000
WAIT_AFTER_LOAD_MS = 5000
BASE_BACKOFF_SECONDS = 15

# Send a "still alive" message after this many days with no new posts AND no
# new products, and again every HEARTBEAT_DAYS after that.
HEARTBEAT_DAYS = 14

# Optional: Discord ID to ping on new posts/products.
# Set "user:<id>" or "role:<id>", e.g. "role:658555028432355348".
MENTION_ID = "role:658555028432355348"

WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

REQUEST_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

SKIP_TITLES = {"news", "rules", "policies", "contact", "discover", "what's happening?!"}

RELATIVE_TIME_RE = re.compile(
    r"\b\d+\s+(?:second|minute|hour|day|week|month|year)s?\s+ago\b"
    r"|^\s*(?:just now|yesterday|today|now)\s*$",
    re.IGNORECASE,
)
PRICE_RE = re.compile(r"\$\s?\d[\d,]*(?:\.\d{1,2})?")
SOLD_OUT_RE = re.compile(r"sold\s*out", re.IGNORECASE)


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


def looks_like_timestamp(text):
    return bool(RELATIVE_TIME_RE.search(text))


def mention_prefix():
    if not MENTION_ID:
        return ""
    kind, _, ident = MENTION_ID.partition(":")
    if kind == "role":
        return f"<@&{ident}> "
    if kind == "user":
        return f"<@{ident}> "
    return ""


# --- Fetching -----------------------------------------------------------

def fetch_forum_html():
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
                try:
                    page.wait_for_load_state("networkidle", timeout=30000)
                except Exception:
                    pass
                page.wait_for_timeout(WAIT_AFTER_LOAD_MS)
                html = page.content()
                final_url = page.url
                page_title = page.title()
                browser.close()

            print(f"Forum fetched OK: url={final_url} title={page_title!r} bytes={len(html)}")
            if "vercel" in html[:2000].lower() and len(html) < 6000:
                raise RuntimeError("Got what looks like a challenge page, not the forum")
            return html

        except Exception as e:
            last_exc = e
            print(f"Forum attempt {attempt} failed: {e}")
            if attempt < FETCH_ATTEMPTS:
                wait = BASE_BACKOFF_SECONDS * (2 ** (attempt - 1))
                print(f"Waiting {wait}s before retry...")
                time.sleep(wait)
    raise last_exc


def fetch_store_html():
    """Fetch the store collection page with plain HTTP (no challenge there)."""
    last_exc = None
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        try:
            resp = requests.get(STORE_URL, headers=REQUEST_HEADERS, timeout=30)
            if resp.status_code in (429,) or 500 <= resp.status_code < 600:
                raise requests.HTTPError(f"{resp.status_code} error", response=resp)
            resp.raise_for_status()
            print(f"Store fetched OK: HTTP {resp.status_code} bytes={len(resp.text)}")
            return resp.text
        except requests.RequestException as e:
            last_exc = e
            print(f"Store attempt {attempt} failed: {e}")
            if attempt < FETCH_ATTEMPTS:
                wait = BASE_BACKOFF_SECONDS * (2 ** (attempt - 1))
                print(f"Waiting {wait}s before retry...")
                time.sleep(wait)
    raise last_exc


# --- Extraction ----------------------------------------------------------

def _merge_candidate(candidates, key, entry):
    existing = candidates.get(key)
    if existing is None:
        candidates[key] = entry
    elif len(entry["title"]) > len(existing["title"]):
        existing["title"] = entry["title"]  # keep position, richer text


def extract_posts(html):
    """Forum posts, newest first, deduplicated by post URL."""
    soup = BeautifulSoup(html, "html.parser")
    candidates = {}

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

        heading = a.find(["h1", "h2", "h3", "h4", "h5"])
        title = heading.get_text(" ", strip=True) if heading else a.get_text(" ", strip=True)
        title = clean_title(title)
        if len(title) < 8 or title.casefold() in SKIP_TITLES or looks_like_timestamp(title):
            continue

        url = href if href.startswith("http") else SITE + href
        _merge_candidate(candidates, url.casefold(),
                         {"title": title, "url": url})

    # Fallback: markup changed — track headline texts instead
    if not candidates:
        for h in soup.find_all(["h2", "h3", "h4"]):
            text = clean_title(h.get_text(" ", strip=True))
            if len(text) >= 8 and text.casefold() not in SKIP_TITLES:
                _merge_candidate(candidates, "title:" + text.casefold(),
                                 {"title": text, "url": FORUM_URL})

    return list(candidates.values())


def extract_products(html):
    """Store products, deduplicated by product URL."""
    soup = BeautifulSoup(html, "html.parser")
    candidates = {}

    for a in soup.find_all("a", href=True):
        href = a.get("href", "")
        if STORE_PRODUCT_PATH not in href:
            continue
        # Normalize to full URL and drop query/fragment for identity
        if href.startswith("http"):
            url = href
        else:
            url = STORE_SITE + (href if href.startswith("/") else "/" + href)
        base_url = url.split("?")[0].split("#")[0]

        # Prefer a real heading inside the link (the product name)
        heading = a.find(["h1", "h2", "h3", "h4", "h5"])
        if heading:
            title = clean_title(heading.get_text(" ", strip=True))
        else:
            # Strip "Sold Out" badges and prices from raw link text
            title = SOLD_OUT_RE.sub("", a.get_text(" ", strip=True))
            title = clean_title(PRICE_RE.sub("", title))

        if len(title) < 3:
            continue
        _merge_candidate(candidates, base_url.casefold(),
                         {"title": title, "url": base_url})

    return list(candidates.values())


# --- Discord -------------------------------------------------------------

def send_discord(payload):
    if not WEBHOOK_URL:
        print("No DISCORD_WEBHOOK_URL set. Would have sent:", payload)
        return
    r = requests.post(WEBHOOK_URL, json=payload, timeout=30)
    r.raise_for_status()


def _notify_group(new_items, content_line, footer):
    for i in range(0, len(new_items), 10):  # Discord allows max 10 embeds/message
        chunk = new_items[i : i + 10]
        embeds = [
            {
                "title": p["title"][:250],
                "url": p["url"],
                "color": EMBED_COLOR,
                "footer": {"text": footer},
            }
            for p in chunk
        ]
        payload = {"embeds": embeds, "allowed_mentions": {"parse": ["users", "roles"]}}
        if i == 0:
            payload["content"] = content_line
        send_discord(payload)


def notify_new_posts(new_posts):
    _notify_group(new_posts,
                  f"{mention_prefix()}{len(new_posts)} new post(s) in the RT Official News forum",
                  "RT Official News watcher")


def notify_new_products(new_products):
    _notify_group(new_products,
                  f"{mention_prefix()}{len(new_products)} new product(s) added to the RT Store",
                  "RT Store watcher")


def notify_heartbeat(days_idle, checked_at):
    send_discord({
        "content": (
            f" **Watcher heartbeat** — still running. "
            f"No new posts or products in the last {days_idle} day(s). "
            f"Last successful check: {checked_at} UTC.\n"
            f"_If you ever stop receiving these every ~{HEARTBEAT_DAYS} days during a quiet "
            f"stretch, something broke — check the repo's Actions tab._"
        )
    })


# --- State ----------------------------------------------------------------

def item_key(item, fallback_url):
    url = item.get("url", "")
    if url and url != fallback_url:
        return url.casefold()
    return "title:" + item["title"].casefold()


def post_key(p):
    return item_key(p, FORUM_URL)


def product_key(p):
    return item_key(p, "")


def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE) as f:
            state = json.load(f)
    except (json.JSONDecodeError, OSError):
        return None
    if not isinstance(state, dict) or "posts" not in state:
        return None
    return state


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)
        f.write("\n")


def carry_forward_first_seen(old_items, key_func, new_items, now_iso):
    prev = {}
    for item in old_items:
        prev.setdefault(key_func(item), item.get("first_seen"))
    return [
        {
            "title": item["title"],
            "url": item["url"],
            "first_seen": prev.get(key_func(item)) or now_iso,
        }
        for item in new_items
    ]


def dump_debug(html, text_sample_limit=600):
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


# --- Main ------------------------------------------------------------------

def main():
    now = utcnow()
    today = iso(now)
    now_iso = now.isoformat(timespec="seconds")
    error_occurred = False

    # Fetch + extract both sources independently
    current_posts, current_products = None, None

    try:
        forum_html = fetch_forum_html()
        current_posts = extract_posts(forum_html)
        if not current_posts:
            msg = "Could not extract any forum posts — layout may have changed."
            print(msg)
            dump_debug(forum_html)
            send_discord({"content": f" {msg}\n(check the run log for debug details)"})
            current_posts = None
            error_occurred = True
    except Exception as e:
        print(f"Forum fetch failed entirely: {e}")
        send_discord({"content": f" Could not load the forum page: `{e}`"})
        error_occurred = True

    try:
        store_html = fetch_store_html()
        current_products = extract_products(store_html)
        if not current_products:
            msg = "Could not extract any store products — layout may have changed."
            print(msg)
            dump_debug(store_html)
            send_discord({"content": f" {msg}\n(check the run log for debug details)"})
            current_products = None
            error_occurred = True
    except Exception as e:
        print(f"Store fetch failed entirely: {e}")
        send_discord({"content": f" Could not load the store page: `{e}`"})
        error_occurred = True

    state = load_state()
    is_fresh_file = state is None
    if is_fresh_file:
        state = {"posts": [], "last_new_post_at": today, "last_heartbeat_at": today}

    # Posts: first run for posts = no prior "posts" snapshot recorded
    first_posts_run = not state.get("posts_have_been_saved")
    new_posts = []
    if current_posts is not None:
        known = {post_key(p) for p in state.get("posts", [])}
        new_posts = [p for p in current_posts if post_key(p) not in known]
        state["posts"] = carry_forward_first_seen(
            state.get("posts", []), post_key, current_posts[:MAX_STORED_POSTS], now_iso
        )
        state["posts_have_been_saved"] = True
        if new_posts:
            state["last_new_post_at"] = today
            state["last_heartbeat_at"] = today

    # Products: first run = no "products" key yet → baseline, no notifications
    first_products_run = "products" not in state
    new_products = []
    if current_products is not None:
        known = {product_key(p) for p in state.get("products", [])}
        new_products = [p for p in current_products if product_key(p) not in known]
        state["products"] = carry_forward_first_seen(
            state.get("products", []), product_key, current_products[:MAX_STORED_PRODUCTS], now_iso
        )
        if new_products:
            state["last_new_product_at"] = today
            state["last_heartbeat_at"] = today

    # Heartbeat: quiet across BOTH sources?
    last_activity = max(
        state.get("last_new_post_at", today),
        state.get("last_new_product_at", "1970-01-01"),
    )
    if not new_posts and not new_products:
        idle_days = days_between(today, last_activity) or 0
        since_hb = days_between(today, state.get("last_heartbeat_at", today)) or 0
        if idle_days >= HEARTBEAT_DAYS and since_hb >= HEARTBEAT_DAYS:
            print(f"Sending heartbeat (no new posts or products in {idle_days} days).")
            notify_heartbeat(idle_days, now.strftime("%Y-%m-%d %H:%M"))
            state["last_heartbeat_at"] = today

    state["saved_at"] = now_iso
    save_state(state)

    if first_posts_run and current_posts is not None:
        print(f"Posts baseline: stored {len(current_posts)} posts. No forum notification sent.")
    if first_products_run and current_products is not None:
        print(f"Products baseline: stored {len(current_products)} products. No store notification sent.")

    if new_posts:
        print(f"{len(new_posts)} new post(s):")
        for p in new_posts:
            print(" -", p["title"])
        notify_new_posts(list(reversed(new_posts)))
    if new_products:
        print(f"{len(new_products)} new product(s):")
        for p in new_products:
            print(" -", p["title"])
        notify_new_products(list(reversed(new_products)))

    if not new_posts and not new_products:
        print("No new posts or products.")

    sys.exit(1 if error_occurred else 0)


if __name__ == "__main__":
    main()
