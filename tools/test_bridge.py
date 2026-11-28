"""Bridge self-tests, run inside the container by `make test` (docker exec -i stackchan-bridge python - < tools/test_bridge.py):
1. web_search / web_read keep to their time budget against a stalled server, a slow-drip body and a dropped
   connection (own DDG state file, so the live cooldown is untouched);
2. mcp_pipe: a tools/call that arrives while the child respawns after a deadline waits for it and is answered,
   on the same WebSocket (fake Xiaozhi + stub child); a send on a closed socket does not raise;
3. bridge_logs redacts the endpoint, URL queries, tokens and secret env values;
4. youtube_video (link shapes, overview/parts, disk cache, time budget, spoken errors) and the Telegram reader's YouTube ids.
Never prints secrets: a leak is reported by number only."""
import os, sys, json, time, socket, threading, asyncio, tempfile
T = tempfile.mkdtemp(prefix="sc-test-", dir="/tmp")
os.environ.update(DDG_STATE_FILE=f"{T}/ddg.json", BRIDGE_LOG_FILE=f"{T}/bridge.log", MCP_TOOL_DEADLINE_S="4",
                  MCP_CONFIG=f"{T}/mcp_config.json", BOOKMARKS_FILE="/data/bookmarks/smoke-test.json", STACKCHAN_WARM="none")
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
import telegram_channel as TG
page = ('<div class="tgme_widget_message_wrap"><div data-post="Chan/1"><div class="tgme_widget_message_text js-message_text">'
        'A talk<br/>https://youtu.be/svUxhJzV3Ow?si=q and also <a href="https://www.youtube.com/live/BB1OS9zrDDo?si=z">https://www.youtube.com/live/BB1OS9zrDDo?si=z</a>'
        '</div><time datetime="2026-11-20T10:00:00+00:00"></time></div></div>'
        '<div class="tgme_widget_message_wrap"><div data-post="Chan/2"><time datetime="2026-11-21T10:00:00+00:00"></time></div></div>')
TG.fetch = lambda ch: page
got = TG.posts("Chan")
check("telegram reader pulls YouTube ids out and keeps links unspoken",
      len(got) == 1 and sorted(got[0]["videos"]) == ["BB1OS9zrDDo", "svUxhJzV3Ow"] and "youtu" not in got[0]["body"] and "(YouTube video)" in got[0]["body"], str(got[0]["videos"]) if got else "no posts")
import ahmed_saad_server as AS, habib_omar_server as HB
check("teacher tools registered", all(hasattr(m, n) for m, n in ((AS, "ahmed_saad_updates"), (HB, "habib_omar_latest"), (HB, "habib_omar_read"))))

print(f"test_bridge: {len(FAILS)} failed" if FAILS else "test_bridge: all passed")
os._exit(1 if FAILS else 0)  # don't wait for the stalled test servers' worker threads
