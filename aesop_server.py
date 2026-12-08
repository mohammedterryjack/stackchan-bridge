"""Aesop's Fables MCP: live reads of hf://datasets/mohammedtj/aesop-fables (Townsend translation, 313 fables; fast byte-range
copy of MTerryJack/aesop-fables, read through fast_book.py)."""
from __future__ import annotations

import re

from app import mcp
from fast_book import FastBook, deadline, top_bm25

import bookmarks

MAX_LIMIT = 5
SNIPPET_CHARS = 160

_fb = FastBook("mohammedtj/aesop-fables", "Aesop's fables", {"aesop": "SELECT r, id, title, dl FROM {src}"})
_q = _fb.q


def _rows(sql: str, params: list) -> list:
    """(id, title, text, moral) rows for a meta query returning (r, id, title), text read on demand."""
    meta = _q(sql, params)
    txt = _fb.texts([m[0] for m in meta], deadline()) if meta else {}
    return [(i, ti, txt[r]["text"], txt[r]["moral"]) for r, i, ti in meta]


def _speak(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _snippet(text: str, q: str) -> str:
    t = _speak(text)
    pos = t.lower().find(q.lower())
    start = max(0, pos - 50) if pos >= 0 else 0
    snip = t[start:start + SNIPPET_CHARS]
    if start > 0:
        snip = "…" + snip.split(" ", 1)[-1]
    if start + SNIPPET_CHARS < len(t):
        snip = snip.rsplit(" ", 1)[0] + "…"
    return snip


def _terms(q: str) -> list[str]:
    return list(dict.fromkeys(re.findall(r"[a-z0-9]+", q.lower())))


def _search_impl(query: str, limit: int) -> str:
    # BM25-style ranking (k1=1.2, b=0.75) over whole-word matches; all terms must appear.
    q = query.strip()
    if not q:
        raise ValueError("query must be non-empty.")
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be 1 to {MAX_LIMIT}.")
    terms = _terms(q)
    if not terms:
        raise ValueError("query must contain letters or numbers.")
    dl = deadline()
    hits = _fb.find("lt", [r"\b" + re.escape(t) + r"\b" for t in terms], dl, re.ASCII)
    if None in hits:
        raise ValueError(f"{terms[hits.index(None)]!r} is in almost every fable; add a rarer word.")
    meta = {r: (i, ti, d) for r, i, ti, d in _q("SELECT r, id, title, dl FROM aesop", [])}
    full = lambda r, t: f"{meta[r][1]}. {t['text']} {t['moral']}"  # noqa: E731
    ql = q.lower()
    top, txt = top_bm25(_fb, hits, {r: m[2] for r, m in meta.items()}, limit, lambda r: meta[r][0], dl,
                        None if terms == [ql] else (lambda r, t: ql in full(r, t).lower()))
    rows = [(meta[r][0], meta[r][1], full(r, txt[r])) for r in top]
    if not rows:
        return f"No fables mention {q!r}."
    def snip(t: str) -> str:
        return _snippet(t, q) if q.lower() in t.lower() else _snippet(t, terms[0])
    return "\n".join(f"{ti}: {snip(t[len(ti) + 2:])} (fable {i})" for i, ti, t in rows)


def _fmt(row) -> str:
    i, title, text, moral = row
    m = f" Moral: {_speak(moral)}" if moral else ""
    return f"{title}. {_speak(text)}{m} (fable {i})"


def _mark(row, out: str) -> str:
    last = _q("SELECT max(id) FROM aesop", [])[0][0]
    bookmarks.record("aesop", f"fable {row[0]}, {row[1]}", {"fable_id": row[0] + 1} if row[0] < last else None)
    return out


def _read_impl(fable_id: int | None, title: str | None) -> str:
    t = (title or "").strip()
    if (fable_id is None) == (not t):
        raise ValueError("Give exactly one of fable_id or title.")
    if fable_id is not None:
        n = _q("SELECT count(*) FROM aesop", [])[0][0]
        rows = _rows("SELECT r, id, title FROM aesop WHERE id = ?", [int(fable_id)])
        if not rows:
            raise LookupError(f"fable_id must be 1 to {n}.")
        return _mark(rows[0], _fmt(rows[0]))
    rows = _rows("SELECT r, id, title FROM aesop WHERE contains(lower(title), ?) ORDER BY lower(title) <> ?, length(title), id LIMIT 4", [t.lower(), t.lower()])
    if not rows:
        raise LookupError(f"No fable title contains {t!r}. Try aesop_search.")
    others = "; ".join(f"{r[1]} (fable {r[0]})" for r in rows[1:])
    return _mark(rows[0], _fmt(rows[0]) + (f"\nOther matches: {others}" if others else ""))


def _random_impl() -> str:
    return _fmt(_rows("SELECT r, id, title FROM aesop USING SAMPLE 1", [])[0])


def _read_or_random(fable_id: int | None, title: str | None) -> str:
    return _random_impl() if fable_id is None and not title else _read_impl(fable_id, title)


@mcp.tool(name="aesop_read", description="Aesop's fables: tell a fable by number or title, or a random one with no arguments (bedtime story, a story with a moral).")
def aesop_read(fable_id: int | None = None, title: str | None = None) -> str:
    return _read_or_random(fable_id, title)


@mcp.tool(name="aesop_search", description="Aesop's fables: find fables about an animal, theme or lesson, e.g. 'a fable about greed'.")
def aesop_search(query: str, limit: int = 3) -> str:
    return _search_impl(query, limit)
