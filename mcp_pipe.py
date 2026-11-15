"""
MCP stdio <-> WebSocket pipe: one WebSocket to the Xiaozhi endpoint per server in mcp_config.json (stdio only).

    MCP_ENDPOINT=<wss endpoint> python mcp_pipe.py

Config: $MCP_CONFIG or ./mcp_config.json; a missing or invalid config is an error.
"""

import asyncio
import websockets
import subprocess
import logging
import os
import signal
import sys
import json
import re
import time
import itertools
import threading
from logging.handlers import RotatingFileHandler

import bookmarks
from mcp_tool_log import BRIDGE_LOG


# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger('MCP_PIPE')
# Child stderr lines (already formatted log lines) go to the bridge log file verbatim via this logger.
child_log = logging.getLogger('CHILD')
child_log.propagate = False
child_log.addHandler(logging.NullHandler())
LOG_FMT = '%(asctime)s - %(name)s - %(levelname)s - %(message)s'


class _FileFmt(logging.Formatter):
    def format(self, record):
        return record.getMessage() if record.name == 'CHILD' else super().format(record)


def log_to_file(path: str = BRIDGE_LOG) -> None:
    """Also log the pipe and its children to a size-capped file in /tmp (tmpfs), read by the bridge_logs tool."""
    h = RotatingFileHandler(path, maxBytes=512 * 1024, backupCount=1, encoding='utf-8')
    h.setFormatter(_FileFmt(LOG_FMT))
    logging.getLogger().addHandler(h)
    child_log.addHandler(h)
    child_log.setLevel(logging.INFO)

# Reconnection settings
INITIAL_BACKOFF = 1  # Initial wait time in seconds
MAX_BACKOFF = 60  # Maximum wait time in seconds

# WebSocket keepalive / limits
WS_OPTS = dict(ping_interval=15, ping_timeout=10, open_timeout=15, close_timeout=5, max_size=1024 * 1024)

# Hard per-tool deadline (seconds). Exceeding returns JSON-RPC error and kills the hung child.
TOOL_DEADLINE_S = float(os.environ.get("MCP_TOOL_DEADLINE_S", "8"))

# Live child processes by server name (for bookmark_continue routing) and internal tools/call ids awaiting a reply.
_CHILDREN: dict = {}
_INTERNAL: dict = {}
_BM_SEQ = itertools.count(1)

async def connect_with_retry(uri, target):
    """Connect to WebSocket server with retry mechanism for a given server target."""
    reconnect_attempt = 0
    backoff = INITIAL_BACKOFF
    while True:
        state = {"connected": False}  # Infinite reconnection
        try:
            if reconnect_attempt > 0:
                logger.info(f"[{target}] Waiting {backoff}s before reconnection attempt {reconnect_attempt}...")
                await asyncio.sleep(backoff)

            # Attempt to connect
            await connect_to_server(uri, target, state)

        except Exception as e:
            if state["connected"]:
                # Last session was established, so start backoff fresh
                reconnect_attempt = 0
                backoff = INITIAL_BACKOFF
            reconnect_attempt += 1
            logger.warning(f"[{target}] Connection closed (attempt {reconnect_attempt}): {e}")
            # Calculate wait time for next reconnection (exponential backoff)
            backoff = min(backoff * 2, MAX_BACKOFF)

async def connect_to_server(uri, target, state):
    """Connect to WebSocket server and pipe stdio for the given server target."""
    try:
        logger.info(f"[{target}] Connecting to WebSocket server...")
        async with websockets.connect(uri, **WS_OPTS) as websocket:
            state["connected"] = True
            logger.info(f"[{target}] Successfully connected to WebSocket server")
            pending_calls = {}  # JSON-RPC id -> (tool name, start time)

            cmd, env = build_server_command(target)
            # Ensure child stdio is line-buffered even when not a TTY
            env = dict(env)
            env.setdefault("PYTHONUNBUFFERED", "1")

            process_holder = {"proc": None}
            _CHILDREN[target] = process_holder
            # Cache Xiaozhi initialize so in-place respawn after deadline can re-handshake
            session_state = {"init_message": None, "initialized": False, "ready": asyncio.Event(), "closed": False}
            restart_lock = asyncio.Lock()

            def spawn_child(replay_session: bool = False):
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    encoding="utf-8",
                    text=True,
                    bufsize=1,
                    env=env,
                )
                if session_state["closed"]:  # a respawn thread outlived its connection: don't leak the child
                    proc.kill()
                    raise RuntimeError(f"[{target}] connection closed during respawn")
                logger.info(f"[{target}] Started server process: {' '.join(cmd)}")
                # Replay BEFORE publishing to process_holder so the async stdout
                # reader cannot race with initialize drain.
                if replay_session and session_state.get("init_message"):
                    try:
                        proc.stdin.write(session_state["init_message"] + "\n")
                        proc.stdin.flush()
                        deadline = time.monotonic() + 5
                        while time.monotonic() < deadline:
                            line = proc.stdout.readline()
                            if not line:
                                break
                            try:
                                msg = json.loads(line)
                            except Exception:
                                continue
                            if isinstance(msg, dict) and msg.get("id") is not None:
                                break
                        if session_state.get("initialized"):
                            proc.stdin.write(
                                json.dumps(
                                    {"jsonrpc": "2.0", "method": "notifications/initialized"}
                                )
                                + "\n"
                            )
                            proc.stdin.flush()
                        logger.info(f"[{target}] Replayed MCP initialize to respawned child")
                    except Exception as e:
                        logger.error(f"[{target}] Failed to replay initialize: {e}")
                process_holder["proc"] = proc
                return proc

            spawn_child(replay_session=False)
            session_state["ready"].set()

            # The four pipes live and die together: when one ends or fails, cancel the rest (a bare gather left
            # the old deadline watcher respawning children after the socket had closed).
            tasks = [asyncio.create_task(c) for c in (
                pipe_websocket_to_process(websocket, process_holder, target, pending_calls, session_state),
                pipe_process_to_websocket(websocket, process_holder, target, pending_calls, session_state),
                pipe_process_stderr_to_terminal(process_holder, target, session_state),
                watch_tool_deadlines(websocket, process_holder, target, pending_calls, spawn_child, restart_lock, session_state),
            )]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                session_state["closed"] = True
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            for t in done:
                if not t.cancelled() and t.exception() is not None:
                    raise t.exception()
            raise RuntimeError(f"[{target}] pipe ended: {', '.join(t.get_coro().__name__ for t in done)}")
    except websockets.exceptions.ConnectionClosed as e:
        logger.error(f"[{target}] WebSocket connection closed: {e}")
        raise
    except Exception as e:
        logger.error(f"[{target}] Connection error: {e}")
        raise
    finally:
        if "session_state" in locals():
            session_state["closed"] = True
        if _CHILDREN.get(target) is locals().get("process_holder"):
            _CHILDREN.pop(target, None)
        try:
            proc = process_holder.get("proc")
        except Exception:
            proc = None
        if proc is not None and proc.poll() is None:
            logger.info(f"[{target}] Terminating server process")
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            logger.info(f"[{target}] Server process terminated")


def _start_line_reader(stream, loop, out_queue, label):
    """Dedicated thread per stream — never use asyncio.to_thread(readline) across many servers
    (default executor starvation leaves tool responses unread until the hard deadline)."""
    def _run():
        try:
            while True:
                line = stream.readline()
                if not line:
                    break
                asyncio.run_coroutine_threadsafe(out_queue.put(line), loop)
        except Exception as e:
            logger.error(f"{label} line reader error: {e}")
        finally:
            try:
                asyncio.run_coroutine_threadsafe(out_queue.put(None), loop)
            except Exception:
                pass
    t = threading.Thread(target=_run, name=label, daemon=True)
    t.start()
    return t


async def send_or_log(websocket, payload: str, target: str, what: str) -> bool:
    """Send one frame; a closed socket is logged once and reported as False, never raised (no cascade)."""
    try:
        await websocket.send(payload)
        return True
    except websockets.exceptions.ConnectionClosed as e:
        logger.warning(f"[{target}] Xiaozhi connection already closed; dropped {what}: {e}")
        return False


def rpc_error(cid, message: str) -> str:
    return json.dumps({"jsonrpc": "2.0", "id": cid, "error": {"code": -32000, "message": message}}, ensure_ascii=False)


async def watch_tool_deadlines(websocket, process_holder, target, pending_calls, spawn_child, restart_lock, session_state):
    """Fail loudly if any tools/call exceeds TOOL_DEADLINE_S; restart child in place (keep WS). While the child
    restarts, session_state["ready"] is clear and new calls wait for it (pipe_websocket_to_process)."""
    try:
        while True:
            await asyncio.sleep(0.2)
            proc = process_holder.get("proc")
            if proc is None:
                continue
            now = time.monotonic()
            overdue = [
                (cid, tool, started)
                for cid, (tool, started) in list(pending_calls.items())
                if now - started >= TOOL_DEADLINE_S
            ]
            if not overdue:
                continue
            async with restart_lock:
                # re-check under lock
                now = time.monotonic()
                overdue = [
                    (cid, tool, started)
                    for cid, (tool, started) in list(pending_calls.items())
                    if now - started >= TOOL_DEADLINE_S
                ]
                if not overdue:
                    continue
                session_state["ready"].clear()
                sent_ok = True
                for cid, tool, started in overdue:
                    pending_calls.pop(cid, None)
                    elapsed_ms = (now - started) * 1000
                    logger.error(
                        f"[{target}] tools/call DEADLINE tool={tool} id={cid} "
                        f"elapsed_ms={elapsed_ms:.0f} limit_s={TOOL_DEADLINE_S:.0f}"
                    )
                    msg = f"tool {tool!r} exceeded {TOOL_DEADLINE_S:.0f}s hard deadline (elapsed_ms={elapsed_ms:.0f})"
                    sent_ok = await send_or_log(websocket, rpc_error(cid, msg), target, f"deadline error id={cid}") and sent_ok
                # Calls already written to the hung child die with it: answer them now instead of a second deadline.
                for cid, (tool, started) in list(pending_calls.items()):
                    pending_calls.pop(cid, None)
                    logger.error(f"[{target}] tools/call CUT tool={tool} id={cid} (child restarted)")
                    msg = f"tool {tool!r} was cut off because the tool server restarted; ask again"
                    sent_ok = await send_or_log(websocket, rpc_error(cid, msg), target, f"restart error id={cid}") and sent_ok
                if not sent_ok:
                    return  # socket gone: end this connection's pipes; the reconnect starts a fresh child
                # Kill hung child and respawn off the event loop (replay uses blocking readline).
                # Keep the WebSocket so Xiaozhi does not 4004/reconnect.
                def _kill_and_respawn():
                    old = process_holder.get("proc")
                    if old is not None and old.poll() is None:
                        try:
                            old.kill()
                        except Exception:
                            pass
                        try:
                            old.wait(timeout=2)
                        except Exception:
                            pass
                    spawn_child(replay_session=True)

                try:
                    await asyncio.to_thread(_kill_and_respawn)
                    logger.info(f"[{target}] Respawned server process after deadline (WS kept)")
                except Exception as e:
                    logger.error(f"[{target}] Failed to respawn after deadline: {e}")
                    raise
                session_state["ready"].set()
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error(f"[{target}] Error in tool deadline watcher: {e}")
        raise


async def pipe_websocket_to_process(websocket, process_holder, target, pending_calls, session_state):
    """Read data from WebSocket and write to process stdin"""
    try:
        while True:
            message = await websocket.recv()
            logger.debug(f"[{target}] << {str(message)[:120]}...")

            if isinstance(message, bytes):
                message = message.decode("utf-8")
            # Normalize: Xiaozhi may already include a trailing newline; never send blank lines
            message = message.strip()
            if not message:
                continue
            msg = json.loads(message)
            if isinstance(msg, dict) and msg.get("method") in ("initialize", "tools/list"):
                logger.info(f"[{target}] << {msg['method']} id={msg.get('id')}")
            if isinstance(msg, dict) and msg.get("method") == "initialize":
                session_state["init_message"] = message
                session_state["initialized"] = False
            elif isinstance(msg, dict) and msg.get("method") == "notifications/initialized":
                session_state["initialized"] = True
            if isinstance(msg, dict) and msg.get("method") == "tools/call" and target == MORE_HOST and msg["params"].get("name") == MORE_TOOL:
                await websocket.send(more_text_response(msg))
                continue
            if isinstance(msg, dict) and msg.get("method") == "tools/call" and target == MORE_HOST and msg["params"].get("name") in bookmarks.PIPE_TOOLS:
                asyncio.create_task(bookmark_call(websocket, msg))
                continue
            is_call = isinstance(msg, dict) and msg.get("method") == "tools/call"
            arrived = time.monotonic()
            if is_call:
                tool = msg["params"]["name"]
                logger.info(f"[{target}] tools/call start tool={tool} id={msg['id']}")
            # The child may be restarting after a deadline: wait for it (bounded by the deadline), never drop the WS.
            proc = await child_ready(process_holder, session_state, TOOL_DEADLINE_S - 1)
            if proc is None:
                waited = time.monotonic() - arrived
                logger.error(f"[{target}] child not ready after {waited:.1f}s; refused {msg.get('method') if isinstance(msg, dict) else '?'} id={msg.get('id') if isinstance(msg, dict) else None}")
                if isinstance(msg, dict) and msg.get("id") is not None:
                    await send_or_log(websocket, rpc_error(msg["id"], "Stack-chan's tools are restarting; try again in a few seconds"), target, "not-ready error")
                continue
            if is_call:
                pending_calls[msg["id"]] = (tool, arrived)
            proc.stdin.write(message + "\n")
            proc.stdin.flush()
    except Exception as e:
        logger.error(f"[{target}] Error in WebSocket to process pipe: {e}")
        raise
    finally:
        proc = process_holder.get("proc")
        if proc is not None and proc.stdin and not proc.stdin.closed:
            try:
                proc.stdin.close()
            except Exception:
                pass


async def respawned(process_holder, attached, session_state) -> bool:
    """After a child's EOF: True once a new child is published; False after 5 s with no restart in progress."""
    quiet = 0.0
    while process_holder.get("proc") is attached:
        await asyncio.sleep(0.1)
        quiet = 0.0 if not session_state["ready"].is_set() else quiet + 0.1
        if quiet >= 5:
            return False
    return True


async def child_ready(process_holder, session_state, limit: float):
    """The live child once no restart is in progress, or None after `limit` seconds."""
    end = time.monotonic() + limit
    while True:
        proc = process_holder.get("proc")
        if session_state["ready"].is_set() and proc is not None and proc.stdin is not None and proc.poll() is None:
            return proc
        if time.monotonic() >= end:
            return None
        await asyncio.sleep(0.05)


_PYD_MSG = {"int_parsing": "must be a number", "float_parsing": "must be a number", "int_from_float": "must be a whole number",
            "bool_parsing": "must be true or false", "string_type": "must be text", "missing_argument": "is required"}


def _speakable_validation(text: str) -> str | None:
    """Turn a pydantic 'validation error for call[...]' into a short spoken error, no links."""
    if "validation error for call[" not in text:
        return None
    lines = text.splitlines()[1:]
    out = []
    for i, ln in enumerate(lines):
        if ln and not ln.startswith(" ") and i + 1 < len(lines):
            m = re.search(r"\[type=([a-z_]+)", lines[i + 1])
            out.append(f"{ln.strip()} {_PYD_MSG.get(m.group(1) if m else '', 'has the wrong type')}")
    return "Error: " + ("; ".join(out) or "wrong arguments") + "."


def _slim_schema(node):
    """Shrink a tool input schema for Xiaozhi's token-capped tool list: drop titles and null defaults, and turn
    Optional (anyOf X|null) into plain X. Types, enums, required lists and real defaults are kept."""
    if isinstance(node, list):
        return [_slim_schema(n) for n in node]
    if not isinstance(node, dict):
        return node
    out = {}
    for k, v in node.items():
        if k == "title" and isinstance(v, str):
            continue
        if k == "default" and v is None:
            continue
        out[k] = _slim_schema(v) if k in ("properties", "items", "anyOf", "$defs", "additionalProperties") or isinstance(v, (dict, list)) and k not in ("enum", "required", "default", "examples") else v
    if "properties" in out and isinstance(out["properties"], dict):
        out["properties"] = {name: _slim_schema(p) for name, p in node["properties"].items()}
    alts = out.get("anyOf")
    if isinstance(alts, list):
        non_null = [a for a in alts if not (isinstance(a, dict) and a.get("type") == "null")]
        if len(non_null) == 1 and len(non_null) < len(alts):
            merged = {**{k: v for k, v in out.items() if k != "anyOf"}, **non_null[0]}
            return merged
    if out.get("additionalProperties") is False and "properties" in out:
        out.pop("additionalProperties")
    return out


def _slim_payload(payload: str) -> str:
    """Drop structuredContent (duplicate of text content) and tool outputSchema to keep Xiaozhi frames small."""
    try:
        msg = json.loads(payload)
    except ValueError:
        return payload
    if not isinstance(msg, dict) or not isinstance(msg.get("result"), dict):
        return payload
    res = msg["result"]
    changed = False
    if "structuredContent" in res:
        res.pop("structuredContent"); changed = True
    if "_meta" in res:
        res.pop("_meta"); changed = True
    if res.get("isError"):
        for c in res.get("content") or []:
            if isinstance(c, dict) and isinstance(c.get("text"), str):
                short = _speakable_validation(c["text"])
                if short:
                    c["text"] = short; changed = True
    for t in res.get("tools") or []:
        if isinstance(t, dict):
            t.pop("outputSchema", None)
            t.pop("annotations", None)
            t.pop("_meta", None)
            if isinstance(t.get("inputSchema"), dict):
                t["inputSchema"] = _slim_schema(t["inputSchema"])
            changed = True
    return json.dumps(msg, ensure_ascii=False) if changed else payload



# ---- Reply length cap: long tool replies make Stack-chan's TTS glitch. Every text reply over
# CAP_MAX chars is split at sentence/verse/line boundaries into ~CAP_TARGET-char parts; part 1 is
# returned with a note, later parts come from the more_text tool (served here, registered on MORE_HOST).
CAP_TARGET = int(os.environ.get("MCP_REPLY_TARGET", "750"))
CAP_MAX = int(os.environ.get("MCP_REPLY_MAX", "1000"))
MORE_TOOL = "more_text"
MORE_HOST = "stackchan"  # the one process serving Stack-chan's own tools (server.py)
_PAGES = {"tool": None, "parts": []}
_SENT = re.compile(r"(?<=[.!?\u061F\u06D4\u1362\u1361;:])\s+|(?<=[\u3002])")


def _units(text: str, size: int) -> list[str]:
    out = []
    for line in text.split("\n"):
        for sent in (_SENT.split(line) if len(line) > size else [line]):
            while len(sent) > size:
                cut = sent.rfind(" ", 0, size)
                cut = cut if cut > size // 2 else size
                out.append(sent[:cut]); sent = sent[cut:].lstrip()
            out.append(sent)
        out.append("\n")
    return out[:-1]


def split_reply(text: str) -> list[str]:
    room = CAP_MAX - 90
    parts, cur = [], ""
    for u in _units(text, CAP_TARGET):
        sep = "" if (u == "\n" or cur.endswith("\n") or not cur) else " "
        if cur and len(cur) + len(sep) + len(u) > (CAP_TARGET if len(cur) >= CAP_TARGET * 0.6 else room):
            parts.append(cur.strip()); cur = "" if u == "\n" else u
        else:
            cur += sep + u if u != "\n" else u
    if cur.strip():
        parts.append(cur.strip())
    return parts or [text[:room]]


def _part_text(i: int) -> str:
    parts, n = _PAGES["parts"], len(_PAGES["parts"])
    tail = f"\n[Part {i} of {n}. To continue, call {MORE_TOOL}(part={i + 1}).]" if i < n else f"\n[Part {i} of {n}, end.]"
    return parts[i - 1] + tail


def cap_reply(payload: str, tool: str) -> str:
    try:
        msg = json.loads(payload)
    except ValueError:
        return payload
    res = msg.get("result") if isinstance(msg, dict) else None
    if not isinstance(res, dict):
        return payload
    texts = [c for c in res.get("content") or [] if isinstance(c, dict) and c.get("type") == "text"]
    full = "\n".join(c.get("text", "") for c in texts)
    if len(full) <= CAP_MAX:
        return payload
    _PAGES["tool"], _PAGES["parts"] = tool, split_reply(full)
    res["content"] = [{"type": "text", "text": _part_text(1)}]
    logger.info(f"reply capped tool={tool} chars={len(full)} parts={len(_PAGES['parts'])}")
    return json.dumps(msg, ensure_ascii=False)


MORE_SPEC = {"name": MORE_TOOL, "description": "Read more of the last long reply ('Part N of M'): part = the next part number.",
             "inputSchema": {"type": "object", "properties": {"part": {"type": "integer"}}, "required": ["part"]}}


def more_text_response(msg: dict) -> str:
    part = (msg.get("params") or {}).get("arguments", {}).get("part")
    n = len(_PAGES["parts"])
    try:
        i = int(part)
    except (TypeError, ValueError):
        i = 0
    if not n:
        text, err = "Error: there is no long reply to continue. Call the original tool again.", True
    elif not 1 <= i <= n:
        text, err = f"Error: part {part} is out of range: the last reply from {_PAGES['tool']} has parts 1 to {n}.", True
    else:
        text, err = _part_text(i), False
    logger.info(f"[{MORE_HOST}] {MORE_TOOL} part={part} of={n} isError={err}")
    return json.dumps({"jsonrpc": "2.0", "id": msg.get("id"), "result": {"content": [{"type": "text", "text": text}], "isError": err}}, ensure_ascii=False)


def add_more_tool(payload: str) -> str:
    """Advertise the pipe-served tools (more_text and the bookmark_* tools) in MORE_HOST's tools/list."""
    try:
        msg = json.loads(payload)
    except ValueError:
        return payload
    tools = (msg.get("result") or {}).get("tools") if isinstance(msg, dict) else None
    if not isinstance(tools, list) or any(t.get("name") == MORE_TOOL for t in tools):
        return payload
    tools.append(MORE_SPEC)
    tools.extend(bookmarks.TOOL_SPECS)
    return json.dumps(msg, ensure_ascii=False)


# ---- Bookmarks: book servers record their place via bookmarks.record(); the bookmark_* tools are served here (on
# MORE_HOST). bookmark_continue sends the saved read call to the live child of that book's server and returns its reply.
async def _child_call(server: str, tool: str, args: dict) -> str:
    holder = _CHILDREN.get(server)
    proc = holder.get("proc") if holder else None
    if proc is None or proc.poll() is not None or proc.stdin is None:
        raise RuntimeError(f"the {server} server is not running right now")
    cid = f"bm-{next(_BM_SEQ)}"
    fut = asyncio.get_running_loop().create_future()
    _INTERNAL[cid] = fut
    limit = TOOL_DEADLINE_S - 1
    try:
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": cid, "method": "tools/call", "params": {"name": tool, "arguments": args}}, ensure_ascii=False) + "\n")
        proc.stdin.flush()
        resp = await asyncio.wait_for(fut, limit)
    except asyncio.TimeoutError:
        raise RuntimeError(f"{tool} took longer than {limit:.0f}s") from None
    finally:
        _INTERNAL.pop(cid, None)
    if "error" in resp:
        raise RuntimeError((resp["error"] or {}).get("message") or "tool error")
    res = resp.get("result") or {}
    text = "\n".join(c.get("text", "") for c in res.get("content") or [] if isinstance(c, dict) and c.get("type") == "text")
    if res.get("isError"):
        raise RuntimeError(text or f"{tool} failed")
    return text


async def bookmark_call(websocket, msg: dict) -> None:
    name = msg["params"]["name"]
    args = msg["params"].get("arguments") or {}
    t0 = time.monotonic()
    try:
        if name == "bookmark_continue":
            key, tool, targs, head = bookmarks.plan_continue(args.get("book"))
            logger.info(f"[{MORE_HOST}] bookmark_continue book={key} -> {tool} {json.dumps(targs, ensure_ascii=False)}")
            text = head + "\n" + await _child_call(MORE_HOST, tool, targs)
        else:
            text = bookmarks.handle(name, args)
        err = False
    except Exception as e:
        text, err = f"Error: {e}", True
    payload = json.dumps({"jsonrpc": "2.0", "id": msg.get("id"), "result": {"content": [{"type": "text", "text": text}], "isError": err}}, ensure_ascii=False)
    if not err:
        payload = cap_reply(payload, name)
    logger.info(f"[{MORE_HOST}] {name} args={json.dumps(args, ensure_ascii=False)} isError={err} ms={(time.monotonic() - t0) * 1000:.0f}")
    await send_or_log(websocket, payload, MORE_HOST, f"{name} reply")


async def pipe_process_to_websocket(websocket, process_holder, target, pending_calls, session_state):
    """Read process stdout via a dedicated thread; forward lines to WebSocket."""
    loop = asyncio.get_running_loop()
    try:
        while True:
            proc = process_holder.get("proc")
            if proc is None or proc.stdout is None:
                await asyncio.sleep(0.05)
                continue
            # Attach a fresh reader to the current child; if child is respawned, reattach
            q = asyncio.Queue()
            attached = proc
            _start_line_reader(proc.stdout, loop, q, f"[{target}]-stdout")
            while process_holder.get("proc") is attached:
                line = await q.get()
                if line is None:
                    # EOF on this child
                    if process_holder.get("proc") is attached:
                        logger.info(f"[{target}] Process has ended output")
                        # Wait for the respawn (deadline path) instead of killing the WS
                        if not await respawned(process_holder, attached, session_state):
                            break
                    break
                data = line
                # Send clean WS frame (no trailing newline) — Xiaozhi expects one JSON object per message
                payload = data.rstrip("\r\n")
                if not payload:
                    continue
                payload = _slim_payload(payload)
                if '"bm-' in payload[:200]:
                    try:
                        _m = json.loads(payload)
                    except ValueError:
                        _m = None
                    if isinstance(_m, dict) and _m.get("id") in _INTERNAL:
                        fut = _INTERNAL.pop(_m["id"])
                        if not fut.done():
                            fut.set_result(_m)
                        continue
                if target == MORE_HOST:
                    payload = add_more_tool(payload)
                if '"content"' in payload:
                    try:
                        _id = json.loads(payload).get("id")
                    except ValueError:
                        _id = None
                    if _id in pending_calls:
                        payload = cap_reply(payload, pending_calls[_id][0])
                logger.debug(f"[{target}] >> {payload[:120]}...")
                await websocket.send(payload)
                try:
                    resp = json.loads(payload)
                except Exception:
                    continue
                if isinstance(resp, dict) and isinstance((resp.get("result") or {}).get("tools"), list):
                    logger.info(f"[{target}] >> tools/list reply tools={len(resp['result']['tools'])} bytes={len(payload.encode('utf-8'))}")
                if isinstance(resp, dict) and resp.get("id") in pending_calls:
                    tool, started = pending_calls.pop(resp["id"])
                    is_error = "error" in resp or bool((resp.get("result") or {}).get("isError"))
                    why = ""
                    if is_error:
                        why = (resp.get("error") or {}).get("message") or " ".join(
                            c.get("text", "") for c in (resp.get("result") or {}).get("content") or [] if isinstance(c, dict))
                        why = " why=" + re.sub(r"\s+", " ", why).strip()[:160]
                    logger.info(
                        f"[{target}] tools/call done tool={tool} id={resp['id']} "
                        f"duration_ms={(time.monotonic() - started) * 1000:.0f} "
                        f"bytes={len(payload.encode('utf-8'))} isError={is_error}{why}"
                    )
            if process_holder.get("proc") is attached and (attached.poll() is not None):
                # Child died and was not respawned — end pipe (triggers WS reconnect)
                break
    except Exception as e:
        logger.error(f"[{target}] Error in process to WebSocket pipe: {e}")
        raise


async def pipe_process_stderr_to_terminal(process_holder, target, session_state):
    """Read process stderr via a dedicated thread; print to terminal."""
    loop = asyncio.get_running_loop()
    try:
        while True:
            proc = process_holder.get("proc")
            if proc is None or proc.stderr is None:
                await asyncio.sleep(0.05)
                continue
            q = asyncio.Queue()
            attached = proc
            _start_line_reader(proc.stderr, loop, q, f"[{target}]-stderr")
            while process_holder.get("proc") is attached:
                line = await q.get()
                if line is None:
                    if process_holder.get("proc") is attached:
                        logger.info(f"[{target}] Process has ended stderr output")
                        if not await respawned(process_holder, attached, session_state):
                            break
                    break
                sys.stderr.write(line)
                sys.stderr.flush()
                child_log.info(line.rstrip("\n"))
            if process_holder.get("proc") is attached and (attached.poll() is not None):
                break
    except Exception as e:
        logger.error(f"[{target}] Error in process stderr pipe: {e}")
        raise


def signal_handler(sig, frame):
    """Handle interrupt signals"""
    logger.info("Received interrupt signal, shutting down...")
    sys.exit(0)

def load_config() -> dict:
    """mcp_config.json ($MCP_CONFIG or ./mcp_config.json); raises if missing or invalid."""
    path = os.environ.get("MCP_CONFIG") or os.path.join(os.getcwd(), "mcp_config.json")
    with open(path, "r", encoding="utf-8") as f:
        servers = json.load(f)["mcpServers"]
    if not servers:
        raise RuntimeError(f"no mcpServers in {path}")
    return servers


def build_server_command(target: str):
    """[cmd, ...] and env for one configured stdio server."""
    entry = load_config()[target]
    if (entry.get("type") or "stdio") != "stdio" or not entry.get("command"):
        raise RuntimeError(f"server {target!r} must be a stdio server with a command")
    return [entry["command"], *(entry.get("args") or [])], {**os.environ, **{str(k): str(v) for k, v in (entry.get("env") or {}).items()}}


if __name__ == "__main__":
    # Register signal handler
    signal.signal(signal.SIGINT, signal_handler)
    
    # Get token from environment variable or command line arguments
    log_to_file()
    endpoint_url = os.environ.get('MCP_ENDPOINT')
    if not endpoint_url:
        logger.error("Please set the `MCP_ENDPOINT` environment variable")
        sys.exit(1)
    
    # Bookmarks volume must be writable before any book server starts (fail loudly, no fallback)
    try:
        logger.info(f"Bookmarks file OK: {bookmarks.check_writable()}")
    except Exception as e:
        logger.error(f"Bookmarks unavailable: {e}")
        sys.exit(1)

    async def _main():
        servers = list(load_config())
        logger.info(f"Starting servers: {', '.join(servers)}")
        # Run all forever; each connection retries on its own
        await asyncio.gather(*(asyncio.create_task(connect_with_retry(endpoint_url, t)) for t in servers))

    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        logger.info("Program interrupted by user")
    except Exception as e:
        logger.error(f"Program execution error: {e}")