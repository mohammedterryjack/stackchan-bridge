"""Declassified CIA files MCP: cia_files_search(query, limit) and cia_files_read(doc_id, part).

Two sources, each always named in the reply:
 1. The CIA's STARGATE collection (12,473 documents, 92,938 pages, including the Gateway Experience assessment
    CIA-RDP96-00788R001700210016-5): the Hugging Face dataset mohammedtj/cia-reading-room, pinned to the revision current at
    first use, read live with small parallel HTTP byte-range reads of known offsets (the Epstein-tools layout; no DuckDB):
      data/layout.bin    counts and the byte offset of every block below (0.36 MB, kept in memory after the first call)
      data/postings.bin  word and word-pair index: bucket = crc32(term) % 32768, one zlib block per bucket (~2 KB); each
                         posting has the document number and the precomputed bm25 score
      data/cards.bin     zlib shards of 64 document cards (id, title, date, pages, tokens, parts, text start, opening)
      data/keys.bin      zlib buckets of cards by crc32(UPPER doc_id): an id lookup is one ~3 KB read
      data/text.bin      the text in the ~700-character reading parts, zlib blocks of 16 parts (~5 KB): one part = one read
    A search is one round of parallel posting reads, then one round of parallel card reads; a read is one key read, then
    (for part >= 1) one text read. Nothing is kept on the bridge except the layout table.
 2. The whole CIA FOIA Electronic Reading Room (about 1.05 million documents): the Internet Archive's mirror collection
    'ciareadingroom'. cia.gov's own search and document/PDF URLs redirect to the reading-room home page for scripted
    clients, so the mirror is used. Its search covers titles and (patchily) text; a document's text is the mirror's OCR
    file (<id>_djvu.txt), fetched through stackchan_http with a 7-day disk cache. If a scan has no usable text layer the
    tool says so (it does not OCR live).
No silent fallbacks: if the Internet Archive fails, the reply says so; if both sources fail, it is a spoken error."""
from __future__ import annotations

import json
import zlib
import struct
import socket
import array
import os
import re
import math
import threading
from concurrent.futures import ThreadPoolExecutor
import time
import urllib.error
import urllib.request
import urllib.parse

import hf_data

import stackchan_http as sh
from app import mcp
from mcp_tool_log import get_logger, logged, note

log = get_logger("CIA")

MAX_LIMIT = 5
CARD_POOL = 12  # candidates (best by bm25) whose cards (titles, openings) are fetched for title ranking
PHRASE_MAX_PARTS = 40
COMMON_DF = 0.10  # a word in more than 10% of documents is 'common': rerank only
MAX_VERIFY = 60  # 3+ word phrases: best-ranked candidates whose text is checked for the whole phrase
PART_CHARS = 700
SNIPPET_CHARS = 70
REPLY_MAX = 980  # mcp_pipe splits replies over 1000 chars into more_text pages; stay under it
IA_SEARCH = "https://archive.org/advancedsearch.php"
IA_META = "https://archive.org/metadata/"
IA_DL = "https://archive.org/download/"
IA_PREFIX = "cia-readingroom-document-"
IA_TTL = 7 * 86400
BUDGET_S = 6.0


_PHRASE = re.compile(r'"([^"]*)"|“([^”]*)”|(\S+)')


def _terms(query: str) -> list[tuple[str, bool]]:
    """(term, quoted) pairs; quoted phrases stay phrases."""
    out = []
    for m in _PHRASE.finditer(query):
        quoted = m.group(1) is not None or m.group(2) is not None
        t = next(g for g in m.groups() if g is not None).strip()
        if re.search(r"\w", t):
            out.append((t, quoted))
    return out


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("\f", " ")).strip()


def _snip(text: str, n: int) -> str:
    text = _flat(text)
    return text if len(text) <= n else text[:n].rsplit(" ", 1)[0] + "..."


def _snippet(text: str, terms: list[str]) -> str:
    low = text.lower()
    pos = -1
    for t in terms + [w for t in terms for w in t.split()]:
        pos = low.find(t.lower())
        if pos >= 0:
            break
    start = 0 if pos < 0 else max(0, pos - SNIPPET_CHARS // 3)
    if start:
        sp = text.find(" ", start)
        start = sp + 1 if 0 <= sp < pos else start
    snip = _flat(text[start:start + SNIPPET_CHARS + 20])
    snip = snip if len(snip) <= SNIPPET_CHARS else snip[:SNIPPET_CHARS].rsplit(" ", 1)[0] + "..."
    return ("..." if start else "") + snip



def _title(t: str | None, doc_id: str) -> str:
    return t.strip() if t and t.strip() else f"(untitled) {doc_id}"


# ---------------------------------------------------------------- STARGATE on Hugging Face (book-tools pattern)
REPO = os.environ.get("CIA_HF_REPO", "mohammedtj/cia-reading-room")
_rev: str | None = None
_rev_lock = threading.Lock()
_TOK = re.compile(r"\w+")
SEP = "\x1f"




# ---------------------------------------------------------------- remote dataset: pinned revision, byte-range reads
CALL_BUDGET_S = 7.6   # the pipe gives a tool 8 s
REQ_TIMEOUT_S = 4.0
DOWN = "I can't reach the CIA STARGATE dataset on Hugging Face right now. Try again in a minute."
SLOW = "The CIA STARGATE dataset on Hugging Face was too slow to finish this lookup in time. Try again."
US, RS, GS = "\x1f", "\x1e", "\x1d"


def _revision() -> str:
    global _rev
    with _rev_lock:
        if _rev is None:
            try:
                _rev = hf_data.hf_revision(REPO)
            except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
                log.error(f"{REPO}: revision lookup failed: {type(e).__name__}: {str(e)[:200]}")
                raise RuntimeError(DOWN) from e
        return _rev


def _deadline() -> float:
    return time.monotonic() + CALL_BUDGET_S


def _left(dl: float) -> float:
    left = dl - time.monotonic()
    if left < 0.4:
        raise TimeoutError(SLOW)
    return left


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):  # the 302 to the CDN is followed by hand so the signed URL can be reused
        return None


_opener = urllib.request.build_opener(_NoRedirect)
_direct: dict[str, tuple[str, float]] = {}  # file -> (signed CDN url, time)
DIRECT_TTL_S = 900


def _range_once(name: str, a: int, b: int, timeout: float) -> bytes:
    """Bytes a..b (inclusive) of data/<name> at the pinned revision."""
    hit = _direct.get(name)
    use_direct = hit is not None and time.monotonic() - hit[1] < DIRECT_TTL_S
    url = hit[0] if use_direct else f"https://huggingface.co/datasets/{REPO}/resolve/{_revision()}/data/{name}"
    for _ in range(3):
        req = urllib.request.Request(url, headers={"Range": f"bytes={a}-{b}"})
        try:
            with _opener.open(req, timeout=timeout) as r:
                if r.status != 206 and not (r.status == 200 and a == 0):
                    raise RuntimeError(f"{name}: the server ignored the byte range (status {r.status})")
                return r.read(b - a + 2)
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308) and e.headers.get("Location"):
                url = urllib.request.urljoin(url, e.headers["Location"])
                _direct[name] = (url, time.monotonic())
                use_direct = True
                continue
            if use_direct and e.code in (400, 401, 403, 404, 410):
                _direct.pop(name, None)
                url, use_direct = f"https://huggingface.co/datasets/{REPO}/resolve/{_revision()}/data/{name}", False
                continue
            if e.code == 404:
                raise RuntimeError(f"The CIA STARGATE dataset has no data/{name} at revision {_revision()[:8]}.") from e
            raise
    raise RuntimeError(f"{name}: too many redirects")


def _range(name: str, a: int, b: int, dl: float, exact: bool = True) -> bytes:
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
                raise RuntimeError(DOWN) from e
    if exact and len(data) != b - a + 1:
        raise RuntimeError(f"{name}: expected {b - a + 1} bytes at {a}, got {len(data)}")
    return data


_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="cia")


def _parallel(fn, items: list):
    return [f.result() for f in [_pool.submit(fn, x) for x in items]]


_layout: dict | None = None
_layout_lock = threading.Lock()


def _lay(dl: float) -> dict:
    """The layout table (0.36 MB): counts and the byte offset of every block. Kept in memory after the first call."""
    global _layout
    with _layout_lock:
        if _layout is None:
            raw = _range("layout.bin", 0, 4_000_000, dl, exact=False)
            if raw[:4] != b"CIAL":
                raise RuntimeError("The CIA STARGATE dataset layout.bin is not the expected version.")
            (jl,) = struct.unpack("<I", raw[4:8])
            meta = json.loads(raw[8:8 + jl])
            pos = 8 + jl
            n = meta["n_docs"]
            for key, count in (("post_offs", meta["post_buckets"] + 1), ("key_offs", meta["key_buckets"] + 1),
                               ("card_offs", math.ceil(n / meta["card_shard"]) + 1),
                               ("text_offs", math.ceil(meta["text_rows"] / meta["text_block_rows"]) + 1)):
                arr = array.array("Q")
                arr.frombytes(raw[pos:pos + 8 * count])
                if len(arr) != count:
                    raise RuntimeError("The CIA STARGATE dataset layout.bin is cut short.")
                meta[key] = arr
                pos += 8 * count
            _layout = meta
        return _layout


def _block(name: str, offs, i: int, dl: float) -> bytes:
    return zlib.decompress(_range(name, offs[i], offs[i + 1] - 1, dl))


def _posting(term: str, dl: float):
    """(df, {n: bm25 score}) of a word or word pair, or None if it is not in the index. One ~2 KB bucket read."""
    lay = _lay(dl)
    raw = _block("postings.bin", lay["post_offs"], zlib.crc32(term.encode()) % lay["post_buckets"], dl)
    (nent,) = struct.unpack_from("<I", raw, 0)
    pos, want, ents = 4, term.encode(), []
    for _ in range(nent):
        tl = raw[pos]
        t = raw[pos + 1:pos + 1 + tl]
        df, cnt = struct.unpack_from("<II", raw, pos + 1 + tl)
        pos += 1 + tl + 8
        ents.append((t, df, cnt))
    off = pos
    scale = lay.get("score_scale", 1000)
    for t, df, cnt in ents:
        if t == want:
            d = array.array("I"); d.frombytes(raw[off:off + 4 * cnt])
            sc = array.array("H"); sc.frombytes(raw[off + 4 * cnt:off + 6 * cnt])
            out, acc = {}, 0
            for delta, s in zip(d, sc):
                acc += delta
                out[acc] = s / scale
            return df, out
        off += 6 * cnt
    return None


def _card_fields(card: str, n: int) -> dict:
    f = card.split(US)
    if len(f) != 8:
        raise RuntimeError(f"The CIA STARGATE dataset has an unexpected card format (document {n}).")
    return {"n": n, "doc_id": f[0], "title": f[1], "date": f[2], "pages": int(f[3]) if f[3] else None,
            "tokens": int(f[4] or 0), "parts": int(f[5] or 0), "start": int(f[6] or 0), "opening": f[7]}


def _cards(ns: list[int], dl: float) -> dict[int, dict]:
    """n -> card: one card shard (64 cards, ~8 KB) per distinct shard, all at the same time."""
    if not ns:
        return {}
    lay = _lay(dl)
    size = lay["card_shard"]
    shards = sorted({n // size for n in ns})
    blocks = dict(zip(shards, _parallel(lambda i: _block("cards.bin", lay["card_offs"], i, dl), shards)))
    out = {}
    for n in ns:
        recs = blocks[n // size].decode().split(RS)
        out[n] = _card_fields(recs[n % size], n)
    return out


def _lookup(did: str, dl: float) -> dict | None:
    """The card of a document id (one key bucket read, ~3 KB), or None if it is not in the STARGATE collection."""
    key = did.upper()
    lay = _lay(dl)
    text = _block("keys.bin", lay["key_offs"], zlib.crc32(key.encode()) % lay["key_buckets"], dl).decode()
    pre = key + GS
    for rec in text.split(RS):
        if rec.startswith(pre):
            n, card = rec[len(pre):].split(US, 1)
            return _card_fields(card, int(n))
    return None


def _rows(a: int, b: int, dl: float) -> list[tuple[int, int, int, int, str]]:
    """(n, part, page, total_pages, text) of text rows a..b: one read per 16-row block, all at the same time."""
    lay = _lay(dl)
    size = lay["text_block_rows"]
    blocks = list(range(a // size, b // size + 1))
    out = []
    for i, raw in zip(blocks, _parallel(lambda i: _block("text.bin", lay["text_offs"], i, dl), blocks)):
        pos, r = 0, i * size
        while pos < len(raw):
            n, part, pg, tpg, ln = struct.unpack_from("<IIIII", raw, pos)
            if a <= r <= b:
                out.append((n, part, pg, tpg, raw[pos + 20:pos + 20 + ln].decode()))
            pos += 20 + ln
            r += 1
    return out


def _tokens(s: str) -> list[str]:
    return _TOK.findall(s.lower())


def _local_search(terms: list[tuple[str, bool]], limit: int, dl: float) -> tuple[int, list[tuple], bool]:
    """STARGATE documents matching the query, via the hash-bucketed postings (one ~2 KB range read per word / word pair,
    in parallel), then the cards of the candidate hits (one ~8 KB shard read per 64-card shard, in parallel). Quoted
    phrases = consecutive words (bigrams; 3+ words are checked against the text of the best hits). Common words (in more
    than COMMON_DF of the documents) only add to the score: they never exclude a document and never cause a refusal.
    Ranked by how many query words appear in the title, then bm25 (precomputed per posting)."""
    units: list[str] = []
    words: list[str] = []
    phrases: list[list[str]] = []
    for t, quoted in terms:
        ws = _tokens(t)
        words += ws
        if quoted and len(ws) > 1:
            phrases.append(ws)
        else:
            units += ws
    if not units and not phrases:
        raise ValueError("Tell me what to search for in the CIA files.")
    big_keys = sorted({SEP.join(ph[i:i + 2]) for ph in phrases for i in range(len(ph) - 1)})
    unit_words = sorted(set(units))
    phrase_words = sorted({w for ph in phrases for w in ph})
    keys = sorted(set(unit_words) | set(phrase_words) | set(big_keys))
    lay = _lay(dl)
    got = dict(zip(keys, _parallel(lambda k: _posting(k, dl), keys)))
    n_docs = lay["n_docs"]
    rare = [w for w in unit_words if got[w] is not None and got[w][0] <= COMMON_DF * n_docs]
    required_units = rare if rare else unit_words
    sets: list[set[int]] = []
    for k in required_units + big_keys:
        if got[k] is None:
            return 0, [], True
        sets.append(set(got[k][1]))
    cands = set.intersection(*sets) if sets else set()
    if not cands:
        return 0, [], True
    qw = sorted(set(words))
    score = {}
    for n in cands:
        s = 0.0
        for w in qw:
            g = got.get(w)
            if g is not None:
                s += g[1].get(n, 0.0)
        score[n] = s
    order = sorted(cands, key=lambda n: (-score[n], n))
    pool_n = order[:CARD_POOL]
    cards = _cards(pool_n, dl)
    ranked = sorted(pool_n, key=lambda n: (-sum(1 for w in qw if w in (cards[n]["title"] or "").lower()), -score[n], n))
    exact = True  # the candidate count from the postings is exact
    long_phrases = [ph for ph in phrases if len(ph) > 2]
    if long_phrases:
        exact = len(order) <= min(MAX_VERIFY, CARD_POOL)
        check = ranked[:MAX_VERIFY]
        texts = dict(zip(check, _parallel(lambda n: _doc_text(cards[n], PHRASE_MAX_PARTS, dl), check)))
        ranked = [n for n in check
                  if all(" " + " ".join(ph) + " " in " " + " ".join(_tokens((cards[n]["title"] or "") + "\n" + texts[n])) + " "
                         for ph in long_phrases)]
        total = len(ranked)
    else:
        total = len(order)
    top = [cards[n] for n in ranked[:limit]]
    return total, [(c["doc_id"], c["title"], c["date"], c["pages"], c["opening"] or "") for c in top], exact


def _doc_text(card: dict, max_parts: int, dl: float) -> str:
    if not card["parts"]:
        return ""
    a = card["start"]
    return " ".join(t for _, _, _, _, t in _rows(a, a + min(card["parts"], max_parts) - 1, dl))


# ---------------------------------------------------------------- Internet Archive mirror of the reading room
def _lucene(terms: list[tuple[str, bool]]) -> str:
    parts = []
    for t, quoted in terms:
        t = re.sub(r'[+\-!(){}\[\]^"~*?:\\/&|]', " ", t)
        t = re.sub(r"\s+", " ", t).strip()
        if t:
            parts.append(f'"{t}"' if (quoted or " " in t) else t)
    if not parts:
        raise ValueError("Tell me what to search for in the CIA files.")
    q = " AND ".join(parts)
    return f"collection:ciareadingroom AND (title:({q}) OR text:({q}))"


def _ia_doc_id(identifier: str) -> str:
    d = identifier[len(IA_PREFIX):] if identifier.startswith(IA_PREFIX) else identifier
    return d.upper()


def _ia_title(title: str | None) -> str:
    return re.sub(r"^CIA Reading Room [^:]+:\s*", "", title or "").strip()


def _ia_search(terms, limit: int, deadline: float) -> tuple[int, list[dict]]:
    params = {"q": _lucene(terms), "fl[]": ["identifier", "title", "date"], "rows": str(limit + 5), "output": "json"}
    r = sh.get(IA_SEARCH, params=params, ttl=IA_TTL, deadline=deadline)
    try:
        d = r.json()["response"]
        return int(d["numFound"]), list(d["docs"])
    except (ValueError, KeyError, TypeError) as e:
        raise RuntimeError("The Internet Archive's CIA reading room search returned something unexpected.") from e


def _ia_identifier(doc_id: str) -> str:
    d = doc_id.strip()
    if d.lower().startswith(IA_PREFIX):
        d = d[len(IA_PREFIX):]
    return IA_PREFIX + d.lower()


def _ia_meta(identifier: str, deadline: float) -> dict:
    # /metadata/<id>/files lists the item's files; an unknown id answers {"error": ...} (HTTP 200)
    r = sh.get(IA_META + urllib.parse.quote(identifier) + "/files", ttl=IA_TTL, deadline=deadline, ok_status=(404,))
    if r.status_code == 404:
        return {}
    try:
        d = r.json() or {}
    except ValueError as e:
        raise RuntimeError("The Internet Archive returned unexpected metadata for this CIA document.") from e
    return d


def _ia_text(identifier: str, meta: dict, deadline: float) -> str | None:
    """The mirror's OCR text, or None if the item has no text file."""
    names = [f.get("name", "") for f in meta.get("files", [])]
    txt = [n for n in names if n.endswith("_djvu.txt")]
    if not txt:
        return None
    r = sh.get(IA_DL + urllib.parse.quote(identifier) + "/" + urllib.parse.quote(txt[0]), ttl=IA_TTL, deadline=deadline,
               ok_status=(404,))
    if r.status_code == 404:
        return None
    return r.content.decode("utf-8", "replace")


def _usable(text: str | None) -> bool:
    """A scan with no usable text layer: almost no real words (3+ letters) in the OCR output."""
    if not text:
        return False
    words = re.findall(r"[A-Za-z]{3,}", text)
    return len(words) >= 20 and sum(len(w) for w in words) >= 0.25 * len(text)


# ---------------------------------------------------------------- parts
def _parts(text: str) -> list[tuple[int, int]]:
    """(start, end) offsets of ~PART_CHARS parts, cut at whitespace."""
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


def _page_of(text: str, offset: int) -> tuple[int, int]:
    pages = text.count("\f") + 1
    return text.count("\f", 0, offset) + 1, pages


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


# ---------------------------------------------------------------- search
def _search(query: str, limit: int) -> str:
    q = (query or "").strip()
    shown = q.strip('"“”').strip() or q
    if not q:
        raise ValueError("Tell me what to search for in the CIA files.")
    if len(q) > 200:
        raise ValueError("That search is too long; use a few words.")
    limit = int(limit)
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
    terms = _terms(q)
    if not terms:
        raise ValueError("Tell me what to search for in the CIA files.")
    deadline = time.monotonic() + BUDGET_S

    # The Hugging Face lookups (postings, document metadata) and the Internet Archive search run side by side, so a
    # search costs about one remote round trip, not three (the bridge kills any tool call after 8 s).
    pool = ThreadPoolExecutor(max_workers=2)
    ia_future = pool.submit(_ia_search, terms, limit, deadline)
    local_err = None
    total_local, local, exact = 0, [], True
    try:
        total_local, local, exact = _local_search(terms, limit, deadline)
        texts = {r[0]: r[4] for r in local}
    except Exception as e:
        local_err = str(e) or type(e).__name__

    ia_err = None
    total_ia, ia = 0, []
    try:
        total_ia, ia = ia_future.result()
    except Exception as e:
        ia_err = str(e) or type(e).__name__
        log.error(f"IA search failed: {type(e).__name__}: {e}")
    pool.shutdown(wait=False)

    if local_err and ia_err:
        raise RuntimeError(f"{local_err} Also, the Internet Archive's copy of the CIA reading room didn't answer.")

    words = [t for t, _ in terms]
    lines = []
    seen = set()
    n = 0
    if not local_err:
        cnt = f"{total_local}" if exact else f"at least {total_local}"
        head = f'STARGATE collection (full text, Hugging Face): {cnt} document{"s" if total_local != 1 or not exact else ""} {"match" if total_local != 1 or not exact else "matches"} "{shown}"'
        lines.append(head + (f", best {len(local)}:" if total_local > len(local) else (":" if local else ".")))
        for doc_id, title, date, pages, _ in local:
            n += 1
            seen.add(doc_id.upper())
            meta = ", ".join(x for x in (date, f"{pages} page{'s' if pages != 1 else ''}") if x)
            note(doc_id)
            lines.append(f"{n}. {_snip(_title(title, doc_id), 70)} ({doc_id}) [{meta}] - {_snippet(texts[doc_id], words)}")
    else:
        lines.append(local_err)

    if ia_err:
        lines.append("The Internet Archive's copy of the wider CIA reading room didn't answer, so only the STARGATE "
                     "collection was searched.")
    else:
        extra = []
        for d in ia:
            did = _ia_doc_id(d.get("identifier", ""))
            if did.upper() in seen:
                continue
            extra.append((did, _ia_title(d.get("title")), (d.get("date") or "")[:10]))
        extra = extra[: max(2, limit - len(local))]
        lines.append(f"Wider CIA reading room (Internet Archive mirror, mostly titles): {total_ia} match"
                     + (f", {len(extra)} more shown:" if extra else "."))
        for did, title, date in extra:
            n += 1
            note(did)
            lines.append(f"{n}. {_snip(_title(title, did), 80)} ({did})" + (f" [{date}]" if date else ""))
    if n:
        lines.append("Overview: cia_files_read(doc_id=ID, part=0); text: part=1, 2, ...")
    return _fit(lines, ("Wider CIA reading room",))


# ---------------------------------------------------------------- read
_ID_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{2,80}$")


def _norm_id(doc_id: str) -> str:
    d = (doc_id or "").strip().strip("'\"")
    if d.lower().startswith(IA_PREFIX):
        d = d[len(IA_PREFIX):]
    if not d:
        raise ValueError("Give me a CIA document id from cia_files_search.")
    if not _ID_OK.match(d):
        raise ValueError(f"'{d}' doesn't look like a CIA document id (for example CIA-RDP96-00788R001700210016-5).")
    return d


def _read(doc_id: str, part: int) -> str:
    p = int(part)
    if p < 0:
        raise ValueError("part must be 0 (overview) or 1 or more")
    did = _norm_id(doc_id)
    deadline = _deadline()
    source = "STARGATE collection, Project Interloper transcription"
    # A Hugging Face failure is a spoken error, never a quiet switch to the mirror's OCR.
    # One key-bucket read (~3 KB) gives the card: metadata, opening, part count and where the text starts.
    card = _lookup(did, deadline)
    if card is not None:
        doc, title, date, pages, nparts = card["doc_id"], card["title"], card["date"], card["pages"], card["parts"]
        note(doc)
        if p == 0:
            facts = [source]
            if date:
                facts.append(f"dated {date}")
            if pages:
                facts.append(f"{pages} page{'s' if pages != 1 else ''}")
            lines = [f"CIA document: {_snip(_title(title, doc), 140)} ({doc}). " + ", ".join(facts) + "."]
            if nparts:
                lines.append(f"Opening: {_snip(card['opening'] or '', 300)}")
                lines.append(f"Full text: cia_files_read(doc_id='{doc}', part=1), {nparts} part{'s' if nparts != 1 else ''}.")
            else:
                lines.append("There is no usable extracted text for this document (the scan may be illegible or image-only). "
                             f"Scan: https://archive.org/details/{_ia_identifier(doc)}")
            return _fit(lines, ("Opening: ",))
        if not nparts:
            raise RuntimeError(f"There is no usable extracted text for CIA document {doc}.")
        if p > nparts:  # answered from the card: no text read
            raise ValueError(f"part {p} out of range: this document has parts 1 to {nparts}")
        row = card["start"] + p - 1
        got = _rows(row, row, deadline)
        if not got or got[0][0] != card["n"] or got[0][1] != p:
            raise RuntimeError(f"Part {p} of {doc} is missing or misplaced in the CIA STARGATE dataset.")
        _, _, pg, total_pg, body = got[0]
        body = re.sub(r"[ \t]*\n[ \t]*", "\n", body.replace("\f", "\n")).strip()
        where = f", page {pg} of {total_pg}" if total_pg > 1 else ""
        left = nparts - p
        nxt = (f"cia_files_read(doc_id='{doc}', part={p + 1})" if left else "end of document")
        more = f"{left} part{'s' if left != 1 else ''} left" if left else "last part"
        return f"{_snip(_title(title, doc), 80)} ({doc}). Part {p} of {nparts} ({more}){where}:\n{body}\nNext: {nxt}"

    # Not in the STARGATE collection: the wider reading room, through the Internet Archive mirror.
    ident = _ia_identifier(did)
    try:
        meta = _ia_meta(ident, deadline)
    except sh.HttpError as e:
        raise RuntimeError(f"{did} isn't in the STARGATE collection on Hugging Face, and the Internet Archive's copy of the "
                           f"CIA reading room didn't answer ({type(e).__name__}). Try again in a minute.") from e
    files = meta.get("result") if isinstance(meta.get("result"), list) else None
    if files is None:
        raise LookupError(f"I don't know a CIA document '{did}'. Find one with cia_files_search and use its id.")
    doc = _ia_doc_id(ident)
    try:
        im = sh.get(IA_META + urllib.parse.quote(ident) + "/metadata", ttl=IA_TTL, deadline=deadline).json()
        m = (im or {}).get("result") or {}
    except (sh.HttpError, ValueError) as e:
        raise RuntimeError(f"The Internet Archive didn't send the details of {doc} ({type(e).__name__}). Try again in a minute.") from e
    title, date = _ia_title(m.get("title")), str(m.get("date") or "")[:10]
    try:
        text = _ia_text(ident, {"files": files}, deadline)
    except sh.HttpError as e:
        raise RuntimeError(f"The Internet Archive didn't send the text of {doc} ({type(e).__name__}). Try again in a minute.") from e
    source = "Internet Archive mirror of the CIA reading room (OCR)"
    if text is not None and not _usable(text):
        text = ""
        source += ": this scan has no usable text layer"
    note(doc)
    parts = _parts(text) if text else []
    n = len(parts)
    if p == 0:
        facts = [source]
        if date:
            facts.append(f"dated {date}")
        npages = text.count("\f") + 1 if text and "\f" in text else None
        if npages:
            facts.append(f"{npages} page{'s' if npages != 1 else ''}")
        lines = [f"CIA document: {_snip(_title(title, doc), 140)} ({doc}). " + ", ".join(facts) + "."]
        if n:
            lines.append(f"Opening: {_snip(text[parts[0][0]:parts[0][1]], 300)}")
            lines.append(f"Full text: cia_files_read(doc_id='{doc}', part=1), {n} part{'s' if n != 1 else ''}.")
        else:
            lines.append("There is no usable extracted text for this document (the scan may be illegible or image-only). "
                         f"Scan: https://archive.org/details/{_ia_identifier(doc)}")
        return _fit(lines, ("Opening: ",))
    if not n:
        raise RuntimeError(f"There is no usable extracted text for CIA document {doc}.")
    if p > n:
        raise ValueError(f"part {p} out of range: this document has parts 1 to {n}")
    a, b = parts[p - 1]
    body = re.sub(r"[ \t]*\n[ \t]*", "\n", text[a:b].replace("\f", "\n")).strip()
    pg, total_pg = _page_of(text, a)
    where = f", page {pg} of {total_pg}" if total_pg > 1 else ""
    left = n - p
    nxt = (f"cia_files_read(doc_id='{doc}', part={p + 1})" if left else "end of document")
    more = f"{left} part{'s' if left != 1 else ''} left" if left else "last part"
    return f"{_snip(_title(title, doc), 80)} ({doc}). Part {p} of {n} ({more}){where}:\n{body}\nNext: {nxt}"


@mcp.tool(name="cia_files_search", description=(
    "Search declassified CIA documents, e.g. the Gateway Experience report, Stargate remote viewing or MKUltra. "
    "Give words or a \"phrase\". Each hit has a title, date, id and snippet; read it with cia_files_read."))
@logged(log)
def cia_files_search(query: str, limit: int = 5) -> str:
    return _search(query, limit)


@mcp.tool(name="cia_files_read", description=(
    "Read a declassified CIA document by the id from cia_files_search. part=0 is an overview; part=1, 2, 3... reads the "
    "text in short parts and says how many parts are left."))
@logged(log)
def cia_files_read(doc_id: str, part: int = 0) -> str:
    return _read(doc_id, part)


def warm() -> None:
    """Pin the revision and load the small layout table at start-up so the first user call does not pay for them.
    Failures are logged loudly; the call itself still fails loudly if Hugging Face is unreachable."""
    t0 = time.monotonic()
    try:
        _lay(_deadline())
        log.info(f"{REPO}: warmed (revision pinned, layout loaded) ms={(time.monotonic() - t0) * 1000:.0f}")
    except Exception as e:
        log.error(f"{REPO}: startup warm failed: {type(e).__name__}: {e}")


if os.environ.get("STACKCHAN_WARM", "all") == "all":
    threading.Thread(target=warm, name="cia-warm", daemon=True).start()
