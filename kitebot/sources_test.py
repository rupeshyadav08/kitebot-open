"""Check which research sources the bots can actually reach, and how fast.

`python -m kitebot sources-test` asks Claude to run one web search limited to each source's
domain (the same server-side web search the bots use), in parallel, and records results,
errors and time. Then it runs one combined research call over all sources and prints the
summary and how long it took. Writes reports/sources_test.md.
"""
from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from .sources import SOURCES, search_urls

DOMAINS = {
    "SEBI": "sebi.gov.in", "NSE": "nseindia.com", "BSE": "bseindia.com", "RBI": "rbi.org.in",
    "RBI DBIE": "dbie.rbi.org.in", "Screener": "screener.in", "Tickertape": "tickertape.in",
    "Investing.com": "investing.com", "Moneycontrol": "moneycontrol.com",
    "Economic Times": "economictimes.indiatimes.com", "Business Standard": "business-standard.com",
    "Livemint": "livemint.com", "Reuters": "reuters.com", "Finology": "ticker.finology.in",
    "Reddit": "reddit.com",
}
MODEL = os.environ.get("CLAUDE_MODEL") or "claude-opus-5-5"


def _errors(resp) -> list[str]:
    out = []
    for b in getattr(resp, "content", None) or []:
        if getattr(b, "type", "") == "web_search_tool_result":
            c = getattr(b, "content", None)
            code = getattr(c, "error_code", None) if not isinstance(c, list) else None
            if code:
                out.append(str(code))
    return out


def probe(client, name: str, domain: str) -> dict:
    t0 = time.time()
    try:
        r = client.messages.create(
            model=MODEL, max_tokens=600,
            tools=[{"type": "web_search_20260209", "name": "web_search", "max_uses": 1, "allowed_domains": [domain]}],
            messages=[{"role": "user", "content": f"Search {domain} for the latest Indian stock market news or data "
                       "(Nifty, Sensex, FII flows, RBI, results). Reply in one line: the newest item you found, its date, "
                       "and the page title. If nothing came back, say NONE."}])
        urls = search_urls(r)
        text = " ".join(b.text for b in r.content if getattr(b, "type", "") == "text").strip().replace("\n", " ")
        return {"name": name, "domain": domain, "ok": bool(urls), "results": len(urls), "errors": _errors(r),
                "seconds": round(time.time() - t0, 1), "top": urls[0]["url"] if urls else "", "said": text[:220]}
    except Exception as e:
        return {"name": name, "domain": domain, "ok": False, "results": 0, "errors": [type(e).__name__],
                "seconds": round(time.time() - t0, 1), "top": "", "said": str(e)[:200]}


def full_research(client) -> dict:
    t0 = time.time()
    msgs = [{"role": "user", "content": (
        f"Today is {datetime.now():%A %d %B %Y}. Research the Indian market for tomorrow's session as a trading desk "
        f"would. Use these sources: {SOURCES}. Cover: global cues and GIFT Nifty, FII/DII flows, RBI or SEBI news, "
        "notable results or corporate news in Nifty heavyweights, India VIX, and retail mood on Reddit. Then give a "
        "short summary (under 200 words) with a bias for Nifty (up, down or flat) and how confident you are. "
        "Cite dates.")}]
    tools = [{"type": "web_search_20260209", "name": "web_search", "max_uses": 15}]
    r = client.messages.create(model=MODEL, max_tokens=6000, thinking={"type": "adaptive"}, tools=tools, messages=msgs)
    urls = search_urls(r)
    for _ in range(4):
        if r.stop_reason != "pause_turn":
            break
        msgs = msgs + [{"role": "assistant", "content": r.content}]
        r = client.messages.create(model=MODEL, max_tokens=6000, thinking={"type": "adaptive"}, tools=tools, messages=msgs)
        urls += [u for u in search_urls(r) if u not in urls]
    text = "\n".join(b.text for b in r.content if getattr(b, "type", "") == "text").strip()
    return {"seconds": round(time.time() - t0, 1), "pages": urls, "summary": text}


def run(reports_dir: Path, client=None) -> str:
    if client is None:
        import anthropic
        client = anthropic.Anthropic()
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=8) as ex:
        rows = list(ex.map(lambda kv: probe(client, *kv), DOMAINS.items()))
    probe_time = round(time.time() - t0, 1)
    res = full_research(client)
    by_site = {}
    for u in res["pages"]:
        for name, d in DOMAINS.items():
            if d in u["url"]:
                by_site[name] = by_site.get(name, 0) + 1
    lines = [f"# Research sources test, {datetime.now():%a %d %b %Y %H:%M} IST", "",
             f"One web search per source, run in parallel: {probe_time}s in total.", "",
             "| Source | Reachable | Results | Time (s) | Newest item found |", "|---|---|---|---|---|"]
    for r in rows:
        said = (r["said"] or ", ".join(r["errors"])).replace("|", "/")
        lines.append(f"| {r['name']} ({r['domain']}) | {'yes' if r['ok'] else 'NO ' + ','.join(r['errors'])} | "
                     f"{r['results']} | {r['seconds']} | {said} |")
    lines += ["", f"## Full research run: {res['seconds']}s, {len(res['pages'])} pages read", "",
              "Pages by source: " + (", ".join(f"{k} {v}" for k, v in sorted(by_site.items(), key=lambda x: -x[1])) or "none"),
              "", res["summary"], "", "### Pages read", ""]
    lines += [f"- [{u['title'] or u['url']}]({u['url']})" for u in res["pages"][:30]]
    from .feeds import collect
    t1 = time.time()
    items, status = collect()
    lines += ["", f"## Direct feeds from this machine ({round(time.time() - t1, 1)}s)", "",
              "For sites that block the web-search crawler.", ""]
    lines += [f"- {k}: {v}" for k, v in status.items()]
    md = "\n".join(lines) + "\n"
    (reports_dir / "sources_test.md").write_text(md)
    print(md)
    return md
