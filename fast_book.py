"""Fast reads of Mo's book datasets on Hugging Face (the Epstein/CIA byte-range design, for the book tools).

Each book is a mohammedtj/<name> dataset built by tools/build_fast_book.py:
  data/layout.bin    header (row count, byte offset of every rows.bin block and postings.bin chunk), the meta table
                     (ids, numbers, names, titles, text lengths and word counts; no body text) and the sorted word list of
                     each indexed field. Read once per process (one request) and kept: the meta table goes into an
                     in-memory DuckDB, so the tools' listing/navigation SQL runs locally in milliseconds.
  data/postings.bin  per word: the rows it is in and how often (zlib chunks of consecutive words).
  data/rows.bin      the long text columns, zlib blocks of ~16,000 characters in row order.
A search matches its pattern against the word list in RAM (the same regex the tools used on the text, so the same rows
match), reads the postings of the matching words in one round of parallel range reads, and the text of the rows it
answers with in a second round. A read is one block read. The dataset revision is pinned per process (the commit the
first read resolved). Slow or unreachable answers are spoken errors (no fallback)."""
from __future__ import annotations

import array
import bisect
import json
import math
import os
import re
import socket
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor

import duckdb

from mcp_tool_log import get_logger

log = get_logger("FAST_BOOK")
CALL_BUDGET_S = 7.6  # the pipe gives a tool 8 s
REQ_TIMEOUT_S = 4.0
MAX_RANGES = 12  # parallel range reads per round
MAX_POSTING_BYTES = int(os.environ.get("FAST_BOOK_MAX_POSTING_BYTES", str(12 << 20)))
MAX_EXPAND = 200_000  # words in the list matched by one pattern
DIRECT_TTL_S = 900
BOOKS: list["FastBook"] = []
_pool = ThreadPoolExecutor(max_workers=12, thread_name_prefix="fast-book")
_db: duckdb.DuckDBPyConnection | None = None
_db_lock = threading.Lock()


def deadline() -> float:
    return time.monotonic() + CALL_BUDGET_S


def _database() -> duckdb.DuckDBPyConnection:
    global _db
    with _db_lock:
        if _db is None:
            _db = duckdb.connect(config={"memory_limit": os.environ.get("FAST_BOOK_DUCKDB_MEMORY", "160MB"), "threads": 2,
                                         "temp_directory": "/tmp/duckdb-fastbook"})
        return _db


def parallel(fn, items: list) -> list:
    futs = [_pool.submit(fn, x) for x in items]
    return [f.result() for f in futs]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):  # the 302 to the CDN is read by hand: its signed URL is reused, its commit pinned
        return None


_opener = urllib.request.build_opener(_NoRedirect)


class FastBook:
    """views: view name -> SELECT over {src} (the meta table). on_ready(q) runs once after loading (dataset checks)."""

    def __init__(self, repo: str, label: str, views: dict[str, str], on_ready=None):
        self.repo, self.label, self.views, self.on_ready = repo, label, views, on_ready
        self.schema = "fb_" + re.sub(r"\W", "_", repo.split("/")[-1])
        self.rev: str | None = None
        self.lay: dict | None = None
        self.vocab: dict[str, tuple[str, array.array]] = {}
        self._direct: dict[str, tuple[str, float]] = {}
        self._lock = threading.Lock()
        self.slow = f"The {label} data on Hugging Face was too slow to answer in time. Try again (the second try is usually quicker)."
        self.down = f"I can't reach the {label} data on Hugging Face right now. Try again in a minute."
        BOOKS.append(self)

    # ------------------------------------------------------------ HTTP
    def _left(self, dl: float) -> float:
        left = dl - time.monotonic()
        if left < 0.4:
            raise TimeoutError(self.slow)
        return left

    def _get_once(self, name: str, a: int | None, b: int | None, timeout: float) -> bytes:
        hit = self._direct.get(name)
        direct = hit is not None and time.monotonic() - hit[1] < DIRECT_TTL_S
        url = hit[0] if direct else f"https://huggingface.co/datasets/{self.repo}/resolve/{self.rev or 'main'}/data/{name}"
        for _ in range(4):
            req = urllib.request.Request(url, headers={"Range": f"bytes={a}-{b}"} if a is not None else {})
            try:
                with _opener.open(req, timeout=timeout) as r:
                    if a is not None and r.status != 206 and not (r.status == 200 and a == 0):
                        raise RuntimeError(f"{name}: the server ignored the byte range (status {r.status})")
                    return r.read() if a is None else r.read(b - a + 2)
            except urllib.error.HTTPError as e:
                if e.code in (301, 302, 303, 307, 308) and e.headers.get("Location"):
                    commit = e.headers.get("X-Repo-Commit")
                    if commit:
                        if self.rev is None:
                            self.rev = commit
                        elif commit != self.rev:  # main moved between two first reads: ask again at the pinned commit
                            url = f"https://huggingface.co/datasets/{self.repo}/resolve/{self.rev}/data/{name}"
                            continue
                    url = urllib.request.urljoin(url, e.headers["Location"])
                    if "huggingface.co" not in urllib.parse.urlsplit(url).netloc:
                        self._direct[name] = (url, time.monotonic())
                    continue
                if direct and e.code in (400, 401, 403, 404, 410):  # signed link expired: ask the hub again
                    self._direct.pop(name, None)
                    url, direct = f"https://huggingface.co/datasets/{self.repo}/resolve/{self.rev or 'main'}/data/{name}", False
                    continue
                if e.code in (401, 404):
                    log.error(f"{self.repo}: data/{name}: HTTP {e.code}")
                    raise RuntimeError(f"I can't find the {self.label} data on Hugging Face ({self.repo}, data/{name}).") from e
                raise
        raise RuntimeError(f"{name}: too many redirects")

    def _get(self, name: str, a: int | None, b: int | None, dl: float) -> bytes:
        for attempt in (1, 2):
            left = self._left(dl)
            try:
                data = self._get_once(name, a, b, min(REQ_TIMEOUT_S, left))
                break
            except (socket.timeout, TimeoutError) as e:
                if str(e) == self.slow:
                    raise
                if attempt == 2 or dl - time.monotonic() < 1.5:
                    raise TimeoutError(self.slow) from None
            except (urllib.error.URLError, ConnectionError, OSError) as e:
                if attempt == 2 or dl - time.monotonic() < 1.5:
                    log.error(f"{self.repo}: {name} {a}-{b}: {type(e).__name__}: {str(e)[:200]}")
                    raise RuntimeError(self.down) from e
        if a is not None and len(data) != b - a + 1:
            raise RuntimeError(f"{self.label}: data/{name} expected {b - a + 1} bytes at {a}, got {len(data)}")
        return data

    # ------------------------------------------------------------ layout, meta, word lists
    def ensure(self, dl: float | None = None) -> None:
        if self.lay is not None:
            return
        dl = dl or deadline()
        with self._lock:
            if self.lay is not None:
                return
            t0 = time.monotonic()
            # one round: the layout, plus one byte of each other file so their signed CDN links are known
            raw, _, _ = parallel(lambda job: self._get(*job, dl), [("layout.bin", None, None), ("rows.bin", 0, 0), ("postings.bin", 0, 0)])
            if raw[:4] != b"FBK1":
                raise RuntimeError(f"The {self.label} dataset layout.bin is not the expected version.")
            (hl,) = struct.unpack_from("<I", raw, 4)
            lay = json.loads(zlib.decompress(raw[8:8 + hl]))
            pos = 8 + hl
            meta = raw[pos:pos + lay["meta_len"]]
            pos += lay["meta_len"]
            vocab = {}
            for f in lay["field_order"]:
                fd = lay["fields"][f]
                words = zlib.decompress(raw[pos:pos + fd["vocab_len"]]).decode()
                pos += fd["vocab_len"]
                s = "\n" + words + "\n"
                starts = array.array("I", (m.end() for m in re.finditer("\n", s)))[:-1]  # start of each word
                if len(starts) != fd["ntok"]:
                    raise RuntimeError(f"The {self.label} dataset word list is cut short ({len(starts)} of {fd['ntok']}).")
                vocab[f] = (s, starts)
            if pos != len(raw):
                raise RuntimeError(f"The {self.label} dataset layout.bin has {len(raw) - pos} unexpected bytes.")
            os.makedirs("/tmp/duckdb-fastbook", exist_ok=True)
            path = f"/tmp/duckdb-fastbook/{self.schema}-{os.getpid()}.parquet"
            with open(path, "wb") as fh:
                fh.write(meta)
            cur = _database().cursor()
            try:
                cur.execute(f"CREATE SCHEMA IF NOT EXISTS {self.schema}")
                cur.execute(f"CREATE OR REPLACE TABLE {self.schema}._m AS SELECT * FROM read_parquet('{path}')")
                for name, sel in self.views.items():
                    cur.execute(f"CREATE OR REPLACE VIEW {self.schema}.{name} AS " + sel.format(src=f"{self.schema}._m"))
            finally:
                cur.close()
                os.remove(path)
            lay["block_first"] = array.array("I", lay["block_first"])
            lay["block_off"] = array.array("Q", lay["block_off"])
            for fd in lay["fields"].values():
                fd["chunk_first"] = array.array("I", fd["chunk_first"])
                fd["chunk_off"] = array.array("Q", fd["chunk_off"])
            self.vocab, self.lay = vocab, lay
            if self.on_ready:
                try:
                    self.on_ready(self.q)
                except Exception:
                    self.lay = None
                    raise
            log.info(f"{self.repo}@{(self.rev or '?')[:12]} ready rows={lay['n']} words="
                     + ",".join(f"{f}:{lay['fields'][f]['ntok']}" for f in lay["field_order"]) + f" ms={(time.monotonic() - t0) * 1000:.0f}")

    def q(self, sql: str, params=()) -> list:
        """SQL over the meta views (in RAM, no network once loaded)."""
        self.ensure()
        cur = _database().cursor()
        try:
            cur.execute(f"USE {self.schema}")
            return cur.execute(sql, list(params)).fetchall()
        finally:
            cur.close()

    @property
    def n(self) -> int:
        self.ensure()
        return self.lay["n"]

    # ------------------------------------------------------------ text
    def texts(self, rs, dl: float) -> dict[int, dict]:
        """r -> {text column: value} for the given rows: one block read per distinct block, all at once."""
        self.ensure(dl)
        lay = self.lay
        bf, bo, cols = lay["block_first"], lay["block_off"], lay["text_cols"]
        blocks = sorted({bisect.bisect_right(bf, r) - 1 for r in rs})
        if len(blocks) > MAX_RANGES * 3:
            raise RuntimeError(f"internal: {len(blocks)} text blocks asked for in one call")
        got = parallel(lambda i: (i, json.loads(zlib.decompress(self._get("rows.bin", bo[i], bo[i + 1] - 1, dl)))), blocks)
        out = {}
        want = set(rs)
        for i, rows in got:
            for k, row in enumerate(rows):
                r = bf[i] + k
                if r in want:
                    out[r] = dict(zip(cols, row))
        missing = want - set(out)
        if missing:
            raise RuntimeError(f"The {self.label} dataset rows.bin is missing rows {sorted(missing)[:5]}.")
        return out

    def blocks_of(self, rs) -> list[int]:
        bf = self.lay["block_first"]
        return [bisect.bisect_right(bf, r) - 1 for r in rs]

    # ------------------------------------------------------------ word index
    def words(self, field: str, pattern: str, flags: int = 0) -> list[tuple[int, int]]:
        """[(word number, matches of the pattern in that word)] for every word of the field that the regex matches."""
        self.ensure()
        s, starts = self.vocab[field]
        rx = re.compile(pattern, flags)
        out, pos = [], 0
        while True:
            m = rx.search(s, pos)
            if not m:
                return out
            i = bisect.bisect_right(starts, m.start()) - 1
            if i < 0:
                pos = m.start() + 1
                continue
            a = starts[i]
            b = s.index("\n", a)
            if m.start() == a - 1 or m.start() >= b:  # matched on a separator only (pattern without word characters)
                pos = max(m.end(), m.start() + 1)
                continue
            word = s[a:b]
            out.append((i, len(rx.findall(word))))
            if len(out) > MAX_EXPAND:
                return out
            pos = b

    def find(self, field: str, patterns: list[str], dl: float, flags: int = 0, max_bytes: int | None = None) -> list:
        """For each pattern: {r: occurrences in the row} (all rows matching it), or None when its words' postings are bigger
        than max_bytes (the caller decides: skip it as a filter, or say it is too common). One round of range reads."""
        self.ensure(dl)
        fd = self.lay["fields"][field]
        cf, co = fd["chunk_first"], fd["chunk_off"]
        cap = MAX_POSTING_BYTES if max_bytes is None else max_bytes
        per, chunks = [], set()
        for p in patterns:
            ws = self.words(field, p, flags)
            cs = sorted({bisect.bisect_right(cf, w) - 1 for w, _ in ws})
            size = sum(co[c + 1] - co[c] for c in cs)
            if len(ws) > MAX_EXPAND or size > cap:
                per.append(None)
                continue
            per.append((ws, cs))
            chunks.update(cs)
        ranges = _coalesce(sorted(chunks), co)
        got: dict[int, bytes] = {}

        def fetch(rg):
            c0, c1 = rg
            raw = self._get("postings.bin", co[c0], co[c1 + 1] - 1, dl)
            return [(c, raw[co[c] - co[c0]:co[c + 1] - co[c0]]) for c in range(c0, c1 + 1)]
        for part in parallel(fetch, ranges):
            for c, z in part:
                if c in chunks:
                    got[c] = z
        decoded: dict[int, tuple] = {}
        out = []
        for item in per:
            if item is None:
                out.append(None)
                continue
            ws, _ = item
            acc: dict[int, int] = {}
            for w, mult in ws:
                c = bisect.bisect_right(cf, w) - 1
                if c not in decoded:
                    decoded[c] = _decode(zlib.decompress(got[c]))
                counts, offs, body = decoded[c]
                k = w - cf[c]
                cnt, off = counts[k], offs[k]
                rows = array.array("I")
                rows.frombytes(body[off:off + 4 * cnt])
                tfs = array.array("H")
                tfs.frombytes(body[off + 4 * cnt:off + 6 * cnt])
                for r, t in zip(rows, tfs):
                    acc[r] = acc.get(r, 0) + t * mult
            out.append(acc)
        return out


def _decode(raw: bytes):
    (k,) = struct.unpack_from("<I", raw, 0)
    counts = array.array("I")
    counts.frombytes(raw[4:4 + 4 * k])
    offs, off = [], 0
    for c in counts:
        offs.append(off)
        off += 6 * c
    return counts, offs, memoryview(raw)[4 + 4 * k:]


def _coalesce(cs: list[int], co) -> list[tuple[int, int]]:
    """Group sorted chunk numbers into at most MAX_RANGES contiguous ranges (joining the smallest gaps first)."""
    if not cs:
        return []
    rg = [[cs[0], cs[0]]]
    for c in cs[1:]:
        if co[c] - co[rg[-1][1] + 1] <= 64 * 1024:
            rg[-1][1] = c
        else:
            rg.append([c, c])
    while len(rg) > MAX_RANGES:
        gaps = [(co[rg[i + 1][0]] - co[rg[i][1] + 1], i) for i in range(len(rg) - 1)]
        _, i = min(gaps)
        rg[i][1] = rg[i + 1][1]
        del rg[i + 1]
    return [tuple(x) for x in rg]


def bm25(hits: list[dict], rows_dl: dict[int, int], n: int, avgdl: float) -> dict[int, float]:
    """The tools' BM25 (k1=1.2, b=0.75, idf = ln(1 + (n - df + 0.5) / (df + 0.5))) over rows having every term."""
    common = set(rows_dl)
    for h in hits:
        common &= h.keys()
    dfs = [sum(1 for r in h if r in rows_dl) for h in hits]
    idf = [math.log(1 + (n - df + 0.5) / (df + 0.5)) for df in dfs]
    return {r: sum(idf[i] * h[r] * 2.2 / (h[r] + 1.2 * (0.25 + 0.75 * rows_dl[r] / avgdl)) for i, h in enumerate(hits)) for r in common}


def warm_all() -> None:
    """Load every book's layout at start-up, all at once, so the first calls are quick; failures are logged loudly."""
    def one(b):
        try:
            b.ensure(time.monotonic() + 60)
        except Exception as e:  # noqa: BLE001 - logged; a real call fails loudly on its own
            log.error(f"warm-up of {b.repo} failed: {type(e).__name__}: {str(e)[:200]}")
    for b in BOOKS:
        threading.Thread(target=one, args=(b,), name=f"fast-book-warm-{b.schema}", daemon=True).start()


def top_bm25(fb: FastBook, hits: list[dict], rows_dl: dict[int, int], limit: int, tie, dl: float, phrase_in=None,
             max_blocks: int = 24) -> tuple[list[int], dict]:
    """Rows ranked like the tools' SQL: BM25 over rows_dl (the rows in scope, with their word counts), plus 1.0 when
    phrase_in(r, text row) holds, best first, ties by tie(r). Only rows that could still reach the top (BM25 within 1.0 of the
    limit-th) have their text read for the phrase check. Returns (top rows, their text)."""
    n = len(rows_dl)
    avgdl = (sum(rows_dl.values()) / n) if n else 1.0
    sc = bm25(hits, rows_dl, n, avgdl)
    order = sorted(sc, key=lambda r: (-sc[r], tie(r)))
    if not order:
        return [], {}
    if phrase_in is None:
        top = order[:limit]
        return top, fb.texts(top, dl)
    floor = sc[order[min(limit, len(order)) - 1]] - 1.0
    cand, blocks = [], set()
    for r in order:
        if sc[r] < floor - 1e-9:
            break
        b = fb.blocks_of([r])[0]
        if b not in blocks and len(blocks) >= max_blocks and len(cand) >= limit:
            break
        blocks.add(b)
        cand.append(r)
    txt = fb.texts(cand, dl)
    final = {r: sc[r] + (1.0 if phrase_in(r, txt[r]) else 0.0) for r in cand}
    return sorted(cand, key=lambda r: (-final[r], tie(r)))[:limit], txt


IN_ROWS = "r IN (SELECT unnest(string_split(?, ','))::INTEGER)"  # with rows_arg(rs): a row set as one string parameter


def rows_arg(rs) -> str:
    """A row set for IN_ROWS (DuckDB turns a long Python list parameter into a value slowly: seconds for 40,000 rows)."""
    return ",".join(map(str, sorted(rs))) or "-1"
