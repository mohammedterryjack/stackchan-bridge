"""Shared verse-corpus MCP builder for gospel_server.py and ethiopian_server.py: one row per verse from a Hugging Face
dataset in the fast byte-range layout (fast_book.py: books, chapters and verse numbers in RAM, text read live). Tools: {pfx}_read (no chapter = random verse), {pfx}_search (no query = list books). Each call logs one stderr line via
mcp_tool_log; an unreachable dataset fails the call aloud (no fallback)."""

from __future__ import annotations

import re
import time

from fastmcp import FastMCP

from fast_book import FastBook, deadline, IN_ROWS, rows_arg

import bookmarks

from mcp_tool_log import get_logger, logged, note

MAX_VERSES = 8
MAX_CHARS = 1000
MAX_LIMIT = 5


def _k(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


LANGS = {"gez": "Ge'ez (Classical Ethiopic)", "grc": "Greek", "ar": "Arabic", "fr": "French"}


def _lang_note(lang: str) -> str:
    return "" if lang in (None, "en") else f" [Source text in {LANGS.get(lang, lang)}, no English in this dataset: translate or explain it for the user.]"


class Corpus:
    def __init__(self, name: str, repo: str, pfx: str, books: list[str], aliases: dict[str, str], lang: bool = False):
        self.repo, self.pfx, self.books, self.aliases = repo, pfx, books, aliases
        self.log = get_logger(name)
        self.names: dict[str, str] = {}
        self.order: list[tuple[str, str, int, int]] = []
        self.table = FastBook(repo, name.title(), {"t": "SELECT r, id, book_key, book, chapter, verse, len_text, source, "
                              + ("language" if lang else "'en'") + " AS lang FROM {src}"}, on_ready=self._index)

    def _index(self, q) -> None:
        rows = q("SELECT book_key, any_value(book), min(id), count(*), count(DISTINCT chapter) FROM t GROUP BY 1 ORDER BY 3")
        missing = set(self.books) - {r[0] for r in rows}
        if missing:
            raise RuntimeError(f"Books missing from {self.repo}: {sorted(missing)}")
        self.order = [(r[0], r[1], r[3], r[4]) for r in rows]
        for bk, b, _, _ in self.order:
            self.names[_k(bk)] = bk
            self.names[_k(b)] = bk
            self.names[_k(b.split(" (")[0])] = bk
        for a, bk in self.aliases.items():
            self.names[_k(a)] = bk
        self.log.info(f"{self.repo} rows={sum(r[3] for r in rows)} books={len(rows)} " + " ".join(f"[{bk}]={n}" for bk, _, n, _ in self.order))

    def q(self, sql: str, params: list) -> list:
        return self.table.q(sql, params)

    def book(self, book: str) -> tuple[str, str]:
        self.table.ensure()
        key = _k(book)
        bk = self.names.get(key)
        if bk is None:
            hits = sorted({v for n, v in self.names.items() if key and (n.startswith(key) or key in n)})
            if len(hits) == 1:
                bk = hits[0]
            else:
                raise ValueError(f"unknown book {book!r}. Books: {', '.join(b for _, b, _, _ in self.order)}.")
        return bk, next(b for k, b, _, _ in self.order if k == bk)

    def books_impl(self) -> str:
        self.table.ensure()
        out = [f"{b} ({ch} ch, {n} v)" for _, b, n, ch in self.order]
        note = f" {self.note}" if getattr(self, "note", "") else ""
        return f"{len(out)} books: " + "; ".join(out) + f". Read with {self.pfx}_read(book, chapter).{note}"

    def read_impl(self, book: str, chapter: int, verse_start: int | None, verse_end: int | None) -> str:
        bk, name = self.book(book)
        c = int(chapter)
        lo, hi = self.q("SELECT min(chapter), max(chapter) FROM t WHERE book_key = ?", [bk])[0]
        if not lo <= c <= hi:
            raise ValueError(f"{name} chapter {c} is out of range: chapters {lo} to {hi}.")
        vmax = self.q("SELECT max(verse) FROM t WHERE book_key = ? AND chapter = ?", [bk, c])[0][0]
        if vmax is None:
            raise ValueError(f"{name} has no chapter {c} in this text (gap in the source).")
        s = int(verse_start) if verse_start else 1
        e = int(verse_end) if verse_end else s + MAX_VERSES - 1
        if not 1 <= s <= vmax and not (s == 0 and bk == "barnabas") or e < s:
            raise ValueError(f"{name} {c} has verses 1 to {vmax}; got {s}-{e}.")
        e = min(e, s + MAX_VERSES - 1)
        meta = self.q("SELECT id, verse, r, lang FROM t WHERE book_key = ? AND chapter = ? AND verse BETWEEN ? AND ? ORDER BY verse", [bk, c, s, e])
        txt = self.table.texts([m[2] for m in meta], deadline()) if meta else {}
        rows = [(rid, v, txt[r]["text"], lg) for rid, v, r, lg in meta]
        out, last = [], s - 1
        for rid, v, txt, _ in rows:
            if out and sum(len(x) for x in out) + len(txt) > MAX_CHARS:
                break
            out.append(f"{v} {txt}")
            last = v
            note(rid)
        if not rows:
            raise ValueError(f"{name} {c}:{s}-{e} has no verses in this text.")
        ref = f"{name} {c}:{s}" + (f"-{last}" if last > s else "")
        nxt = f"{self.pfx}_read('{name}', {c}, {last + 1})" if last < vmax else (f"{self.pfx}_read('{name}', {c + 1})" if c < hi else "end of book")
        bookmarks.record(self.pfx, ref, {"book": name, "chapter": c, "verse_start": last + 1} if last < vmax else ({"book": name, "chapter": c + 1} if c < hi else None))
        return " ".join(out)[:MAX_CHARS + 400] + f" ({ref}).{_lang_note(rows[0][3])} Next: {nxt}"

    def search_impl(self, query: str, book: str | None, limit: int) -> str:
        words = re.findall(r"\w[\w']*", (query or "").lower())
        if not words:
            raise ValueError("query must contain words (English, or Ge'ez for Ge'ez books).")
        if not 1 <= int(limit) <= MAX_LIMIT:
            raise ValueError(f"limit {limit} is out of range: use 1 to {MAX_LIMIT}.")
        f, fp, scope = "", [], "all books"
        if book:
            bk, scope = self.book(book)
            f, fp = " AND book_key = ?", [bk]
        phrase = " ".join(words)
        pats = [rf"\b{re.escape(w)}" if w.isascii() else re.escape(w) for w in words]
        dl = deadline()
        hits = self.table.find("lt", pats, dl, re.ASCII)
        if None in hits:
            raise ValueError(f"{words[hits.index(None)]!r} is in almost every verse; add a rarer word.")
        common = set.intersection(*(set(h) for h in hits))
        meta = {m[0]: m[1:] for m in self.q("SELECT r, id, book, chapter, verse FROM t WHERE " + IN_ROWS + f"{f} ORDER BY id",
                                            [rows_arg(common)] + fp)}
        total, order = len(meta), list(meta)
        if len(words) > 1:  # verses holding the whole phrase first, then by id: read matches in id order, 24 blocks a round,
            # until `limit` of them hold the phrase (or all are read; if time runs short, the ones read so far decide)
            has, i, blocks = [], 0, None
            while i < len(order) and len(has) < int(limit) and dl - time.monotonic() > 2.5:
                chk, blocks = [], set()
                while i < len(order):
                    b = self.table.blocks_of([order[i]])[0]
                    if b not in blocks and len(blocks) >= 24:
                        break
                    blocks.add(b)
                    chk.append(order[i])
                    i += 1
                txt = self.table.texts(chk, dl)
                has += [r for r in chk if phrase in txt[r]["text"].lower()]
            first = set(has[:int(limit)])
            order = [r for r in order if r in first] + [r for r in order if r not in first]
        top = order[:int(limit)]
        txt = self.table.texts(top, dl) if top else {}
        rows = [(meta[r][0], meta[r][1], meta[r][2], meta[r][3], txt[r]["text"]) for r in top]
        if not rows:
            return f"No verse in {scope} has all of: {', '.join(words)}. Try fewer words or {self.pfx}_read()."
        note(*[r[0] for r in rows])
        out = [f"{b} {c}:{v}: {t[:200]}" for _, b, c, v, t in rows]
        return f"{total} verses match in {scope}; top {len(rows)}: " + " | ".join(out) + f". Next: {self.pfx}_read(book, chapter, verse) for context."

    def random_impl(self, book: str | None) -> str:
        f, fp = "", []
        if book:
            bk, _ = self.book(book)
            f, fp = " AND book_key = ?", [bk]
        rid, b, c, v, r, lg = self.q(f"SELECT id, book, chapter, verse, r, lang FROM t WHERE len_text > 60{f} ORDER BY random() LIMIT 1", fp)[0]
        t = self.table.texts([r], deadline())[r]["text"]
        note(rid)
        return f"{t} ({b} {c}:{v}).{_lang_note(lg)} Next: {self.pfx}_read('{b}', {c}, {v + 1}) or {self.pfx}_read()."

    def register(self, mcp: FastMCP, docs: dict[str, str]) -> None:
        def read(book: str | None = None, chapter: int | None = None, verse_start: int | None = None, verse_end: int | None = None) -> str:
            if chapter is None:
                if verse_start is not None or verse_end is not None:
                    raise ValueError("give the chapter with the verses")
                return self.random_impl(book)
            if not book:
                raise ValueError(f"give the book with the chapter; books: {self.books_impl()}")
            return self.read_impl(book, chapter, verse_start, verse_end)

        def search(query: str | None = None, book: str | None = None, limit: int = 3) -> str:
            if not (query or "").strip():
                return self.books_impl()
            return self.search_impl(query, book, limit)

        for n, fn in [("read", read), ("search", search)]:
            fn.__name__ = f"{self.pfx}_{n}"
            mcp.tool(name=fn.__name__, description=docs[n])(logged(self.log)(fn))
