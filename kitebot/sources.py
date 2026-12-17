"""News sources Claude is pointed at, and a helper that records which pages it actually read."""
from __future__ import annotations

SOURCES = ("SEBI circulars and orders (sebi.gov.in), NSE and BSE announcements and circulars "
           "(nseindia.com, bseindia.com), RBI press releases and the RBI DBIE database (rbi.org.in, "
           "dbie.rbi.org.in), company fundamentals on screener.in and tickertape.in, global markets, "
           "futures and the economic calendar on in.investing.com, news from Business Standard, Hindu "
           "BusinessLine, Economic Times, Livemint and ticker.finology.in, and retail sentiment on "
           "Reddit (r/IndianStockMarket, r/IndiaInvestments, r/stocktechindia). Treat Reddit as mood only: "
           "never trade on a Reddit claim unless an official or news source confirms it")


def search_urls(resp) -> list[dict]:
    """Pages returned by web search in one API response: [{'title', 'url'}]."""
    out = []
    for b in getattr(resp, "content", None) or []:
        if getattr(b, "type", "") != "web_search_tool_result":
            continue
        c = getattr(b, "content", None)
        if not isinstance(c, list):
            continue
        for r in c:
            url = getattr(r, "url", None) or (r.get("url") if isinstance(r, dict) else None)
            title = getattr(r, "title", None) or (r.get("title") if isinstance(r, dict) else "")
            if url and all(x["url"] != url for x in out):
                out.append({"title": (title or "")[:120], "url": url})
    return out


def search_errors(resp) -> list[str]:
    """Error codes from failed web searches in one API response (e.g. 'too_many_requests')."""
    out = []
    for b in getattr(resp, "content", None) or []:
        if getattr(b, "type", "") != "web_search_tool_result":
            continue
        c = getattr(b, "content", None)
        if isinstance(c, list):
            continue
        code = getattr(c, "error_code", None) or (c.get("error_code") if isinstance(c, dict) else None)
        out.append(str(code or "unknown"))
    return out
