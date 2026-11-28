"""Talk to the WARP container through a shared control volume (trigger files + status.json).

The bridge never gets the docker socket and never sees WARP account keys (those stay in the
stackchan-warp volume, mounted only on the warp container). A rotate request is a small JSON
file in WARP_CTL_DIR; the warp entrypoint registers a fresh account and restarts wireproxy.
"""
from __future__ import annotations

import json
import os
import time
import uuid

DIR_DEFAULT = "/data/warp-ctl"
POLL_S = 2.0
SWITCH_PHRASE = "YouTube blocked this WARP address, so I'm switching to a fresh one. Try again in a moment."


def _dir() -> str:
    return os.environ.get("WARP_CTL_DIR", DIR_DEFAULT)


def status() -> dict:
    path = os.path.join(_dir(), "status.json")
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def _atomic_write(path: str, text: str) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def request(why: str, force: bool = False) -> str:
    """Ask the WARP container to register a fresh account.

    Returns one of: started, in-flight, too-soon, daily-cap, failed, unavailable.
    Does not wait for the new tunnel (that takes ~20 s); poll with wait_ready if the budget allows.
    """
    ctl = _dir()
    try:
        os.makedirs(ctl, exist_ok=True)
    except OSError:
        return "unavailable"
    st = status()
    if st.get("state") == "rotating" and not force:
        return "in-flight"
    req_id = uuid.uuid4().hex[:12]
    body = json.dumps({"id": req_id, "why": str(why or "blocked")[:40], "t": time.time()})
    name = "force" if force else "request"
    try:
        _atomic_write(os.path.join(ctl, name), body)
    except OSError:
        return "unavailable"
    deadline = time.monotonic() + POLL_S
    while time.monotonic() < deadline:
        st = status()
        if st.get("request") == req_id:
            state = str(st.get("state") or "")
            if state == "rotating":
                return "started"
            if state == "ready":
                return "started"
            if state == "denied":
                reason = str(st.get("reason") or "denied")
                return reason if reason in ("too-soon", "daily-cap", "in-flight") else "unavailable"
            if state == "failed":
                return "failed"
        elif st.get("state") == "rotating":
            return "in-flight"
        time.sleep(0.15)
    return "unavailable"


def wait_ready(deadline: float, since: float) -> bool:
    """True if a successful rotation finished after `since` (unix time) before `deadline` (monotonic)."""
    while time.monotonic() < deadline:
        st = status()
        if st.get("state") == "failed" and float(st.get("updated") or 0) >= since:
            return False
        if st.get("state") == "ready" and float(st.get("last_rotate") or 0) >= since:
            return True
        time.sleep(0.2)
    return False


def force_and_wait(timeout: float = 90.0) -> bool:
    """Manual `make warp-rotate`: bypass the interval/cap, wait for the new tunnel, print a short result."""
    t0 = time.time()
    s = request("manual", force=True)
    print("WARP rotate", s)
    if s not in ("started", "in-flight"):
        return False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = status()
        if st.get("state") == "failed" and float(st.get("updated") or 0) >= t0:
            print("WARP rotate failed:", st.get("reason") or "failed")
            return False
        if st.get("state") == "ready" and float(st.get("last_rotate") or 0) >= t0:
            print("WARP rotate ready count_today=", st.get("count_today"))
            return True
        time.sleep(2)
    print("WARP rotate timed out waiting for a new tunnel")
    return False

