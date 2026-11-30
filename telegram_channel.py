"""Shared reader for public Telegram channels (the login-free t.me/s/<channel> web preview) used by the teacher
update tools (Habib Omar, Ahmed Saad, Naqshbandi / Sufi Qalam). Fetched through stackchan_http (Chrome profile, anonymous cookie jar, cached
2 minutes on disk, never in RAM); if Telegram is unavailable an older copy is shown only with an explicit note
(stale_notes) that the tool must say. Every post is returned with its
date, its text (YouTube links replaced by the words 'YouTube video', which are not worth speaking) and the ids of the
YouTube videos it links, which Stack-chan passes to the generic youtube_video tool. Fails loudly on any layout change."""

from __future__ import annotations

import html
import re
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import stackchan_http as sh
from youtube_video_server import oembed, video_id

stale_notes = sh.stale_notes  # tools wrap their fetching in `with tg.stale_notes() as stale:` and say every note
CACHE_TTL = 120
_YT_URL = re.compile(r"https?://(?:www\.|m\.)?(?:youtube\.com|youtu\.be)/[^\s<>\"']+", re.I)
_pool = ThreadPoolExecutor(max_workers=5, thread_name_prefix="tgtitle")


def clean(text: str) -> str:
    text = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", " ", text or "", flags=re.I)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    text = "".join(c for c in text if ord(c) < 0x10000 and unicodedata.category(c) not in ("So", "Cs", "Co"))
    text = text.replace("*", "").replace("\u200d", "").replace("\ufe0f", "")
    return re.sub(r"[ \t]+", " ", re.sub(r"\s*\n\s*", "\n", text)).strip()


def fetch(channel: str) -> str:
    r = sh.get(f"https://t.me/s/{channel}", profile="telegram", ttl=CACHE_TTL, allow_stale=True, deadline=time.monotonic() + 5.5)
    if len(r.content) < 200:
        raise RuntimeError(f"empty or tiny response from t.me/s/{channel} ({len(r.content)} bytes)")
    return r.text


def posts(channel: str, source: str = "telegram") -> list[dict]:
    """Text posts of the channel's preview page, oldest first as Telegram lists them."""
    page = fetch(channel)
    blocks = re.split(r'<div class="tgme_widget_message_wrap', page)[1:]
    if not blocks:
        raise RuntimeError(f"t.me/s/{channel} has no messages (layout may have changed)")
    out = []
    for b in blocks:
        post = re.search(r'data-post="(' + re.escape(channel) + r'/\d+)"', b, re.I)
        when = re.search(r'<time datetime="([^"]+)"', b)
        if not post or not when:
            raise RuntimeError(f"t.me/s/{channel} message without id or time (layout may have changed)")
        txt = re.search(r'<div class="tgme_widget_message_text[^"]*"[^>]*>([\s\S]*?)</div>', b)
        if not txt:
            continue  # photo/video post with no caption: nothing to speak
        raw = txt.group(1)
        vids: list[str] = []
        for url in _YT_URL.findall(html.unescape(" ".join(re.findall(r'href="([^"]+)"', raw)) + " " + raw)):
            try:
                v = video_id(url.rstrip(".,)"))
            except ValueError:
                continue  # a channel or playlist link, not one video
            if v not in vids:
                vids.append(v)
        body = _YT_URL.sub("(YouTube video)", clean(raw))
        body = re.sub(r"(\(YouTube video\)\s*)+", "(YouTube video) ", body).strip()
        if not body:
            continue
        dt = datetime.fromisoformat(when.group(1)).astimezone(timezone.utc)
        flat = re.sub(r"\s+", " ", body)
        title = flat if len(flat) <= 140 else flat[:140].rsplit(" ", 1)[0] + "..."
        out.append({"source": source, "title": title, "when": dt, "date": f"{dt:%Y-%m-%d %H:%M} UTC",
                    "link": "https://t.me/" + post.group(1), "body": body, "videos": vids})
    if not out:
        raise RuntimeError(f"t.me/s/{channel} returned no text messages")
    return out


def name_bare_videos(items: list[dict]) -> None:
    """A post that is only a YouTube link has no words to say: use the video's own title (looked up in parallel).
    A failed lookup is said out loud in the title, never skipped."""
    bare = [it for it in items if it.get("videos") and re.fullmatch(r"(\(YouTube video\)\s*)+", it["body"])]
    futs = [(it, _pool.submit(oembed, it["videos"][0])) for it in bare]
    for it, fut in futs:
        try:
            title, channel = fut.result(timeout=4)
            it["title"] = f"{title} ({channel})"
        except Exception as e:  # noqa: BLE001
            it["title"] = f"(YouTube video, title lookup failed: {type(e).__name__})"


def videos_note(item: dict) -> str:
    vs = item.get("videos") or []
    if not vs:
        return ""
    return "YouTube in this post: " + ", ".join(f"youtube_video(video='{v}')" for v in vs[:3]) + "."
