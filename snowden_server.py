"""Snowden documents MCP: search and read the publicly published Snowden documents from an on-disk SQLite index
(/opt/snowden/snowden.sqlite, built into the image by tools/build_snowden_index.py from Libroot's Snowchive,
snowchive-meta: documents published by news outlets, The Intercept's SIDtoday release, and related FOIA releases).
Nothing is fetched at run time and no text is kept in RAM: each call opens the index read-only, reads only the rows
it needs (for a read, that one document's text, to split it into parts) and closes it. snowden_search(query, limit) lists documents; snowden_read(doc_id, part)
gives an overview (part 0) or reads the text in ~700-character parts. Fails loudly with a spoken error."""
from __future__ import annotations

import json
import os
import re
import sqlite3

from app import mcp
from mcp_tool_log import get_logger, logged, note

log = get_logger("SNOWDEN")

DB = os.environ.get("SNOWDEN_DB", "/opt/snowden/snowden.sqlite")
MAX_LIMIT = 5
PART_CHARS = 700
SNIPPET_CHARS = 60
REPLY_MAX = 980  # mcp_pipe splits replies over 1000 chars into more_text pages; stay under it
COLLECTIONS = {"reported": "reported", "sidtoday": "SIDtoday", "foia": "FOIA"}
KIND = {"reported": "reported Snowden document", "sidtoday": "SIDtoday newsletter", "foia": "FOIA release"}
MISSING = "The Snowden document index is missing from the bridge, so I can't search the Snowden files."


def _connect() -> sqlite3.Connection:
    if not os.path.exists(DB):
        raise RuntimeError(MISSING)
    try:
        db = sqlite3.connect(f"file:{DB}?mode=ro&immutable=1", uri=True)
        db.execute("PRAGMA cache_size = -2000")  # ~2 MB of pages at most
        db.execute("SELECT COUNT(*) FROM meta").fetchone()
        return db
    except sqlite3.DatabaseError as e:
        log.error(f"snowden index unreadable: {type(e).__name__}: {e}")
        raise RuntimeError("The Snowden document index on the bridge is damaged, so I can't search the Snowden files.") from e


_PHRASE = re.compile(r'"([^"]*)"|“([^”]*)”|(\S+)')


def _terms(query: str) -> list[str]:
    """Quoted phrases stay phrases; every other word is one term. Each term is quoted for FTS5, so punctuation such as
    '-', '/' or ':' is literal and can never be read as an FTS operator."""
    terms = []
    for m in _PHRASE.finditer(query):
        t = next(g for g in m.groups() if g is not None).strip()
        if re.search(r"\w", t):
            terms.append(t)
    return terms


def _match(terms: list[str]) -> str:
    return " AND ".join('"' + t.replace('"', '""') + '"' for t in terms)


def _snip(text: str, n: int) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= n else text[:n].rsplit(" ", 1)[0] + "..."


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _snippet(text: str, terms: list[str]) -> str:
    low = text.lower()
    pos = -1
    for t in terms:
        pos = low.find(t.lower())
        if pos >= 0:
            break
    if pos < 0:
        for t in terms:
            for w in t.split():
                pos = low.find(w.lower())
                if pos >= 0:
                    break
            if pos >= 0:
                break
    start = 0 if pos < 0 else max(0, pos - SNIPPET_CHARS // 3)
    if start:
        sp = text.find(" ", start)
        start = sp + 1 if 0 <= sp < pos else start
    snip = _flat(text[start:start + SNIPPET_CHARS + 20])
    snip = snip if len(snip) <= SNIPPET_CHARS else snip[:SNIPPET_CHARS].rsplit(" ", 1)[0] + "..."
    return ("..." if start else "") + snip


def _pubs(raw: str, short: bool = False) -> str:
    pubs = json.loads(raw or "[]")
    seen, out = set(), []
    for p in pubs:
        name = (p.get("publisher") or "").strip()
        if name and name not in seen:
            seen.add(name)
            year = (p.get("date_published") or "")[:4] if short else p.get("date_published")
            out.append(f"{name} {year}" if year else name)
    if not out:
        return ""
    return out[0] + (f" (+{len(out) - 1} more)" if len(out) > 1 else "")


def _glossary(db: sqlite3.Connection, query: str) -> str:
    q = query.strip().strip('"“”').lower()
    if not q:
        return ""
    for term, aka, definition in db.execute("SELECT term, aka, definition FROM glossary"):
        names = [term.lower()] + [a.lower() for a in json.loads(aka or "[]")]
        if q in names or q.replace("-", "").replace(" ", "") in {n.replace("-", "").replace(" ", "") for n in names}:
            return f"Glossary, {term}: {_snip(definition, 120)}"
    return ""


def _search(query: str, limit: int) -> str:
    q = (query or "").strip()
    shown = q.strip('"“”').strip() or q
    if not q:
        raise ValueError("Tell me what to search for in the Snowden documents.")
    if len(q) > 200:
        raise ValueError("That search is too long; use a few words.")
    limit = int(limit)
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
    terms = _terms(q)
    if not terms:
        raise ValueError("Tell me what to search for in the Snowden documents.")
    db = _connect()
    try:
        m = _match(terms)
        total = db.execute("SELECT COUNT(*) FROM docs_fts WHERE docs_fts MATCH ?", (m,)).fetchone()[0]
        gloss = _glossary(db, q)
        if not total:
            return (f'No Snowden document matches "{shown}". Try fewer or different words.'
                    + (f"\n{gloss}" if gloss else ""))
        rows = db.execute(
            "SELECT d.rowid, d.code, d.title, d.collection, d.doc_date, d.publication FROM docs_fts f "
            "JOIN docs d ON d.rowid = f.rowid WHERE docs_fts MATCH ? "
            "ORDER BY bm25(docs_fts, 8.0, 3.0, 2.0, 1.0), d.rowid LIMIT ?", (m, limit)).fetchall()
        lines = [f'Snowden documents: {total} match "{shown}"' + (f", best {len(rows)}:" if total > len(rows) else ":")]
        if gloss:
            lines.append(gloss)
        for i, (rid, code, title, coll, date, pubs) in enumerate(rows, 1):
            text = db.execute("SELECT substr(text, 1, 200000) FROM texts WHERE rowid = ?", (rid,)).fetchone()[0]
            desc = db.execute("SELECT description FROM docs WHERE rowid = ?", (rid,)).fetchone()[0]
            snip = _snippet(text, terms)
            if not any(t.lower() in snip.lower() for t in terms) and desc:
                snip = _snippet(desc, terms)
            meta = ", ".join(x for x in (COLLECTIONS.get(coll, coll), date, _pubs(pubs, short=True)) if x)
            note(code)
            lines.append(f"{i}. {_snip(title, 60)} ({code}) [{meta}] - {snip}")
        lines.append("Overview: snowden_read(doc_id=CODE, part=0); text: part=1, 2, ...")
        out = "\n".join(lines)
        if len(out) > REPLY_MAX and gloss:  # drop the glossary line before any result
            lines.remove(gloss)
            out = "\n".join(lines)
        while len(out) > REPLY_MAX and len(lines) > 3:
            lines.pop(-2)
            out = "\n".join(lines)
        return out
    finally:
        db.close()


def _resolve(db: sqlite3.Connection, doc_id: str) -> tuple:
    d = (doc_id or "").strip()
    if not d:
        raise ValueError("Give me a document code from snowden_search.")
    cols = "rowid, id, code, title, collection, doc_date, creator, classification, pages, description, publication, n_versions"
    row = db.execute(f"SELECT {cols} FROM docs WHERE lower(id) = lower(?) OR lower(code) = lower(?)", (d, d)).fetchone()
    if row:
        return row
    rows = db.execute(f"SELECT {cols} FROM docs WHERE rowid IN (SELECT doc_rowid FROM aliases WHERE alias = lower(?))",
                      (d,)).fetchall()
    if len(rows) == 1:
        return rows[0]
    if len(rows) > 1:
        raise LookupError(f"'{d}' is another name for several Snowden documents: "
                          + ", ".join(f"{r[3]} ({r[2]})" for r in rows[:4]) + ". Use one of those codes.")
    rows = db.execute(f"SELECT {cols} FROM docs WHERE lower(title) = lower(?)", (d,)).fetchall()
    if len(rows) == 1:
        return rows[0]
    raise LookupError(f"I don't know a Snowden document '{d}'. Find one with snowden_search and use its code.")


def _parts(text: str) -> list[tuple[int, int]]:
    """(start, end) character offsets of each ~PART_CHARS part of one document's text, cut at whitespace.
    Only this one document is held, for the duration of the call."""
    parts, start, n = [], 0, len(text)
    while start < n:
        if n - start <= PART_CHARS:
            parts.append((start, n))
            break
        cut = max(text.rfind(" ", start + PART_CHARS // 2, start + PART_CHARS),
                  text.rfind("\n", start + PART_CHARS // 2, start + PART_CHARS))
        end = cut if cut > start else start + PART_CHARS
        parts.append((start, end))
        start = end
        while start < n and text[start].isspace():
            start += 1
    return parts


def _read(doc_id: str, part: int) -> str:
    p = int(part)
    if p < 0:
        raise ValueError("part must be 0 (overview) or 1 or more")
    db = _connect()
    try:
        rid, did, code, title, coll, date, creator, clas, pages, desc, pubs, n_versions = _resolve(db, doc_id)
        note(code)
        text = db.execute("SELECT text FROM texts WHERE rowid = ?", (rid,)).fetchone()[0]
        parts = _parts(text)
        n = len(parts)
        kind = KIND.get(coll, coll)
        if p == 0:
            facts = [kind]
            if creator:
                facts.append(f"from {creator}")
            if date:
                facts.append(f"dated {date}")
            if pages:
                facts.append(f"{pages} page{'s' if pages != 1 else ''}")
            lines = [f"Snowden document: {_snip(title, 140)} ({code}). " + ", ".join(facts) + "."]
            pub = _pubs(pubs)
            if pub:
                lines.append(f"Published by {pub}.")
            if clas:
                lines.append(f"Marking: {_snip(clas, 90)}.")
            if desc:
                lines.append(f"Summary: {_snip(desc, 330)}")
            if n:
                opening = text[parts[0][0]:parts[0][0] + 220]
                lines.append(f"Opening: {_snip(opening, 200)}")
            if n_versions:
                lines.append(f"The archive also has {n_versions} other published cop{'ies' if n_versions != 1 else 'y'} of it.")
            lines.append(f"Full text: snowden_read(doc_id='{code}', part=1), {n} part{'s' if n != 1 else ''}."
                         if n else "The archive has no extracted text for this document.")
            out = "\n".join(lines)
            while len(out) > REPLY_MAX and len(lines) > 2:
                # drop the least essential line first: opening, then marking
                for key in ("Opening: ", "Marking: ", "Summary: "):
                    idx = next((i for i, l in enumerate(lines) if l.startswith(key)), None)
                    if idx is not None:
                        lines.pop(idx)
                        break
                else:
                    break
                out = "\n".join(lines)
            return out
        if not n:
            raise RuntimeError(f"The archive has no extracted text for '{title}' ({code}).")
        if p > n:
            raise ValueError(f"part {p} out of range: this document has parts 1 to {n}")
        a, b = parts[p - 1]
        body = text[a:b]
        body = re.sub(r"[ \t]*\n[ \t]*", "\n", body).strip()
        nxt = f"snowden_read(doc_id='{code}', part={p + 1})" if p < n else "end of document"
        return f"{_snip(title, 80)} ({code}). Part {p} of {n}:\n{body}\nNext: {nxt}"
    finally:
        db.close()


@mcp.tool(name="snowden_search", description=(
    "Search the published Snowden documents (Snowchive: news-outlet leaks, SIDtoday newsletters, related FOIA releases) "
    "by words or \"phrase\". Lists titles, codes, dates, publishers and snippets. Open one with snowden_read."))
@logged(log)
def snowden_search(query: str, limit: int = 5) -> str:
    return _search(query, limit)


@mcp.tool(name="snowden_read", description=(
    "Read one published Snowden document by its code from snowden_search: part=0 is an overview (summary, publisher, "
    "date, opening), part=1,2,3... reads the text in short parts."))
@logged(log)
def snowden_read(doc_id: str, part: int = 0) -> str:
    return _read(doc_id, part)
