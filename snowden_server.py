"""Snowden documents MCP: search and read the publicly published Snowden documents (Libroot's Snowchive, snowchive-meta:
documents published by news outlets, The Intercept's SIDtoday release, and related FOIA releases), held in the Hugging
Face dataset mohammedtj/snowden-archive and queried live with DuckDB exactly like the book tools (hf_data: remote parquet
pinned to a revision, 64 MB cap, 7 s query timeout; nothing kept on the bridge or in RAM):
  data/index.parquet  one row per word and per adjacent word pair (w1 U+001F w2), sorted by term, row groups of 16,000
                      terms: term, docs (delta-coded document numbers n), tf (word count in that document; NULL for pairs)
  data/meta.parquet   one row group: kind 'd' = one document (n, card), kind 'g' = one glossary entry. A document card is
                      15 fields joined by U+001E: id, code, title, collection, doc_date, creator, classification, pages,
                      description, publication (JSON), n_versions, aliases (JSON), tokens, opening (first 1,500 chars), parts
  data/train.parquet  the cleaned full text, one row per document in n order, 256 documents per row group (n, code, text)
Each call runs one statement per file, one after the other (one remote range read each; measured on oldmac: a search
about 2-4 s, a read about 2-3 s warm).
snowden_search(query, limit) lists documents; snowden_read(doc_id, part) gives an overview (part 0) or reads the text in
~700-character parts (one document's text is held for the duration of the call, to split it). Fails loudly with a
spoken error."""
from __future__ import annotations

import json
import math
import os
import re
import threading
import unicodedata
import urllib.error

import duckdb
import hf_data

from app import mcp
from mcp_tool_log import get_logger, logged, note

log = get_logger("SNOWDEN")

REPO = os.environ.get("SNOWDEN_HF_REPO", "mohammedtj/snowden-archive")
LOCAL_DIR = os.environ.get("SNOWDEN_LOCAL_DIR", "")  # tests only: a staged copy of data/*.parquet
MAX_LIMIT = 5
PART_CHARS = 700
SNIPPET_CHARS = 60
REPLY_MAX = 980  # mcp_pipe splits replies over 1000 chars into more_text pages; stay under it
SEP = "\x1f"
COLLECTIONS = {"reported": "reported", "sidtoday": "SIDtoday", "foia": "FOIA"}
KIND = {"reported": "reported Snowden document", "sidtoday": "SIDtoday newsletter", "foia": "FOIA release"}
DOWN = "I can't reach the Snowden documents dataset on Hugging Face right now. Try again in a minute."

_rev: str | None = None
_rev_lock = threading.Lock()
_TOK = re.compile(r"\w+")


# ---------------------------------------------------------------- remote dataset (book-tools hf_data path)
def _src(name: str) -> str:
    if LOCAL_DIR:
        return f"read_parquet('{LOCAL_DIR.rstrip('/')}/{name}.parquet')"
    global _rev
    with _rev_lock:
        if _rev is None:
            try:
                _rev = hf_data.hf_revision(REPO)
            except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
                log.error(f"{REPO}: revision lookup failed: {type(e).__name__}: {str(e)[:200]}")
                raise RuntimeError(DOWN) from e
        rev = _rev
    return f"read_parquet('hf://datasets/{REPO}@{rev}/data/{name}.parquet')"


def _hq(sql: str, params=()) -> list:
    """One DuckDB query over the remote dataset; failures are spoken errors (no fallback)."""
    cur = hf_data._database().cursor()
    timer = threading.Timer(hf_data.QUERY_TIMEOUT_S, cur.interrupt)
    try:
        timer.start()
        return cur.execute(sql, list(params)).fetchall()
    except duckdb.InterruptException:
        raise TimeoutError(f"The Snowden documents dataset on Hugging Face took longer than {hf_data.QUERY_TIMEOUT_S:.0f} "
                           "seconds to answer. Try again.") from None
    except (duckdb.IOException, duckdb.HTTPException) as e:
        log.error(f"{REPO}: {type(e).__name__}: {str(e)[:200]}")
        raise RuntimeError(DOWN) from e
    finally:
        timer.cancel()
        cur.close()


def _tokens(s: str) -> list[str]:
    """Same word rule as tools/build_snowden_dataset.py: NFKD, accents dropped, lower-cased, \\w+ of 2 to 40 characters."""
    s = "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c)).lower()
    return [t for t in _TOK.findall(s) if 2 <= len(t) <= 40]


_PHRASE = re.compile(r'"([^"]*)"|“([^”]*)”|(\S+)')


def _terms(query: str) -> list[tuple[str, bool]]:
    """Quoted phrases stay phrases; every other word is one term."""
    out = []
    for m in _PHRASE.finditer(query):
        quoted = m.group(1) is not None or m.group(2) is not None
        t = next(g for g in m.groups() if g is not None).strip()
        if re.search(r"\w", t):
            out.append((t, quoted))
    return out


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


DOC_FIELDS = ("id", "code", "title", "collection", "doc_date", "creator", "classification", "pages", "description",
              "publication", "n_versions", "aliases", "tokens", "opening", "parts")
FS = "\x1e"


def _decode(deltas) -> list[int]:
    out, n = [], 0
    for d in deltas or []:
        n += d
        out.append(n)
    return out


def _load(keys: list[str]) -> tuple[dict, list]:
    """Two remote reads at the same time (each its own DuckDB cursor and 7 s timeout): the index rows for keys (words
    and word pairs) and the whole meta file. Returns (term -> (document numbers, tf or None), meta rows [(kind, n, card)])."""
    out: dict = {}

    def run(name: str, sql: str, params: list) -> None:
        try:
            out[name] = _hq(sql, params)
        except Exception as e:  # re-raised in the caller, loudly
            out[name] = e

    jobs = [threading.Thread(target=run, args=("meta", f"SELECT kind, n, card FROM {_src('meta')}", []))]
    if keys:
        jobs.append(threading.Thread(target=run, args=("index", f"SELECT term, docs, tf FROM {_src('index')} "
                                                               f"WHERE term IN ({','.join('?' * len(keys))})", keys)))
    _src("meta")  # resolve the pinned revision once, before the threads
    for j in jobs:
        j.start()
    for j in jobs:
        j.join()
    for v in out.values():
        if isinstance(v, Exception):
            raise v
    index = {t: (_decode(docs), tf) for t, docs, tf in out.get("index", [])}
    return index, out["meta"]


def _docs(meta: list) -> dict[int, dict]:
    out = {}
    for kind, n, card in meta:
        if kind == "d":
            f = card.split(FS)
            if len(f) != len(DOC_FIELDS):
                raise RuntimeError(f"The Snowden documents dataset on Hugging Face has an unexpected format (document {n}).")
            out[n] = dict(zip(DOC_FIELDS, f), n=n)
    return out


def _glossary(query: str, meta: list) -> str:
    q = query.strip().strip('"“”').lower()
    if not q:
        return ""
    flat = lambda x: x.replace("-", "").replace(" ", "")
    for kind, _, card in meta:
        if kind != "g":
            continue
        term, aka, definition = (card.split(FS) + ["", "", ""])[:3]
        names = [term.lower()] + [x.lower() for x in json.loads(aka or "[]")]
        if q in names or flat(q) in {flat(n) for n in names}:
            return f"Glossary, {term}: {_snip(definition, 120)}"
    return ""


def _find(terms: list[tuple[str, bool]], limit: int, query: str = ""):
    """(total, rows, gloss): documents containing every term (a quoted phrase = its consecutive word pairs), via the
    word and word-pair index on Hugging Face. Ranked by how many query words are in the title, then bm25. rows = doc
    dicts of the best `limit`."""
    words: list[str] = []
    phrases: list[list[str]] = []
    for t, quoted in terms:
        ws = _tokens(t)
        words += ws
        if quoted and len(ws) > 1:
            phrases.append(ws)
    words = sorted(set(words))
    if not words:
        raise ValueError("Tell me what to search for in the Snowden documents (words of two or more letters).")
    big_keys = sorted({SEP.join(ph[i:i + 2]) for ph in phrases for i in range(len(ph) - 1)})
    index, meta = _load(sorted(set(words) | set(big_keys)))
    docs = _docs(meta)
    gloss = _glossary(query, meta)
    if any(w not in index or index[w][1] is None for w in words) or any(k not in index for k in big_keys):
        return 0, [], gloss
    uni = {w: dict(zip(index[w][0], index[w][1])) for w in words}
    sets = [set(uni[w]) for w in words] + [set(index[k][0]) for k in big_keys]
    cands = set.intersection(*sets) & set(docs)
    if not cands:
        return 0, [], gloss
    N = len(docs)
    avgdl = max(sum(int(d["tokens"] or 0) for d in docs.values()) / N, 1)
    k1, b = 1.2, 0.75
    scored = []
    for n in cands:
        sc, dl = 0.0, int(docs[n]["tokens"] or 0) or 1
        for w in words:
            tf = uni[w].get(n, 0)
            df = len(uni[w])
            if tf:
                sc += math.log(1 + (N - df + 0.5) / (df + 0.5)) * tf * (k1 + 1) / (tf + k1 * (1 - b + b * dl / avgdl))
        title_words = set(_tokens(docs[n]["title"]))
        scored.append((-sum(1 for w in words if w in title_words), -sc, n))
    scored.sort()
    return len(scored), [docs[n] for _, _, n in scored[:limit]], gloss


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
    total, rows, gloss = _find(terms, limit, q)
    if not rows:
        return (f'No Snowden document matches "{shown}". Try fewer or different words.' + (f"\n{gloss}" if gloss else ""))
    lines = [f'Snowden documents: {total} match "{shown}"' + (f", best {len(rows)}:" if total > len(rows) else ":")]
    if gloss:
        lines.append(gloss)
    words = [t for t, _ in terms]
    for i, d in enumerate(rows, 1):
        code, title, coll, date, pubs, desc = d["code"], d["title"], d["collection"], d["doc_date"], d["publication"], d["description"]
        snip = _snippet(d["opening"], words)
        if not any(t.lower() in snip.lower() for t in words) and desc:
            snip = _snippet(desc, words)
        meta = ", ".join(x for x in (date, COLLECTIONS.get(coll, coll), _pubs(pubs, short=True)) if x)
        note(code)
        lines.append(f"{i}. {_snip(title, 60)} ({code}) [{meta}] - {snip}")
    lines.append("Open one: snowden_read(doc_id=CODE). Text: part=1, 2, ...")
    out = "\n".join(lines)
    if len(out) > REPLY_MAX and gloss:  # drop the glossary line before any result
        lines.remove(gloss)
        out = "\n".join(lines)
    while len(out) > REPLY_MAX and len(lines) > 3:
        lines.pop(-2)
        out = "\n".join(lines)
    return out


def _resolve(doc_id: str, docs: dict[int, dict]) -> dict:
    d = (doc_id or "").strip()
    if not d:
        raise ValueError("Give me a document code from snowden_search.")
    low = d.lower()
    rows = [x for x in docs.values() if x["id"].lower() == low or x["code"].lower() == low]
    if rows:
        return rows[0]
    rows = [x for x in docs.values() if low in [a.lower() for a in json.loads(x["aliases"] or "[]")]]
    if len(rows) == 1:
        return rows[0]
    if len(rows) > 1:
        raise LookupError(f"'{d}' is another name for several Snowden documents: "
                          + ", ".join(f"{r['title']} ({r['code']})" for r in rows[:4]) + ". Use one of those codes.")
    rows = [x for x in docs.values() if x["title"].lower() == low]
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
    meta = _hq(f"SELECT kind, n, card FROM {_src('meta')}")
    d = _resolve(doc_id, _docs(meta))
    n_, code, title, coll, date = d["n"], d["code"], d["title"], d["collection"], d["doc_date"]
    creator, clas, pages, desc, pubs = d["creator"], d["classification"], d["pages"], d["description"], d["publication"]
    n_versions = int(d["n_versions"] or 0)
    note(code)
    if p == 0:
        text = d["opening"]
    else:
        rows = _hq(f"SELECT text FROM {_src('train')} WHERE n = ?", [n_])
        text = rows[0][0] if rows else ""
    parts = _parts(text) if p else []
    n = len(parts) if p else int(d["parts"] or 0)  # part 0 only has the stored opening, not the whole text
    kind = KIND.get(coll, coll)
    if p == 0:
        facts = [kind]
        if creator:
            facts.append(f"from {creator}")
        if date:
            facts.append(f"dated {date}")
        if pages:
            facts.append(f"{pages} page{'s' if pages != '1' else ''}")
        lines = [f"Snowden document: {_snip(title, 140)} ({code}). " + ", ".join(facts) + "."]
        pub = _pubs(pubs)
        if pub:
            lines.append(f"Published by {pub}.")
        if clas:
            lines.append(f"Marking: {_snip(clas, 90)}.")
        if desc:
            lines.append(f"Summary: {_snip(desc, 330)}")
        if n:
            opening = text[:220]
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
    left = n - p
    nxt = (f"{left} part{'s' if left != 1 else ''} left: snowden_read(doc_id='{code}', part={p + 1})" if left
           else "end of document")
    return f"{_snip(title, 80)} ({code}). Part {p} of {n}:\n{body}\nNext: {nxt}"


@mcp.tool(name="snowden_search", description=(
    "Search the published Snowden documents: NSA leaks reported by the press, SIDtoday and related FOIA releases. Use it "
    "for questions about programmes like PRISM, XKeyscore, Tempora, MUSCULAR, Boundless Informant or the Five Eyes. "
    "Each hit gives a title, date, code and snippet; open it with snowden_read(doc_id=CODE)."))
@logged(log)
def snowden_search(query: str, limit: int = 5) -> str:
    return _search(query, limit)


@mcp.tool(name="snowden_read", description=(
    "Read one published Snowden document by its code from snowden_search. part=0 is an overview (summary, publisher, "
    "date, opening); part=1, 2, 3... reads the text in short parts and says how many parts are left."))
@logged(log)
def snowden_read(doc_id: str, part: int = 0) -> str:
    return _read(doc_id, part)
