"""Shared outbound HTTP for every Stack-chan tool: one client, one set of rules, nothing silent.

* Client: curl_cffi (libcurl). Per-site profiles decide how a request looks: YouTube and Telegram present a real
  Chrome (TLS + headers, matched by the library); DuckDuckGo and the public APIs keep an honest identifying
  User-Agent (DuckDuckGo shows a bot check to a Chrome UA on its html endpoint; Nominatim's policy requires an
  identifying UA). Header spoofing never fixes an IP-based limit (YouTube's caption 429): that is waited out.
* Cookies: anonymous, per-domain jars on the bookmarks volume, only for profiles that ask for it, behind the
  STACKCHAN_HTTP_COOKIES switch (0 turns them off). Nothing from a logged-in session is ever loaded, and login
  cookie names are refused.
* Pacing: per-key minimum gap plus jitter. Cooldowns: a 429 (Retry-After aware) or a caller's own block detection
  starts a cooldown during which that key sends NOTHING and fails at once with a spoken error. Both live in one
  small file on the volume, so every process (live bridge, test runs) and every restart respects them.
* Cache: shared on-disk response cache (per-profile TTL, size cap, oldest evicted), nothing held in RAM. An expired
  copy is NEVER served silently: a failure raises a spoken error naming the host and the reason, unless the caller
  passed allow_stale=True, in which case the reply must say so (Response.stale_note, also collected by
  stale_notes()).
* Retries: connection errors, timeouts and 502/503/504 are retried with backoff and jitter, but only while the call's
  deadline allows; every wait counts against the caller's budget. 429s are never retried.
Every failure is a RuntimeError subclass whose message names the host and the reason (read aloud as is)."""
from __future__ import annotations

import base64
import contextlib
import contextvars
import email.utils
import fcntl
import hashlib
import json
import math
import os
import random
import tempfile
import time
import urllib.parse
from dataclasses import dataclass

from curl_cffi import CurlOpt, requests as cr
from curl_cffi.requests import exceptions as crx

from mcp_tool_log import get_logger

log = get_logger("HTTP")

DIR = os.environ.get("STACKCHAN_HTTP_DIR", "/data/bookmarks/http")
COOKIES_ON = os.environ.get("STACKCHAN_HTTP_COOKIES", "1") != "0"
DEFAULT_BUDGET_S = 6.0          # when a caller gives no deadline (mcp_pipe kills a call at 8 s)
CACHE_MAX_BYTES = 24 * 1024 * 1024
CACHE_ENTRY_MAX = 1024 * 1024   # larger responses are used but not cached
CACHE_MAX_AGE_S = 7 * 86400
STALE_MAX_AGE_S = 2 * 86400     # an expired copy older than this is never offered
HARD_BODY_MAX = 6 * 1024 * 1024
COOKIE_MAX_AGE_S = 30 * 86400
RETRY_STATUS = (502, 503, 504)
LOGIN_COOKIES = {"SID", "HSID", "SSID", "APISID", "SAPISID", "LOGIN_INFO", "__Secure-1PSID", "__Secure-3PSID",
                 "__Secure-1PAPISID", "__Secure-3PAPISID", "__Secure-1PSIDTS", "__Secure-3PSIDTS"}
HONEST_UA = "stackchan-bridge/1.0 (github.com/mohammedterryjack/stackchan-bridge)"
LANG = "en-GB,en;q=0.9"


class HttpError(RuntimeError):
    """Base: a spoken failure naming the host and the reason."""


class HostTimeout(HttpError):
    pass


class HostUnreachable(HttpError):
    pass


class HostBlocked(HttpError):
    """The host (or our own cooldown for it) says: no requests for a while."""

    def __init__(self, msg: str, remaining_s: float = 0.0):
        super().__init__(msg)
        self.remaining_s = remaining_s


class HostBusy(HttpError):
    pass


@dataclass(frozen=True)
class Profile:
    name: str
    label: str = ""
    ua: str = HONEST_UA
    impersonate: str | None = None   # curl_cffi browser profile; None = plain client with our own UA
    min_gap: float = 0.0
    jitter: float = 0.0
    ttl: float = 0.0                 # response cache seconds; 0 = no cache unless the call asks
    cooldown_429: float = 300.0
    cookies: bool = False
    retries: int = 1


PROFILES: dict[str, Profile] = {p.name: p for p in (
    Profile("youtube", "YouTube", impersonate="chrome", min_gap=0.4, jitter=0.4, cooldown_429=600, cookies=True),
    Profile("telegram", "Telegram", impersonate="chrome", min_gap=1.0, jitter=0.5, cooldown_429=300, cookies=True),
    Profile("youtube-captions", "YouTube captions", min_gap=3.0, jitter=1.5, cooldown_429=1800, retries=0),
    Profile("ddg", "DuckDuckGo", ua="stackchan-web/1.0", min_gap=2.0, ttl=300, cooldown_429=900, retries=0),
    Profile("web", "That website", ua="stackchan-web/1.0", ttl=300),
    Profile("nominatim", "Nominatim", min_gap=1.1, jitter=0.2, ttl=7 * 86400, cooldown_429=900),
    Profile("api", "", ),
    Profile("metals", "the gold and silver price feed", ttl=6 * 3600, cooldown_429=600),
)}
HOSTS = {"youtube.com": "youtube", "www.youtube.com": "youtube", "m.youtube.com": "youtube", "t.me": "telegram",
         "html.duckduckgo.com": "ddg", "nominatim.openstreetmap.org": "nominatim",
         "xaus.com": "metals"}


def profile_for(url: str, name: str | None = None) -> Profile:
    if name:
        return PROFILES[name]
    return PROFILES[HOSTS.get(urllib.parse.urlparse(url).hostname or "", "api")]


# ---------------------------------------------------------------- small on-disk state (cooldowns, pacing)
def _dir(*sub: str) -> str:
    p = os.path.join(DIR, *sub)
    os.makedirs(p, exist_ok=True)
    return p


def _atomic_write(path: str, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise


def _read_state() -> dict:
    try:
        with open(os.path.join(DIR, "state.json"), encoding="utf-8") as f:
            st = json.load(f)
        return st if isinstance(st, dict) else {}
    except FileNotFoundError:
        return {}


@contextlib.contextmanager
def _locked_state():
    """Read-modify-write the shared state under an flock (processes and threads)."""
    _dir()
    with open(os.path.join(DIR, "state.lock"), "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        st = _read_state()
        st.setdefault("cool", {})
        st.setdefault("last", {})
        yield st
        _atomic_write(os.path.join(DIR, "state.json"), json.dumps(st))


def _minutes(sec: float) -> str:
    n = max(1, math.ceil(sec / 60))
    return f"{n} minute{'s' if n != 1 else ''}"


def cooldown_remaining(key: str) -> tuple[float, str]:
    c = (_read_state().get("cool") or {}).get(key) or {}
    return max(0.0, float(c.get("until") or 0) - time.time()), str(c.get("why") or "")


def _blocked(key: str, label: str, phrase: str | None, rem: float, why: str) -> HostBlocked:
    head = phrase or f"{label or key} is rate-limiting us" + (f" ({why})" if why else "")
    return HostBlocked(f"{head}; try again in {_minutes(rem)}.", rem)


def check_cooldown(key: str, label: str = "", phrase: str | None = None) -> None:
    """Raise a spoken HostBlocked at once, sending nothing, while `key` is cooling down."""
    rem, why = cooldown_remaining(key)
    if rem > 0:
        raise _blocked(key, label, phrase, rem, why)


def start_cooldown(key: str, seconds: float, why: str, label: str = "", phrase: str | None = None) -> HostBlocked:
    """Persist a cooldown for `key` and return the spoken error to raise."""
    with _locked_state() as st:
        st["cool"][key] = {"until": time.time() + seconds, "why": why[:160]}
    log.warning(f"cooldown start key={key} ({why}); nothing is sent for {_minutes(seconds)}")
    return _blocked(key, label, phrase, seconds, why)


def clear_cooldown(key: str) -> bool:
    """Forget a cooldown (only used when the thing that was blocked has been replaced, e.g. a new WARP address)."""
    with _locked_state() as st:
        return st["cool"].pop(key, None) is not None


def pace(key: str, gap: float, jitter: float = 0.0, deadline: float | None = None, label: str = "") -> None:
    """Wait for this key's turn (gap + jitter since its previous request, across processes); the wait counts against
    the caller's deadline, and a wait that cannot fit fails at once instead of overrunning it."""
    if gap <= 0:
        return
    with _locked_state() as st:
        now = time.time()
        slot = max(now, float(st["last"].get(key) or 0) + gap + random.uniform(0, jitter))
        wait = slot - now
        if deadline is not None and time.monotonic() + wait > deadline - 0.8:
            raise HostBusy(f"{label or key} was only just asked something; try again in {max(1, math.ceil(wait))} seconds.")
        st["last"][key] = slot
    if wait > 0:
        time.sleep(wait)


def retry_after_s(headers: dict) -> float | None:
    v = (headers.get("retry-after") or "").strip()
    if not v:
        return None
    if v.isdigit():
        return float(v)
    try:
        return max(0.0, email.utils.parsedate_to_datetime(v).timestamp() - time.time())
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- response + cache
class Response:
    def __init__(self, status: int, content: bytes, headers: dict, url: str, age_s: float = 0.0, cached: bool = False,
                 stale: bool = False, stale_note: str = ""):
        self.status_code, self.content, self.headers, self.url = status, content, headers, url
        self.age_s, self.cached, self.stale, self.stale_note = age_s, cached, stale, stale_note

    @property
    def text(self) -> str:
        enc = "utf-8"
        for part in (self.headers.get("content-type") or "").split(";")[1:]:
            k, _, v = part.strip().partition("=")
            if k.lower() == "charset" and v:
                enc = v.strip("\"'")
        try:
            return self.content.decode(enc, errors="replace")
        except LookupError:
            return self.content.decode("utf-8", errors="replace")

    def json(self):
        return json.loads(self.content.decode("utf-8", errors="replace"))


def ago(sec: float) -> str:
    if sec < 90:
        return "a minute"
    if sec < 3300:
        return f"{round(sec / 60)} minutes"
    if sec < 5400:
        return "an hour"
    if sec < 2 * 86400:
        h = round(sec / 3600)
        return "an hour" if h == 1 else f"{h} hours"
    return f"{round(sec / 86400)} days"


def _cache_path(method: str, url: str, params, data, js, prof: str) -> str:
    raw = json.dumps([method, url, sorted((params or {}).items()), data if isinstance(data, (str, type(None))) else sorted(data.items()) if isinstance(data, dict) else str(data), js, prof], default=str, sort_keys=True)
    return os.path.join(DIR, "cache", hashlib.sha256(raw.encode()).hexdigest() + ".json")


def _cache_load(path: str) -> tuple[Response, float] | None:
    try:
        with open(path, encoding="utf-8") as f:
            e = json.load(f)
        body = base64.b64decode(e["b64"]) if e.get("b64") else e["text"].encode("utf-8")
        with contextlib.suppress(OSError):
            os.utime(path)
        return Response(e["status"], body, e.get("headers") or {}, e.get("url", "")), time.time() - float(e["t"])
    except (FileNotFoundError, KeyError, ValueError, OSError):
        return None


def _cache_store(path: str, r: Response) -> None:
    if len(r.content) > CACHE_ENTRY_MAX:
        return
    e = {"t": time.time(), "status": r.status_code, "url": r.url,
         "headers": {k: v for k, v in r.headers.items() if k in ("content-type",)}}
    try:
        e["text"] = r.content.decode("utf-8")
    except UnicodeDecodeError:
        e["b64"] = base64.b64encode(r.content).decode()
    _dir("cache")
    _atomic_write(path, json.dumps(e, ensure_ascii=False))
    _evict()


def _evict() -> None:
    d = os.path.join(DIR, "cache")
    files = []
    for n in os.listdir(d):
        p = os.path.join(d, n)
        try:
            st = os.stat(p)
        except OSError:
            continue
        if n.startswith(".tmp-"):
            if time.time() - st.st_mtime > 300:
                with contextlib.suppress(OSError):
                    os.remove(p)
            continue
        files.append((st.st_mtime, st.st_size, p))
    files.sort()
    total = sum(s for _, s, _ in files)
    for mt, size, p in files:
        if total <= CACHE_MAX_BYTES and time.time() - mt <= CACHE_MAX_AGE_S:
            break
        with contextlib.suppress(OSError):
            os.remove(p)
        total -= size


_stale: contextvars.ContextVar[list | None] = contextvars.ContextVar("stackchan_http_stale", default=None)


@contextlib.contextmanager
def stale_notes():
    """Collect the notes of every stale copy served inside the block (same thread); the tool must say them."""
    notes: list[str] = []
    tok = _stale.set(notes)
    try:
        yield notes
    finally:
        _stale.reset(tok)


def _why(e: HttpError) -> str:
    return {HostTimeout: "it did not answer in time", HostUnreachable: "it could not be reached",
            HostBlocked: "it is rate-limiting us", HostBusy: "it was only just asked"}.get(type(e), "it gave an error")


def _serve_stale(path: str, host: str, label: str, why: str) -> Response | None:
    hit = _cache_load(path)
    if not hit or hit[1] > STALE_MAX_AGE_S:
        return None
    r, age = hit
    r.cached, r.stale, r.age_s = True, True, age
    r.stale_note = f"{label or host} is unavailable ({why}), so this is a copy from {ago(age)} ago."
    log.warning(f"serving stale copy host={host} age={age:.0f}s reason={why}")
    notes = _stale.get()
    if notes is not None:
        notes.append(r.stale_note)
    return r


# ---------------------------------------------------------------- cookies (anonymous, per domain)
def _domain(host: str) -> str:
    parts = host.split(".")
    if all(p.isdigit() for p in parts):
        return host
    return ".".join(parts[-2:]) if len(parts) > 2 else host


def _jar_path(host: str) -> str:
    return os.path.join(DIR, "cookies", _domain(host) + ".json")


def _jar_load(host: str) -> dict:
    try:
        with open(_jar_path(host), encoding="utf-8") as f:
            jar = json.load(f)
    except (FileNotFoundError, ValueError):
        return {}
    now = time.time()
    return {k: v for k, v in jar.items() if k not in LOGIN_COOKIES and now - float(v.get("t", 0)) < COOKIE_MAX_AGE_S}


def _jar_save(host: str, jar: dict, got: dict) -> None:
    refused = sorted(set(got) & LOGIN_COOKIES)
    if refused:
        log.warning(f"refused login-type cookies from {host}: {', '.join(refused)}")
    new = {k: {"v": v, "t": time.time()} for k, v in got.items() if k not in LOGIN_COOKIES}
    if not new or all(jar.get(k, {}).get("v") == new[k]["v"] for k in new):
        return
    jar.update(new)
    _dir("cookies")
    _atomic_write(_jar_path(host), json.dumps(jar))


# ---------------------------------------------------------------- the request
def _one(method: str, url: str, prof: Profile, timeout: float, params, data, js, headers: dict, cookies: dict | None,
         ua: str | None):
    h: dict = {"Accept-Language": LANG}
    if not prof.impersonate:
        h["User-Agent"] = ua or prof.ua
    h.update(headers or {})
    with cr.Session(impersonate=prof.impersonate, timeout=timeout, curl_options={CurlOpt.MAXFILESIZE_LARGE: HARD_BODY_MAX}) as s:
        r = s.request(method, url, params=params, data=data, json=js, headers=h, cookies=cookies, timeout=timeout,
                      allow_redirects=True)
        got = {c.name: c.value for c in s.cookies.jar}
    return r, got


def request(method: str, url: str, *, params: dict | None = None, data=None, json: dict | None = None,
            headers: dict | None = None, cookies: dict | None = None, profile: str | None = None,
            key: str | None = None, ua: str | None = None, ttl: float | None = None, deadline: float | None = None,
            allow_stale: bool = False, ok_status=(), max_body: int | None = None, validate=None,
            retries: int | None = None) -> Response:
    """One outbound request under the shared rules. `deadline` is a time.monotonic() instant (default: now + 6 s).
    Any status >= 400 raises HttpError unless listed in ok_status. `validate(resp)` may raise to reject a live
    response before it is cached. max_body truncates the body (the transfer itself stops at 6 MiB)."""
    method = method.upper()
    prof = profile_for(url, profile)
    host = urllib.parse.urlparse(url).hostname or "?"
    label = prof.label or host
    k = key or host
    ttl_s = prof.ttl if ttl is None else ttl
    path = _cache_path(method, url, params, data, json, prof.name)
    if ttl_s > 0:
        hit = _cache_load(path)
        if hit and hit[1] < ttl_s:
            hit[0].cached, hit[0].age_s = True, hit[1]
            return hit[0]
    deadline = deadline if deadline is not None else time.monotonic() + DEFAULT_BUDGET_S
    try:
        resp = _live(method, url, prof, host, label, k, params, data, json, headers or {}, cookies, ua, deadline,
                     ok_status, prof.retries if retries is None else retries)
        if max_body is not None and len(resp.content) > max_body:
            resp.content = resp.content[:max_body]
        if validate:
            validate(resp)
    except HttpError as e:
        if allow_stale:
            s = _serve_stale(path, host, label, _why(e))
            if s:
                return s
        raise
    if ttl_s > 0 and resp.status_code == 200:
        _cache_store(path, resp)
    return resp


def _live(method, url, prof, host, label, k, params, data, js, headers, cookies, ua, deadline, ok_status, retries) -> Response:
    check_cooldown(k, label)
    pace(k, prof.min_gap, prof.jitter, deadline, label)
    jar = _jar_load(host) if (prof.cookies and COOKIES_ON) else {}
    send = {n: v["v"] for n, v in jar.items()}
    send.update(cookies or {})
    attempt = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining < 0.4:
            raise HostTimeout(f"{label} didn't answer in time ({host}); try again in a minute.")
        t = remaining if attempt >= retries else max(1.5, remaining * 0.6)
        reason = ""
        try:
            r, got = _one(method, url, prof, min(t, remaining), params, data, js, headers, send or None, ua)
        except crx.Timeout:
            reason, err = "timed out", HostTimeout(f"{label} didn't answer in time ({host}); try again in a minute.")
        except crx.RequestException as e:
            text = str(e).lower()
            if "maximum file size" in text or "(63)" in text:
                raise HttpError(f"{label} sent a page that is too large to read ({host}).") from None
            reason = f"connection failed: {type(e).__name__}"
            err = HostUnreachable(f"couldn't reach {label} ({host}: {type(e).__name__}); try again in a minute.")
            err.__cause__ = e
        else:
            hdrs = {k2.lower(): v for k2, v in r.headers.items()}
            if prof.cookies and COOKIES_ON:
                _jar_save(host, jar, got)
            code = r.status_code
            if code == 429:
                ra = retry_after_s(hdrs)
                secs = min(3600.0, max(30.0, ra)) if ra is not None else prof.cooldown_429
                raise start_cooldown(k, secs, "HTTP 429", label)
            if code in RETRY_STATUS and code not in ok_status:
                ra = retry_after_s(hdrs)
                if ra is not None and ra > 5:
                    raise start_cooldown(k, min(3600.0, ra), f"HTTP {code} with a Retry-After", label)
                reason, err = f"HTTP {code}", HttpError(f"{label} answered HTTP {code} ({host}); try again in a minute.")
            elif code >= 400 and code not in ok_status:
                raise HttpError(f"{label} answered HTTP {code} ({host}).")
            else:
                return Response(code, r.content, hdrs, str(r.url))
        if attempt >= retries:
            raise err
        backoff = 0.3 * (2 ** attempt) + random.uniform(0, 0.2)
        if deadline - time.monotonic() - backoff < 1.0:
            raise err
        log.info(f"retry {attempt + 1} host={host} ({reason}) after {backoff:.1f}s")
        time.sleep(backoff)
        attempt += 1


def get(url: str, **kw) -> Response:
    return request("GET", url, **kw)


def post(url: str, **kw) -> Response:
    return request("POST", url, **kw)
