"""Hacker News MCP: Firebase item API + Algolia search. Spoken plain text."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

import time

import stackchan_http as sh
from app import mcp

FB = "https://hacker-news.firebaseio.com/v0"
ALGOLIA = "https://hn.algolia.com/api/v1"
MAX_STORIES = 10
MAX_COMMENTS = 4
UA = "stackchan-hn/1.0"
CALL_BUDGET_S = 5.0
STORY_TYPES = {
    "top": "topstories",
    "new": "newstories",
    "ask_hn": "askstories",
    "show_hn": "showstories",
}


def _get_json(url: str, params: dict | None = None, ttl: float = 60) -> Any:
    """Shared client (stackchan_http): disk-cached for `ttl` seconds, honest UA, spoken error naming the host."""
    return sh.get(url, params=params, ua=UA, ttl=ttl, deadline=time.monotonic() + CALL_BUDGET_S).json()


def _item(item_id: int) -> dict | None:
    data = _get_json(f"{FB}/item/{int(item_id)}.json", ttl=300)
    if not data or data.get("deleted") or data.get("dead"):
        return None
    return data


def _story_line(it: dict) -> dict:
    return {
        "id": it.get("id"),
        "title": it.get("title"),
        "author": it.get("by"),
        "points": it.get("score"),
        "comments": it.get("descendants"),
    }


def _say(st: dict) -> str:
    bits = [st["title"] or "(untitled)", f"{st.get('points') or 0} points"]
    if st.get("comments") is not None:
        bits.append(f"{st['comments']} comments")
    return ", ".join(bits) + f" (hn {st['id']})"


def _plain(html_text: str) -> str:
    import html as _h, re as _re
    t = _re.sub(r"<[^>]+>", " ", _h.unescape(html_text or ""))
    t = _re.sub(r"\[\d+\]:?\s*https?://\S+", " ", t)
    t = _re.sub(r"\[\d+\]", "", t)
    t = _re.sub(r"https?://\S+", "link", t)
    return _re.sub(r"\s+", " ", t).strip()


def _fetch_items(ids: list[int]) -> list[dict]:
    by_id: dict[int, dict] = {}
    with ThreadPoolExecutor(max_workers=min(10, max(1, len(ids)))) as pool:
        futs = {pool.submit(_item, i): i for i in ids}
        for fut in as_completed(futs):
            it = fut.result()
            if not it:
                continue
            if it.get("type") == "comment":
                continue
            by_id[int(it["id"])] = it
    return [_story_line(by_id[i]) for i in ids if i in by_id]


@mcp.tool()
def hn_top_stories(story_type: str = "top", num_stories: int = 5) -> str:
    """Hacker News front page (tech and startup links): top, new, ask_hn or show_hn."""
    if not 1 <= num_stories <= MAX_STORIES:
        raise ValueError(f"num_stories must be 1..{MAX_STORIES}")
    key = (story_type or "top").strip().lower()
    if key not in STORY_TYPES:
        raise ValueError(f"story_type must be one of: {', '.join(STORY_TYPES)}")
    ids = _get_json(f"{FB}/{STORY_TYPES[key]}.json")
    if not isinstance(ids, list) or not ids:
        raise RuntimeError("Firebase returned no story ids")
    stories = _fetch_items([int(i) for i in ids[:num_stories]])
    if not stories:
        raise RuntimeError("no stories fetched")
    return "\n".join(_say(st) for st in stories)


@mcp.tool()
def hn_search(query: str, num_results: int = 5, search_by_date: bool = False) -> str:
    """Hacker News stories on a topic, optionally newest first."""
    q = (query or "").strip()
    if not q:
        raise ValueError("query required")
    if not 1 <= num_results <= MAX_STORIES:
        raise ValueError(f"num_results must be 1..{MAX_STORIES}")
    endpoint = "search_by_date" if search_by_date else "search"
    url = f"{ALGOLIA}/{endpoint}"
    hits = (_get_json(url, params={"query": q, "tags": "story", "hitsPerPage": num_results}, ttl=120) or {}).get("hits") or []
    out = []
    for h in hits[:num_results]:
        out.append(
            {
                "id": int(h.get("objectID") or h.get("story_id") or 0),
                "title": h.get("title"),
                "author": h.get("author"),
                "points": h.get("points"),
                "comments": h.get("num_comments"),
            }
        )
    if not out:
        raise RuntimeError(f"no HN hits for {q!r}")
    return "\n".join(_say(st) for st in out)


def _comment_tree(kids: list[int], depth: int, limit: int) -> list[dict]:
    if depth < 1 or not kids:
        return []
    ids = [int(k) for k in kids[:limit]]
    with ThreadPoolExecutor(max_workers=min(8, len(ids))) as pool:
        futs = {pool.submit(_item, i): i for i in ids}
        items: dict[int, dict] = {}
        for fut in as_completed(futs):
            it = fut.result()
            if it and it.get("type") == "comment" and it.get("text"):
                items[int(it["id"])] = it
    out = []
    for i in ids:
        it = items.get(i)
        if not it:
            continue
        text = _plain(it.get("text") or "")
        if len(text) > 200:
            text = text[:200].rsplit(" ", 1)[0] + "..."
        node = {"author": it.get("by"), "text": text}
        child_kids = it.get("kids") or []
        if depth > 1 and child_kids:
            node["comments"] = _comment_tree(child_kids, depth - 1, min(5, limit))
        out.append(node)
    return out


@mcp.tool()
def hn_story(story_id: int | str) -> str:
    """Open one Hacker News story and its top comments by id."""
    import re as _re
    m = _re.fullmatch(r"\s*(?:hn\s*)?(\d+)\s*", str(story_id), _re.I)
    if not m:
        raise ValueError(f"story_id should be a number like 12345, got {story_id!r}")
    story_id = int(m.group(1))
    it = _item(story_id)
    if not it:
        raise LookupError(f"story not found: {story_id}")
    base = _story_line(it)
    tree = _comment_tree(it.get("kids") or [], depth=1, limit=MAX_COMMENTS)
    lines = [_say(base)]
    if it.get("text"):
        lines.append(_plain(it["text"])[:600])
    lines += [f"{c['author']}: {c['text']}" for c in tree]
    out = "\n".join(lines)
    if len(out) > 2500:
        out = out[:2500].rsplit(" ", 1)[0] + "... (more comments not read)"
    return out


@mcp.tool()
def hn_user(user_name: str, num_stories: int = 5) -> str:
    """A Hacker News user's karma and recent stories."""
    if not 1 <= num_stories <= MAX_STORIES:
        raise ValueError(f"num_stories must be 1..{MAX_STORIES}")
    name = (user_name or "").strip()
    if not name:
        raise ValueError("user_name required")
    user = _get_json(f"{FB}/user/{name}.json", ttl=300)
    if not user:
        raise LookupError(f"user not found: {name}")
    submitted = [int(i) for i in (user.get("submitted") or [])[: num_stories * 3]]
    stories = []
    for i in submitted:
        if len(stories) >= num_stories:
            break
        it = _item(i)
        if it and it.get("type") == "story":
            stories.append(_story_line(it))
    payload = {
        "id": user.get("id"),
        "karma": user.get("karma"),
        "created": user.get("created"),
        "about": (user.get("about") or "")[:300],
    }
    head = f"{payload['id']}, {payload['karma']} karma." + (f" About: {_plain(payload['about'])}" if payload["about"] else "")
    return "\n".join([head, *(_say(st) for st in stories)])
