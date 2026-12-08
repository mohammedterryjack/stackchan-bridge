"""Epstein files MCP: epstein_search(query, limit) and epstein_read(doc_id, part).

Official, redacted public releases only (US DOJ Epstein Library Data Sets 1-12, the DOJ records released by the House
Oversight Committee in Sep 2025, House Oversight estate records, unsealed Giuffre v. Maxwell filings), held in the
Hugging Face dataset mohammedtj/epstein-files and read live from the pinned dataset revision; nothing is kept on the bridge
except a 0.7 MB layout table. From the bridge every HTTP read costs about 1 s, so a lookup is built from a few small,
parallel range reads of known byte ranges (no scan, no query planner):
  data/layout.bin     counts, bm25 constants and the byte offset of every bucket of the three files below
  data/postings.bin   word index: bucket = crc32(word) % 65536, one zlib block per bucket (~8 KB). A word's entry holds its
                      document frequency and its postings: n (document number, delta coded) and s (bm25 score of the word in
                      that document, precomputed). A word in at most 131,072 documents keeps every posting (exact AND);
                      the 177 commoner words keep only their 4,000 best-scoring ones (they only rank, never filter)
  data/cards.bin      zlib shards of 1,024 document cards (doc_id, source, type, date, parts, start, title, opening) by n
  data/keys.bin       zlib buckets of cards by crc32(UPPER doc_id): an id lookup is one read and gives the whole card
  data/text.bin       the text in ~700-character parts, in (n, part) order, as zlib blocks of 32 parts; a document's first
                      part is row `start`, so a part is one block read (the same rows are data/train.parquet)
  data/docs.parquet   one row per document (not read by the tool, kept for anyone using the dataset)
A search is one round of parallel posting reads, then one round of parallel card reads; a read is one key read, then one
text read. Slow or unreachable answers are spoken errors, never a fallback.
Being named in these files does not imply wrongdoing."""
from __future__ import annotations

import array
import heapq
import json
import os
import re
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor
from itertools import accumulate

import hf_data

from app import mcp
from mcp_tool_log import get_logger, logged, note

log = get_logger("EPSTEIN")

REPO = os.environ.get("EPSTEIN_HF_REPO", "mohammedtj/epstein-files")
LOCAL_DIR = os.environ.get("EPSTEIN_LOCAL_DIR", "")  # tests only: a staged copy of data/*
MAX_LIMIT = 5
PHRASE_DOCS = 6  # of the best-ranked documents, how many have their text read and checked for a quoted phrase
PHRASE_MAX_PARTS = 20  # only the first 20 parts (about 14,000 chars) of each are checked
CALL_BUDGET_S = 7.6  # the pipe gives a tool 8 s: later reads get only what is left, and fail loudly when nothing is
REQ_TIMEOUT_S = 4.0  # one range read
REPLY_MAX = 980  # mcp_pipe splits replies over 1000 chars into more_text pages; stay under it
STOPWORD_FRAC = 0.64  # a word in at least this share of all documents (to, the, and, of) carries no search by itself
NOTE = "Being named in these files does not imply wrongdoing."
US, RS, GS = "\x1f", "\x1e", "\x1d"
SLOW = ("The Epstein files dataset on Hugging Face was too slow to finish this lookup in time. Try again "
        "(the second try is usually quicker).")
UNREACHABLE = "I can't reach the Epstein files dataset on Hugging Face right now. Try again in a minute."

_rev: str | None = None
_rev_lock = threading.Lock()
_PHRASE = re.compile(r'"([^"]*)"|\u201c([^\u201d]*)\u201d|(\S+)')
_TOK = re.compile(r"[^\W_]+")
if sys.byteorder != "little":  # the binary files hold little-endian arrays
    raise RuntimeError("epstein_server needs a little-endian machine")


# ---------------------------------------------------------------- remote dataset: pinned revision, range reads
def _revision() -> str:
    global _rev
    with _rev_lock:
        if _rev is None:
            try:
                _rev = hf_data.hf_revision(REPO)
            except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
                log.error(f"{REPO}: revision lookup failed: {type(e).__name__}: {str(e)[:200]}")
                raise RuntimeError(UNREACHABLE) from e
        return _rev


def _deadline() -> float:
    return time.monotonic() + CALL_BUDGET_S


def _left(dl: float) -> float:
    left = dl - time.monotonic()
    if left < 0.4:
        raise TimeoutError(SLOW)
    return left


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):  # the 302 to the CDN is read by hand, so its signed URL can be reused
        return None


_opener = urllib.request.build_opener(_NoRedirect)
_direct: dict[tuple[str, str], tuple[str, float]] = {}  # (repo, file) -> (signed CDN url, time)
DIRECT_TTL_S = 900


def _range_once(name: str, a: int, b: int, timeout: float) -> bytes:
    """Bytes a..b (inclusive) of data/<name> at the pinned revision."""
    hit = _direct.get((REPO, name))
    use_direct = hit is not None and time.monotonic() - hit[1] < DIRECT_TTL_S
    url = hit[0] if use_direct else f"https://huggingface.co/datasets/{REPO}/resolve/{_revision()}/data/{name}"
    for _ in range(3):
        req = urllib.request.Request(url, headers={"Range": f"bytes={a}-{b}"})
        try:
            with _opener.open(req, timeout=timeout) as r:
                if r.status != 206 and not (r.status == 200 and a == 0):
                    raise RuntimeError(f"{name}: the server ignored the byte range (status {r.status})")
                data = r.read(b - a + 2)
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308) and e.headers.get("Location"):
                url = urllib.request.urljoin(url, e.headers["Location"])
                _direct[(REPO, name)] = (url, time.monotonic())
                use_direct = True
                continue
            if use_direct and e.code in (400, 401, 403, 404, 410):  # signed link expired: ask the hub again
                _direct.pop((REPO, name), None)
                url, use_direct = f"https://huggingface.co/datasets/{REPO}/resolve/{_revision()}/data/{name}", False
                continue
            if e.code == 404:
                raise RuntimeError(f"The Epstein files dataset has no data/{name} at revision {_revision()[:8]}.") from e
            raise
        return data
    raise RuntimeError(f"{name}: too many redirects")


def _range(name: str, a: int, b: int, dl: float, exact: bool = True) -> bytes:
    """Bytes a..b of a dataset file: a local copy in tests, else range reads (one retry if time allows)."""
    if LOCAL_DIR:
        with open(os.path.join(LOCAL_DIR, name), "rb") as f:
            f.seek(a)
            data = f.read(b - a + 1)
    else:
        for attempt in (1, 2):
            left = _left(dl)
            try:
                data = _range_once(name, a, b, min(REQ_TIMEOUT_S, left))
                break
            except (socket.timeout, TimeoutError):
                if attempt == 2 or dl - time.monotonic() < 1.5:
                    raise TimeoutError(SLOW) from None
            except (urllib.error.URLError, ConnectionError, OSError) as e:
                if attempt == 2 or dl - time.monotonic() < 1.5:
                    log.error(f"{REPO}: {name} {a}-{b}: {type(e).__name__}: {str(e)[:200]}")
                    raise RuntimeError(UNREACHABLE) from e
    if exact and len(data) != b - a + 1:
        raise RuntimeError(f"{name}: expected {b - a + 1} bytes at {a}, got {len(data)}")
    return data


_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="epstein")


def _parallel(fn, items: list):
    """[fn(item) ...] with the items running at the same time; the first error is raised."""
    futs = [_pool.submit(fn, x) for x in items]
    return [f.result() for f in futs]


# ---------------------------------------------------------------- layout and the three binary files
_layout: dict | None = None
_layout_repo = ""
_layout_lock = threading.Lock()


def _lay(dl: float) -> dict:
    global _layout, _layout_repo
    with _layout_lock:
        if _layout is None or _layout_repo != REPO:
            raw = _range("layout.bin", 0, 4_000_000, dl, exact=False)
            if raw[:4] != b"EPL7":
                raise RuntimeError("The Epstein files dataset layout.bin is not the expected version.")
            (jl,) = struct.unpack("<I", raw[4:8])
            meta = json.loads(raw[8:8 + jl])
            pos = 8 + jl
            for key, count in (("post_offs", meta["post_buckets"] + 1), ("key_offs", meta["key_buckets"] + 1),
                               ("card_offs", meta["card_shards"] + 1), ("text_offs", meta["text_blocks"] + 1)):
                arr = array.array("Q")
                arr.frombytes(raw[pos:pos + 8 * count])
                if len(arr) != count:
                    raise RuntimeError("The Epstein files dataset layout.bin is cut short.")
                meta[key] = arr
                pos += 8 * count
            _layout, _layout_repo = meta, REPO
        return _layout


def _block(name: str, offs, i: int, dl: float) -> bytes:
    data = zlib.decompress(_range(name, offs[i], offs[i + 1] - 1, dl))
    return data


def _posting(word: str, dl: float):
    """(df, cnt, ns, ss) of a word, or None when it is not in the index. ns = ascending document numbers, ss = bm25 scores."""
    lay = _lay(dl)
    raw = _block("postings.bin", lay["post_offs"], zlib.crc32(word.encode()) % lay["post_buckets"], dl)
    (nent,) = struct.unpack_from("<I", raw, 0)
    pos, want, ents = 4, word.encode(), []
    for _ in range(nent):
        tl = raw[pos]
        term = raw[pos + 1:pos + 1 + tl]
        df, cnt = struct.unpack_from("<II", raw, pos + 1 + tl)
        pos += 1 + tl + 8
        ents.append((term, df, cnt))
    off = pos
    for term, df, cnt in ents:
        if term == want:
            d = array.array("I")
            d.frombytes(raw[off:off + 4 * cnt])
            s = array.array("H")
            s.frombytes(raw[off + 4 * cnt:off + 6 * cnt])
            return df, cnt, list(accumulate(d)), s
        off += 6 * cnt
    return None


def _card_fields(card: str, n: int) -> dict:
    f = card.split(US)
    return {"n": n, "doc_id": f[0], "source": f[1], "doc_type": f[2], "date": f[3], "parts": int(f[4]), "start": int(f[5]),
            "title": f[6], "opening": f[7]}


def _cards(ns: list[int], dl: float) -> dict[int, dict]:
    """n -> card: one 1,024-card shard read per distinct shard, all at the same time."""
    if not ns:
        return {}
    lay = _lay(dl)
    size = lay["card_shard"]
    shards = sorted({n // size for n in ns})
    blocks = dict(zip(shards, _parallel(lambda i: _block("cards.bin", lay["card_offs"], i, dl), shards)))
    out = {}
    for n in ns:
        out[n] = _card_fields(blocks[n // size].decode().split(RS)[n % size], n)
    return out


def _lookup(doc_id: str, dl: float) -> dict:
    """The card (with n) of a document id, one key bucket read."""
    did = re.sub(r"\s+", "", doc_id or "")
    if not did:
        raise ValueError("Tell me which document to read (an id from epstein_search, e.g. EFTA00001234).")
    key = did.upper()
    lay = _lay(dl)
    text = _block("keys.bin", lay["key_offs"], zlib.crc32(key.encode()) % lay["key_buckets"], dl).decode()
    pre = key + GS
    for rec in text.split(RS):
        if rec.startswith(pre):
            n, card = rec[len(pre):].split(US, 1)
            return _card_fields(card, int(n))
    raise ValueError(f"There is no document {did} in the official Epstein releases I hold. Use an id from epstein_search "
                     "(documents the DOJ withdrew or re-redacted are left out).")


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


# ---------------------------------------------------------------- ranking
def _rank(words: list[str], k: int, dl: float):
    """(top, total, hard, soft, left_out): the best k document numbers and how many documents contain every hard word.
    Words in at most 131,072 documents are hard (their whole posting list is read, so the AND is exact); the commoner
    ones are soft: only their 4,000 best-scoring postings exist, so they rank the hard words' documents and never filter
    them. If every word is soft, the documents in all the soft lists are ranked (total is then None: not a count). A word
    missing from the index gives no documents."""
    lay = _lay(dl)
    got = _parallel(lambda w: _posting(w, dl), words)
    info = dict(zip(words, got))
    if any(v is None for v in info.values()):
        return [], 0, words, [], []
    stops = [w for w in words if info[w][0] >= STOPWORD_FRAC * lay["n_docs"]]
    if len(stops) == len(words):
        raise ValueError(f"{'That is' if len(words) == 1 else 'Those are'} too common in the Epstein files to search on "
                         f"({', '.join(words)}). Add a name, a place or a date.")
    words = [w for w in words if w not in stops]  # to, the, and, of... carry no search: left out when other words remain
    hard = sorted((w for w in words if info[w][0] == info[w][1]), key=lambda w: (info[w][0], w))
    soft = [w for w in words if w not in hard]
    if hard:
        _, _, ns, ss = info[hard[0]]
        cand = dict(zip(ns, ss))
        for w in hard[1:]:
            _, _, ns, ss = info[w]
            other = dict(zip(ns, ss))
            cand = {n: sc + other[n] for n, sc in cand.items() if n in other}
            if not cand:
                break
        total = len(cand)
        for w in soft:  # a soft word only adds its score where the document is among its best postings
            _, _, ns, ss = info[w]
            other = dict(zip(ns, ss))
            cand = {n: sc + other.get(n, 0) for n, sc in cand.items()}
        top = heapq.nlargest(k, cand.items(), key=lambda kv: (kv[1], -kv[0]))
        return [n for n, _ in top], total, hard, soft, stops
    # all soft
    _, _, ns, ss = info[soft[0]]
    cand = dict(zip(ns, ss))
    for w in soft[1:]:
        _, _, ns, ss = info[w]
        other = dict(zip(ns, ss))
        cand = {n: sc + other[n] for n, sc in cand.items() if n in other}
    if not cand:
        raise ValueError(f"No document among the best matches for {', '.join(soft)} holds all of them, and they are very "
                         "common. Add a name, a place or a date.")
    top = heapq.nlargest(k, cand.items(), key=lambda kv: (kv[1], -kv[0]))
    return [n for n, _ in top], (info[soft[0]][0] if len(soft) == 1 else None), hard, soft, stops


def _rows(a: int, b: int, dl: float) -> list[tuple[int, int, str]]:
    """(n, part, text) of text rows a..b: one read per 32-row block, all at the same time."""
    lay = _lay(dl)
    size = lay["text_block_rows"]
    blocks = list(range(a // size, b // size + 1))
    out = []
    for i, raw in zip(blocks, _parallel(lambda i: _block("text.bin", lay["text_offs"], i, dl), blocks)):
        pos, r = 0, i * size
        while pos < len(raw):
            n, part, ln = struct.unpack_from("<III", raw, pos)
            if a <= r <= b:
                out.append((n, part, raw[pos + 12:pos + 12 + ln].decode()))
            pos += 12 + ln
            r += 1
    return out


def _text(card: dict, max_part: int, dl: float) -> str:
    a = card["start"]
    return " ".join(t for _, _, t in _rows(a, a + min(card["parts"], max_part) - 1, dl))


def _has_phrase(text: str, phrase: list[str]) -> bool:
    return " " + " ".join(phrase) + " " in " " + " ".join(_tokens(text)) + " "


def _search_index(terms: list[tuple[str, bool]], limit: int, dl: float):
    """(total, exact, rows, with_all, hard, soft): rows = (card, text-for-snippet); for a quoted phrase, total counts the
    checked documents that contain it, out of with_all containing all its words."""
    words, phrases = [], []
    for t, quoted in terms:
        ws = _tokens(t)
        words += ws
        if quoted and len(ws) > 1:
            phrases.append(ws)
    words = sorted(set(words))
    if not words:
        raise ValueError("Tell me what to search for in the Epstein files (words of two or more letters).")
    top, total_all, hard, soft, stops = _rank(words, PHRASE_DOCS if phrases else limit, dl)
    if not top:
        return 0, True, [], 0, hard, soft, stops
    cards = _cards(top, dl)
    if not phrases:
        return total_all, True, [(cards[n], "") for n in top], total_all, hard, soft, stops
    texts = dict(zip(top, _parallel(lambda n: _text(cards[n], PHRASE_MAX_PARTS, dl), top)))
    exact = total_all is not None and len(top) == total_all and all(cards[n]["parts"] <= PHRASE_MAX_PARTS for n in top)
    hits = [n for n in top if all(_has_phrase(texts[n], ph) for ph in phrases)]
    return len(hits), exact, [(cards[n], texts[n]) for n in hits[:limit]], total_all, hard, soft, stops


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
    dl = _deadline()
    total, exact, rows, with_all, hard, soft, stops = _search_index(terms, limit, dl)
    shown = q.strip('"\u201c\u201d').strip() or q
    phrased = any(quoted and len(_tokens(t)) > 1 for t, quoted in terms)
    if not rows:
        more = "" if exact else (f" among the best-ranked documents I checked ({with_all} contain all its words, so the "
                                 "phrase may still be in others)" if with_all else " among the best-ranked documents I checked")
        return f'No document in the official Epstein releases matches "{shown}"{more}. {NOTE}'
    plural = "s" if total != 1 else ""
    if phrased:
        cnt = f"{total} document{plural} match" if exact else f"at least {total} document{plural} match"
        checked = (f" ({with_all} contain all its words; I checked the best-ranked)" if with_all is not None
                   else " (I checked the best-ranked)")
        head = f'Epstein files (official releases): {cnt} "{shown}"{"" if exact else checked}'
    elif total is None:
        head = (f'Epstein files (official releases): best matches for "{shown}" - these words are all very common, so this is '
                "the best-ranked, not a count")
    elif soft and hard:
        head = (f'Epstein files (official releases): {total} document{plural} contain {", ".join(repr(w) for w in hard)}; '
                f'{", ".join(soft)} {"is" if len(soft) == 1 else "are"} very common, so only ranks them')
    else:
        head = f'Epstein files (official releases): {total} document{plural} match "{shown}"'
    if stops:
        head += f" (ignoring {', '.join(stops)})"
    lines = [head + (f", best {len(rows)}:" if (total is None or total > len(rows)) else ":")]
    words = [t for t, _ in terms]
    for i, (c, text) in enumerate(rows, 1):
        note(c["doc_id"])
        title = _snip(c["title"], 50) or "(untitled)"
        meta = ", ".join(x for x in (c["source"], c["date"]) if x)
        snip = _snippet(text, words) if text.strip() else (_snip(c["opening"], 70) if c["opening"] else "(no extracted text)")
        lines.append(f"{i}. {title} ({c['doc_id']}) [{meta}] - {snip}")
    lines.append(f"Overview: epstein_read(doc_id=ID, part=0); text: part=1, 2, ... {NOTE}")
    return _fit(lines, ())


def _read(doc_id: str, part: int) -> str:
    p = int(part)
    if p < 0:
        raise ValueError("part must be 0 (overview) or 1 or more")
    dl = _deadline()
    c = _lookup(doc_id, dl)
    doc, nparts, source = c["doc_id"], c["parts"], c["source"]
    note(doc)
    if p == 0:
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
    row = c["start"] + p - 1
    got = _rows(row, row, dl)
    if not got or got[0][0] != c["n"] or got[0][1] != p:
        raise RuntimeError(f"Part {p} of {doc} is missing or misplaced in the dataset (row {row}).")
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
    """Right after start-up, read the revision, the layout table and one byte of each file (so its signed CDN link is known), so
    the first real search pays for none of them. Only a head start: a failure is logged, and a real
    call that needs the dataset still fails loudly on its own."""
    try:
        dl = time.monotonic() + 30
        _lay(dl)
        _parallel(lambda nm: _range(nm, 0, 0, dl), ["postings.bin", "cards.bin", "keys.bin", "text.bin"])
    except Exception as e:  # noqa: BLE001 - warm-up only
        log.warning(f"warm-up skipped: {type(e).__name__}: {str(e)[:160]}")


if not LOCAL_DIR:
    threading.Thread(target=_warm, name="epstein-warm", daemon=True).start()
