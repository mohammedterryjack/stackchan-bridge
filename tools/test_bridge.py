"""Bridge self-tests, run inside the container by `make test` (docker exec -i stackchan-bridge python - < tools/test_bridge.py):
1. web_search / web_read keep to their time budget against a stalled server, a slow-drip body and a dropped
   connection (own DDG state file, so the live cooldown is untouched);
2. mcp_pipe: a tools/call that arrives while the child respawns after a deadline waits for it and is answered,
   on the same WebSocket (fake Xiaozhi + stub child); a send on a closed socket does not raise;
3. bridge_logs redacts the endpoint, URL queries, tokens and secret env values;
4. youtube_video (link shapes, overview/parts, disk cache, time budget, spoken errors) and the Telegram reader's YouTube ids;
5. stackchan_http against a local server: per-profile headers, 503 retry inside the budget, 429 + Retry-After cooldown
   persisted and sending nothing, disk cache (TTL, size cap), no silent stale copies (spoken error, or an explicit
   note), pacing, anonymous cookie jar (login cookies refused, off switch), size cap, and the caption cooldown.
Never prints secrets: a leak is reported by number only."""
import os, sys, json, time, socket, threading, asyncio, tempfile
T = tempfile.mkdtemp(prefix="sc-test-", dir="/tmp")
os.environ.update(STACKCHAN_HTTP_DIR=f"{T}/http", BRIDGE_LOG_FILE=f"{T}/bridge.log", MCP_TOOL_DEADLINE_S="4",
                  MCP_CONFIG=f"{T}/mcp_config.json", BOOKMARKS_FILE="/data/bookmarks/smoke-test.json", STACKCHAN_WARM="none",
                  WARP_CTL_DIR=f"{T}/warp-ctl")  # never the live control volume
os.environ.pop("YT_PROXY_URL", None)  # compose sets it to WARP in the container; the tests set it themselves
sys.path.insert(0, "/app")
FAILS = []


def check(name, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + name + (f" ({detail})" if detail else ""), flush=True)
    if not ok:
        FAILS.append(name)


def serve(mode):
    """Local TCP server: 'stall' accepts and never answers, 'drip' sends headers then a byte a second, 'drop' closes."""
    s = socket.socket(); s.bind(("127.0.0.1", 0)); s.listen(8)
    def run():
        while True:
            c, _ = s.accept()
            if mode == "drop":
                c.close(); continue
            def hold(c=c):
                try:
                    if mode == "drip":
                        c.recv(65536)
                        c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 100000\r\n\r\n")
                        for _ in range(60):
                            c.sendall(b"a"); time.sleep(1)
                    else:
                        time.sleep(60)
                except OSError:
                    pass
            threading.Thread(target=hold, daemon=True).start()
    threading.Thread(target=run, daemon=True).start()
    return f"http://127.0.0.1:{s.getsockname()[1]}/"


def timed(fn, *a):
    t0 = time.monotonic()
    try:
        out, err = fn(*a), None
    except Exception as e:
        out, err = None, str(e)
    return time.monotonic() - t0, out, err


# ---- 1. web time budget
import web_search_server as W
search, read = getattr(W.web_search, "fn", W.web_search), getattr(W.web_read, "fn", W.web_read)
W.DDG_URL = serve("stall") + "html/"
dt, _, err = timed(search, "budget test stalled")
check("web_search stalled server answers itself within budget", err is not None and "didn't answer within 6.5 seconds" in err and dt < 7.2, f"{dt:.1f}s: {err}")
dt, _, err = timed(read, serve("stall"))
check("web_read stalled server answers itself within budget", err is not None and "didn't answer within 6.5 seconds" in err and dt < 7.2, f"{dt:.1f}s: {err}")
dt, _, err = timed(read, serve("drip") + "page")
check("web_read slow-drip body stops at the budget", err is not None and "didn't answer within 6.5 seconds" in err and dt < 7.2, f"{dt:.1f}s: {err}")
W.DDG_URL = serve("drop") + "html/"
dt, _, err = timed(search, "budget test dropped")
check("web_search dropped connection gives the cooldown message", err is not None and "rate-limiting" in err and dt < 7.2, f"{dt:.1f}s: {err}")
dt, _, err = timed(search, "budget test during cooldown")
check("web_search during cooldown fails at once", err is not None and "rate-limiting" in err and dt < 0.5, f"{dt:.2f}s")

# ---- 2. mcp_pipe respawn race
import websockets
import mcp_pipe
CHILD = f"{T}/child.py"
open(CHILD, "w").write('''import sys, json, time
time.sleep(1.5)  # slow start: widens the respawn window like server.py's imports
for line in sys.stdin:
    m = json.loads(line)
    if m.get("method") == "initialize":
        out = {"jsonrpc": "2.0", "id": m["id"], "result": {"protocolVersion": "2024-11-05", "capabilities": {}, "serverInfo": {"name": "stub", "version": "1"}}}
    elif m.get("method") == "tools/call":
        if m["params"]["name"] == "slow":
            time.sleep(60)
        out = {"jsonrpc": "2.0", "id": m["id"], "result": {"content": [{"type": "text", "text": "ok " + m["params"]["name"]}], "isError": False}}
    else:
        continue
    print(json.dumps(out), flush=True)
''')
json.dump({"mcpServers": {"race": {"command": sys.executable, "args": [CHILD]}}}, open(os.environ["MCP_CONFIG"], "w"))


async def race():
    seen = {"conns": 0, "r1": None, "r2": None, "closed": None}
    done = asyncio.Event()

    async def xiaozhi(ws, *_):
        seen["conns"] += 1
        if seen["conns"] > 1:
            return
        async def reply(i, limit):
            while True:
                m = json.loads(await asyncio.wait_for(ws.recv(), limit))
                if m.get("id") == i:
                    return m
        try:
            await ws.send(json.dumps({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}))
            await reply(0, 10)
            await ws.send(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}))
            await ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "slow", "arguments": {}}}))
            seen["r1"] = await reply(1, 8)
            # the hung child has just been killed and the new one is still starting (replaying initialize): this
            # used to raise 'child process not available for stdin write' and tear the WebSocket down
            await asyncio.sleep(0.3)
            await ws.send(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "fast", "arguments": {}}}))
            seen["r2"] = await reply(2, 10)
            await asyncio.sleep(0.5)
            seen["closed"] = ws.close_code
        except Exception as e:
            seen["closed"] = f"{type(e).__name__}: {e}"
        finally:
            done.set()

    async with websockets.serve(xiaozhi, "127.0.0.1", 0) as srv:
        port = list(srv.sockets)[0].getsockname()[1]
        pipe = asyncio.create_task(mcp_pipe.connect_with_retry(f"ws://127.0.0.1:{port}/mcp", "race"))
        try:
            await asyncio.wait_for(done.wait(), 25)
        finally:
            pipe.cancel()
            await asyncio.gather(pipe, return_exceptions=True)
    return seen

seen = asyncio.run(race())
r1, r2 = seen["r1"] or {}, seen["r2"] or {}
check("pipe: overdue call gets a deadline error", "deadline" in json.dumps(r1.get("error") or {}), json.dumps(r1)[:120])
check("pipe: call during respawn waits and is answered", (r2.get("result") or {}).get("content", [{}])[0].get("text") == "ok fast", json.dumps(r2)[:120] or str(seen["closed"]))
check("pipe: WebSocket kept (one connection, still open)", seen["conns"] == 1 and seen["closed"] is None, f"conns={seen['conns']} closed={seen['closed']}")


class ClosedWS:
    async def send(self, payload):
        raise websockets.exceptions.ConnectionClosedError(None, None)

ok = asyncio.run(mcp_pipe.send_or_log(ClosedWS(), "{}", "race", "deadline error id=9"))
check("pipe: deadline error on a closed socket is logged, not raised", ok is False)

# ---- 3. bridge_logs redaction
import bridge_logs_server as B
logs = getattr(B.bridge_logs, "fn", B.bridge_logs)
endpoint = os.environ.get("MCP_ENDPOINT") or "wss://api.example.me/mcp/?token=FAKEENDPOINTTOKEN123"
secrets = [endpoint, "FAKEQUERYSECRET42", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJlZmFrZQ", "hf_FAKEhuggingfaceTOKEN99", "s3cr3tPASSWORDvalue", "api.example.me"]
now = time.strftime("%Y-%m-%d %H:%M:%S")
lines = [f"{now},001 - MCP_PIPE - WARNING - [stackchan] Connection closed (attempt 1): cannot reach {endpoint}",
         f"{now},002 - MCP_PIPE - INFO - [stackchan] tools/call done tool=web_read id=7 duration_ms=900 bytes=99 isError=True why=fetch failed https://site.test/p?q=1&token=FAKEQUERYSECRET42",
         f"{now},003 - WEB_SEARCH - ERROR - tool=web_search args={{}} ids=[] ms=5 error=RuntimeError: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJlZmFrZQ with hf_FAKEhuggingfaceTOKEN99",
         f"{now},004 - MCP_PIPE - ERROR - [stackchan] tools/call DEADLINE tool=web_search id=8 elapsed_ms=8101 limit_s=8",
         f"{now},005 - HF_DATA - ERROR - login failed password=s3cr3tPASSWORDvalue at wss://api.example.me/x"]
open(os.environ["BRIDGE_LOG_FILE"], "w").write("\n".join(lines) + "\n")
out = logs(minutes=5)
leaks = [i for i, s in enumerate(secrets) if s and s in out]
check("bridge_logs redacts endpoint, URL queries, tokens and secrets", not leaks, f"leaked secret #{leaks}" if leaks else "")
check("bridge_logs still says what went wrong", all(w in out for w in ("web_search took over 8 seconds", "web_read failed", "lost the Xiaozhi connection")) and len(out) <= 1000, f"{len(out)} chars")
check("bridge_logs tool filter", "web_read" not in logs(minutes=5, tool="search"))
os.remove(os.environ["BRIDGE_LOG_FILE"])

# ---- 4. youtube_video + telegram channel reader (no network: stubs and a fixture page)
os.environ["YT_CACHE_DIR"] = f"{T}/yt-cache"
import youtube_video_server as Y
yt = getattr(Y.youtube_video, "fn", Y.youtube_video)
_real_download = Y._download
ids = {"https://youtu.be/svUxhJzV3Ow?is=abc": "svUxhJzV3Ow", "https://www.youtube.com/live/BB1OS9zrDDo?si=x": "BB1OS9zrDDo",
       "youtube.com/shorts/BZnqoczto6Q": "BZnqoczto6Q", "https://m.youtube.com/watch?v=-o_NxzYvaCc&t=5": "-o_NxzYvaCc", "wDa48bpJbww": "wDa48bpJbww"}
check("youtube_video understands every link shape", all(Y.video_id(k) == v for k, v in ids.items()))
check("youtube_video rejects a non-YouTube link", timed(Y.video_id, "https://example.com/watch?v=svUxhJzV3Ow")[2] is not None)
rows = [[i * 6.0, ("[Music] " if i == 0 else "") + f"sentence number {i} of the lesson about patience"] for i in range(400)]
Y._download = lambda vid, lang: {"lang": "ar", "auto": True, "rows": rows, "all": ["ar"]}
Y.oembed = lambda vid: ("A very long lesson title " * 8, "Test Channel")
ov = yt("aaaaaaaaaaa")
check("youtube_video overview fits one reply and offers the parts", len(ov) <= 1000 and "part=1" in ov and "[Music]" not in ov and "Test Channel" in ov, f"{len(ov)} chars")
p2 = yt("aaaaaaaaaaa", part=2)
check("youtube_video part 2 is a short continuable chunk", 600 <= len(p2) <= 1000 and "part=3" in p2 and "Part 2 of" in p2, f"{len(p2)} chars")
check("youtube_video part out of range fails loudly", "out of range" in (timed(yt, "aaaaaaaaaaa", 999)[2] or ""))
Y._download = lambda *a: (_ for _ in ()).throw(AssertionError("second read must come from the disk cache"))
check("youtube_video second read comes from the disk cache", "Opening:" in yt("aaaaaaaaaaa"))
import time as _t
Y.BUDGET_S = 1.5
Y._download = lambda vid, lang: _t.sleep(5)
dt, _, err = timed(yt, "bbbbbbbbbbb")
check("youtube_video stalled YouTube answers itself within budget", err is not None and "didn't answer within 1.5 seconds" in err and dt < 2.5, f"{dt:.1f}s: {err}")
from youtube_transcript_api import IpBlocked, TranscriptsDisabled
check("youtube_video says clearly when YouTube blocks or captions are off",
      "blocking caption requests" in str(Y._error("x", IpBlocked("x"))) and "captions turned off" in str(Y._error("x", TranscriptsDisabled("x"))))
# WARP: captions (only) go through YT_PROXY_URL; a dead proxy is a loud spoken error, never a silent direct request
import requests as _rq
os.environ["YT_PROXY_URL"] = "http://127.0.0.1:9"  # nothing listens there
dt, _, err = timed(_real_download, "eeeeeeeeeee", None)
check("youtube_video: an unreachable WARP proxy fails loudly naming WARP and the container (no fallback to direct)",
      err is not None and "WARP proxy" in err and "stackchan-warp" in err and dt < 6, f"{dt:.1f}s: {str(err)[:80]}")
msg = str(Y._error("x", _rq.exceptions.ConnectTimeout("x")))
check("youtube_video: a proxy timeout also names WARP", "WARP proxy" in msg and "ConnectTimeout" in msg)
check("youtube_video: with the proxy set captions use their own WARP cooldown (the home-IP one is untouched)",
      Y._cap()[0] == "youtube-captions-warp" and "even through the WARP proxy" in str(Y._error("x", IpBlocked("x"))))
dt, _, err = timed(Y._load, "ddddddddddd", None)
check("youtube_video: the WARP cooldown stops caption requests and says when to retry",
      err is not None and "even through the WARP proxy" in err and "30 minutes" in err and dt < 0.5, f"{dt:.2f}s: {str(err)[:80]}")
os.environ.pop("YT_PROXY_URL")
check("youtube_video: with no proxy set captions are direct again and the direct key is used", Y._cap()[0] == "youtube-captions")

import stackchan_http as sh
# Auto-rotate: when YouTube blocks WARP, the bridge writes a trigger file (fake watcher here; the real one is the
# warp container). Own http state dir so the 30 min cooldowns started above stay intact for the later tests.
import warp_ctl, json as _json, threading as _th
Y.BUDGET_S = 6.5
Y._download = _real_download
_http_dir = sh.DIR
sh.DIR = f"{T}/http-rotate"
os.makedirs(sh.DIR, exist_ok=True)
os.makedirs(os.environ["WARP_CTL_DIR"], exist_ok=True)
os.environ["YT_PROXY_URL"] = "http://warp:8080"

class _CapTrack:
    language_code, is_generated = "en", False
    def fetch(self):
        return [type("S", (), {"start": 0.0, "text": "hello from captions"})()]

class _ApiBlocked:
    def __init__(self, *a, **k):
        pass
    def list(self, vid):
        raise IpBlocked(vid)

class _ApiOnceBlocked:
    calls = 0
    def __init__(self, *a, **k):
        pass
    def list(self, vid):
        type(self).calls += 1
        if type(self).calls == 1:
            raise IpBlocked(vid)
        return [_CapTrack()]

def _fake_warp(mode, complete_in=0.0):
    stop = _th.Event()
    ctl = os.environ["WARP_CTL_DIR"]
    def loop():
        while not stop.is_set():
            for name in ("force", "request"):
                path = os.path.join(ctl, name)
                if not os.path.exists(path):
                    continue
                try:
                    body = _json.load(open(path))
                except Exception:
                    body = {}
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
                req, now = body.get("id") or "", _t.time()
                base = {"request": req, "last_rotate": 0, "last_attempt": now, "day": "2026-11-28",
                        "count_today": 0, "updated": now}
                if mode == "too-soon":
                    base.update(state="denied", reason="too-soon", count_today=1)
                elif mode == "daily-cap":
                    base.update(state="denied", reason="daily-cap", count_today=6)
                elif mode == "fail":
                    base.update(state="failed", reason="register-failed")
                elif mode == "hang":
                    base.update(state="rotating", reason="IpBlocked")
                elif mode == "quick":
                    _json.dump({**base, "state": "rotating", "reason": "IpBlocked"}, open(os.path.join(ctl, "status.json"), "w"))
                    if complete_in:
                        _t.sleep(complete_in)
                    now = _t.time()
                    base.update(state="ready", reason="IpBlocked", last_rotate=now, updated=now, count_today=1)
                _json.dump(base, open(os.path.join(ctl, "status.json"), "w"))
            _t.sleep(0.05)
    _th.Thread(target=loop, daemon=True).start()
    return stop

def _cleanup_ctl():
    for n in ("request", "force", "status.json"):
        try:
            os.remove(os.path.join(os.environ["WARP_CTL_DIR"], n))
        except FileNotFoundError:
            pass

Y.YouTubeTranscriptApi = _ApiBlocked
stop = _fake_warp("hang")
dt, _, err = timed(_real_download, "fffffffff01", None)
stop.set()
check("youtube_video: a WARP block starts a rotate and says it is switching address (no 30 min cooldown)",
      err is not None and "switching to a fresh one" in err and "moment" in err
      and sh.cooldown_remaining("youtube-captions-warp")[0] == 0, f"{dt:.1f}s: {str(err)[:90]}")
_cleanup_ctl()

stop = _fake_warp("quick", complete_in=0.2)
Y.YouTubeTranscriptApi = _ApiOnceBlocked
dt, out, err = timed(_real_download, "fffffffff02", None)
stop.set()
check("youtube_video: if the new WARP address is ready in time, the caption download is retried once",
      err is None and out and out["rows"] and _ApiOnceBlocked.calls == 2, f"{dt:.1f}s: {err or out}")
_cleanup_ctl()

# leftover status=rotating: _load/_gate must speak the switching phrase and not call YouTube
_json.dump({"state": "rotating", "request": "x", "reason": "IpBlocked", "last_rotate": 0, "last_attempt": 1,
            "day": "2026-11-28", "count_today": 0, "updated": 1}, open(os.path.join(os.environ["WARP_CTL_DIR"], "status.json"), "w"))
Y.YouTubeTranscriptApi = _ApiBlocked
dt, _, err = timed(Y._load, "fffffffff03", None)
check("youtube_video: while a WARP rotate is in flight, nothing is sent and the spoken error says to try shortly",
      err is not None and "switching to a fresh one" in err and dt < 0.5, f"{dt:.2f}s: {str(err)[:90]}")
_cleanup_ctl()

stop = _fake_warp("daily-cap")
dt, _, err = timed(_real_download, "fffffffff04", None)
stop.set()
check("youtube_video: the daily WARP rotate cap is a 30 min cooldown naming the limit (no silent fallback)",
      err is not None and "limit of 6" in err and "30 minutes" in err
      and sh.cooldown_remaining("youtube-captions-warp")[0] > 0, f"{dt:.1f}s: {str(err)[:110]}")
sh.clear_cooldown("youtube-captions-warp")
_cleanup_ctl()

stop = _fake_warp("too-soon")
dt, _, err = timed(_real_download, "fffffffff05", None)
stop.set()
check("youtube_video: a too-soon WARP rotate is a 30 min cooldown saying an address was just tried",
      err is not None and "already tried recently" in err and "30 minutes" in err, f"{dt:.1f}s: {str(err)[:110]}")
sh.clear_cooldown("youtube-captions-warp")
_cleanup_ctl()

stop = _fake_warp("fail")
dt, _, err = timed(_real_download, "fffffffff06", None)
stop.set()
check("youtube_video: a failed WARP rotate is said out loud, starts the cooldown, and does not fall back to direct",
      err is not None and "switching to a fresh one failed" in err and "no direct fallback" in err
      and "make warp-rotate" in err and sh.cooldown_remaining("youtube-captions-warp")[0] > 0,
      f"{dt:.1f}s: {str(err)[:120]}")
sh.clear_cooldown("youtube-captions-warp")
_cleanup_ctl()
sh.DIR = _http_dir
os.environ.pop("YT_PROXY_URL")
import telegram_channel as TG
page = ('<div class="tgme_widget_message_wrap"><div data-post="Chan/1"><div class="tgme_widget_message_text js-message_text">'
        'A talk<br/>https://youtu.be/svUxhJzV3Ow?si=q and also <a href="https://www.youtube.com/live/BB1OS9zrDDo?si=z">https://www.youtube.com/live/BB1OS9zrDDo?si=z</a>'
        '</div><time datetime="2026-11-20T10:00:00+00:00"></time></div></div>'
        '<div class="tgme_widget_message_wrap"><div data-post="Chan/2"><time datetime="2026-11-21T10:00:00+00:00"></time></div></div>')
TG.fetch = lambda ch: page
got = TG.posts("Chan")
check("telegram reader pulls YouTube ids out and keeps links unspoken",
      len(got) == 1 and sorted(got[0]["videos"]) == ["BB1OS9zrDDo", "svUxhJzV3Ow"] and "youtu" not in got[0]["body"] and "(YouTube video)" in got[0]["body"], str(got[0]["videos"]) if got else "no posts")
import ahmed_saad_server as AS, habib_omar_server as HB, naqshbandi_server as NQ
check("teacher tools registered", all(hasattr(m, n) for m, n in ((AS, "ahmed_saad_updates"), (HB, "habib_omar_latest"), (HB, "habib_omar_read"), (NQ, "naqshbandi_updates"))))
from datetime import datetime, timezone as _tz
_when = datetime(2026, 11, 28, 5, 43, tzinfo=_tz.utc)
_posts = [{"source": "telegram", "title": "A Visit to Makkah and Madinah", "when": _when,
           "date": "2026-11-28 05:43 UTC", "link": "https://t.me/Sufi_qalam/1",
           "body": "A Visit to Makkah and Madinah. Mawlana Sheikh Muhammad Adil ar-Rabbani. (YouTube video)",
           "videos": ["WHtq7l3wG68"]}]
_tg_posts = NQ.tg.posts
NQ.tg.posts = lambda ch: list(_posts)
nq = getattr(NQ.naqshbandi_updates, "fn", NQ.naqshbandi_updates)
listing = nq(limit=3)
check("naqshbandi_updates lists the latest sohbet with its date and video id",
      "Makkah" in listing and "2026-11-28" in listing and "[video WHtq7l3wG68]" in listing
      and "naqshbandi_updates(index=N)" in listing, listing[:180])
one = nq(index=1)
check("naqshbandi_updates reads a post in parts and points youtube_video at the id",
      "Part 1 of" in one and "youtube_video(video='WHtq7l3wG68')" in one and "end of post" in one, one[:200])
check("naqshbandi_updates rejects a bad index or part loudly",
      "out of range" in (timed(lambda: nq(index=99))[2] or "") and "out of range" in (timed(lambda: nq(index=1, part=9))[2] or ""))
NQ.tg.posts = _tg_posts

import zakat_server as ZK
check("zakat_calculate is registered", hasattr(ZK, "zakat_calculate"))
zk = getattr(ZK.zakat_calculate, "fn", ZK.zakat_calculate)
_ZK = dict(currency="GBP", nisab="gold", as_of="2026-12-05",
           holdings='[{"kind":"cash","amount":10000,"acquired":"2025-01-01","source":"capital"}]',
           debts=0, debt_offset_assets=0, receivables="[]", trader_type="none",
           dipped_below_nisab="no", personal_jewellery_value=0,
           gold_price_per_gram=100, silver_price_per_gram=1)

def _zk(**kw):
    a = dict(_ZK); a.update(kw)
    return timed(lambda: zk(**a))

dt, _, err = _zk(currency=None, nisab=None, holdings=None, debts=None)
check("zakat_calculate lists every missing field and does not calculate",
      err is not None and "still need" in err and "currency" in err and "nisab" in err
      and "holdings" in err and "debts" in err and "Zakat due" not in err, str(err)[:220])

dt, out, err = _zk()
check("zakat_calculate: cash above the gold nisab (10000 at £100/g, nisab £8500) pays 2.5%",
      err is None and "Nisab is met" in out and "£250.00" in out, (err or out)[:200])

dt, out, err = _zk(holdings='[{"kind":"cash","amount":8000,"acquired":"2025-01-01","source":"capital"}]')
check("zakat_calculate: cash below the gold nisab pays nothing",
      err is None and "Nisab is not met" in out and "no zakat is due" in out, (err or out)[:200])

_combo = ('[{"kind":"gold","grams":42.5,"purity":24,"acquired":"2025-01-01","source":"capital"},'
          '{"kind":"silver","grams":297.5,"acquired":"2025-01-01","source":"capital"}]')
dt, out, err = _zk(holdings=_combo)
check("zakat_calculate: half a gold nisab plus half a silver nisab are joined by parts and zakat is due",
      err is None and "Nisab is met" in out and "£113.69" in out, (err or out)[:220])

_value = ('[{"kind":"gold","grams":4.25,"purity":24,"acquired":"2025-01-01","source":"capital"},'
          '{"kind":"silver","grams":535.5,"acquired":"2025-01-01","source":"capital"}]')
dt, out, err = _zk(holdings=_value, gold_price_per_gram=10000)
check("zakat_calculate: gold and silver are not joined by market value (Kharashi)",
      err is None and "Nisab is not met" in out, (err or out)[:220])

dt, out, err = _zk(debts=2000)
check("zakat_calculate: debts reduce zakatable cash (10000-2000 falls below a £8500 nisab)",
      err is None and "Nisab is not met" in out and "Debts of £2,000.00" in out, (err or out)[:220])

dt, out, err = _zk(holdings='[{"kind":"cash","amount":30000,"acquired":"2025-01-01","source":"capital"}]',
                   debts=20000, debt_offset_assets=10000)
check("zakat_calculate: debts are first set against personal property (Risala 25.8c: 30, debt 20, goods 10 leaves 20)",
      err is None and "£20,000.00" in out and "£500.00" in out and "set against" in out, (err or out)[:240])

_trade = '[{"kind":"trade","amount":20000,"acquired":"2025-01-01","source":"capital"}]'
dt, out, err = _zk(holdings=_trade, trader_type="muhtakir")
check("zakat_calculate: unsold muhtakir goods are left out until sale",
      err is None and "muhtakir" in out and "not zakated until you sell" in out and "Zakat due" not in out, (err or out)[:220])

_sold = '[{"kind":"trade","amount":20000,"acquired":"2024-01-01","source":"capital","sold_on":"2026-01-01"}]'
dt, out, err = _zk(holdings=_sold, trader_type="muhtakir")
check("zakat_calculate: sold muhtakir goods pay for one year only",
      err is None and "£500.00" in out and "one year only" in out, (err or out)[:220])

dt, out, err = _zk(holdings=_trade, trader_type="mudir", sold_this_year="yes")
check("zakat_calculate: a mudir who sold this year values the stock",
      err is None and "£500.00" in out, (err or out)[:200])

dt, out, err = _zk(holdings=_trade, trader_type="mudir", sold_this_year="no")
check("zakat_calculate: a mudir who sold nothing this year does not value the stock",
      err is None and "not valued this year" in out and "Zakat due" not in out, (err or out)[:220])

dt, out, err = _zk(holdings='[{"kind":"cash","amount":20000,"acquired":"2026-06-01","source":"capital"}]')
check("zakat_calculate: a hawl that has not completed pays nothing and says when it is due",
      err is None and "has not yet completed a lunar year" in out and "Zakat due" not in out, (err or out)[:240])

_faida = ('[{"kind":"cash","amount":10000,"acquired":"2025-01-01","source":"capital"},'
          '{"kind":"cash","amount":5000,"acquired":"2026-06-01","source":"salary"}]')
dt, out, err = _zk(holdings=_faida)
check("zakat_calculate: a salary (fa'ida) has its own hawl and is not in this year's zakat",
      err is None and "£250.00" in out and "£5,000.00" in out and "salary" in out.lower(), (err or out)[:260])

_profit = ('[{"kind":"cash","amount":8000,"acquired":"2025-01-01","source":"capital"},'
           '{"kind":"cash","amount":4000,"acquired":"2025-06-01","source":"profit","joins_acquired":"2025-01-01"}]')
dt, out, err = _zk(holdings=_profit)
check("zakat_calculate: profit follows the hawl of its capital (8000+4000 pays £300)",
      err is None and "£300.00" in out, (err or out)[:200])

class _Boom:
    def __init__(self, *a, **k):
        raise ZK.sh.HostUnreachable("xaus.com is down")
_old_get = ZK.sh.get
ZK.sh.get = lambda *a, **k: (_ for _ in ()).throw(ZK.sh.HostUnreachable("xaus.com is down"))
dt, _, err = _zk(gold_price_per_gram=None, silver_price_per_gram=None)
ZK.sh.get = _old_get
check("zakat_calculate: a failed price fetch is said out loud, with no fallback figure",
      err is not None and "couldn't get live gold and silver prices" in err and "no fallback" in err
      and "gold_price_per_gram" in err, str(err)[:220])

_rec = '[{"amount":5000,"type":"qard","hoped":"yes","collected":"no"}]'
dt, out, err = _zk(receivables=_rec)
check("zakat_calculate: an uncollected loan is not in this year's figure",
      err is None and "still owed" in out and "qard" in out and "£250.00" in out, (err or out)[:240])

_rec_m = '[{"amount":3000,"type":"trade","hoped":"yes","collected":"no"}]'
dt, out, err = _zk(holdings=_trade, trader_type="mudir", sold_this_year="yes", receivables=_rec_m)
check("zakat_calculate: a mudir includes a hoped-for trade debt in the yearly valuation (20000+3000 pays £575)",
      err is None and "hoped-for trade debt" in out and "£575.00" in out, (err or out)[:240])

dt, out, err = _zk(personal_jewellery_value=2000)
check("zakat_calculate: personal-use jewellery is mentioned and excluded",
      err is None and "Jewellery in regular use worth £2,000.00 was not included" in out and "£250.00" in out, (err or out)[:240])

dt, out, err = _zk(dipped_below_nisab="yes", nisab_restored_on="2026-06-01")
check("zakat_calculate: a dip below nisab restarts the lunar year of cash, gold and silver",
      err is None and "starts again from 2026-06-01" in out and "Zakat due" not in out, (err or out)[:260])

dt, out, err = _zk(holdings='[{"kind":"cash","amount":20000,"acquired":"2026-06-01","source":"recovered"}]')
check("zakat_calculate: recovered lost wealth starts a new hawl from the recovery date",
      err is None and "has not yet completed a lunar year" in out and "Zakat due" not in out, (err or out)[:240])

# ---- 5. stackchan_http (local server only: nothing here touches the internet or the live cooldowns)
import http.server, glob
import stackchan_http as sh
sh.DIR = f"{T}/http-unit"
HITS = {}
FEED = b'<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>' + b"".join(
    f"<item><title>Headline number {i}</title><link>http://x/{i}</link><description>d{i}</description></item>".encode() for i in range(4)) + b"</channel></rss>"


class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, body, code=200, extra=(), ctype="text/plain; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(body)))
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers(); self.wfile.write(body)

    def do_GET(self):
        p = self.path.split("?")[0]
        HITS[p] = HITS.get(p, 0) + 1
        if p == "/ua":
            self.reply(json.dumps({k.lower(): v for k, v in self.headers.items()}).encode())
        elif p == "/flaky":
            self.reply(b"x", 503) if HITS[p] == 1 else self.reply(b"recovered")
        elif p == "/always503":
            self.reply(b"x", 503)
        elif p == "/429":
            self.reply(b"slow down", 429, [("Retry-After", "120")])
        elif p == "/cookie":
            self.send_response(200); self.send_header("Set-Cookie", "VISITOR=abc; Path=/"); self.send_header("Set-Cookie", "SID=loggedin; Path=/")
            self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b"ok")
        elif p == "/echo-cookie":
            self.reply((self.headers.get("Cookie") or "none").encode())
        elif p == "/big":
            self.reply(b"z" * 5000)
        elif p == "/feed":
            self.reply(FEED, ctype="application/rss+xml")
        else:
            self.reply(b"hello " + p.encode())


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
U = f"http://127.0.0.1:{srv.server_address[1]}"
j = lambda r: {k.lower(): v for k, v in json.loads(r.text).items()}
check("http: honest profile sends our own User-Agent", j(sh.get(U + "/ua", ua="stackchan-test/1.0", key="t-ua1"))["user-agent"] == "stackchan-test/1.0")
d = j(sh.get(U + "/ua", profile="youtube", key="t-ua2"))
check("http: youtube/telegram profile presents a matched Chrome (UA + client hints)", "Chrome/" in d["user-agent"] and "sec-ch-ua" in d, d["user-agent"][:50])
check("http: duckduckgo profile keeps the plain identifying UA", j(sh.get(U + "/ua", profile="ddg", key="t-ua3"))["user-agent"] == "stackchan-web/1.0")
t0 = time.monotonic(); r = sh.get(U + "/flaky", key="t-flaky"); dt = time.monotonic() - t0
check("http: a 503 is retried inside the budget and then succeeds", r.text == "recovered" and HITS["/flaky"] == 2 and dt < 3, f"{dt:.1f}s hits={HITS['/flaky']}")
dt, _, err = timed(lambda: sh.get(U + "/always503", key="t-503", deadline=time.monotonic() + 4))
check("http: a persistent 503 fails loudly, naming the host, within the budget", err is not None and "127.0.0.1" in err and "HTTP 503" in err and dt < 4.5, f"{dt:.1f}s: {err}")
_, _, err = timed(lambda: sh.get(U + "/429", key="t-429"))
n429 = HITS["/429"]
dt, _, err2 = timed(lambda: sh.get(U + "/429", key="t-429"))
st = json.load(open(f"{sh.DIR}/state.json"))
check("http: 429 + Retry-After starts a persisted cooldown; the next call sends nothing and fails at once",
      err is not None and "rate-limiting" in err and err2 is not None and "2 minutes" in err2 and HITS["/429"] == n429 and dt < 0.3 and "t-429" in st["cool"], f"{dt:.2f}s: {err2}")
sh.get(U + "/cached", key="t-c1", ttl=60)
r2 = sh.get(U + "/cached", key="t-c1", ttl=60)
check("http: a repeat inside the TTL is served from disk (one request, flagged cached)", HITS["/cached"] == 1 and r2.cached and not r2.stale and glob.glob(f"{sh.DIR}/cache/*.json"))
for f in glob.glob(f"{sh.DIR}/cache/*.json"):  # age every cached copy to 3 hours
    e = json.load(open(f)); e["t"] -= 3 * 3600; json.dump(e, open(f, "w"))
srv.shutdown(); srv.server_close()  # the server is now gone
dt, _, err = timed(lambda: sh.get(U + "/cached", key="t-c2", ttl=60, deadline=time.monotonic() + 3))
check("http: an expired copy is NEVER served silently: failure is a spoken error naming the host", err is not None and "127.0.0.1" in err and "couldn't reach" in err, f"{dt:.1f}s: {err}")
with sh.stale_notes() as notes:
    r3 = sh.get(U + "/cached", key="t-c3", ttl=60, deadline=time.monotonic() + 3, allow_stale=True)
check("http: with allow_stale the copy comes back flagged, with an explicit note saying how old", r3.stale and "copy from 3 hours ago" in r3.stale_note and "could not be reached" in r3.stale_note and notes == [r3.stale_note], r3.stale_note)
import news_server as N
nf = getattr(N.news_headlines, "fn", N.news_headlines)
N.SIMON_FEED = U + "/feed"
srv = http.server.ThreadingHTTPServer(("127.0.0.1", srv.server_address[1]), H)  # same port again, feed served once
threading.Thread(target=srv.serve_forever, daemon=True).start()
fresh = nf(source="simon willison", limit=2)
for f in glob.glob(f"{sh.DIR}/cache/*.json"):
    e = json.load(open(f)); e["t"] -= 3600; json.dump(e, open(f, "w"))
srv.shutdown(); srv.server_close()
stale_out = nf(source="simon willison", limit=2)
check("news: fresh feed has no note; an hour-old copy when the feed is down says so first", "Headline number 0" in fresh and "copy from" not in fresh
      and stale_out.startswith("127.0.0.1 is unavailable") and "copy from an hour ago" in stale_out.splitlines()[0] and "Headline number 0" in stale_out, stale_out.splitlines()[0])
for f in glob.glob(f"{sh.DIR}/cache/*.json"):
    os.remove(f)
_, _, err = timed(nf, None, "simon willison", 2)
check("news: feed down and nothing cached fails loudly", err is not None and "couldn't reach" in err, str(err))
# pacing (shared across calls), cookies, size cap
srv = http.server.ThreadingHTTPServer(("127.0.0.1", srv.server_address[1]), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
t0 = time.monotonic()
for _ in range(3):
    sh.pace("t-pace", 0.8, 0.0, time.monotonic() + 9)
check("http: per-key pacing spaces calls out (3 calls at a 0.8 s gap)", 1.5 <= time.monotonic() - t0 <= 2.5, f"{time.monotonic() - t0:.1f}s")
_, _, err = timed(lambda: sh.pace("t-pace", 5.0, 0.0, time.monotonic() + 2, "Test site"))
check("http: a pacing wait that cannot fit the budget fails at once", err is not None and "Test site" in err, str(err))
sh.get(U + "/cookie", profile="telegram", key="t-cook")
jar = json.load(open(f"{sh.DIR}/cookies/127.0.0.1.json"))
echo = sh.get(U + "/echo-cookie", profile="telegram", key="t-cook").text
check("http: anonymous cookie jar kept on disk and sent back; login-type cookies refused", set(jar) == {"VISITOR"} and "VISITOR=abc" in echo and "SID" not in echo, f"{sorted(jar)} {echo}")
sh.COOKIES_ON = False
check("http: cookie switch off sends none", sh.get(U + "/echo-cookie", profile="telegram", key="t-cook").text == "none")
sh.COOKIES_ON = True
check("http: profiles without cookies never send the jar", sh.get(U + "/echo-cookie", key="t-cook2").text == "none")
sh.HARD_BODY_MAX = 1000
_, _, err = timed(lambda: sh.get(U + "/big", key="t-big"))
check("http: an oversize page is refused loudly", err is not None and "too large" in err and "127.0.0.1" in err, str(err))
sh.HARD_BODY_MAX = 6 * 1024 * 1024
sh.CACHE_MAX_BYTES = 600
for i in range(8):
    sh.get(U + f"/page{i}", key="t-cap", ttl=60)
used = sum(os.path.getsize(f) for f in glob.glob(f"{sh.DIR}/cache/*.json"))
check("http: the disk cache stays under its size cap (oldest evicted)", used <= 600 and len(glob.glob(f"{sh.DIR}/cache/*.json")) >= 1, f"{used} B")
# captions: the 30 min cooldown (set above by Y._error(IpBlocked)) stops every further caption request before YouTube is asked
Y._both = lambda *a: (_ for _ in ()).throw(AssertionError("must not ask YouTube while the caption cooldown runs"))
sh.DIR = f"{T}/http"  # the directory youtube_video_server used when it started the cooldown above
dt, _, err = timed(Y._load, "ccccccccccc", None)
check("youtube_video: during the caption cooldown nothing is sent and the spoken error says when to retry",
      err is not None and "blocking caption requests" in err and "30 minutes" in err and dt < 0.3, f"{dt:.2f}s: {err}")
srv.shutdown(); srv.server_close()

# Snowden documents: Hugging Face dataset mohammedtj/snowden-archive, queried live like the book tools
import re as _re
import snowden_server as SD
check("snowden tools registered", hasattr(SD, "snowden_search") and hasattr(SD, "snowden_read"))
# one typical lookup, search through to read: "xkeyscore" -> take the code of the first hit -> overview -> part 1 -> part 2
_, out, err = timed(lambda: SD._search("xkeyscore", 5))
hits = [l for l in (out or "").split("\n") if _re.match(r"\d\. ", l)]
code = (_re.search(r"\(([0-9a-f]{6})\)", hits[0]) if hits else None)
check("snowden_search: each hit has a short title, a 6-character code, kind/date/publisher and a snippet, under the reply cap",
      err is None and 'match "xkeyscore"' in out and len(hits) == 5 and all(_re.match(r"\d\. .{3,63} \([0-9a-f]{6}\) \[.+\] - .{5,}", h) for h in hits)
      and "snowden_read(doc_id=CODE" in out and len(out) <= 980 and any("(c2eec9)" in h for h in hits), (err or out)[:300])
_, ov, e0 = timed(lambda: SD._read(code.group(1), 0)) if code else (0, None, "no code in the first hit")
check("lookup: the code from the first search hit goes straight into snowden_read (overview: title, kind, publisher, part count)",
      e0 is None and f"({code.group(1)})" in ov and "Full text: snowden_read(doc_id='" in ov and _re.search(r"\d+ parts?\.", ov) and len(ov) <= 980,
      (e0 or ov or "")[:300])
m = _re.search(r"(\d+) parts?\.", ov or "")
np_ = int(m.group(1)) if m else -1
_, p1, e1 = timed(lambda: SD._read(code.group(1), 1)) if code else (0, None, "no code")
check("lookup: part 1 pages through the text and says how many parts are left and what to call next",
      e1 is None and f"Part 1 of {np_}:" in (p1 or "") and _re.search(rf"Next: {np_ - 1} parts? left: snowden_read\(doc_id='{code.group(1)}', part=2\)", p1)
      and len(p1 or "") <= 980, (e1 or p1 or "")[:300])
_, p2, e2 = timed(lambda: SD._read("EFF_-_20130731-guard-xkeyscore_training_slides", 1))
_, pl, el = timed(lambda: SD._read("c2eec9", 11))
check("snowden_read: a Snowchive id works like the code; the last part says end of document",
      e2 is None and "Part 1 of 11" in p2 and "What is XKEYSCORE?" in p2 and el is None and "Part 11 of 11" in pl and "Next: end of document" in pl,
      (e2 or el or p2)[:300])
_, out, err = timed(lambda: SD._search('"bulk collection"', 3))
check("snowden_search: a quoted phrase matches consecutive words", err is None and 'match "bulk collection"' in out and "(8a93f5)" in out, (err or out)[:200])
_, out, err = timed(lambda: SD._search("X-KEYSCORE", 2))
check("snowden_search: punctuation like '-' is plain text and the codename glossary entry is shown",
      err is None and "Glossary, XKEYSCORE" in out, (err or out)[:200])
_, out, err = timed(lambda: SD._search("zzzzqqqq", 3))
check("snowden_search: no match is a plain sentence, not an error", err is None and out.startswith('No Snowden document matches "zzzzqqqq"'), (err or out)[:200])
_, _, err = timed(lambda: SD._read("c2eec9", 999))
_, _, err2 = timed(lambda: SD._read("no-such-doc", 0))
_, _, err3 = timed(lambda: SD._search("   ", 3))
_, _, err4 = timed(lambda: SD._search("prism", 99))
check("snowden: a bad part, unknown document, empty query and bad limit are loud, clear errors",
      err is not None and "out of range" in err and "1 to 11" in err and err2 is not None and "snowden_search" in err2
      and err3 is not None and "what to search for" in err3 and err4 is not None and "between 1 and 5" in err4, f"{err} / {err2} / {err3} / {err4}")
_sd_repo, _sd_rev = SD.REPO, SD._rev
SD.REPO, SD._rev = "mohammedtj/no-such-snowden-dataset", None
_, _, err = timed(lambda: SD._search("prism", 3))
_, _, err2 = timed(lambda: SD._read("c2eec9", 1))
SD.REPO, SD._rev = _sd_repo, _sd_rev
check("snowden: dataset unreachable is a spoken error on search and read (no fallback)",
      err is not None and "Hugging Face" in err and err2 is not None and "Hugging Face" in err2, f"{err} / {err2}")

# Declassified CIA files: STARGATE on Hugging Face (live, like the book tools) + Internet Archive mirror (stubbed here)
import cia_files_server as CF
check("cia files tools registered", hasattr(CF, "cia_files_search") and hasattr(CF, "cia_files_read"))
_cf_get = CF.sh.get
GW = "CIA-RDP96-00788R001700210016-5"

class _R:
    def __init__(self, obj=None, status=200, body=b""):
        self.status_code, self._obj, self.content = status, obj, body
    def json(self):
        return self._obj

def _ia_ok(url, **kw):
    if "advancedsearch" in url:
        return _R({"response": {"numFound": 2, "docs": [
            {"identifier": "cia-readingroom-document-" + GW.lower(), "title": "CIA Reading Room x: ANALYSIS AND ASSESSMENT OF GATEWAY PROCESS", "date": "1983-06-09T00:00:00Z"},
            {"identifier": "cia-readingroom-document-00017357", "title": "CIA Reading Room 00017357: MKULTRA SUBPROJECT 101", "date": "1959-04-14T00:00:00Z"}]}})
    if url.endswith("/files"):
        if "nosuchdoc" in url:
            return _R({"error": "Couldn't locate item"})
        return _R({"result": [{"name": "00017357.pdf"}, {"name": "00017357_djvu.txt"}]})
    if url.endswith("/metadata"):
        return _R({"result": {"title": "CIA Reading Room 00017357: MKULTRA SUBPROJECT 101", "date": "1959-04-14"}})
    if url.endswith("_djvu.txt"):
        return _R(body=b"| al Bl i @ of = a ei wi & a Fal & aa = a j S| Ss ae eee")
    raise AssertionError(url)

def _ia_down(url, **kw):
    raise CF.sh.HostUnreachable("archive.org is down")

CF.sh.get = _ia_ok
_, out, err = timed(lambda: CF._search('"gateway process"', 3))
check("cia_files_search finds the Gateway Experience assessment first, with id, date, snippet and both sources, under the cap",
      err is None and out.split("\n")[1].startswith("1. ANALYSIS AND ASSESSMENT OF GATEWAY PROCESS (" + GW + ") [1983-06-09, 29 pages]")
      and "STARGATE collection" in out and "Internet Archive mirror" in out and "MKULTRA SUBPROJECT 101 (00017357)" in out
      and out.count(GW) == 1 and "cia_files_read(doc_id=ID" in out and len(out) <= 980, (err or out)[:300])
_, out, err = timed(lambda: CF._read(GW, 0))
check("cia_files_read part 0 is an overview of the Gateway report (title, date, pages, opening, parts)",
      err is None and "ANALYSIS AND ASSESSMENT OF GATEWAY PROCESS (" + GW + ")" in out and "dated 1983-06-09" in out
      and "29 pages" in out and "Opening:" in out and "part=1)" in out and len(out) <= 980, (err or out)[:300])
_, out, err = timed(lambda: CF._read(GW.lower(), 1))
check("cia_files_read part 1 reads the start of the Gateway report (any case id) with page and next part",
      err is None and "Part 1 of " in out and "page 1 of 29" in out and "Gateway" in out and "part=2)" in out
      and len(out) <= 980, (err or out)[:300])
_, _, err = timed(lambda: CF._read(GW, 9999))
_, _, err2 = timed(lambda: CF._read("nosuchdoc-123", 0))
_, _, err3 = timed(lambda: CF._read("bad id!", 0))
check("cia_files_read rejects a bad part, an unknown id and a malformed id loudly",
      err is not None and "out of range" in str(err) and err2 is not None and "cia_files_search" in str(err2)
      and err3 is not None and "doesn't look like" in str(err3), f"{err} / {err2} / {err3}")
_, out, err = timed(lambda: CF._read("00017357", 0))
check("cia_files_read: a mirror scan with no usable text layer is said so (no live OCR)",
      err is None and "no usable text layer" in out and "MKULTRA SUBPROJECT 101" in out, (err or out)[:300])
CF.sh.get = _ia_down
_, out, err = timed(lambda: CF._search("gateway", 2))
check("cia_files_search says out loud when the Internet Archive is down (STARGATE still searched)",
      err is None and "didn't answer, so only the STARGATE" in out and GW[:10] in out, (err or out)[:300])
_, _, err = timed(lambda: CF._read("00017357", 0))
check("cia_files_read of a non-STARGATE id with the mirror down is a spoken error",
      err is not None and "didn't answer" in err, str(err))
_cf_hq = CF._range  # CIA reads byte ranges of data/*.bin
def _hf_down(path, *a):
    raise RuntimeError("I can't reach the CIA STARGATE dataset on Hugging Face right now. Try again in a minute.")
CF._range = _hf_down
_, _, err = timed(lambda: CF._search("gateway", 2))
_, _, err2 = timed(lambda: CF._read(GW, 0))
CF._range = _cf_hq
check("cia files: Hugging Face down with the mirror down / on read is loud (no silent switch to the mirror)",
      err is not None and "Hugging Face" in err and err2 is not None and "Hugging Face" in err2, f"{err} / {err2}")
CF.sh.get = _cf_get

# Typical lookup, search -> read: take the id from the first STARGATE hit and read that document's overview and part 1
CF.sh.get = _ia_ok
_, out, err = timed(lambda: CF._search('"gateway experience"', 3))
import re as _re
_m = _re.search(r"^1\. .*\((CIA-[A-Z0-9-]+)\)", out or "", _re.M)
_hit = _m.group(1) if _m else None
_, ov, e0 = timed(lambda: CF._read(_hit, 0)) if _hit else (0, None, "no hit")
_, p1, e1 = timed(lambda: CF._read(_hit, 1)) if _hit else (0, None, "no hit")
check("cia files typical lookup: search 'gateway experience' -> first hit id -> read overview -> read part 1 (says parts left)",
      err is None and _hit == GW and e0 is None and f"({GW})" in ov and "part=1)" in ov and e1 is None
      and "Part 1 of " in p1 and "parts left" in p1 and "part=2)" in p1, f"{_hit} / {err or e0 or e1 or p1}"[:300])

# Epstein files: Hugging Face dataset mohammedtj/epstein-files, read live with small parallel range reads (no scan)
import re as _re
import epstein_server as EP
check("epstein tools registered", hasattr(EP, "epstein_search") and hasattr(EP, "epstein_read"))
EP._warm()  # the bridge does this in the background at start-up (revision, layout table, CDN links)
# one typical lookup, search through to read: "maxwell island" -> id of the first hit -> overview -> part 1
t_s1, out, err = timed(lambda: EP._search("maxwell island", 3))
t_s2, _, _ = timed(lambda: EP._search("maxwell island", 3))
hits = [l for l in (out or "").split("\n") if _re.match(r"\d\. ", l)]
eid = (_re.search(r"^1\. .+? \(([^()\s]+)\) \[", hits[0]) if hits else None)
check("epstein_search: each hit has a short title, its id, source/date and a snippet; a count, the read hint and the "
      "'being named' note, under the reply cap",
      err is None and 'match "maxwell island"' in out and len(hits) == 3
      and all(_re.match(r"\d\. .{3,63} \([^()\s]+\) \[.+\] - .{5,}", h) for h in hits)
      and "epstein_read(doc_id=ID" in out and "does not imply wrongdoing" in out and len(out) <= 980,
      (err or out)[:300])
check("epstein_search: a two-word search answers in under 5 s from the bridge (best of two tries)",
      err is None and min(t_s1, t_s2) < 5.0, f"{t_s1:.1f}s / {t_s2:.1f}s")
t_o, ov, e0 = timed(lambda: EP._read(eid.group(1), 0)) if eid else (0, None, "no id in the first hit")
check("lookup: the id from the first search hit goes straight into epstein_read (overview: title, source, date, opening, part count)",
      e0 is None and f"({eid.group(1)})" in ov and "Opening: " in ov and "Full text: epstein_read(doc_id='" in ov
      and _re.search(r"\d+ parts?\.", ov) and len(ov) <= 980 and t_o < 5.0, (e0 or ov or "")[:300] + f" {t_o:.1f}s")
m = _re.search(r"(\d+) parts?\.", ov or "")
np_ = int(m.group(1)) if m else -1
t_p, p1, e1 = timed(lambda: EP._read(eid.group(1), 1)) if eid else (0, None, "no id")
check("lookup: part 1 pages through the text and says how many parts are left and what to call next",
      e1 is None and f"Part 1 of {np_}:" in (p1 or "")
      and (_re.search(rf"Next: {np_ - 1} parts? left: epstein_read\(doc_id='{_re.escape(eid.group(1))}', part=2\)", p1)
           if np_ > 1 else "Next: end of document" in p1)
      and len(p1 or "") <= 980 and t_p < 5.0, (e1 or p1 or "")[:300] + f" {t_p:.1f}s")
t_l, pl, el = timed(lambda: EP._read("gov.uscourts.nysd.447706.1.0", 25))
t_c, pc_, ec = timed(lambda: EP._read("efta00000001", 1))
check("epstein_read: the last part says end of document",
      el is None and "Part 25 of 25:" in pl and "Next: end of document" in pl and t_l < 5.0, (el or pl)[:300] + f" {t_l:.1f}s")
check("epstein_read: an id in any case works", ec is None and "EFTA00000001" in pc_ and t_c < 5.0, (ec or pc_)[:300] + f" {t_c:.1f}s")
t_j, out, err = timed(lambda: EP._search("jeffrey epstein", 3))
check("epstein_search: two very common words still answer (best-ranked, said to be very common), not refused",
      err is None and "very common" in out and _re.search(r"\n1\. .+ \([^()\s]+\) \[", out) and len(out) <= 980,
      (err or out)[:300] + f" {t_j:.1f}s")
t_a, out, err = timed(lambda: EP._search("prince andrew flight", 3))
check("epstein_search: three words are an exact count with ranked hits",
      err is None and 'match "prince andrew flight"' in out and len(out) <= 980, (err or out)[:300] + f" {t_a:.1f}s")
t_f, out, err = timed(lambda: EP._search('"flight logs"', 3))
check("epstein_search: a quoted phrase says 'at least N' (it checks the best-ranked) and finds the phrase",
      err is None and "at least " in out and "contain all its words" in out and "flight logs" in out.lower() and t_f < 8.0,
      (err or out)[:300] + f" {t_f:.1f}s")
_, out, err = timed(lambda: EP._search("the and maxwell", 3))
check("epstein_search: words in nearly every document are left out when other words remain, and said so",
      err is None and "(ignoring and, the)" in out, (err or out)[:300])
_, out, err = timed(lambda: EP._search("the and", 3))
check("epstein_search: only words in nearly every document are refused, with a spoken 'add a name, a place or a date'",
      err is not None and "Add a name, a place or a date" in err, (err or out)[:300])
_, out, err = timed(lambda: EP._search("zzzzqqqq", 3))
check("epstein_search: no match is a plain sentence, not an error",
      err is None and out.startswith('No document in the official Epstein releases matches "zzzzqqqq"'), (err or out)[:200])
_, _, err = timed(lambda: EP._read("gov.uscourts.nysd.447706.1.0", 99))
_, _, err2 = timed(lambda: EP._read("no-such-doc", 0))
_, _, err3 = timed(lambda: EP._search("   ", 3))
_, _, err4 = timed(lambda: EP._search("maxwell", 99))
_, _, err5 = timed(lambda: EP._read("", 0))
check("epstein: a bad part, unknown document, empty query, bad limit and empty id are loud, clear errors",
      err is not None and "out of range" in err and "1 to 25" in err and err2 is not None and "epstein_search" in err2
      and err3 is not None and "what to search for" in err3 and err4 is not None and "between 1 and 5" in err4
      and err5 is not None and "which document" in err5, f"{err} / {err2} / {err3} / {err4} / {err5}")
_ep_repo, _ep_rev = EP.REPO, EP._rev
EP.REPO, EP._rev = "mohammedtj/no-such-epstein-dataset", None
_, _, err = timed(lambda: EP._search("maxwell island", 3))
_, _, err2 = timed(lambda: EP._read("EFTA00000001", 1))
EP.REPO, EP._rev = _ep_repo, _ep_rev
check("epstein: dataset unreachable is a spoken error on search and read (no fallback)",
      err is not None and "Hugging Face" in err and err2 is not None and "Hugging Face" in err2, f"{err} / {err2}")

# Book tools: fast byte-range copies on Hugging Face (mohammedtj/<book>, fast_book.py), same answers as the old DuckDB path
import fast_book as FB
import hilya_server as HI, sufi_classics_server as SC, japanese_server as JA, zine_server as ZI, gospel_server as GO
t_c, out, err = timed(lambda: HI._search_impl("Fudayl zuhd", 2))
check("hilya_search from cold (layout, postings, text) answers with entries and read hints in under 6.5 s",
      err is None and out.count("hilya_read(person='") == 2 and t_c < 6.5, (err or out)[:200] + f" {t_c:.1f}s")
t_w, out, err = timed(lambda: HI._search_impl("patience", 3))
_m = _re.search(r"hilya_read\(person='(\d+)', part=(\d+)\)", out or "")
check("hilya_search warm: a topic word mapped to Arabic answers in under 4.5 s", err is None and _m and t_w < 4.5, (err or out)[:200] + f" {t_w:.1f}s")
t_r, rd, err = timed(lambda: HI._read_impl(_m.group(1), int(_m.group(2)))) if _m else (0, None, "no hit")
check("hilya lookup: the first hit's entry and part read straight away (text, part count, next call) in under 3 s",
      err is None and f"Part {_m.group(2)}/" in rd and "Next: " in rd and t_r < 3.0, (err or rd or "")[:200] + f" {t_r:.1f}s")
SC._fb.ensure()
t_s, out, err = timed(lambda: SC._search_impl("ibnarabi", "الروح", 2))
check("ibnarabi_search (Futuhat, 26 MB of Arabic) answers in under 4.5 s", err is None and "ibnarabi_read(chapter=" in out and t_s < 4.5,
      (err or out)[:200] + f" {t_s:.1f}s")
JA._fb.ensure()
t_j, out, err = timed(lambda: JA._phrase_search("the", 2, "beginner"))
check("japanese_phrase: a word in 37,000 phrases answers in under 4.5 s", err is None and "In Japanese:" in out and t_j < 4.5,
      (err or out)[:200] + f" {t_j:.1f}s")
ZI._fb.ensure()
t_z, out, err = timed(lambda: ZI._search_impl("buffer overflow", None, 3))
check("zine_search: a two-word phrase answers with 3 checked hits in under 5 s",
      err is None and len((out or "").split("\n")) == 3 and "buffer overflow" in (out or "").lower() and t_z < 5.0, (err or out)[:200] + f" {t_z:.1f}s")
t_g, out, err = timed(lambda: GO.c.search_impl("good shepherd", None, 2))
check("gospel_search: phrase verses first, with the match count", err is None and out.startswith("3 verses match") and "good shepherd" in out.lower(),
      (err or out)[:200] + f" {t_g:.1f}s")
# Maliki fiqh books: the Risala (English + Arabic), Mukhtasar Khalil and al-Fawakih al-Dawani (mohammedtj/maliki-*, fast layout)
import risala_server as RI, khalil_server as KH, fawakih_server as FW
RI._fb.ensure(); KH.book.fb.ensure(); FW.book.fb.ensure()
for _q, _want in (("zakat on gold", "(25.6)"), ("combining prayers when travelling", "Joining prayers (12.6)"), ("divorce waiting period", "(33.1)"),
                  ("inheritance shares of daughters", "Daughters (39.7)"), ("wudu", "(2.1)")):
    t_q, out, err = timed(lambda: RI._search_impl(_q, 3))
    check(f"risala_search {_q!r} names the chapter and section ({_want}) with a read hint in under 4.5 s",
          err is None and _want in out and "risala_read(doc_id='" in out and t_q < 4.5, (err or out)[:300] + f" {t_q:.1f}s")
t_q, out, err = timed(lambda: RI._search_impl("الطلاق والعدة", 2))
check("risala_search in Arabic finds the Arabic chapter of 'idda and divorce in under 4.5 s", err is None and "chapter 33" in out and "lang='ar'" in out and t_q < 4.5,
      (err or out)[:300] + f" {t_q:.1f}s")
t_q, out, err = timed(lambda: RI._read_impl("26.2", 1, "en"))
check("risala_read 26.2 gives the camels section in parts with a next call and the Arabic pointer in under 3 s",
      err is None and "Zakat on Livestock" in out and "Part 1/" in out and "Next: risala_read(" in out and "lang='ar'" in out and t_q < 3.0, (err or out)[:300] + f" {t_q:.1f}s")
t_q, out, err = timed(lambda: RI._read_impl("26", 1, "ar"))
check("risala_read lang='ar' reads the Arabic of the chapter in under 3 s", err is None and "وزكاة الإبل" in out and "Next: " in out and t_q < 3.0, (err or out)[:300] + f" {t_q:.1f}s")
_, _, err = timed(lambda: RI._read_impl("99.1", 1, "en"))
check("risala_read: an unknown chapter is a spoken range error", err is not None and "out of range" in err, str(err)[:200])
_, out, err = timed(lambda: RI._contents_impl(25, None))
check("risala_contents lists a chapter's sections with the book's own numbers", err is None and "25.6: On Money" in out, (err or out)[:300])
t_q, out, err = timed(lambda: KH.book.search("zakat on gold", 3))
check("khalil_search maps English words to Arabic and answers in under 4.5 s", err is None and "khalil_read(doc_id='" in out and "الزكاة" in out and t_q < 4.5,
      (err or out)[:300] + f" {t_q:.1f}s")
t_q, out, err = timed(lambda: KH.book.read("45"))
check("khalil_read answers with the text, part count and next call in under 3 s", err is None and "Part 1/" in out and "Next: " in out and t_q < 3.0, (err or out)[:300] + f" {t_q:.1f}s")
t_q, out, err = timed(lambda: FW.book.search("inheritance shares of daughters", 3))
check("fawakih_search finds the inheritance chapter in under 4.5 s", err is None and "باب في الفرائض" in out and t_q < 4.5, (err or out)[:300] + f" {t_q:.1f}s")
t_q, out, err = timed(lambda: KH.book.search("inheritance", 1))
check("khalil_search 'inheritance' puts the book of fara'id first, not the fara'id of wudu", err is None and "باب في بيان الفرائض" in out and t_q < 4.5, (err or out)[:300] + f" {t_q:.1f}s")
t_q, out, err = timed(lambda: FW.book.search("judge", 1))
check("fawakih_search 'judge' puts the chapter on judgements and testimony first", err is None and "الأقضية والشهادات" in out and t_q < 4.5, (err or out)[:300] + f" {t_q:.1f}s")
_, _, err = timed(lambda: FW.book.search("zzzz qqqq", 3))
check("fawakih_search: words with no Arabic mapping are a spoken error", err is not None and "Arabic" in err, str(err)[:200])
import vault7_server as V7
t_q, out, err = timed(lambda: V7._search_impl(""))
check("vault7_search(empty) lists all 24 releases in under 3 s", err is None and "24 releases" in out and "Year Zero" in out and "Dark Matter" in out and t_q < 3.0, (err or out)[:300] + f" {t_q:.1f}s")
t_q, out, err = timed(lambda: V7._search_impl("weeping angel", limit=3))
check("vault7_search finds Weeping Angel docs in under 4.5 s", err is None and "Weeping Angel" in out and "vault7_read(doc_id='" in out and t_q < 4.5, (err or out)[:300] + f" {t_q:.1f}s")
t_q, out, err = timed(lambda: V7._search_impl("marble framework", limit=3))
check("vault7_search finds Marble Framework docs in under 4.5 s", err is None and "Marble" in out and "vault7_read(doc_id='" in out and t_q < 4.5, (err or out)[:300] + f" {t_q:.1f}s")
t_q, out, err = timed(lambda: V7._read_impl("yz-page_12353643", part=0))
check("vault7_read(part=0) returns overview and Next hint in under 3 s", err is None and "Weeping Angel" in out and "Next: vault7_read(" in out and t_q < 3.0, (err or out)[:300] + f" {t_q:.1f}s")
t_q, out, err = timed(lambda: V7._read_impl("yz-page_12353643", part=1))
check("vault7_read(part=1) returns passage text in under 3 s", err is None and "Part 1/" in out and "MI5" in out and t_q < 3.0, (err or out)[:300] + f" {t_q:.1f}s")
_, _, err = timed(lambda: V7._read_impl("no-such-v7-doc", part=0))
check("vault7_read: unknown doc_id is a spoken error", err is not None and "not found" in err, str(err)[:200])
import tabari_server as TB
t_q, out, err = timed(lambda: TB._contents_impl())
check("tabari_contents lists all 39 volumes in under 3 s", err is None and "39 volumes" in out and "39. Biographies" in out and t_q < 3.0, (err or out)[:300] + f" {t_q:.1f}s")
t_q, out, err = timed(lambda: TB._search_impl("Karbala Husayn Yazid", limit=2))
check("tabari_search finds Vol. 19 Karbala passages in under 4.5 s", err is None and "Vol. 19" in out and "tabari_read(doc_id='" in out and t_q < 4.5, (err or out)[:300] + f" {t_q:.1f}s")
t_q, out, err = timed(lambda: TB._read_impl("19.3", part=1, mark=False))
check("tabari_read returns passage text, part count and next call in under 3 s", err is None and "Part 1/" in out and "Next: " in out and "al-Husayn" in out and t_q < 3.0, (err or out)[:300] + f" {t_q:.1f}s")
_, _, err = timed(lambda: TB._read_impl("99.1", part=1, mark=False))
check("tabari_read: out-of-range volume is a spoken error", err is not None and "1 to 39" in err, str(err)[:200])
# Islamic calendar: Umm al-Qura (hijridate) + special days named in al-Ghunya (mohammedtj/islamic-calendar-ghunya)
import calendar_server as CA
from datetime import datetime as _dt
_ld = CA.LONDON
def _ca(y, mo, d, h, mi, mh, ah):
    return CA._status(_dt(y, mo, d, h, mi, tzinfo=_ld), _dt(y, mo, d, *mh, tzinfo=_ld), ah)
t_c, out, err = timed(lambda: _ca(2026, 12, 9, 14, 0, (15, 52), "29-06-1448"))
check("islamic_date before Maghrib on 9 Dec 2026: 29 Jumada al-Akhira 1448, tonight is the first night of Rajab, with a read call, method and next specials",
      err is None and "29 Jumada al-Akhira 1448" in out and "night of 1 Rajab 1448" in out and "First night of Rajab" in out and "jilani_read(chapter=154, part=1)" in out
      and "Umm al-Qura" in out and "moon sighting" in out and "Coming up:" in out and "gives the same date" in out, (err or out)[:300] + f" {t_c:.1f}s")
out = _ca(2027, 1, 22, 18, 0, (16, 40), "14-08-1448")
check("islamic_date after Maghrib on 22 Jan 2027: the Islamic day has turned to the night of 15 Sha'ban (Laylat al-Bara'a)",
      "has already turned" in out and "night of 15 Sha'ban 1448" in out and "Laylat al-Bara'a" in out and "NOTE" not in out, out[:300])
out = _ca(2026, 12, 9, 14, 0, (15, 52), "30-06-1448")
check("islamic_date says out loud when Aladhan's Hijri date differs from the calculation", "NOTE: Aladhan gives 30-06-1448" in out, out[:300])
_, _, err = timed(lambda: _ca(2026, 12, 9, 14, 0, (15, 52), "garbage"))
check("islamic_date: an unreadable Aladhan Hijri date is a spoken error (no fallback)", err is not None and "unreadable Hijri date" in err, str(err)[:200])
ic = getattr(CA.islamic_convert, "fn", CA.islamic_convert)
for _q, _want in (("1 Ramadan 1447", "Wednesday 18 February 2026"), ("10 Muharram 1448", "Thursday 25 June 2026"), ("2026-12-09", "29 Jumada al-Akhira 1448"),
                  ("1448-06-29", "Wednesday 9 December 2026"), ("9 Dhul Hijja 1448 AH", "Saturday 15 May 2027")):
    t_q, out, err = timed(lambda: ic(_q))
    check(f"islamic_convert {_q!r} gives {_want}", err is None and _want in out and "Umm al-Qura" in out and t_q < 3.0, (err or out)[:250] + f" {t_q:.1f}s")
_, out, _ = timed(lambda: ic("10 Muharram 1448"))
check("islamic_convert says Ashura is named by al-Ghunya with a read call", "Ashura" in out and "jilani_read(chapter=216, part=1)" in out, (out or "")[:300])
for _q, _w in (("banana", "couldn't read"), ("30 Jumada al-Akhira 1448", "not a valid date"), ("1 Ramadan 1600", "only cover")):
    _, _, err = timed(lambda: ic(_q))
    check(f"islamic_convert {_q!r} is a spoken error", err is not None and _w in err, str(err)[:200])
sd = getattr(CA.islamic_special_days, "fn", CA.islamic_special_days)
t_q, out, err = timed(lambda: sd(month="Rajab"))
check("islamic_special_days Rajab lists Laylat al-Raghaib, 15 and 27 Rajab with Gregorian dates and read calls in under 3 s",
      err is None and "Laylat al-Raghaib" in out and "27 Rajab" in out and "mid-rajab" in out.lower() and "jilani_read(chapter=157, part=1)" in out and t_q < 3.0, (err or out)[:300] + f" {t_q:.1f}s")
t_q, out, err = timed(lambda: sd(month="Sha'ban"))
check("islamic_special_days Sha'ban lists the night of 15 Sha'ban", err is None and "Laylat al-Bara'a" in out and "jilani_read(chapter=164, part=2)" in out and t_q < 3.0, (err or out)[:300] + f" {t_q:.1f}s")
t_q, out, err = timed(lambda: sd(upcoming=3))
check("islamic_special_days upcoming 3 gives three dated entries", err is None and len([l for l in out.split("\n") if l.startswith("- ")]) == 3 and t_q < 3.0, (err or out)[:300] + f" {t_q:.1f}s")
_, _, err = timed(lambda: sd(month="Rajab", upcoming=2))
check("islamic_special_days: month and upcoming together is a spoken error", err is not None and "not both" in err, str(err)[:200])
for _c, _p, _w in ((154, 1, "أول ليلة من رجب"), (164, 2, "ينزل الله تعالى في ليلة النصف"), (198, 1, "من صام يوم عرفة"), (216, 1, "من صام يوما من المحرم")):
    _, out, err = timed(lambda: SC._read_impl("jilani", _c, _p))
    check(f"al-Ghunya citation chapter {_c} part {_p} reads and contains the cited words", err is None and _w in out, (err or out)[:200])
# (the live islamic_date call, with Aladhan's real Maghrib, is covered by tools/smoke.txt because the network is stubbed here)
_nb = FB.FastBook("mohammedtj/no-such-book-dataset", "test book", {"t": "SELECT * FROM {src}"})
FB.BOOKS.remove(_nb)
_, _, err = timed(lambda: _nb.q("SELECT count(*) FROM t"))
check("fast_book: a dataset that is not there is a spoken Hugging Face error (no fallback)", err is not None and "Hugging Face" in err, str(err)[:200])

print(f"test_bridge: {len(FAILS)} failed" if FAILS else "test_bridge: all passed")
os._exit(1 if FAILS else 0)  # don't wait for the stalled test servers' worker threads
