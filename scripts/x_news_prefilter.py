#!/usr/bin/env python3
"""Zero-quota breaking-news prefilter for X特工 routine 突發熱點預篩草稿 (GitHub Actions edition).

Runs on GitHub Actions in q77113399/gmgn-prefilter (workflow x-news-prefilter.yml), hourly.
State lives in data/state/x-news-prefilter.json and is committed back by the workflow.
Webhook URL and signing secret come ONLY from env X_NEWS_WEBHOOK_URL / X_NEWS_WEBHOOK_SECRET
(GitHub Actions secrets). Nothing secret is stored in this public repo.

Runs mechanically (no LLM). Fetches free public RSS/Atom/Bing-News feeds, scores items for
high-signal topics (humanoid robots, X platform changes, Musk/SpaceX tech, major AI launches),
enriches with FxEmbed (api.fxtwitter.com) when an X post URL is found, and only then sends ONE
signed webhook POST that wakes the routine.

Modes:
  --init-baseline   record every current feed item as seen, never wakes
  --dry-run         full fetch + filter + FxEmbed, prints candidates, never wakes, no state change
  (default)         normal: signed webhook only if a fresh high-signal item passes all checks
  --selftest-sign   verify HMAC signing locally (no network POST)

Hard limits: max 2 wakes per Asia/Taipei calendar day, >= 3h between wakes.
The signing secret is never printed or logged.
"""
import argparse, fcntl, tempfile, hashlib, hmac, html, json, os, re, sys, time
import urllib.request, urllib.error, urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE = os.environ.get("X_NEWS_STATE_FILE") or os.path.join(REPO_ROOT, "data", "state", "x-news-prefilter.json")
LOCK = os.path.join(tempfile.gettempdir(), "x-news-prefilter.lock")  # never inside data/state (that dir is committed)
SIG_HEADER = "X-Prefilter-Signature"
UA = "XNewsPrefilter/1.0"
TZ = timezone(timedelta(hours=8))  # Asia/Taipei
MAX_WAKES_PER_DAY = 2
COOLDOWN_SEC = 3 * 3600
KEEP_RECENT = 500      # rolling window of most recently recorded items
KEEP_TOTAL = 5000     # hard cap; must exceed the ~1,200 items the feeds carry at once,
                      # otherwise trimming would make old feed items look "new" again
MAX_AGE_H = 36          # ignore items older than this (pubDate)
PENDING_MAX_AGE_H = 30  # drop pending candidates older than this
MIN_SCORE = 5
MAX_ITEMS_PER_WAKE = 5
MAX_PAGE_FETCHES = 8

def bing(q):
    return "https://www.bing.com/news/search?q=" + urllib.parse.quote_plus(q) + "&format=rss"

# Verified working feeds (live-tested 2026-12-22). Google News RSS returns HTTP 503
# ("automated queries" block) from this box, so Bing News RSS is used as the news-search substitute.
FEEDS = [
    {"name": "humanoidsdaily", "url": "https://www.humanoidsdaily.com/feed.xml", "topic_hint": "humanoid"},
    {"name": "testingcatalog", "url": "https://www.testingcatalog.com/rss/", "topic_hint": "ai"},
    {"name": "techcrunch_ai", "url": "https://techcrunch.com/category/artificial-intelligence/feed/", "topic_hint": "ai"},
    {"name": "verge_ai", "url": "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml", "topic_hint": "ai"},
    {"name": "bing_humanoid", "url": bing('humanoid robot'), "topic_hint": "humanoid"},
    {"name": "bing_humanoid_makers", "url": bing('humanoid robot tesla optimus figure unitree'), "topic_hint": "humanoid"},
    {"name": "bing_unitree", "url": bing('unitree robot'), "topic_hint": "humanoid"},
    {"name": "bing_figure", "url": bing('figure ai robot'), "topic_hint": "humanoid"},
    {"name": "bing_optimus", "url": bing("tesla optimus robot"), "topic_hint": "humanoid"},
    {"name": "bing_musk_spacex", "url": bing('"Elon Musk" AND (X OR Grok OR SpaceX OR Starship OR Optimus)'), "topic_hint": "musk"},
    {"name": "bing_starship", "url": bing("starship flight spacex"), "topic_hint": "musk"},
    {"name": "bing_x_platform", "url": bing('X app new feature Musk'), "topic_hint": "x"},
    {"name": "bing_x_liquid_glass", "url": bing("x app liquid glass"), "topic_hint": "x"},
    {"name": "bing_ai", "url": bing("OpenAI OR Anthropic OR Claude OR NVIDIA OR Grok"), "topic_hint": "ai"},
    {"name": "bing_grok", "url": bing("grok xai"), "topic_hint": "ai"},
]

# ---------------- keyword sets ----------------
HUMANOID_STRONG = ["humanoid", "optimus", "figure ai", "figure 0", "unitree", "boston dynamics", "atlas robot",
                   "x-humanoid", "tianyi", "tiangong", "agibot", "1x neo", "neo robot", "engineai", "ubtech",
                   "fourier gr", "apptronik", "apollo robot", "digit robot", "agility robotics", "tesla bot",
                   "physical intelligence", "sanctuary ai", "銀河通用", "人形機器人", "宇樹"]
ROBOT_WORD = re.compile(r"\brobot(s|ic|ics)?\b", re.I)
X_PLATFORM = [r"\bx app\b", r"\bx for iphone\b", r"\bx for android\b", r"\bx's (new|algorithm|timeline|feed)",
              r"\bon x\b.*(feature|redesign|roll)", r"liquid glass", r"creator (revenue|payout|reward)",
              r"revenue sharing", r"\bx (platform|redesign|algorithm|timeline|premium|payout)",
              r"\b(twitter|x) (removes|hides|adds|rolls out|launches|tests)\b", r"view count", r"impression count", r"engagement metric", r"engagement number", r"like count", r"metrics from x",
              r"nikita bier", r"\bxchat\b", r"\bx money\b"]
SPACEX = ["starship", "super heavy", "booster catch", "falcon 9", "falcon heavy", "starlink", "spacex"]
MUSK = ["elon musk", "musk"]
AI_NAMES = ["openai", "chatgpt", "anthropic", "claude", "gemini", "google deepmind", "deepmind", "grok", "xai",
            "nvidia", "meta ai", "llama", "deepseek", "mistral", "qwen", "copilot", "sora", "gpt-"]
AI_LAUNCH = ["launch", "launches", "launched", "release", "releases", "released", "unveil", "unveils", "debut",
             "debuts", "introduc", "rolls out", "rollout", "announc", "new model", "open-source", "open sources",
             "leak", "leaked", "spotted", "coming soon", "available now", "ships", "upgrade"]
EVENT_WORDS = ["launch", "unveil", "reveal", "debut", "demo", "demonstrat", "video", "first", "deploy", "factory",
               "production", "open-source", "open source", "record", "catch", "flight", "test", "walk", "dance",
               "flip", "assemble", "build", "deliver", "ships", "announce", "release", "update", "upgrade",
               "feature", "redesign", "roll", "change", "new"]

EXCLUDE_STOCK = [r"\bstocks?\b", r"\bshares\b", r"shareholders?", r"price target", r"earnings", r"should you buy",
                 r"\bbuy\b.*\bstock", r"\binvest(ing|ors?|ment advice)\b", r"\$[0-9,]+ invested", r"to become",
                 r"short squeeze", r"\bipo\b", r"market cap", r"valuation", r"nasdaq", r"\bnyse\b", r"wall street",
                 r"analyst", r"bull(ish)?\b", r"bear(ish)?\b", r"dividend", r"retirees", r"portfolio", r"etf\b",
                 r"stock market", r"raises \$", r"raises [0-9.]+ (billion|million)", r"funding round"]
EXCLUDE_POLITICS = [r"donat", r"giveaway", r"children's investment",r"democrat", r"republican", r"\bgop\b", r"senate", r"congress", r"election", r"\bvote[sd]?\b",
                    r"white house", r"trump account", r"partisan", r"slams", r"blasts", r"mocked", r"gloat",
                    r"backlash", r"lawsuit", r"\bsues?\b", r"fired", r"died", r"death", r"killed", r"suicide",
                    r"fact check", r"scandal", r"doj\b", r"tariff", r"deport"]
EXCLUDE_LISTICLE = [r"^\d+ (best|top|things)", r"\btop \d+\b", r"best .* (of|for) 20\d\d", r"what to know",
                    r"everything we know", r"here'?s (what|how|why)", r"explained:", r"market (research|report|size)",
                    r"forecast", r"cagr", r"\bdeals?\b.*\bsave\b", r"gift guide"]

X_STATUS_RE = re.compile(r"(?:https?://)?(?:www\.|mobile\.)?(?:x|twitter|fxtwitter|vxtwitter|fixupx)\.com/([A-Za-z0-9_]{1,20})/status(?:es)?/(\d{8,25})")


def log(msg):
    print(f"[{datetime.now(TZ).strftime('%F %T %z')}] {msg}", flush=True)


def http_get(url, timeout=25, max_bytes=6_000_000):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read(max_bytes), r.headers.get("content-type", "")


def parse_xml_lenient(b):
    txt = b.decode("utf-8", "replace")
    try:
        return ET.fromstring(txt.encode("utf-8"))
    except ET.ParseError:
        # repair bare ampersands / stray control chars (humanoidsdaily feed has "FM&M")
        txt = re.sub(r"&(?!(amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)", "&amp;", txt)
        txt = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", txt)
        return ET.fromstring(txt.encode("utf-8"))


def strip_html(s):
    s = html.unescape(s or "")
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def local(tag):
    return tag.split("}")[-1] if "}" in tag else tag


def parse_date(s):
    if not s:
        return None
    s = s.strip()
    try:
        d = parsedate_to_datetime(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d
    except Exception:
        pass
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d
    except Exception:
        return None


def canon_url(u):
    u = (u or "").strip()
    if "bing.com/news/apiclick" in u:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(u).query)
        if q.get("url"):
            u = q["url"][0]
    p = urllib.parse.urlsplit(u)
    qs = [(k, v) for k, v in urllib.parse.parse_qsl(p.query) if not k.lower().startswith("utm_")]
    return urllib.parse.urlunsplit((p.scheme.lower() or "https", p.netloc.lower(), p.path.rstrip("/"), urllib.parse.urlencode(qs), ""))


def norm_title(t):
    t = html.unescape(t or "").lower()
    t = re.sub(r"\s+[-|–—]\s+[^-|–—]{2,40}$", "", t)  # drop trailing " - Publisher"
    t = re.sub(r"[^\w\s]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def parse_feed(b):
    root = parse_xml_lenient(b)
    out = []
    for el in root.iter():
        if local(el.tag) not in ("item", "entry"):
            continue
        d = {"title": "", "link": "", "summary": "", "published": None, "raw": ""}
        raw_parts = []
        for ch in el:
            name = local(ch.tag)
            txt = "".join(ch.itertext()) if len(ch) else (ch.text or "")
            raw_parts.append(ET.tostring(ch, encoding="unicode"))
            if name == "title":
                d["title"] = strip_html(txt)
            elif name == "link":
                href = ch.get("href")
                if href and ch.get("rel", "alternate") == "alternate":
                    d["link"] = href
                elif not href and txt.strip():
                    d["link"] = txt.strip()
            elif name in ("description", "summary", "encoded", "content") and not d["summary"]:
                d["summary"] = strip_html(txt)[:1200]
            elif name in ("pubDate", "published", "updated", "date") and d["published"] is None:
                d["published"] = parse_date(txt)
        d["raw"] = html.unescape(" ".join(raw_parts))
        if d["title"] or d["link"]:
            out.append(d)
    return out


def fetch_feeds():
    items, report = [], []
    for f in FEEDS:
        st, parsed, err = None, [], None
        for attempt in range(3):  # Bing News RSS intermittently answers 200 with an empty channel
            try:
                st, b, ct = http_get(f["url"])
                parsed = parse_feed(b)
                err = None
            except urllib.error.HTTPError as e:
                st, parsed, err = e.code, [], None
            except Exception as e:
                st, parsed, err = f"ERR {type(e).__name__}", [], None
            if parsed:
                break
            time.sleep(2 + attempt * 2)
        try:
            report.append({"feed": f["name"], "status": st, "items": len(parsed), "ok": st == 200 and len(parsed) > 0})
            for it in parsed:
                it["feed"] = f["name"]
                it["topic_hint"] = f["topic_hint"]
                items.append(it)
        except Exception as e:
            report.append({"feed": f["name"], "status": f"ERR {type(e).__name__}", "items": 0, "ok": False})
    return items, report


# ---------------- scoring ----------------
def score_item(it):
    title = it["title"]
    text = (title + " " + it.get("summary", "")).lower()
    tl = title.lower()
    reasons, topics = [], []
    for pat in EXCLUDE_STOCK:
        if re.search(pat, tl):
            return -99, ["exclude_stock:" + pat], []
    for pat in EXCLUDE_POLITICS:
        if re.search(pat, tl):
            return -99, ["exclude_politics:" + pat], []
    for pat in EXCLUDE_LISTICLE:
        if re.search(pat, tl):
            return -99, ["exclude_listicle:" + pat], []
    score = 0
    humanoid = any(k in text for k in HUMANOID_STRONG)
    if humanoid:
        score += 5; topics.append("humanoid"); reasons.append("humanoid_kw")
    elif ROBOT_WORD.search(text) and any(k in text for k in ["nvidia", "tesla", "figure", "robotics"]):
        score += 3; topics.append("humanoid"); reasons.append("robot_kw")
    if any(re.search(p, text) for p in X_PLATFORM):
        score += 5; topics.append("x_platform"); reasons.append("x_platform_kw")
    if any(k in text for k in SPACEX):
        score += 3; topics.append("spacex"); reasons.append("spacex_kw")
        if any(k in text for k in ["starship", "catch", "launch", "orbit", "flight"]):
            score += 2; reasons.append("spacex_event")
    musk = any(k in tl for k in MUSK)
    if musk and not topics:
        score += 2; topics.append("musk"); reasons.append("musk_title")
    elif musk:
        score += 1; reasons.append("musk_title")
    ai = any(k in text for k in AI_NAMES)
    if ai and "humanoid" not in topics:
        if any(k in tl for k in AI_LAUNCH):
            score += 4; topics.append("ai"); reasons.append("ai_launch")
        else:
            score += 1; topics.append("ai_general"); reasons.append("ai_mention")
    if any(k in tl for k in EVENT_WORDS):
        score += 1; reasons.append("event_word")
    # hint from dedicated feed
    if it.get("topic_hint") == "humanoid" and "humanoid" not in topics and ROBOT_WORD.search(text):
        score += 1
    if not topics or topics == ["ai_general"]:
        score = min(score, 2)
    return score, reasons, topics


# ---------------- FxEmbed ----------------
def fx_lookup(user, sid):
    url = f"https://api.fxtwitter.com/{user}/status/{sid}"
    try:
        st, b, ct = http_get(url, timeout=20, max_bytes=2_000_000)
        j = json.loads(b.decode("utf-8", "replace"))
        tw = j.get("tweet") or {}
        if not tw:
            return {"url": f"https://x.com/{user}/status/{sid}", "fx_status": st, "ok": False}
        media = []
        for m in ((tw.get("media") or {}).get("all") or [])[:3]:
            media.append({"type": m.get("type"), "url": m.get("url")})
        return {
            "url": tw.get("url") or f"https://x.com/{user}/status/{sid}",
            "fx_status": st, "ok": True,
            "author": (tw.get("author") or {}).get("screen_name"),
            "author_name": (tw.get("author") or {}).get("name"),
            "text": tw.get("text"),
            "likes": tw.get("likes"), "retweets": tw.get("retweets"), "replies": tw.get("replies"),
            "views": tw.get("views"), "created_at": tw.get("created_at"),
            "media": media,
        }
    except urllib.error.HTTPError as e:
        return {"url": f"https://x.com/{user}/status/{sid}", "fx_status": e.code, "ok": False}
    except Exception as e:
        return {"url": f"https://x.com/{user}/status/{sid}", "fx_status": type(e).__name__, "ok": False}


def find_x_refs(it, fetch_page=True):
    blob = " ".join([it.get("link", ""), it.get("summary", ""), it.get("raw", "")])
    refs = [(u, s) for u, s in X_STATUS_RE.findall(blob) if u.lower() not in ("i", "intent")]
    page_checked = False
    if not refs and fetch_page and it.get("link", "").startswith("http"):
        try:
            st, b, ct = http_get(it["link"], timeout=20, max_bytes=3_000_000)
            page_checked = True
            if "html" in (ct or "") or b[:200].lstrip().startswith(b"<"):
                refs = [(u, s) for u, s in X_STATUS_RE.findall(html.unescape(b.decode("utf-8", "replace")))
                        if u.lower() not in ("i", "intent", "share")]
        except Exception:
            page_checked = True
    seen, uniq = set(), []
    for u, s in refs:
        if s not in seen:
            seen.add(s); uniq.append((u, s))
    return uniq[:2], page_checked


# ---------------- state ----------------
def load_state():
    try:
        with open(STATE) as f:
            s = json.load(f)
    except Exception:
        s = {}
    s.setdefault("seen_urls", [])
    s.setdefault("seen_titles", [])
    s.setdefault("pending", [])
    s.setdefault("wakes", [])
    s.setdefault("runs", 0)
    return s


def save_state(s):
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(s, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE)


def touch_seen(state, pairs):
    """Record (url, title) pairs as seen, moving re-observed ones to the recent end."""
    urls, titles = state["seen_urls"], state["seen_titles"]
    us, ts = set(urls), set(titles)
    for cu, nt in pairs:
        if cu:
            if cu in us:
                urls.remove(cu)
            urls.append(cu); us.add(cu)
        if nt:
            if nt in ts:
                titles.remove(nt)
            titles.append(nt); ts.add(nt)


def trim_seen(state, current_pairs):
    cur_u = {cu for cu, _ in current_pairs if cu}
    cur_t = {nt for _, nt in current_pairs if nt}
    for key, cur in (("seen_urls", cur_u), ("seen_titles", cur_t)):
        lst = state[key]
        if len(lst) <= KEEP_TOTAL:
            continue
        keep_old = [x for x in lst if x in cur]
        rest = [x for x in lst if x not in cur]
        room = max(KEEP_RECENT, KEEP_TOTAL - len(keep_old))
        state[key] = keep_old + rest[-room:]


def wake_gate(state, now):
    today = now.astimezone(TZ).strftime("%F")
    todays = [w for w in state["wakes"] if w.get("day") == today and w.get("ok")]
    if len(todays) >= MAX_WAKES_PER_DAY:
        return False, f"daily cap reached ({len(todays)}/{MAX_WAKES_PER_DAY} on {today})"
    oks = [w for w in state["wakes"] if w.get("ok")]
    if oks:
        last = max(w["ts"] for w in oks)
        if now.timestamp() - last < COOLDOWN_SEC:
            return False, f"cooldown ({int((now.timestamp()-last)/60)} min since last wake < 180)"
    return True, "ok"


# ---------------- signing ----------------
def read_secret():
    return os.environ.get("X_NEWS_WEBHOOK_SECRET", "").strip()


def webhook_url():
    return os.environ.get("X_NEWS_WEBHOOK_URL", "").strip()


def sign(body_str, t, secret):
    mac = hmac.new(secret.encode("utf-8"), f"{t}.{body_str}".encode("utf-8"), hashlib.sha256).hexdigest()
    return f"t={t},v1={mac}"


def send_webhook(payload):
    url = webhook_url()
    if not url or not read_secret():
        return None, "missing X_NEWS_WEBHOOK_URL or X_NEWS_WEBHOOK_SECRET"
    body_str = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    t = int(time.time())
    sig = sign(body_str, t, read_secret())
    req = urllib.request.Request(url, data=body_str.encode("utf-8"), method="POST", headers={
        "Content-Type": "application/json; charset=utf-8", "User-Agent": UA, SIG_HEADER: sig})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read(2000).decode("utf-8", "replace")[:300]
    except urllib.error.HTTPError as e:
        return e.code, e.read(2000).decode("utf-8", "replace")[:300]
    except Exception as e:
        return None, type(e).__name__


def selftest_sign():
    secret = read_secret()
    body = json.dumps({"selftest": True, "text": "測試"}, ensure_ascii=False, separators=(",", ":"))
    t = 1797900000
    h = sign(body, t, secret)
    m = re.fullmatch(r"t=(\d+),v1=([0-9a-f]{64})", h)
    ref = hmac.new(secret.encode(), f"{t}.{body}".encode(), hashlib.sha256).hexdigest()
    ok_fmt = bool(m) and m.group(1) == str(t)
    ok_mac = bool(m) and hmac.compare_digest(m.group(2), ref)
    tampered = hmac.new(secret.encode(), f"{t}.{body} ".encode(), hashlib.sha256).hexdigest()
    ok_tamper = bool(m) and not hmac.compare_digest(m.group(2), tampered)
    ok_secret = len(secret) > 0
    print(json.dumps({"format_ok": ok_fmt, "hmac_matches_reference": ok_mac, "tamper_detected": ok_tamper,
                      "secret_loaded_nonempty": ok_secret, "header": SIG_HEADER}))
    return 0 if (ok_fmt and ok_mac and ok_tamper and ok_secret) else 1


# ---------------- main logic ----------------
def build_candidates(items, state, now, baseline_urls, baseline_titles, enrich=True):
    cands = []
    fresh_seen = []
    baseline_dt = parse_date(state.get("baseline_at")) if state.get("baseline_at") else None
    for it in items:
        cu = canon_url(it["link"])
        nt = norm_title(it["title"])
        if not cu and not nt:
            continue
        is_new = cu not in baseline_urls and nt not in baseline_titles
        fresh_seen.append((cu, nt))
        if not is_new:
            continue
        pub = it.get("published")
        age_h = (now - pub).total_seconds() / 3600 if pub else None
        if age_h is not None and age_h > MAX_AGE_H:
            continue
        # Items published before the baseline are old news that a rotating news search
        # (Bing) surfaced late; record them as seen but never treat them as breaking.
        if pub is not None and baseline_dt is not None and pub < baseline_dt:
            continue
        sc, reasons, topics = score_item(it)
        if sc >= MIN_SCORE:
            cands.append({
                "title": it["title"], "url": cu, "norm_title": nt, "feed": it["feed"],
                "summary": it.get("summary", "")[:600],
                "published": pub.astimezone(TZ).strftime("%F %H:%M Taipei") if pub else None,
                "age_h": round(age_h, 1) if age_h is not None else None,
                "score": sc, "topics": topics, "reasons": reasons,
                "_raw": it.get("raw", ""), "_link": it.get("link", ""),
            })
    # dedupe candidates among themselves (same story from several feeds)
    cands.sort(key=lambda c: (-c["score"], c["age_h"] if c["age_h"] is not None else 99))
    uniq, us, ut = [], set(), set()
    for c in cands:
        if c["url"] in us or c["norm_title"] in ut:
            continue
        us.add(c["url"]); ut.add(c["norm_title"]); uniq.append(c)
    if enrich:
        pages = 0
        for c in uniq[:MAX_ITEMS_PER_WAKE * 2]:
            fake = {"link": c["_link"] if "bing.com" not in c["_link"] else c["url"], "summary": c["summary"], "raw": c["_raw"]}
            refs, _ = find_x_refs(fake, fetch_page=pages < MAX_PAGE_FETCHES)
            pages += 1
            c["x_posts"] = [fx_lookup(u, s) for u, s in refs]
    for c in uniq:
        c.pop("_raw", None); c.pop("_link", None)
    return uniq, fresh_seen


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--init-baseline", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--selftest-sign", action="store_true")
    a = ap.parse_args()
    if a.selftest_sign:
        return selftest_sign()

    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    lf = open(LOCK, "w")
    try:
        fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("another prefilter run holds the lock; exit")
        return 0

    now = datetime.now(timezone.utc)
    state = load_state()
    items, report = fetch_feeds()
    ok_feeds = [r for r in report if r["ok"]]
    log("feeds: " + ", ".join(f"{r['feed']}={r['status']}/{r['items']}" for r in report))
    if not ok_feeds:
        log("ERROR: no feed returned parseable items; exit without changes")
        return 1

    if a.init_baseline:
        pairs = [(canon_url(it["link"]), norm_title(it["title"])) for it in items]
        touch_seen(state, pairs)
        trim_seen(state, pairs)
        urls, titles = set(state["seen_urls"]), set(state["seen_titles"])
        state["baseline_at"] = now.astimezone(TZ).isoformat()
        state["baseline_unique_urls"] = len(urls)
        state["baseline_unique_titles"] = len(titles)
        state["pending"] = []
        save_state(state)
        log(f"baseline recorded: {len(items)} feed items, {len(urls)} unique URLs, {len(titles)} unique titles (no webhook)")
        return 0

    if not state.get("baseline_at"):
        log("no baseline yet; run --init-baseline first. exit without waking")
        return 1

    base_urls, base_titles = set(state["seen_urls"]), set(state["seen_titles"])
    # pending candidates from earlier runs (held by cap/cooldown) are re-considered if still unseen-delivered
    pend = [p for p in state["pending"] if now.timestamp() - p.get("first_seen_ts", 0) < PENDING_MAX_AGE_H * 3600]
    pend_urls = {p["url"] for p in pend}
    cands, fresh_seen = build_candidates(items, state, now, base_urls - pend_urls,
                                         base_titles - {p["norm_title"] for p in pend}, enrich=True)
    # merge: keep enriched pending info
    merged, mu = [], set()
    for c in cands + pend:
        if c["url"] in mu:
            continue
        mu.add(c["url"]); merged.append(c)
    merged.sort(key=lambda c: (-c["score"], c.get("age_h") or 99))
    new_count = sum(1 for cu, nt in fresh_seen if cu not in base_urls and nt not in base_titles)
    log(f"new unseen items: {new_count}; high-signal candidates (incl. pending): {len(merged)}")
    for c in merged[:10]:
        xp = c.get("x_posts") or []
        log(f"  cand score={c['score']} topics={c['topics']} feed={c['feed']} age={c.get('age_h')}h | {c['title']} | {c['url']}"
            + (f" | x_posts={[(x.get('author'), x.get('views'), x.get('ok')) for x in xp]}" if xp else ""))

    gate_ok, gate_reason = wake_gate(state, now)

    if a.dry_run:
        log(f"dry-run: wake gate = {gate_ok} ({gate_reason}); would {'SEND' if merged and gate_ok else 'NOT send'} webhook; state unchanged")
        print(json.dumps({"dry_run": True, "feeds": report, "new_unseen_items": new_count,
                          "candidates": merged[:10], "wake_gate_ok": gate_ok, "wake_gate_reason": gate_reason},
                         ensure_ascii=False, indent=1))
        return 0

    # normal mode: mark non-candidate fresh items as seen now; candidates are marked once handled
    state["runs"] = state.get("runs", 0) + 1
    state["last_run"] = now.astimezone(TZ).isoformat()
    cand_urls = {c["url"] for c in merged}
    cand_titles = {c["norm_title"] for c in merged}
    touch_seen(state, [(cu, nt) for cu, nt in fresh_seen if cu not in cand_urls and nt not in cand_titles])

    if not merged:
        state["pending"] = []
        trim_seen(state, fresh_seen)
        save_state(state)
        log("no high-signal candidate; quiet exit")
        return 0

    if not gate_ok:
        for c in merged:
            c.setdefault("first_seen_ts", now.timestamp())
        state["pending"] = merged[:20]
        trim_seen(state, fresh_seen)
        save_state(state)
        log(f"candidates held as pending: {gate_reason}")
        return 0

    chosen = merged[:MAX_ITEMS_PER_WAKE]
    payload = {
        "event": "breaking_news_prefilter",
        "routine": "突發熱點預篩草稿",
        "generated_at": now.astimezone(TZ).strftime("%F %H:%M Taipei"),
        "instruction": "Verify these fresh high-signal items, then draft 突發-style Traditional Chinese X posts (no 。/；, no links in body, end with a punchline, no engagement bait, skip anything already delivered).",
        "items": [{k: c.get(k) for k in ("title", "url", "feed", "summary", "published", "score", "topics", "x_posts")} for c in chosen],
    }
    status, resp = send_webhook(payload)
    ok = status is not None and 200 <= status < 300
    state["wakes"].append({"ts": now.timestamp(), "day": now.astimezone(TZ).strftime("%F"),
                           "at": now.astimezone(TZ).isoformat(), "status": status, "ok": ok,
                           "titles": [c["title"] for c in chosen]})
    state["wakes"] = state["wakes"][-100:]
    touch_seen(state, [(c["url"], c["norm_title"]) for c in merged])
    state["pending"] = []
    trim_seen(state, fresh_seen)
    save_state(state)
    log(f"webhook POST status={status} ok={ok} items={len(chosen)}")
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
