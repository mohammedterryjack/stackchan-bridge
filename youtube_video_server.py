"""YouTube video contents for ANY YouTube link or video id, whichever tool it came from (Habib Omar, Ahmed Saad, news,
Hacker News, web search, YouTube search...). One tool, youtube_video: the video's title, channel, length and its
captions (transcript) as a short overview, or read in short numbered parts. Captions come from YouTube itself
(youtube-transcript-api); there is no speech recognition and no translation (YouTube blocks translated captions from
home networks, and Stack-chan translates when speaking). Captions are cached on disk (the bookmarks volume, newest
40 videos), never held in RAM. Everything has a 6.5 s budget; any failure raises a clear spoken error (no fallback)."""

from __future__ import annotations

import json
import os
import re
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout

import requests
from app import mcp
from youtube_transcript_api import (
    AgeRestricted, CouldNotRetrieveTranscript, InvalidVideoId, IpBlocked, NoTranscriptFound, PoTokenRequired,
    RequestBlocked, TranscriptsDisabled, VideoUnavailable, VideoUnplayable, YouTubeRequestFailed, YouTubeTranscriptApi,
)
from youtube_transcript_api.proxies import GenericProxyConfig

import stackchan_http as sh
import warp_ctl
from mcp_tool_log import get_logger, logged, note

log = get_logger("YOUTUBE_VIDEO")

BUDGET_S = 6.5
PART_CHARS = 700
CACHE_DIR = os.environ.get("YT_CACHE_DIR", "/data/bookmarks/yt-cache")
CACHE_KEEP = 40
CAP_KEY, CAP_LABEL = "youtube-captions", "YouTube captions"  # shared cooldown + pacing key in stackchan_http
CAP_COOLDOWN_S = 30 * 60
CAP_PHRASE = "YouTube is blocking caption requests from this network right now"
WARP_KEY, WARP_LABEL = "youtube-captions-warp", "YouTube captions through WARP"  # own cooldown: the direct (home IP) one says nothing about WARP
WARP_PHRASE = "YouTube is blocking caption requests even through the WARP proxy right now"


def _proxy() -> str:
    """Captions ONLY go through YT_PROXY_URL (compose sets it to the WARP container); everything else stays direct.
    Unset = direct from this network. Set = always the proxy: it is never skipped when it is down (no silent fallback)."""
    return os.environ.get("YT_PROXY_URL", "").strip()


def _cap() -> tuple[str, str, str]:
    return (WARP_KEY, WARP_LABEL, WARP_PHRASE) if _proxy() else (CAP_KEY, CAP_LABEL, CAP_PHRASE)


RETRY_NEED_S = 3.0  # seconds a caption retry needs after a finished rotation
ROTATE_POLL_S = 2.0


def _gate() -> None:
    """Rotating: say so at once (don't pile a 30 minute cooldown on a new address). Otherwise honour the cooldown."""
    if _proxy() and warp_ctl.status().get("state") == "rotating":
        raise RuntimeError(warp_ctl.SWITCH_PHRASE)
    sh.check_cooldown(*_cap())


def _fetch(vid: str, language: str | None, proxy: str) -> dict:
    api = YouTubeTranscriptApi(http_client=_TimeoutSession(),
                               proxy_config=GenericProxyConfig(http_url=proxy, https_url=proxy) if proxy else None)
    tl = api.list(vid)
    tracks = list(tl)
    if not tracks:
        raise RuntimeError(f"Video {vid} has no captions, so there is no transcript to read.")
    if language:
        code = language.strip().lower()
        pick = next((t for t in tracks if t.language_code.lower() == code), None)
        if not pick:
            raise RuntimeError(f"Video {vid} has no '{code}' captions; it has: " + ", ".join(
                f"{t.language_code}{' (automatic)' if t.is_generated else ''}" for t in tracks) + ".")
    else:
        pick = next((t for t in tracks if not t.is_generated), tracks[0])
    snips = pick.fetch()
    rows = [[round(s.start, 1), s.text] for s in snips]
    if not rows:
        raise RuntimeError(f"Video {vid} has an empty caption track.")
    return {"lang": pick.language_code, "auto": bool(pick.is_generated), "rows": rows,
            "all": [t.language_code for t in tracks]}


def _rotate_and_maybe_retry(vid: str, language: str | None, proxy: str, e: Exception, end: float) -> dict:
    """YouTube blocked the current WARP address: ask the warp container for a fresh account (no docker socket,
    no silent fallback to the home IP). Retry once only if the remaining budget can cover it; otherwise say
    we're switching and to try again shortly. A refused or failed rotation starts the 30 minute WARP cooldown."""
    why = type(e).__name__
    since = time.time()
    st = warp_ctl.request(why)
    log.warning(f"WARP rotate requested why={why} result={st}")
    if st in ("started", "in-flight"):
        left = end - time.monotonic()
        if left > RETRY_NEED_S and warp_ctl.wait_ready(min(end - RETRY_NEED_S, time.monotonic() + ROTATE_POLL_S), since):
            log.warning("WARP rotate ready; retrying the caption download once")
            try:
                return _fetch(vid, language, proxy)
            except (IpBlocked, RequestBlocked):
                raise RuntimeError(warp_ctl.SWITCH_PHRASE) from None
            except RuntimeError:
                raise
            except Exception as e2:  # noqa: BLE001
                raise _error(vid, e2) from None
        raise RuntimeError(warp_ctl.SWITCH_PHRASE)
    extra = ("a fresh address was already tried recently" if st == "too-soon"
             else "today's limit of 6 fresh WARP addresses is used up" if st == "daily-cap"
             else f"switching to a fresh one failed ({st}). There is no direct fallback. "
                  "Ask Mo to run make warp-rotate if it keeps failing")
    phrase = (f"{WARP_PHRASE}, and {extra}" if st in ("too-soon", "daily-cap")
              else f"YouTube blocked this WARP address, and {extra}")
    raise sh.start_cooldown(WARP_KEY, CAP_COOLDOWN_S, f"{why} on the caption download ({st})",
                            WARP_LABEL, phrase=phrase)
_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="yt")
_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")


def video_id(video: str) -> str:
    """Any YouTube link (watch?v=, youtu.be/, /live/, /shorts/, /embed/, with or without tracking params) or a bare id."""
    s = (video or "").strip()
    if _ID.match(s):
        return s
    u = urllib.parse.urlparse(s if "//" in s else "https://" + s)
    host = u.netloc.lower().removeprefix("www.").removeprefix("m.")
    cand = ""
    if host == "youtu.be":
        cand = u.path.strip("/").split("/")[0]
    elif host in ("youtube.com", "music.youtube.com", "youtube-nocookie.com"):
        seg = u.path.strip("/").split("/")
        cand = (urllib.parse.parse_qs(u.query).get("v") or [""])[0] if seg[0] == "watch" else (seg[1] if len(seg) > 1 and seg[0] in ("live", "shorts", "embed", "v") else "")
    if not _ID.match(cand):
        raise ValueError("that is not a YouTube link or video id; pass a youtube.com or youtu.be link, or the 11-character video id")
    return cand


class _TimeoutSession(requests.Session):
    """youtube-transcript-api's requests have no timeout by default; this gives every one a short, bounded one."""

    def request(self, *a, **kw):  # type: ignore[override]
        kw.setdefault("timeout", (3, 4))
        return super().request(*a, **kw)


def _both(vid: str, language: str | None) -> tuple[dict, tuple[str, str]]:
    """Captions and title/channel fetched in parallel under ONE shared budget."""
    end = time.monotonic() + BUDGET_S
    futs = {"captions": _pool.submit(_download, vid, language), "title": _pool.submit(oembed, vid)}
    out = {}
    for what, fut in futs.items():
        try:
            out[what] = fut.result(timeout=max(0.1, end - time.monotonic()))
        except FutureTimeout:
            raise RuntimeError(f"YouTube didn't answer within {BUDGET_S:g} seconds ({what}); try again in a minute.") from None
    return out["captions"], out["title"]


def oembed(vid: str) -> tuple[str, str]:
    """(title, channel) from YouTube's oEmbed endpoint (cached a day on disk by stackchan_http)."""
    try:
        r = sh.get("https://www.youtube.com/oembed", params={"url": f"https://www.youtube.com/watch?v={vid}", "format": "json"},
                   profile="youtube", ttl=86400, deadline=time.monotonic() + 4, ok_status=(401, 403, 404))
    except sh.HttpError as e:
        raise RuntimeError(str(e)) from None
    if r.status_code in (401, 403, 404):
        raise RuntimeError(f"YouTube has no public page for video {vid} (private, removed, or not allowed to be looked up)")
    d = r.json()
    return str(d.get("title") or "").strip(), str(d.get("author_name") or "").strip()


def _error(vid: str, e: Exception) -> RuntimeError:
    if _proxy() and isinstance(e, requests.exceptions.RequestException):
        # the proxy itself (or its tunnel to YouTube) is down: say so, never retry direct from the home IP
        return RuntimeError("The WARP proxy that fetches YouTube captions isn't answering "
                            f"({type(e).__name__}), so video {vid} can't be read. Ask Mo to restart the stackchan-warp container.")
    if isinstance(e, (IpBlocked, RequestBlocked)):
        # an IP-based limit: no header trick fixes it, and every retry can extend it, so nothing is sent for 30 minutes
        key, label, phrase = _cap()
        return sh.start_cooldown(key, CAP_COOLDOWN_S, f"{type(e).__name__} on the caption download", label, phrase=phrase)
    if isinstance(e, TranscriptsDisabled):
        return RuntimeError(f"Video {vid} has captions turned off, so there is no transcript to read.")
    if isinstance(e, NoTranscriptFound):
        return RuntimeError(f"Video {vid} has no captions in that language.")
    if isinstance(e, (VideoUnavailable, VideoUnplayable)):
        return RuntimeError(f"Video {vid} is unavailable or can't be played (private, removed, or a live stream that hasn't ended with captions yet).")
    if isinstance(e, AgeRestricted):
        return RuntimeError(f"Video {vid} is age-restricted, so its captions can't be read.")
    if isinstance(e, InvalidVideoId):
        return RuntimeError(f"{vid} is not a valid YouTube video id.")
    if isinstance(e, PoTokenRequired):
        return RuntimeError("YouTube now demands a proof token for captions; the tool needs updating.")
    if isinstance(e, (YouTubeRequestFailed, CouldNotRetrieveTranscript)):
        return RuntimeError(f"YouTube would not give the captions for video {vid} ({type(e).__name__}).")
    return RuntimeError(f"Reading video {vid} failed ({type(e).__name__}).")


def _download(vid: str, language: str | None) -> dict:
    key, label, phrase = _cap()
    end = time.monotonic() + BUDGET_S
    _gate()
    sh.pace(key, sh.PROFILES[CAP_KEY].min_gap, sh.PROFILES[CAP_KEY].jitter, end, label)
    proxy = _proxy()
    try:
        return _fetch(vid, language, proxy)
    except RuntimeError:
        raise
    except Exception as e:  # noqa: BLE001 - mapped to one spoken error
        if _proxy() and isinstance(e, (IpBlocked, RequestBlocked)):
            return _rotate_and_maybe_retry(vid, language, proxy, e, end)
        raise _error(vid, e) from None


def _evict() -> None:
    files = sorted((os.path.join(CACHE_DIR, f) for f in os.listdir(CACHE_DIR) if f.endswith(".json")), key=os.path.getmtime)
    for f in files[:-CACHE_KEEP]:
        os.remove(f)


def _load(vid: str, language: str | None) -> dict:
    os.makedirs(CACHE_DIR, exist_ok=True)
    path = os.path.join(CACHE_DIR, f"{vid}.{(language or 'default').lower()}.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    _gate()  # blocked or mid-rotation: say so at once, send nothing
    t0 = time.monotonic()
    data, (data["title"], data["channel"]) = _both(vid, language)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)
    _evict()
    log.info(f"captions fetched video={vid} lang={data['lang']} snippets={len(data['rows'])} in {time.monotonic() - t0:.1f}s")
    return data


def _tidy(text: str) -> str:
    """Drop caption sound tags like [Music] / [موسيقى] and speaker marks."""
    return re.sub(r"\s+", " ", re.sub(r"\[[^\]]{1,30}\]|>>+", " ", text)).strip()


def _chunks(rows: list) -> list[tuple[float, str]]:
    out, cur, start = [], "", 0.0
    for t, text in rows:
        text = _tidy(text.replace("\n", " "))
        if not text:
            continue
        if not cur:
            start = t
        cur += (" " if cur else "") + text
        if len(cur) >= PART_CHARS:
            out.append((start, cur)); cur = ""
    if cur:
        out.append((start, cur))
    return out


def _clock(sec: float) -> str:
    m = int(sec // 60)
    return f"minute {m}" if m < 60 else f"{m // 60}h{m % 60:02d}"


def _snip(text: str, n: int) -> str:
    return text if len(text) <= n else text[:n].rsplit(" ", 1)[0] + "..."


@mcp.tool(name="youtube_video", description=(
    "Contents of ANY YouTube video: pass the YouTube link or video id from ANY tool or search (Habib Omar, Ahmed Saad, "
    "news, Hacker News, web, YouTube search) and get its title, channel, length and an overview of what is said "
    "(from captions, often Arabic or automatic). part=1,2,3... reads the whole transcript in short parts. "
    "Summarise it in your own words; translate Arabic when speaking."))
@logged(log)
def youtube_video(video: str, part: int = 0, language: str | None = None) -> str:
    p = int(part)
    if p < 0:
        raise ValueError("part must be 0 (overview) or 1 or more")
    vid = video_id(video)
    note(f"https://www.youtube.com/watch?v={vid}")
    data = _load(vid, language)
    chunks = _chunks(data["rows"])
    n = len(chunks)
    if not n:
        raise RuntimeError(f"Video {vid} has captions but no spoken text in them.")
    length = _clock(data["rows"][-1][0])
    kind = f"{data['lang']} {'automatic ' if data['auto'] else ''}captions"
    head = f"YouTube: {_snip(data['title'], 120)}, by {data['channel']}. About {length}, {kind}."
    if p == 0:
        picks = [chunks[round(n * f)] for f in (0.35, 0.7)] if n >= 4 else []
        lines = [head, f"Opening: {_snip(chunks[0][1], 200)}"]
        lines += [f"Around {_clock(t)}: {_snip(c, 120)}" for t, c in picks]
        if n > 1:
            lines.append(f"Near the end ({_clock(chunks[-1][0])}): {_snip(chunks[-1][1], 120)}")
        lines.append(f"Captions are automatic, names may be misspelled. Full transcript: youtube_video(video='{vid}', part=1), {n} parts.")
        return "\n".join(lines)
    if p > n:
        raise ValueError(f"part {p} out of range: this video has parts 1 to {n}")
    t, c = chunks[p - 1]
    nxt = f"youtube_video(video='{vid}', part={p + 1})" if p < n else "end of transcript"
    return "\n".join([f"YouTube: {_snip(data['title'], 80)}. Part {p} of {n}, from {_clock(t)}:", c, f"Next: {nxt}"])
