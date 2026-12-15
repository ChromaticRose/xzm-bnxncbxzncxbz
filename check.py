"""
Watches the Rooster Teeth "Official News" forum AND the RT Store for updates,
posting new entries to Discord.

Usage:
    python check.py          # checks both (local testing)
    python check.py forum    # forum only   (workflow step 1)
    python check.py store    # store only   (workflow step 2; heartbeat runs here)

- Forum is fetched via Playwright (headless Chromium) because the site sits
  behind a JavaScript bot-challenge that plain HTTP clients cannot pass.
- Store is a normal Shopify collection page, fetched with plain requests.

State is kept in three self-describing files (committed back by the workflow):

    forum_state.json    — forum posts           ("FORUM" section)
    store_state.json    — store products         ("STORE" section)
    watcher_state.json  — heartbeat bookkeeping

Each state file begins with a "source" header line describing what it holds.
An older combined posts_state.json is migrated automatically on the first run;
the workflow deletes it once the new files exist.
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

FORUM_SOURCE_LABEL = (
    "FORUM — RT Official News forum "
    "(https://roosterteeth.com/community/forum/rt-official-news)"
)
STORE_SOURCE_LABEL = (
    "STORE — RT Store, all products "
    "(https://store.roosterteeth.com/collections/all)"
)
WATCHER_SOURCE_LABEL = "WATCHER — heartbeat bookkeeping for the whole run"

# --- State files --------------------------------------------------------
FORUM_STATE_FILE = "forum_state.json"
STORE_STATE_FILE = "store_state.json"
WATCHER_STATE_FILE = "watcher_state.json"
LEGACY_STATE_FILE = "posts_state.json"   # old combined file, migrated then deleted

DEBUG_FORUM_FILE = "debug_forum_last_page.html"
DEBUG_STORE_FILE = "debug_store_last_page.html"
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


# --- Logging helpers ------------------------------------------------------

TAG = {"forum": "[FORUM]", "store": "[STORE]"}


def banner(source, label):
    width = 46
    line = "═" * width
    print(f"\n╔{line}╗")
    print(f"║ {label:^{width}} ║")
    print(f"╚{line}╝")


def say(source, msg):
    print(f"{TAG[source]} {msg}")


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

            say("forum", f"fetched OK: url={final_url} title={page_title!r} bytes={len(html)}")
            if "vercel" in html[:2000].lower() and len(html) < 6000:
                raise RuntimeError("got what looks like a challenge page, not the forum")
            return html

        except Exception as e:
            last_exc = e
            say("forum", f"attempt {attempt} failed: {e}")
            if attempt < FETCH_ATTEMPTS:
                wait = BASE_BACKOFF_SECONDS * (2 ** (attempt - 1))
                say("forum", f"waiting {wait}s before retry...")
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
            say("store", f"fetched OK: HTTP {resp.status_code} bytes={len(resp.text)}")
            return resp.text
        except requests.RequestException as e:
            last_exc = e
            say("store", f"attempt {attempt} failed: {e}")
            if attempt < FETCH_ATTEMPTS:
                wait = BASE_BACKOFF_SECONDS * (2 ** (attempt - 1))
                say("store", f"waiting {wait}s before retry...")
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
        if href.startswith("http"):
            url = href
        else:
            url = STORE_SITE + (href if href.startswith("/") else "/" + href)
        base_url = url.split("?")[0].split("#")[0]

        heading = a.find(["h1", "h2", "h3", "h4", "h5"])
        if heading:
            title = clean_title(heading.get_text(" ", strip=True))
        else:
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
        print("(no webhook set) would have sent:", str(payload)[:200])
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
            f"🫀 **Watcher heartbeat** — still running. "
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


def load_json(path):
    if not os.path.exists(path):
        return None
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (json.JSONDecodeError, OSError):
        return None


def save_json(path, data):
    with open(path, "w") as f:
        json.dump(data, f, indent=2)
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


def load_forum_state(today):
    """Forum state, migrating from the legacy combined file if needed."""
    state = load_json(FORUM_STATE_FILE)
    if state is None or "posts" not in state:
        legacy = load_json(LEGACY_STATE_FILE)
        if legacy and (legacy.get("posts_have_been_saved") or legacy.get("posts")):
            state = {
                "source": FORUM_SOURCE_LABEL,
                "posts": legacy.get("posts", []),
                "posts_have_been_saved": True,
                "last_new_post_at": legacy.get("last_new_post_at", today),
            }
            say("forum", f"state migrated from old {LEGACY_STATE_FILE}")
        else:
            state = {
                "source": FORUM_SOURCE_LABEL,
                "posts": [],
                "posts_have_been_saved": False,
                "last_new_post_at": today,
            }
    state.setdefault("source", FORUM_SOURCE_LABEL)
    return state


def load_store_state(today):
    """Store state, migrating from the legacy combined file if needed."""
    state = load_json(STORE_STATE_FILE)
    if state is None or "products" not in state:
        legacy = load_json(LEGACY_STATE_FILE)
        if legacy and legacy.get("products"):
            state = {
                "source": STORE_SOURCE_LABEL,
                "products": legacy.get("products", []),
                "products_have_been_saved": True,
                "last_new_product_at": legacy.get("last_new_product_at", today),
            }
            say("store", f"state migrated from old {LEGACY_STATE_FILE}")
        else:
            state = {
                "source": STORE_SOURCE_LABEL,
                "products": [],
                "products_have_been_saved": False,
                "last_new_product_at": today,
            }
    state.setdefault("source", STORE_SOURCE_LABEL)
    return state


def load_watcher_state(today):
    state = load_json(WATCHER_STATE_FILE)
    if state is None:
        legacy = load_json(LEGACY_STATE_FILE)
        hb = legacy.get("last_heartbeat_at", today) if legacy else today
        state = {
            "source": WATCHER_SOURCE_LABEL,
            "last_heartbeat_at": hb,
        }
    state.setdefault("source", WATCHER_SOURCE_LABEL)
    state.setdefault("last_heartbeat_at", today)
    return state


def dump_debug(source, html, debug_file, text_sample_limit=600):
    try:
        with open(debug_file, "w") as f:
            f.write(html)
        say(source, f"debug: full page saved to {debug_file} ({len(html)} bytes)")
    except OSError as e:
        say(source, f"debug: could not save debug file: {e}")

    soup = BeautifulSoup(html, "html.parser")
    say(source, f"debug: page <title> = {soup.title.string if soup.title else None!r}")
    say(source, f"debug: number of <a> links on page = {len(soup.find_all('a'))}")
    headings = [" ".join(h.get_text().split())[:60] for h in soup.find_all(["h1", "h2", "h3", "h4"])][:20]
    say(source, f"debug: first headings: {headings}")
    text_sample = " ".join(soup.get_text(" ", strip=True).split())[:text_sample_limit]
    say(source, f"debug: first {text_sample_limit} chars of text: {text_sample!r}")


# --- Per-source checks ------------------------------------------------------

def check_forum(state, now):
    """Returns (new_posts, error_occurred). Mutates state."""
    try:
        html = fetch_forum_html()
    except Exception as e:
        say("forum", f"fetch failed entirely: {e}")
        send_discord({"content": f" Could not load the forum page: `{e}`"})
        return [], True

    current = extract_posts(html)
    if not current:
        msg = "Could not extract any forum posts — layout may have changed."
        say("forum", msg)
        dump_debug("forum", html, DEBUG_FORUM_FILE)
        send_discord({"content": f" {msg}\n(check the run log for debug details)"})
        return [], True

    now_iso = now.isoformat(timespec="seconds")
    today = iso(now)

    known = {post_key(p) for p in state.get("posts", [])}
    new_posts = [p for p in current if post_key(p) not in known]

    state["posts"] = carry_forward_first_seen(
        state.get("posts", []), post_key, current[:MAX_STORED_POSTS], now_iso
    )
    state["posts_have_been_saved"] = True
    if new_posts:
        state["last_new_post_at"] = today
        for p in new_posts:
            say("forum", f"NEW POST: {p['title']}")

    return new_posts, False


def check_store(state, now):
    """Returns (new_products, error_occurred). Mutates state."""
    try:
        html = fetch_store_html()
    except Exception as e:
        say("store", f"fetch failed entirely: {e}")
        send_discord({"content": f" Could not load the store page: `{e}`"})
        return [], True

    current = extract_products(html)
    if not current:
        msg = "Could not extract any store products — layout may have changed."
        say("store", msg)
        dump_debug("store", html, DEBUG_STORE_FILE)
        send_discord({"content": f" {msg}\n(check the run log for debug details)"})
        return [], True

    now_iso = now.isoformat(timespec="seconds")
    today = iso(now)

    known = {product_key(p) for p in state.get("products", [])}
    new_products = [p for p in current if product_key(p) not in known]

    state["products"] = carry_forward_first_seen(
        state.get("products", []), product_key, current[:MAX_STORED_PRODUCTS], now_iso
    )
    state["products_have_been_saved"] = True
    if new_products:
        state["last_new_product_at"] = today
        for p in new_products:
            say("store", f"NEW PRODUCT: {p['title']}")

    return new_products, False


# --- Main --------------------------------------------------------------------

def main():
    source_arg = sys.argv[1] if len(sys.argv) > 1 else "all"
    if source_arg not in ("all", "forum", "store"):
        print(f"Unknown source: {source_arg!r} (use 'forum', 'store', or 'all')")
        sys.exit(2)

    now = utcnow()
    now_iso = now.isoformat(timespec="seconds")
    today = iso(now)
    error_occurred = False

    # ── Source 1: the forum ─────────────────────────────────────────────
    if source_arg in ("all", "forum"):
        banner("forum", "FORUM CHECK  ·  RT Official News")
        fstate = load_forum_state(today)
        first_run = not fstate["posts_have_been_saved"]

        new_posts, err = check_forum(fstate, now)
        error_occurred = error_occurred or err

        if first_run and not err:
            say("forum", f"baseline: stored {len(fstate['posts'])} posts. No notification sent.")
            new_posts = []

        if new_posts:
            notify_new_posts(list(reversed(new_posts)))
        else:
            say("forum", f"done: {len(fstate['posts'])} posts known, no new.")

        fstate["saved_at"] = now_iso
        save_json(FORUM_STATE_FILE, fstate)

    # ── Source 2: the store ──────────────────────────────────────────────
    if source_arg in ("all", "store"):
        banner("store", "STORE CHECK  ·  RT Merchandise")
        sstate = load_store_state(today)
        first_run = not sstate["products_have_been_saved"]

        new_products, err = check_store(sstate, now)
        error_occurred = error_occurred or err

        if first_run and not err:
            say("store", f"baseline: stored {len(sstate['products'])} products. No notification sent.")
            new_products = []

        if new_products:
            notify_new_products(list(reversed(new_products)))
        else:
            say("store", f"done: {len(sstate['products'])} products known, no new.")

        sstate["saved_at"] = now_iso
        save_json(STORE_STATE_FILE, sstate)

        # ── Heartbeat: runs once per cycle, after both sources ──────────
        # Quiet time spans BOTH sources: the most recent of a new post or a
        # new product resets the clock.
        wstate = load_watcher_state(today)
        fstate = load_forum_state(today)  # read-only: just need last_new_post_at
        last_activity = max(
            fstate.get("last_new_post_at", today),
            sstate.get("last_new_product_at", "1970-01-01"),
        )
        idle_days = days_between(today, last_activity) or 0
        since_hb = days_between(today, wstate.get("last_heartbeat_at", today)) or 0
        if idle_days >= HEARTBEAT_DAYS and since_hb >= HEARTBEAT_DAYS:
            say("store", f"heartbeat due (no new posts or products in {idle_days} days).")
            notify_heartbeat(idle_days, now.strftime("%Y-%m-%d %H:%M"))
            wstate["last_heartbeat_at"] = today

        wstate["saved_at"] = now_iso
        save_json(WATCHER_STATE_FILE, wstate)

    sys.exit(1 if error_occurred else 0)


if __name__ == "__main__":
    main()
