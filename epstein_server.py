"""Epstein files MCP: epstein_search(query, limit) and epstein_read(doc_id, part).

Official, redacted public releases only (US DOJ Epstein Library Data Sets 1-12, the DOJ records released by the House
Oversight Committee in Sep 2025, House Oversight estate records, unsealed Giuffre v. Maxwell filings), held in the
Hugging Face dataset mohammedtj/epstein-files and queried live with DuckDB exactly like the book tools (hf_data: remote
parquet pinned to a revision, 64 MB cap, 7 s query timeout, nothing kept on the bridge or in RAM). Every remote column
chunk is a separate HTTP round trip (1-3 s from the bridge), so the layout keeps a call to a few of them:
  data/postings.parquet  flat word index, one row per (word, document): term, ns (= n * 65536 + s, s being the
                      precomputed uint16 bm25 score of the word in the document); row groups sorted by term with min/max
                      statistics, so a lookup reads one or two small row groups and no counting is needed
  data/cards.parquet  one packed string per document, row index = n (read with file_row_number, so only that row
                      group's single column is fetched): doc_id, source, doc_type, doc_date, parts, start, title, opening
  data/keys.parquet   doc_key (upper-case id, sorted, min/max statistics) + packed rec: n, start, parts, doc_id, source
  data/train.parquet  the text in ~700-char parts, in (n, part) order, 8192-row groups; a document's first part is row
                      `start`, so a part is read by file_row_number
  data/docs.parquet   one row per document (n, doc_id, doc_key, source, doc_type, doc_date, chars, parts, tokens);
                      not read by the tool, kept for anyone using the dataset
Being named in these files does not imply wrongdoing."""
from __future__ import annotations

import os
import re
import threading
import time
import urllib.error

import duckdb
import hf_data

from app import mcp
from mcp_tool_log import get_logger, logged, note

log = get_logger("EPSTEIN")

REPO = os.environ.get("EPSTEIN_HF_REPO", "mohammedtj/epstein-files")
LOCAL_DIR = os.environ.get("EPSTEIN_LOCAL_DIR", "")  # tests only: a staged copy of data/*.parquet
MAX_LIMIT = 5
TOP_POOL = 60  # best-ranked candidates considered for a quoted phrase
MAX_PHRASE_DOCS = 6  # of them, how many documents' text is read and checked
PHRASE_MAX_PARTS = 20  # only the first 20 parts (about 14,000 chars) of each are checked
CALL_BUDGET_S = 7.6  # the pipe gives a tool 8 s: later queries get only what is left, and fail loudly when nothing is
REPLY_MAX = 980  # mcp_pipe splits replies over 1000 chars into more_text pages; stay under it
NOTE = "Being named in these files does not imply wrongdoing."
US = "\x1f"

_rev: str | None = None
_rev_lock = threading.Lock()
_call = threading.local()
_PHRASE = re.compile(r'"([^"]*)"|“([^”]*)”|(\S+)')
_TOK = re.compile(r"[^\W_]+")


# ---------------------------------------------------------------- remote dataset (book-tools hf_data path)
def _path(name: str) -> str:
    if LOCAL_DIR:
        return "'" + LOCAL_DIR.rstrip("/") + f"/{name}.parquet'"
    global _rev
    with _rev_lock:
        if _rev is None:
            try:
                _rev = hf_data.hf_revision(REPO)
            except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
                log.error(f"{REPO}: revision lookup failed: {type(e).__name__}: {str(e)[:200]}")
                raise RuntimeError("I can't reach the Epstein files dataset on Hugging Face right now. Try again in a minute.") from e
        rev = _rev
    return f"'hf://datasets/{REPO}@{rev}/data/{name}.parquet'"


def _src(name: str, rownum: bool = False) -> str:
    return f"read_parquet({_path(name)}{', file_row_number=true' if rownum else ''})"


def _start_call() -> None:
    _call.t0 = time.monotonic()


def _hq(sql: str, params=()) -> list:
    t0 = getattr(_call, "t0", None)
    left = hf_data.QUERY_TIMEOUT_S if t0 is None else min(hf_data.QUERY_TIMEOUT_S, CALL_BUDGET_S - (time.monotonic() - t0))
    if left < 0.5:
        raise TimeoutError("The Epstein files dataset on Hugging Face was too slow to finish this lookup in time. Try again "
                           "(the second try is usually quicker).")
    cur = hf_data._database().cursor()
    timer = threading.Timer(left, cur.interrupt)
    try:
        timer.start()
        return cur.execute(sql, list(params)).fetchall()
    except duckdb.InterruptException:
        raise TimeoutError("The Epstein files dataset on Hugging Face was too slow to finish this lookup in time. Try again "
                           "(the second try is usually quicker).") from None
    except (duckdb.IOException, duckdb.HTTPException) as e:
        log.error(f"{REPO}: {type(e).__name__}: {str(e)[:200]}")
        raise RuntimeError("I can't reach the Epstein files dataset on Hugging Face right now. Try again in a minute.") from e
    finally:
        timer.cancel()
        cur.close()


# ---------------------------------------------------------------- helpers
def _terms(query: str) -> list[tuple[str, bool]]:
    out = []
    for m in _PHRASE.finditer(query):
        quoted = m.group(1) is not None or m.group(2) is not None
        t = next(g for g in m.groups() if g is not None).strip()
        if re.search(r"\w", t):
            out.append((t, quoted))
    return out


def _tokens(s: str) -> list[str]:
    return [t for t in _TOK.findall(s.lower()) if 2 <= len(t) <= 40]


_GARBAGE = re.compile(r"<[^<>\s]{0,3}>|<[/=]?[A-Za-z]{1,3}(?=\s)|(?<=\s)[A-Za-z]{0,3}>")


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", _GARBAGE.sub(" ", text)).strip()


def _snip(text: str, n: int) -> str:
    text = _flat(text)
    return text if len(text) <= n else text[:n].rsplit(" ", 1)[0] + "..."


def _snippet(text: str, terms: list[str], n: int = 70) -> str:
    low = text.lower()
    pos = -1
    for t in terms + [w for t in terms for w in t.split()]:
        pos = low.find(t.lower())
        if pos >= 0:
            break
    start = 0 if pos < 0 else max(0, pos - n // 3)
    if start:
        sp = text.find(" ", start)
        start = sp + 1 if 0 <= sp < pos else start
    snip = _flat(text[start:start + n + 20])
    snip = snip if len(snip) <= n else snip[:n].rsplit(" ", 1)[0] + "..."
    return ("..." if start else "") + snip


def _fit(lines: list[str], droppable: tuple[str, ...]) -> str:
    out = "\n".join(lines)
    while len(out) > REPLY_MAX:
        for key in droppable:
            idx = next((i for i, l in enumerate(lines) if l.startswith(key)), None)
            if idx is not None:
                lines.pop(idx)
                break
        else:
            if len(lines) > 3:
                lines.pop(-2)
            else:
                break
        out = "\n".join(lines)
    return out



_spans: list[tuple[str, str]] | None = None


def _rowgroup_spans() -> list[tuple[str, str]]:
    """(first term, last term) of every row group of the postings file, read once from its footer. The file is sorted by
    term, so a word's row groups are those whose span holds it: that is how common a word is, with no counting query."""
    global _spans
    if _spans is None:
        rows = _hq(f"SELECT row_group_id, stats_min_value, stats_max_value FROM parquet_metadata({_path('postings')}) "
                   f"WHERE path_in_schema = 'term' ORDER BY row_group_id")
        if not rows or any(a is None or b is None for _, a, b in rows):
            raise RuntimeError("The Epstein files dataset's word index has no row group statistics.")
        _spans = [(a, b) for _, a, b in rows]
    return _spans


DRIVER_MAX_GROUPS = 2  # the rarest of several words may span at most this many row groups (about 520,000 documents)
SINGLE_MAX_GROUPS = 3  # a single-word search streams its row groups: at most this many fit the 8 s budget


def _ranked(words: list[str], k: int):
    """(ns, total, used): the best k documents (best bm25 first) containing every word of `used`, and how many contain
    them all. Streaming SQL over the flat postings (term, ns = n * 65536 + s: the bm25 score of the word in the document, precomputed),
    so only two small columns are read and nothing is held beyond the few rows of the answer: one word is one streaming
    aggregate; several words are driven by the rarest word, a semi-join on the others (never a group-by over a very
    common word). If even the rarest word is in more than DRIVER_MAX_GROUPS (one word: SINGLE_MAX_GROUPS) row groups, the search is refused with a spoken
    error asking for a rarer word (scanning it would not fit the 8 s budget). A word missing from the index gives no documents."""
    spans = _rowgroup_spans()
    groups = {w: sum(1 for a, b in spans if a <= w <= b) for w in words}
    if any(g == 0 for g in groups.values()):
        return [], 0, words
    order = sorted(words, key=lambda w: (groups[w], w))
    if groups[order[0]] > (DRIVER_MAX_GROUPS if len(order) > 1 else SINGLE_MAX_GROUPS):
        raise ValueError(f'{"Even the rarest word you gave" if len(order) > 1 else "That word"}, "{order[0]}", is too common in the '
                         f'Epstein files to search on. Add a rarer word, such as a name or a place.')
    src = _src("postings")
    if len(order) == 1:
        rows = _hq(f"""SELECT count(*), max_by(n, CAST(s AS BIGINT) * 4194304 - n, {int(k)}) FROM
                       (SELECT ns >> 16 AS n, ns & 65535 AS s FROM {src} WHERE term = ?)""", order)
        total, top = rows[0]
        return list(top or []), total, order
    ctes, params = [], []
    for i, w in enumerate(order):
        semi = "" if i == 0 else " AND n IN (SELECT n FROM t0)"
        ctes.append(f"t{i} AS (SELECT ns >> 16 AS n, ns & 65535 AS s FROM {src} WHERE term = ?{semi})")
        params.append(w)
    frm = "t0" + "".join(f" JOIN t{i} USING (n)" for i in range(1, len(order)))
    expr = " + ".join(f"CAST(t{i}.s AS BIGINT)" for i in range(len(order)))
    rows = _hq(f"WITH {', '.join(ctes)} SELECT n, count(*) OVER () FROM (SELECT n, {expr} AS score FROM {frm}) "
               f"ORDER BY score DESC, n LIMIT {int(k)}", params)
    return [r[0] for r in rows], (rows[0][1] if rows else 0), order


def _cards(ns: list[int]) -> dict[int, dict]:
    """n -> card, one query: the card row of document n is row n of cards.parquet, so only the row groups holding
    these rows are read, and each holds one column."""
    if not ns:
        return {}
    inl = ",".join(str(int(n)) for n in sorted(set(ns)))
    out = {}
    for rn, card in _hq(f"SELECT file_row_number, card FROM {_src('cards', True)} WHERE file_row_number IN ({inl})"):
        f = card.split(US)
        out[rn] = {"doc_id": f[0], "source": f[1], "doc_type": f[2], "date": f[3], "parts": int(f[4]), "start": int(f[5]),
                   "title": f[6], "opening": f[7]}
    return out


def _texts(cards: dict[int, dict], ns: list[int], max_part: int) -> dict[int, str]:
    """n -> first max_part parts joined, one query: a document's parts are consecutive train rows from `start`."""
    ranges = [(n, cards[n]["start"], cards[n]["start"] + min(cards[n]["parts"], max_part) - 1) for n in ns if cards[n]["parts"]]
    if not ranges:
        return {}
    cond = " OR ".join(f"file_row_number BETWEEN {a} AND {b}" for _, a, b in ranges)
    rows = _hq(f"SELECT file_row_number, text FROM {_src('train', True)} WHERE {cond} ORDER BY file_row_number")
    out: dict[int, list[str]] = {}
    for rn, text in rows:
        for n, a, b in ranges:
            if a <= rn <= b:
                out.setdefault(n, []).append(text)
                break
    return {n: " ".join(v) for n, v in out.items()}


def _has_phrase(text: str, phrase: list[str]) -> bool:
    return " " + " ".join(phrase) + " " in " " + " ".join(_tokens(text)) + " "


def _search_index(terms: list[tuple[str, bool]], limit: int):
    """(total, exact, rows, with_all_words, used): rows = (card, text-for-snippet); for a quoted phrase, total counts the
    checked documents that contain it, out of with_all_words containing all its words; used = the words searched on."""
    words, phrases = [], []
    for t, quoted in terms:
        ws = _tokens(t)
        words += ws
        if quoted and len(ws) > 1:
            phrases.append(ws)
    words = sorted(set(words))
    if not words:
        raise ValueError("Tell me what to search for in the Epstein files (words of two or more letters).")
    order, total_all, used = _ranked(words, TOP_POOL if phrases else limit)
    if not order:
        return 0, True, [], 0, used
    if not phrases:
        cards = _cards(order)
        return total_all, True, [(cards[n], "") for n in order if n in cards], total_all, used
    # consecutive words of a quoted phrase must all be present (the word index); then the text of the best-ranked
    # candidates (first PHRASE_MAX_PARTS parts of each) is checked for the words in order.
    check = order[:MAX_PHRASE_DOCS]
    cards = _cards(check)
    texts = _texts(cards, check, PHRASE_MAX_PARTS)
    exact = len(check) == total_all and all(cards[n]["parts"] <= PHRASE_MAX_PARTS for n in check)
    hits = [n for n in check if n in texts and all(_has_phrase(texts[n], ph) for ph in phrases)]
    return len(hits), exact, [(cards[n], texts[n]) for n in hits[:limit]], total_all, used


def _search(query: str, limit: int) -> str:
    q = (query or "").strip()
    if not q:
        raise ValueError("Tell me what to search for in the Epstein files.")
    if len(q) > 200:
        raise ValueError("That search is too long; use a few words.")
    limit = int(limit)
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
    terms = _terms(q)
    if not terms:
        raise ValueError("Tell me what to search for in the Epstein files.")
    _start_call()
    total, exact, rows, with_all, used = _search_index(terms, limit)
    shown = q.strip('"\u201c\u201d').strip() or q
    if not rows:
        more = "" if exact else (f" among the best-ranked documents I checked ({with_all} contain all its words, so the "
                                 "phrase may still be in others)")
        return f'No document in the official Epstein releases matches "{shown}"{more}. {NOTE}'
    plural = "s" if total != 1 else ""
    cnt = f"{total} document{plural} match" if exact else f"at least {total} document{plural} match"
    head = (f'Epstein files (official releases): {cnt} "{shown}"'
            + ("" if exact else f" ({with_all} contain all its words; I checked the best-ranked)"))
    lines = [head + (f", best {len(rows)}:" if total > len(rows) else ":")]
    words = [t for t, _ in terms]
    for i, (c, text) in enumerate(rows, 1):
        note(c["doc_id"])
        title = _snip(c["title"], 50) or "(untitled)"
        meta = ", ".join(x for x in (c["source"], c["date"]) if x)
        snip = _snippet(text, words) if text.strip() else (_snip(c["opening"], 70) if c["opening"] else "(no extracted text)")
        lines.append(f"{i}. {title} ({c['doc_id']}) [{meta}] - {snip}")
    lines.append(f"Overview: epstein_read(doc_id=ID, part=0); text: part=1, 2, ... {NOTE}")
    return _fit(lines, ())


def _lookup(doc_id: str):
    did = re.sub(r"\s+", "", doc_id or "")
    if not did:
        raise ValueError("Tell me which document to read (an id from epstein_search, e.g. EFTA00001234).")
    rows = _hq(f"SELECT rec FROM {_src('keys')} WHERE doc_key = ?", [did.upper()])
    if not rows:
        raise ValueError(f"There is no document {did} in the official Epstein releases I hold. Use an id from epstein_search "
                         "(documents the DOJ withdrew or re-redacted are left out).")
    n, start, parts, doc, source = rows[0][0].split(US)
    return int(n), int(start), int(parts), doc, source


def _read(doc_id: str, part: int) -> str:
    p = int(part)
    if p < 0:
        raise ValueError("part must be 0 (overview) or 1 or more")
    _start_call()
    n, start, nparts, doc, source = _lookup(doc_id)
    note(doc)
    if p == 0:
        c = _cards([n])[n]
        facts = [x for x in (source, c["doc_type"], f"dated {c['date']}" if c["date"] else None) if x]
        lines = [f"Epstein files document: {_snip(c['title'], 100) or doc} ({doc}). " + ", ".join(facts) + "."]
        if nparts:
            lines.append(f"Opening: {_snip(c['opening'], 160)}")
            lines.append(f"Full text: epstein_read(doc_id='{doc}', part=1), {nparts} part{'s' if nparts != 1 else ''}.")
        else:
            lines.append("This document has no extracted text (it may be an image-only scan or a fully redacted page).")
        lines.append(NOTE)
        return _fit(lines, ("Opening: ",))
    if not nparts:
        raise RuntimeError(f"Document {doc} has no extracted text (it may be an image-only scan or a fully redacted page).")
    if p > nparts:
        raise ValueError(f"part {p} out of range: this document has parts 1 to {nparts}")
    got = _hq(f"SELECT n, part, text FROM {_src('train', True)} WHERE file_row_number = ?", [start + p - 1])
    if not got or got[0][0] != n or got[0][1] != p:
        raise RuntimeError(f"Part {p} of {doc} is missing or misplaced in the dataset (row {start + p - 1}).")
    body = re.sub(r"[ \t]*\n[ \t]*", "\n", got[0][2]).strip()
    left = nparts - p
    nxt = (f"{left} part{'s' if left != 1 else ''} left: epstein_read(doc_id='{doc}', part={p + 1})" if left
           else "end of document")
    return f"{doc} ({source}). Part {p} of {nparts}:\n{body}\nNext: {nxt}"


@mcp.tool(name="epstein_search", description=(
    "Search the official, redacted Epstein files (US DOJ releases, House Oversight records, unsealed Giuffre v. Maxwell "
    "filings). Use it for questions about Epstein, Maxwell, flight logs, emails, depositions or financial records. Words or "
    "\"a phrase\". Each hit gives a title, source, date, id and snippet; open it with epstein_read(doc_id=ID). "
    "Being named in these files does not imply wrongdoing."))
@logged(log)
def epstein_search(query: str, limit: int = 3) -> str:
    return _search(query, limit)


@mcp.tool(name="epstein_read", description=(
    "Read one Epstein files document by its id from epstein_search. part=0 is an overview (title, source, date, opening); "
    "part=1, 2, 3... reads the text in short parts and says how many parts are left. Being named does not imply wrongdoing."))
@logged(log)
def epstein_read(doc_id: str, part: int = 0) -> str:
    return _read(doc_id, part)


def _warm() -> None:
    """Right after start-up, read the revision and the footers (and the row group statistics) into DuckDB's caches, so the
    first real search does not pay for them (about 5 s from the bridge). Only a head start: a failure here is logged, and a
    real call that needs the dataset still fails loudly on its own."""
    try:
        _rowgroup_spans()
        for name in ("cards", "keys", "train"):
            _hq(f"SELECT 1 FROM {_src(name)} LIMIT 0")
    except Exception as e:  # noqa: BLE001 - warm-up only
        log.warning(f"warm-up skipped: {type(e).__name__}: {str(e)[:160]}")


if not LOCAL_DIR:
    threading.Thread(target=_warm, name="epstein-warm", daemon=True).start()
