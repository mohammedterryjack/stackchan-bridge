"""Web search MCP: DuckDuckGo HTML + page read. Spoken plain text; fail loudly.

DuckDuckGo shows a bot check to the whole IP when scripted searches come in bursts, and keeps it up longer if
retried. All network rules live in stackchan_http: a 5 minute on-disk response cache (nothing in RAM), at least 2 s
between DuckDuckGo requests, an honest identifying User-Agent (a Chrome UA gets the bot check), and on a bot check
(202 / anomaly page) or a dropped connection no retry: a 15 minute cooldown, persisted on disk, during which every
search fails at once with a spoken message and sends nothing. No other engine.

Each call has one overall time budget (BUDGET_S, safely under mcp_pipe's 8 s deadline) covering the gap wait,
DNS, connect, redirects and body (curl's total timeout), so the tool always answers itself instead of being killed
by the pipe."""
from __future__ import annotations

import html as html_lib
import re
import time
from urllib.parse import parse_qs, unquote, urlparse

import stackchan_http as sh
from app import mcp

from mcp_tool_log import get_logger

BUDGET_S = 6.5  # whole call, all requests and waits; mcp_pipe kills the server at 8 s
MAX_BODY = 2 * 1024 * 1024
MAX_RESULTS = 8
DEFAULT_RESULTS = 5
DEFAULT_FETCH = 2500
MAX_FETCH = 4000
DDG_URL = "https://html.duckduckgo.com/html/"
DDG_KEY = "duckduckgo"
DDG_LABEL = "DuckDuckGo"
COOLDOWN_S = 15 * 60

log = get_logger("WEB_SEARCH")

_last_urls: list[str] = []  # in-memory only: URLs from the most recent web_search (a few links, not page text)


def _timeout_msg(what: str) -> RuntimeError:
    return RuntimeError(f"{what} didn't answer within {BUDGET_S:g} seconds; try again in a minute.")


def _bot_check(r: sh.Response) -> None:
    body = r.text
    if r.status_code == 202 or (r.status_code == 200 and "anomaly" in body.lower() and "result__a" not in body):
        raise sh.start_cooldown(DDG_KEY, COOLDOWN_S, f"bot check, HTTP {r.status_code}", DDG_LABEL)


def _ddg_post(q: str, deadline: float) -> str:
    """One DuckDuckGo request (or a cached one), respecting cooldown and the minimum gap (counted in the budget); bot
    check or dropped connection -> cooldown."""
    try:
        r = sh.post(DDG_URL, data={"q": q, "b": "", "kl": "uk-en"}, profile="ddg", key=DDG_KEY, deadline=deadline,
                    ok_status=(202,), max_body=MAX_BODY, validate=_bot_check)
    except sh.HostTimeout:
        log.warning("DuckDuckGo over the budget; gave up")
        raise _timeout_msg(DDG_LABEL) from None
    except sh.HostUnreachable as e:
        raise sh.start_cooldown(DDG_KEY, COOLDOWN_S, f"connection dropped: {type(e.__cause__).__name__}", DDG_LABEL) from e
    return r.text


def _fetch(u: str, deadline: float) -> str:
    try:
        r = sh.get(u, profile="web", deadline=deadline, max_body=MAX_BODY)
    except sh.HostTimeout:
        log.warning("web_read over the budget; gave up")
        raise _timeout_msg("That website") from None
    ctype = (r.headers.get("content-type") or "").lower()
    if "html" not in ctype and "text" not in ctype and "json" not in ctype:
        raise RuntimeError(f"unsupported content-type: {ctype or 'unknown'}")
    return r.text


def _clean(text: str) -> str:
    t = html_lib.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    return re.sub(r"\s+", " ", t).strip()


def _unwrap_ddg(href: str) -> str:
    # DDG redirect links: /l/?uddg=<url>
    if "uddg=" in href:
        qs = parse_qs(urlparse(href).query)
        if "uddg" in qs:
            return unquote(qs["uddg"][0])
    if href.startswith("//"):
        return "https:" + href
    return href


@mcp.tool()
def web_search(query: str, max_results: int = DEFAULT_RESULTS) -> str:
    """Search the web for facts and questions no other tool covers."""
    q = (query or "").strip()
    deadline = time.monotonic() + BUDGET_S
    if not q:
        raise ValueError("query required")
    if not 1 <= max_results <= MAX_RESULTS:
        raise ValueError(f"max_results must be 1..{MAX_RESULTS}")
    body = _ddg_post(q, deadline)
    # Parse result blocks
    results = []
    # Each result: <a class="result__a" href="...">title</a> ... <a class="result__snippet"> or <td class="result-snippet">
    for m in re.finditer(
        r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>(.*?)<(?:a class="result__snippet"|td class="result-snippet")[^>]*>(.*?)</',
        body,
        flags=re.I | re.S,
    ):
        url = _unwrap_ddg(html_lib.unescape(m.group(1)))
        title = _clean(m.group(2))
        snippet = _clean(m.group(4))
        if not title or not url or url.startswith("https://duckduckgo.com"):
            continue
        results.append((title, url, snippet))
        if len(results) >= max_results:
            break
    if not results:
        # alternate markup
        for m in re.finditer(
            r'<a[^>]+class="[^"]*result__a[^"]*"[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
            body,
            flags=re.I | re.S,
        ):
            url = _unwrap_ddg(html_lib.unescape(m.group(1)))
            title = _clean(m.group(2))
            if title and url and "duckduckgo.com" not in url:
                results.append((title, url, ""))
            if len(results) >= max_results:
                break
    if not results:
        raise RuntimeError(f"DuckDuckGo returned no results for {q!r} (blocked or empty)")
    _last_urls[:] = [u for _, u, _ in results]
    lines = []
    for i, (title, url, snip) in enumerate(results, 1):
        if len(snip) > 160:
            snip = snip[:160].rsplit(" ", 1)[0] + "..."
        lines.append(f"{title} – {snip} (result {i})" if snip else f"{title} (result {i})")
    return "\n".join(lines)


@mcp.tool()
def web_read(url: str, max_length: int = DEFAULT_FETCH) -> str:
    """Read a web page in full: a web_search result number, a web address or a site name."""
    deadline = time.monotonic() + BUDGET_S
    u = str(url or "").strip()
    m = re.fullmatch(r"(?:result\s*)?(\d{1,2})", u, re.I)
    if m:
        n = int(m.group(1))
        if not _last_urls:
            raise ValueError("no recent web_search; search first or give a web address")
        if not 1 <= n <= len(_last_urls):
            raise ValueError(f"result must be 1..{len(_last_urls)}")
        u = _last_urls[n - 1]
    if re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}(/\S*)?", u, re.I):
        u = "https://" + u  # spoken bare domain, e.g. simonwillison.net
    if not u.startswith(("http://", "https://")):
        raise ValueError("url must be http(s)")
    if not 200 <= max_length <= MAX_FETCH:
        raise ValueError(f"max_length must be 200..{MAX_FETCH}")
    text = _clean(re.sub(r"(?is)<(script|style|noscript|svg|head)\b.*?</\1>", " ", _fetch(u, deadline)))
    if len(text) > max_length:
        text = text[:max_length] + "…"
    if not text:
        raise RuntimeError("empty body")
    return text
