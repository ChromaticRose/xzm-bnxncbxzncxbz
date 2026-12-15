"""
Morning Somewhere RvB watcher.

Runs daily. Fetches the podcast's RSS feed, and for each new episode:
  1. Scans title + description for RvB mentions (definite/iffy tiers).
  2. Downloads the episode MP3 and transcribes it via Google's
     gemini-transcribe-1 (free tier), using the Files API +
     Interactions route (the model's supported API).
  3. Scans the transcript (with per-segment timestamps) for mentions,
     clustering hits less than 5 minutes apart into single mentions.
  4. Sends the agreed Discord notification matrix.

"Sponsor Chat" episodes are skipped entirely. State lives in
podcast_state.json (committed back by the workflow).
"""

import datetime as dt
import email.utils
import json
import os
import re
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

import requests

# --- Sources & settings ---------------------------------------------------
RSS_URL = "https://anchor.fm/s/fd4a2e70/podcast/rss"

GEMINI_MODEL = "gemini-transcribe-1"

STATE_FILE = "podcast_state.json"
MAX_STORED_EPISODES = 1500   # must exceed total feed size so old entries are never trimmed
EMBED_COLOR = 0x6D4AFF

HEARTBEAT_DAYS = 14            # quiet-stretch "still alive" message cadence
TRANSCRIPT_MAX_ATTEMPTS = 3    # failed transcript attempts before giving up
MENTION_GAP_SECONDS = 300      # transcript hits >5 min apart = separate mentions

# Discord ID to ping on PINGING notifications ("role:<id>" or "user:<id>").
MENTION_ID = "role:658555028432355348"

DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

# --- Keyword matching -------------------------------------------------------

def normalize(text):
    text = text.lower().replace("\u2019", "'").replace("\u2018", "'")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()

_CONNECTOR = r"(?:vs|v s|versus|ver|verse|vers|v)"
DEFINITE_RE = re.compile(
    r"\brvb\b"
    r"|\br v b\b"
    r"|\bredvsblue\b"
    rf"|\bred {_CONNECTOR} blue\b"
)
IFFY_RE = re.compile(r"\bred(?: [a-z0-9]+){0,2} blue\b")


def scan_text(text):
    """Returns {'definite': [...matched strings], 'iffy': [...]} for raw text."""
    norm = normalize(text)
    definite_spans = [(m.start(), m.end()) for m in DEFINITE_RE.finditer(norm)]
    definite = [norm[a:b] for a, b in definite_spans]
    iffy = []
    for m in IFFY_RE.finditer(norm):
        span = (m.start(), m.end())
        if any(a <= span[0] and span[1] <= b for a, b in definite_spans):
            continue  # already definite
        if " and " in m.group():
            continue  # "red and blue" politics/sports talk
        iffy.append(m.group())
    return {"definite": definite, "iffy": iffy}


def tier_of(matches):
    if matches["definite"]:
        return "definite"
    if matches["iffy"]:
        return "iffy"
    return None


def is_sponsor_chat(title):
    return "sponsor chat" in normalize(title)

# --- Logging ----------------------------------------------------------------

def banner(label):
    line = "═" * 46
    print(f"\n╔{line}╗\n║ {label:^46} ║\n╚{line}╝")


def say(msg):
    print(f"[PODCAST] {msg}")

# --- RSS ---------------------------------------------------------------------

def fetch_feed():
    resp = requests.get(RSS_URL, timeout=30,
                        headers={"User-Agent": "Mozilla/5.0 (watcher)"})
    resp.raise_for_status()
    return ET.fromstring(resp.content)


def parse_episodes(feed):
    """Newest-first list of episodes from the RSS feed."""
    episodes = []
    for item in feed.iter("item"):
        def txt(tag):
            el = item.find(tag)
            return el.text.strip() if el is not None and el.text else ""
        guid = txt("guid")
        title = txt("title")
        link = txt("link")
        desc = txt("description")
        pub = txt("pubDate")
        enclosure = item.find("enclosure")
        audio_url = enclosure.get("url") if enclosure is not None else ""
        try:
            published = email.utils.parsedate_to_datetime(pub).date().isoformat()
        except Exception:
            published = dt.date.today().isoformat()
        if guid:
            episodes.append({
                "id": guid, "title": title, "url": link,
                "description": desc, "published": published,
                "audio_url": audio_url,
            })
    return episodes

# --- State --------------------------------------------------------------------

def load_state(today):
    try:
        with open(STATE_FILE) as f:
            state = json.load(f)
        if not isinstance(state, dict):
            raise ValueError
    except (OSError, ValueError, json.JSONDecodeError):
        state = {}
    state.setdefault("source",
                     "PODCAST — Morning Somewhere (RSS: anchor.fm/s/fd4a2e70/podcast/rss)")
    state.setdefault("episodes", [])
    state.setdefault("episodes_have_been_saved", False)
    state.setdefault("last_new_episode_at", today)
    state.setdefault("last_heartbeat_at", today)
    return state


def save_state(state, now_iso):
    state["saved_at"] = now_iso
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)
        f.write("\n")

# --- Audio download ------------------------------------------------------------

def download_audio(url, dest_dir):
    say(f"downloading audio: {url}")
    path = os.path.join(dest_dir, "episode.mp3")
    with requests.get(url, stream=True, timeout=300,
                      headers={"User-Agent": "Mozilla/5.0 (watcher)"}) as r:
        r.raise_for_status()
        with open(path, "wb") as f:
            for chunk in r.iter_content(1024 * 256):
                f.write(chunk)
    size = os.path.getsize(path)
    say(f"downloaded {size/1024/1024:.1f} MB")
    return path

# --- Transcription: Gemini Transcribe via Files API + Interactions ----------------

_gemini_client = None


def gemini_client():
    global _gemini_client
    if _gemini_client is None:
        from google import genai
        # The Transcribe models live on the v1beta API surface.
        _gemini_client = genai.Client(
            api_key=GEMINI_API_KEY,
            http_options={"api_version": "v1beta"},
        )
    return _gemini_client


def _seconds(v):
    """Best-effort conversion of a timestamp value to seconds."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        f = float(v)
        # Heuristic: real segment times for us are < 1 hour; larger values are ms.
        return f / 1000.0 if f > 3600 else f
    if isinstance(v, str):
        s = v.strip().rstrip("s")
        try:
            return float(s)
        except ValueError:
            return None
    return None


_START_KEYS = ("startTime", "startOffset", "startTimeOffset", "startOffsetMs",
               "startMs", "start_ms", "startTimeSeconds")
_END_KEYS = ("endTime", "endOffset", "endTimeOffset", "endOffsetMs",
             "endMs", "end_ms", "endTimeSeconds")
_WORD_KEYS = ("word", "text", "token")


def _collect_words(node, words):
    """Walk the response dict and pull out any {time + word} entries."""
    if isinstance(node, dict):
        keys = set(node.keys())
        start = next((_seconds(node[k]) for k in _START_KEYS
                      if k in keys and _seconds(node[k]) is not None), None)
        word = next((node[k] for k in _WORD_KEYS
                     if isinstance(node.get(k), str) and node[k].strip()), None)
        if start is not None and word is not None:
            end = next((_seconds(node[k]) for k in _END_KEYS
                        if k in keys and _seconds(node[k]) is not None), None)
            words.append({"start": start, "end": end, "text": word})
        for v in node.values():
            _collect_words(v, words)
    elif isinstance(node, list):
        for v in node:
            _collect_words(v, words)


def gemini_transcribe(path):
    """Transcribe one audio file via the Gemini Transcribe API.
    Returns timed segments (or a single untimed segment if the API
    returns text without timing data)."""
    say(f"Gemini: uploading {os.path.basename(path)} "
        f"({os.path.getsize(path)/1024/1024:.1f} MB)")
    last_err = None
    for attempt in range(1, 3):
        try:
            audio_file = gemini_client().files.upload(file=path)
            input_block = [{"type": "audio", "uri": audio_file.uri,
                            "mime_type": audio_file.mime_type or "audio/mpeg"}]
            try:
                resp = gemini_client().interactions.create(
                    model=GEMINI_MODEL,
                    input=input_block,
                    generation_config={"transcription_config": {
                        "timestamp_granularities": ["word"]}},
                )
            except Exception as cfg_err:
                msg = str(cfg_err).lower()
                if "transcription" not in msg and "timestamp" not in msg \
                        and "generation_config" not in msg and "invalid" not in msg:
                    raise
                say("word-timestamp config rejected — trying plain transcription")
                resp = gemini_client().interactions.create(
                    model=GEMINI_MODEL, input=input_block)
            text = (getattr(resp, "output_text", None)
                    or getattr(resp, "text", "") or "").strip()
            dump = resp.model_dump(exclude_none=True) if hasattr(resp, "model_dump") else {}
            words = []
            _collect_words(dump, words)
            words.sort(key=lambda w: w["start"])
            if words:
                # Group words into pseudo-segments for span-based matching.
                segments, cur = [], []
                for w in words:
                    gap = (w["start"] - cur[-1]["end"]) if cur else 0
                    if cur and (len(cur) >= 12 or gap > 2.0):
                        segments.append({
                            "start": cur[0]["start"],
                            "end": cur[-1]["end"],
                            "text": " ".join(x["text"] for x in cur),
                        })
                        cur = []
                    cur.append(w)
                    if w.get("end") is None:
                        w["end"] = w["start"] + 0.5
                segments.append({
                    "start": cur[0]["start"],
                    "end": cur[-1]["end"],
                    "text": " ".join(x["text"] for x in cur),
                })
                say(f"Gemini: {len(words)} timed words from {os.path.basename(path)}")
                return segments
            if text:
                say("Gemini returned text but no timed words — timestamps unavailable")
                return [{"start": 0.0, "end": 0.0, "text": text}]
            say(f"Gemini response had no usable text; keys seen: "
                f"{list(dump.keys())[:10]}")
            raise RuntimeError("empty Gemini response")
        except Exception as e:
            last_err = e
            say(f"Gemini attempt {attempt} failed: {e}")
            if attempt < 2:
                time.sleep(20)
    raise last_err


def get_transcript_segments(ep, dest_dir):
    """Returns (segments, source_name) or raises RuntimeError."""
    audio_path = download_audio(ep["audio_url"], dest_dir)
    return gemini_transcribe(audio_path), "gemini"

# --- Timestamps & clustering --------------------------------------------------------

def fmt_ts(seconds):
    m, s = divmod(int(max(0, seconds)), 60)
    return f"{m}:{s:02d}"


def build_corpus(segments):
    """Normalized full text + per-segment character spans for timestamp mapping."""
    corpus, spans, pos = "", [], 0
    for seg in segments:
        norm = normalize(seg["text"])
        if not norm:
            continue
        start = pos
        corpus += norm + " "
        pos = len(corpus)
        spans.append({"t0": seg["start"], "t1": seg["end"], "c0": start, "c1": pos - 1})
    return corpus, spans


def transcript_hits(segments):
    """Scan the transcript; return definite/iffy hits with time ranges."""
    corpus, spans = build_corpus(segments)
    if not corpus:
        return {"definite": [], "iffy": []}
    out = {"definite": [], "iffy": []}
    def spans_for(c0, c1):
        covering = [s for s in spans if s["c0"] <= c0 and c1 <= s["c1"]]
        if not covering:  # match straddles segments — take intersecting ones
            covering = [s for s in spans if s["c0"] < c1 and c1 > s["c0"]]
        if not covering:
            return None
        return (min(s["t0"] for s in covering), max(s["t1"] for s in covering))
    definite_spans = []
    for m in DEFINITE_RE.finditer(corpus):
        t = spans_for(m.start(), m.end())
        if t:
            out["definite"].append({"time": t, "text": m.group()})
            definite_spans.append((m.start(), m.end()))
    for m in IFFY_RE.finditer(corpus):
        if any(a <= m.start() and m.end() <= b for a, b in definite_spans):
            continue
        if " and " in m.group():
            continue
        t = spans_for(m.start(), m.end())
        if t:
            out["iffy"].append({"time": t, "text": m.group()})
    return out


def cluster_mentions(hits):
    """Group hits into mentions separated by > MENTION_GAP_SECONDS."""
    items = sorted(hits, key=lambda h: h["time"][0])
    clusters = []
    for hit in items:
        if clusters and hit["time"][0] - clusters[-1]["t1"] <= MENTION_GAP_SECONDS:
            clusters[-1]["t1"] = max(clusters[-1]["t1"], hit["time"][1])
            clusters[-1]["hits"].append(hit)
        else:
            clusters.append({"t0": hit["time"][0], "t1": hit["time"][1], "hits": [hit]})
    return clusters


def describe_mentions(clusters):
    parts = [f"{fmt_ts(c['t0'])}–{fmt_ts(c['t1'])}" if c["t1"] - c["t0"] > 5
             else fmt_ts(c["t0"]) for c in clusters]
    label = "mention" if len(clusters) == 1 else "mentions"
    return f"{label}: " + ", ".join(parts)


def transcript_has_times(segments):
    return any(s["start"] > 0 or s["end"] > 0 for s in segments)

# --- Discord -------------------------------------------------------------------------

def send_discord(payload):
    if not DISCORD_WEBHOOK_URL:
        say(f"(no webhook set) would have sent: {str(payload)[:200]}")
        return
    r = requests.post(DISCORD_WEBHOOK_URL, json=payload, timeout=30)
    r.raise_for_status()


def mention_prefix():
    if not MENTION_ID:
        return ""
    kind, _, ident = MENTION_ID.partition(":")
    if kind == "role":
        return f"<@&{ident}> "
    if kind == "user":
        return f"<@{ident}> "
    return ""


def base_payload(ping, content, embed=None):
    payload = {"content": content, "allowed_mentions": {"parse": ["users", "roles"]}}
    if embed:
        payload["embeds"] = [embed]
    if not ping:
        payload["content"] = content.replace(mention_prefix(), "", 1)
    return payload


def make_embed(ep, body_text, footer="Morning Somewhere watcher"):
    return {
        "title": ep["title"][:250],
        "url": ep["url"] or None,
        "color": EMBED_COLOR,
        "description": body_text[:4000],
        "footer": {"text": footer},
    }


def snippet(hits, width=200):
    """Readable fallback lines for matched phrases with their times."""
    return "\n".join(f"`{fmt_ts(h['time'][0])}` «{h['text']}»" for h in hits[:4])

# --- Notifications per the agreed matrix ----------------------------------------------

def notify_desc_definite(ep, mention_lines, transcript_note):
    prefix = mention_prefix()
    body = f"**RvB mentioned in the episode description.**\n\n{ep['description'][:3800]}"
    if mention_lines:
        body += f"\n\n**Spoken {mention_lines}**"
    elif transcript_note:
        body += f"\n\n_{transcript_note}_"
    send_discord(base_payload(
        True,
        f"{prefix}🔴 RvB mentioned in the description of **{ep['title']}**!",
        make_embed(ep, body)))


def notify_transcript_definite(ep, clusters, d_hits, i_clusters):
    prefix = mention_prefix()
    body = f"**RvB was said in this episode.**\n\n{describe_mentions(clusters)}"
    body += f"\n\n{snippet(d_hits)}"
    if i_clusters:
        body += f"\n\n_Possible also:_ {describe_mentions(i_clusters)}"
    send_discord(base_payload(
        True,
        f"{prefix}🔴 RvB mentioned in **{ep['title']}**!",
        make_embed(ep, body)))


def notify_possible(ep, desc_matches, clusters, hits):
    body = "**Possible RvB mention (low confidence).**"
    if desc_matches["iffy"]:
        body += f"\n\n_Description says:_ «{'», «'.join(desc_matches['iffy'][:5])}»"
    if clusters:
        body += f"\n\n{describe_mentions(clusters)}\n{snippet(hits)}"
    send_discord(base_payload(
        False,
        f"🟡 Possible RvB mention in **{ep['title']}**",
        make_embed(ep, body)))


def notify_transcript_failure(ep, attempts, final=False):
    note = (f"after {attempts} attempts — scanned description only"
            if final else f"(attempt {attempts}/3; will retry)")
    send_discord(base_payload(
        False,
        f"⚠️ Could not transcribe **{ep['title']}** {note}",
        make_embed(ep, f"Transcription failed {note}. The episode was still "
                       f"scanned via its title and description.")))

# --- Per-episode processing -------------------------------------------------------------

def process_episode(ep, rec, today):
    """rec: this episode's state record. Returns updated rec."""
    if rec.get("status") == "sponsor_skip":
        return rec
    if rec.get("status") in ("seen", "give_up"):
        return rec

    say(f"processing: {ep['title']}")
    desc_matches = scan_text(ep["title"] + "\n" + ep["description"])
    desc_tier = tier_of(desc_matches)
    say(f"description tier: {desc_tier or 'none'} "
        f"(definite={desc_matches['definite'][:3]}, iffy={desc_matches['iffy'][:3]})")

    if desc_tier == "definite" and rec.get("notified"):
        return rec  # already pinged on an earlier retry; no re-ping (ruling 1)

    # Attempt transcription
    with tempfile.TemporaryDirectory() as tmp:
        try:
            segments, src = get_transcript_segments(ep, tmp)
        except Exception as err:
            rec["attempts"] = rec.get("attempts", 0) + 1
            rec["last_error"] = str(err)[:300]
            say(f"transcription failed: {err}")
            final = rec["attempts"] >= TRANSCRIPT_MAX_ATTEMPTS
            if final:
                rec["status"] = "give_up"
                notify_transcript_failure(ep, rec["attempts"], final=True)
            elif not rec.get("warned"):
                rec["warned"] = True
                notify_transcript_failure(ep, rec["attempts"], final=False)
            if desc_tier == "definite" and not rec.get("notified"):
                notify_desc_definite(ep, [], "timestamps unavailable: transcription failed")
                rec["notified"] = True
            else:
                rec["status"] = "pending"
            return rec

    say(f"transcript OK via {src} ({len(segments)} segments)")
    has_times = transcript_has_times(segments)
    hits = transcript_hits(segments)
    d_clusters = cluster_mentions(hits["definite"])
    i_clusters = cluster_mentions(hits["iffy"])
    say(f"transcript hits: definite={len(d_clusters)}, iffy={len(i_clusters)}, "
        f"timed={has_times}")

    timing_note = None if has_times else "timestamps unavailable from the transcriber"

    # Routing per the agreed matrix
    if desc_tier == "definite":
        if d_clusters and has_times:
            notify_desc_definite(ep, describe_mentions(d_clusters), None)
        elif d_clusters:
            notify_desc_definite(ep, [], timing_note or "spoken mentions found but untimed")
        else:
            notify_desc_definite(ep, [], "no spoken mentions found in the transcript")
        rec["notified"] = True
    elif d_clusters:
        notify_transcript_definite(ep, d_clusters, hits["definite"], i_clusters)
        rec["notified"] = True
    elif desc_tier == "iffy" or i_clusters:
        if i_clusters and not has_times:
            # Iffy + untimed: still notify as possible, without fake 0:00 stamps.
            notify_possible(ep, desc_matches, [], hits["iffy"])
        else:
            notify_possible(ep, desc_matches, i_clusters, hits["iffy"])
        rec["notified"] = True
    else:
        say("no matches — staying silent")

    rec["status"] = "seen"
    rec["desc_tier"] = desc_tier
    rec["transcript_source"] = src
    rec["mentions"] = [fmt_ts(c["t0"]) for c in d_clusters] if has_times else []
    return rec

# --- Heartbeat -----------------------------------------------------------------------------

def days_between(later_iso, earlier_iso):
    try:
        return (dt.date.fromisoformat(later_iso) - dt.date.fromisoformat(earlier_iso)).days
    except ValueError:
        return None


def maybe_heartbeat(state, today):
    idle = days_between(today, state.get("last_new_episode_at", today)) or 0
    since = days_between(today, state.get("last_heartbeat_at", today)) or 0
    if idle >= HEARTBEAT_DAYS and since >= HEARTBEAT_DAYS:
        say(f"heartbeat due (no new episodes in {idle} days)")
        send_discord(base_payload(False, (
            f"🫀 **Podcast watcher heartbeat** — still running. No new Morning Somewhere "
            f"episodes in {idle} day(s). If these stop arriving, check the repo's Actions tab.")))
        state["last_heartbeat_at"] = today

# --- Main -------------------------------------------------------------------------------------

def main():
    banner("PODCAST CHECK  ·  Morning Somewhere → RvB mentions")
    now = dt.datetime.now(dt.timezone.utc)
    today = now.date().isoformat()
    now_iso = now.isoformat(timespec="seconds")

    try:
        episodes = parse_episodes(fetch_feed())
        say(f"feed fetched OK: {len(episodes)} episodes in feed")
    except Exception as e:
        say(f"FEED FETCH FAILED: {e}")
        send_discord(base_payload(False, f"⚠️ Podcast watcher could not load the RSS feed: `{e}`"))
        sys.exit(1)

    state = load_state(today)
    by_id = {r["id"]: r for r in state["episodes"]}

    first_run = not state.get("episodes_have_been_saved")

    # Backlog guard: an episode only counts as "new" if its publish date is
    # at least as recent as the newest episode already in state. Old feed
    # entries can never be swept as new, even if state is lost.
    known_dates = [r.get("published") for r in state["episodes"] if r.get("published")]
    cutoff = max(known_dates) if known_dates else None

    # 1. Retry pending episodes from previous runs (always retried, whatever
    #    their age — a genuinely new episode that failed transcription must
    #    never be silently dropped).
    for rec in state["episodes"]:
        if rec.get("status") == "pending":
            ep = next((e for e in episodes if e["id"] == rec["id"]), None)
            if ep:
                process_episode(ep, rec, today)

    # 2. New episodes (oldest first so notifications arrive in order)
    new_eps = [e for e in reversed(episodes)
               if e["id"] not in by_id
               and (cutoff is None or (e["published"] or "") >= cutoff)]
    if first_run:
        say(f"first run: storing all {len(episodes)} feed episodes as baseline, "
            f"no notifications")
        for e in episodes:
            by_id[e["id"]] = {"id": e["id"], "title": e["title"],
                              "published": e["published"], "status": "baseline",
                              "first_seen": now_iso}
        new_eps = []
    for ep in new_eps:
        say(f"NEW EPISODE: {ep['title']} ({ep['published']})")
        rec = {"id": ep["id"], "title": ep["title"], "url": ep["url"],
               "published": ep["published"], "first_seen": now_iso, "status": "new",
               "attempts": 0}
        if is_sponsor_chat(ep["title"]):
            say("sponsor chat — skipping entirely")
            rec["status"] = "sponsor_skip"
        else:
            process_episode(ep, rec, today)
        by_id[ep["id"]] = rec
        if rec["status"] in ("seen", "give_up", "sponsor_skip", "baseline"):
            state["last_new_episode_at"] = today

        # 3. Persist trimmed state (sorted newest-first so the file reads
    #    chronologically top-down)
    state["episodes"] = sorted(
        by_id.values(),
        key=lambda r: (r.get("published") or ""),
        reverse=True,
    )[:MAX_STORED_EPISODES]
    state["episodes_have_been_saved"] = True
    maybe_heartbeat(state, today)
    save_state(state, now_iso)
    say("done.")
    sys.exit(0)


if __name__ == "__main__":
    main()
