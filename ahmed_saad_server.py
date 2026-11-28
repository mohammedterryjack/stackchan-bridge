"""Shaykh Ahmed Saad al-Azhari updates MCP: his public Telegram channel t.me/ShaykhAhmedSaad (mostly English talks and
lessons, many linking YouTube videos), live fetch on every call, nothing stored. One tool, ahmed_saad_updates:
no index = the latest posts newest first, index=N = read that post in parts. YouTube links in a post come back as
video ids for the generic youtube_video tool. Fails loudly."""

from __future__ import annotations

import re
from datetime import datetime, timezone

from app import mcp

import telegram_channel as tg
from mcp_tool_log import get_logger, logged, note

log = get_logger("AHMED_SAAD")

CHANNEL = "ShaykhAhmedSaad"
LABEL = "Shaykh Ahmed Saad al-Azhari"
MAX_LIMIT = 10
PART_CHARS = 800


def _newest_first() -> list[dict]:
    items = tg.posts(CHANNEL)
    items.sort(key=lambda it: it["when"], reverse=True)
    return items


def _age(when: datetime) -> str:
    hours = (datetime.now(timezone.utc) - when).total_seconds() / 3600
    if hours < 1:
        return "under an hour ago"
    return f"{int(hours)} hours ago" if hours < 48 else f"{int(hours // 24)} days ago"


def _parts(text: str) -> list[str]:
    text = re.sub(r"\s+", " ", text).strip()
    out, i = [], 0
    while i < len(text):
        j = min(len(text), i + PART_CHARS)
        if j < len(text):
            k = text.rfind(" ", i + PART_CHARS // 2, j)
            j = k if k > i else j
        out.append(text[i:j].strip())
        i = j
    return [p for p in out if p]


@mcp.tool(name="ahmed_saad_updates", description=(
    f"{LABEL} (Shaykh Ahmed Saad) latest posts from his Telegram channel: lessons, talks and YouTube links, newest first, each dated. "
    "No index = the list; index=N reads post N in parts (part=2...). YouTube links come back as ids: open them with youtube_video."))
@logged(log)
def ahmed_saad_updates(index: int | None = None, limit: int = 5, part: int = 1) -> str:
    with tg.stale_notes() as stale:
        items = _newest_first()
    stale = list(dict.fromkeys(stale))
    if index is None:
        if not 1 <= int(limit) <= MAX_LIMIT:
            raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
        items = items[: int(limit)]
        tg.name_bare_videos(items)
        note(*[it["link"] for it in items])
        lines = [f"{LABEL}, latest posts, newest first:", *stale]
        for i, it in enumerate(items, 1):
            t = it["title"] if len(it["title"]) <= 90 else it["title"][:90].rsplit(" ", 1)[0] + "..."
            vid = f" [video {it['videos'][0]}]" if it["videos"] else ""
            lines.append(f"{i}. [{it['date'][:10]}, {_age(it['when'])}] {t}{vid}")
        lines.append("Read one with ahmed_saad_updates(index=N); open a video with youtube_video.")
        return "\n".join(lines)
    i, p = int(index), int(part)
    if not 1 <= i <= len(items):
        raise ValueError(f"index {i} out of range: 1 to {len(items)}")
    if p < 1:
        raise ValueError("part must be 1 or more")
    item = items[i - 1]
    parts = _parts(item["body"])
    if p > len(parts):
        raise ValueError(f"part {p} out of range: this post has parts 1 to {len(parts)}")
    if re.fullmatch(r"(\(YouTube video\)\s*)+", item["body"]):
        tg.name_bare_videos([item])
        parts = _parts(item["title"] + ". " + item["body"])
    note(item["link"])
    tail = tg.videos_note(item)
    more = f"ahmed_saad_updates(index={i}, part={p + 1})" if p < len(parts) else "end of post"
    return "\n".join(x for x in [*stale, f"{LABEL}. [{item['date']}] Part {p} of {len(parts)}:", parts[p - 1], tail, f"Next: {more}"] if x)
