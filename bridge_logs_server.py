"""bridge_logs: Stack-chan reads its own recent bridge log to say what went wrong (failed or slow tools, deadlines,
DuckDuckGo cooldowns, restarts, Xiaozhi reconnects). mcp_pipe.py writes the log (its own lines and every child's
stderr) to a size-capped rotating file in /tmp (tmpfs: BRIDGE_LOG, at most 2 x 512 KB, gone on restart). Everything
spoken is redacted first: the Xiaozhi endpoint, URL queries, tokens, keys and secret-named environment values."""
from __future__ import annotations

import os
import re
from datetime import datetime, timedelta

from app import mcp
from mcp_tool_log import BRIDGE_LOG

MAX_LINES = 10
_LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ - (\S+) - ([A-Z]+) - (.*)$")
_SECRET_ENV = re.compile(r"ENDPOINT|TOKEN|KEY|SECRET|PASS|AUTH|COOKIE|CREDENTIAL", re.I)
_REDACT = [
    (re.compile(r"\bwss?://\S+", re.I), "[Xiaozhi endpoint]"),
    (re.compile(r"(https?://[^\s?#'\"]+)[?#][^\s'\"]*", re.I), r"\1?[hidden]"),
    (re.compile(r"(?i)\b(access_token|token|api_key|apikey|key|secret|password|passwd|auth|signature|sig)(\s*[=:]\s*)[^\s&,;'\"]+"), r"\1\2[hidden]"),
    (re.compile(r"(?i)\bbearer\s+\S+"), "Bearer [hidden]"),
    (re.compile(r"\beyJ[\w-]+\.[\w-]+\.[\w-]+"), "[hidden]"),
    (re.compile(r"\b(?:hf|ghp|gho|ghs|github_pat|sk|xox[a-z])[-_][\w-]{8,}"), "[hidden]"),
    (re.compile(r"[A-Za-z0-9+/_-]{32,}={0,2}"), "[hidden]"),
]


def redact(text: str) -> str:
    for k, v in os.environ.items():
        if len(v) >= 6 and _SECRET_ENV.search(k):
            text = text.replace(v, "[hidden]")
    for rx, sub in _REDACT:
        text = rx.sub(sub, text)
    return text


def _kv(msg: str, key: str) -> str | None:
    m = re.search(rf"\b{key}=(\S+)", msg)
    return m.group(1) if m else None


def _event(name: str, level: str, msg: str):
    """(tool or None, problem?, sentence) for one log line, or None to skip it."""
    if name == "MCP_PIPE":
        tool = _kv(msg, "tool")
        if "tools/call done" in msg:
            secs = int(_kv(msg, "duration_ms") or 0) / 1000
            if "isError=True" in msg:
                why = msg.split(" why=", 1)[1] if " why=" in msg else "no reason given"
                why = re.sub(r"^Error executing tool \S+: ", "", why)
                return tool, True, f"{tool} failed after {secs:.1f} s: {why}"
            return tool, False, f"{tool} worked in {secs:.1f} s"
        if "tools/call DEADLINE" in msg:
            return tool, True, f"{tool} took over {_kv(msg, 'limit_s') or 8} seconds and was stopped, so the tool server restarted"
        if "tools/call CUT" in msg:
            return tool, True, f"{tool} was cut off by a tool server restart"
        if "child not ready" in msg:
            return None, True, "a request was refused while the tool server was still restarting"
        if "Successfully connected" in msg:
            return None, False, "connected to Xiaozhi"
        if "Connection closed" in msg:
            return None, True, "lost the Xiaozhi connection: " + msg.split("): ", 1)[-1]
        if "tools/call start" in msg or "<< " in msg or ">> tools/list" in msg or "Started server process" in msg:
            return None
    if name == "WEB_SEARCH":
        if "cooldown start" in msg:
            why = re.search(r"\((.*?)\);", msg)
            return "web_search", True, f"DuckDuckGo blocked searches for 15 minutes ({why.group(1) if why else 'rate limit'})"
        if "cooldown end" in msg:
            return "web_search", False, "DuckDuckGo searches allowed again"
        if level in ("WARNING", "ERROR"):
            return "web_search", True, msg
    if level not in ("WARNING", "ERROR"):
        return None
    tool = _kv(msg, "tool")
    if tool and " error=" in msg:  # mcp_tool_log line
        return tool, True, f"{tool} error: {msg.split(' error=', 1)[1]}"
    return tool, True, f"{name.lower()}: {msg}"


def _lines():
    for path in (BRIDGE_LOG + ".1", BRIDGE_LOG):
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                yield from f
        except FileNotFoundError:
            continue


@mcp.tool()
def bridge_logs(minutes: int = 15, tool: str | None = None, errors_only: bool = True) -> str:
    """Stack-chan's own recent tool log, newest first: use when asked what went wrong or why a tool failed. tool = part of a tool name, e.g. search."""
    if not 1 <= minutes <= 24 * 60:
        raise ValueError("minutes must be 1 to 1440")
    if not os.path.exists(BRIDGE_LOG):
        raise RuntimeError(f"no bridge log at {BRIDGE_LOG}; mcp_pipe.py writes it, so the bridge is not running it")
    want = (tool or "").strip().lower().replace(" ", "_") or None
    since = datetime.now() - timedelta(minutes=minutes)
    events, calls = [], 0
    for line in _lines():
        m = _LINE.match(line.rstrip("\n"))
        if not m:
            continue
        when = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
        if when < since:
            continue
        ev = _event(m.group(2), m.group(3), m.group(4))
        if ev is None or ev[0] == "bridge_logs":
            continue
        etool, problem, text = ev
        if "tools/call done" in m.group(4) or "DEADLINE" in m.group(4):
            calls += 1 if (not want or (etool and want in etool.lower())) else 0
        if want and not (etool and want in etool.lower()):
            continue
        if errors_only and not problem:
            continue
        text = redact(re.sub(r"\s+", " ", text).strip())[:180]
        if events and events[-1][1] == text:
            events[-1][2] += 1
            events[-1][0] = when
            continue
        events.append([when, text, 1])
    problems = len(events)
    scope = f" for {want}" if want else ""
    head = f"In the last {minutes} minutes{scope}: {calls} tool call{'s' if calls != 1 else ''}"
    if not events:
        return head + (", and nothing went wrong." if errors_only else ", and nothing logged.")
    head += f", {problems} {'problem' if errors_only else 'event'}{'s' if problems != 1 else ''}, newest first:"
    out = [f"{w:%H:%M} {t.rstrip('.')}" + (f" ({n} times)" if n > 1 else "") + "." for w, t, n in reversed(events[-MAX_LINES:])]
    if problems > MAX_LINES:
        out.append(f"And {problems - MAX_LINES} older.")
    return head + "\n" + "\n".join(out)
