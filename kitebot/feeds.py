"""Headlines fetched directly from sites that block Anthropic's web-search crawler.

Economic Times, Livemint and Hindu BusinessLine publish RSS feeds (Business Standard's feed refuses the VM,
but web search reaches that site). This runs
wherever the bot runs (for example a small VM), with short timeouts, and never raises: a site that fails is
just left out. News is cached for 10 minutes in data/.
We respect sites that refuse bots: Moneycontrol returns 403 to automated requests, so it is not
fetched; Reuters has no public feed. Reddit: if REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET are set
(a free "script" app at reddit.com/prefs/apps), the official OAuth API is used; otherwise one
subreddit's public RSS is read per 30 minutes, rotating, to stay inside Reddit's rate limit.
Set KITEBOT_FEEDS=0 to turn this off (the tests do).
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from pathlib import Path

UA = "kitebot-paper-research/1.0 (personal, non-commercial)"
RSS = {
    "Economic Times": ["https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms"],
    "Livemint": ["https://www.livemint.com/rss/markets"],
    "Hindu BusinessLine": ["https://www.thehindubusinessline.com/markets/feeder/default.rss"],
}
REDDIT = ["IndianStockMarket", "IndiaInvestments", "stocktechindia"]
CACHE_SECONDS = 600
REDDIT_CACHE_SECONDS = 1800
ATOM = "{http://www.w3.org/2005/Atom}"


def _get(url: str, timeout: float = 8.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(2_000_000)


def rss(source: str, url: str, max_age_h: float = 24) -> list[dict]:
    root = ET.fromstring(_get(url))
    out, now = [], time.time()
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        when = it.findtext("pubDate") or ""
        try:
            ts = parsedate_to_datetime(when).timestamp()
        except Exception:
            ts = now
        if title and now - ts <= max_age_h * 3600:
            out.append({"source": source, "title": re.sub(r"\s+", " ", title)[:200], "ts": ts,
                        "url": (it.findtext("link") or "").strip()})
    return out


_token: dict = {}


def _reddit_token() -> str | None:
    cid, sec = os.environ.get("REDDIT_CLIENT_ID"), os.environ.get("REDDIT_CLIENT_SECRET")
    if not cid or not sec:
        return None
    if _token.get("exp", 0) > time.time() + 60:
        return _token["v"]
    import base64
    import urllib.parse
    req = urllib.request.Request("https://www.reddit.com/api/v1/access_token",
                                 data=urllib.parse.urlencode({"grant_type": "client_credentials"}).encode(),
                                 headers={"User-Agent": UA, "Authorization": "Basic " +
                                          base64.b64encode(f"{cid}:{sec}".encode()).decode()})
    with urllib.request.urlopen(req, timeout=8) as r:
        d = json.loads(r.read())
    _token.update(v=d["access_token"], exp=time.time() + d.get("expires_in", 3600))
    return _token["v"]


def reddit_rss(sub: str) -> list[dict]:
    root = ET.fromstring(_get(f"https://www.reddit.com/r/{sub}/.rss"))
    out = []
    for e in root.iter(f"{ATOM}entry"):
        title = (e.findtext(f"{ATOM}title") or "").strip()
        when = e.findtext(f"{ATOM}updated") or ""
        try:
            from datetime import datetime
            ts = datetime.fromisoformat(when.replace("Z", "+00:00")).timestamp()
        except Exception:
            ts = time.time()
        link = e.find(f"{ATOM}link")
        if title:
            out.append({"source": f"Reddit r/{sub}", "title": title[:200], "ts": ts,
                        "url": link.get("href", "") if link is not None else ""})
    return out


def reddit(sub: str, limit: int = 12) -> list[dict]:
    """Official OAuth API (needs REDDIT_CLIENT_ID/SECRET)."""
    tok = _reddit_token()
    req = urllib.request.Request(f"https://oauth.reddit.com/r/{sub}/hot?limit={limit}",
                                 headers={"User-Agent": UA, "Authorization": f"bearer {tok}"})
    with urllib.request.urlopen(req, timeout=8) as r:
        d = json.loads(r.read())
    out = []
    for c in d.get("data", {}).get("children", []):
        p = c.get("data", {})
        if p.get("stickied"):
            continue
        out.append({"source": f"Reddit r/{sub}", "title": (p.get("title") or "")[:200], "ts": p.get("created_utc", 0),
                    "url": "https://www.reddit.com" + p.get("permalink", ""), "score": p.get("score", 0),
                    "comments": p.get("num_comments", 0)})
    return out


def collect() -> tuple[list[dict], dict]:
    items, status = [], {}
    for src, urls in RSS.items():
        got, err = [], None
        for u in urls:
            try:
                got += rss(src, u)
            except Exception as e:
                err = type(e).__name__
        items += got
        status[src] = f"{len(got)} headlines" if got else f"failed ({err})"
    if os.environ.get("REDDIT_CLIENT_ID") and os.environ.get("REDDIT_CLIENT_SECRET"):
        subs, fetch, how = REDDIT, reddit, "API"
    else:       # no API app: one subreddit per 30 minutes, rotating, to respect the rate limit
        subs, fetch, how = [REDDIT[int(time.time() // REDDIT_CACHE_SECONDS) % len(REDDIT)]], reddit_rss, "RSS"
    for sub in subs:
        try:
            got = fetch(sub)
            items += got
            status[f"Reddit r/{sub}"] = f"{len(got)} posts ({how})"
        except Exception as e:
            status[f"Reddit r/{sub}"] = f"failed ({type(e).__name__}, {how})"
    seen, uniq = set(), []
    for it in sorted(items, key=lambda x: -x["ts"]):
        k = it["title"].lower()
        if k not in seen:
            seen.add(k); uniq.append(it)
    return uniq, status


def digest(cache_dir: Path | None = None, max_items: int = 40) -> str:
    """Text block for Claude's prompt, or "" if disabled or nothing could be fetched."""
    if os.environ.get("KITEBOT_FEEDS", "1") == "0":
        return ""
    cache = (cache_dir or Path("data")) / "feeds_cache.json"
    data = None
    try:
        if cache.exists() and time.time() - cache.stat().st_mtime < CACHE_SECONDS:
            data = json.loads(cache.read_text())
    except Exception:
        data = None
    if data is None:
        items, status = collect()
        data = {"items": items, "status": status}
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(data))
        except Exception:
            pass
    items = data["items"]
    if not items:
        return ""
    news = [i for i in items if not i["source"].startswith("Reddit")][:max_items - 12]
    red = [i for i in items if i["source"].startswith("Reddit")][:12]
    fmt = lambda i: (f"- [{i['source']}, {time.strftime('%d %b %H:%M', time.localtime(i['ts']))}] {i['title']}"
                     + (f" (score {i['score']}, {i['comments']} comments)" if "score" in i else ""))
    out = ["Headlines fetched directly from sites your web search cannot open (newest first):"]
    out += [fmt(i) for i in news]
    if red:
        out += ["Reddit retail chatter (mood only; never trade on it unless an official or news source confirms):"]
        out += [fmt(i) for i in red]
    return "\n".join(out)


if __name__ == "__main__":
    items, status = collect()
    for k, v in status.items():
        print(f"{k}: {v}")
    os.environ["KITEBOT_FEEDS"] = "1"
    print(digest(Path("/tmp")))
