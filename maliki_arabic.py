"""Arabic Maliki fiqh books as MCP tools (Mukhtasar Khalil, al-Fawakih al-Dawani), each read live from its own fast byte-range
dataset on Hugging Face (fast_book.py: section titles and word list in RAM, text read on demand). register() adds
<prefix>_contents, <prefix>_read and <prefix>_search. English topic words are mapped to Arabic (maliki_search.EN_AR); Arabic is
normalised (diacritics dropped, alif/ya/ta marbuta/hamza unified) and matched with the definite article and common prefixes."""
from __future__ import annotations

import re
import types

from app import mcp
from fast_book import FastBook, deadline

import bookmarks
import maliki_search as ms

from mcp_tool_log import get_logger, logged, note

MAX_LIMIT = 5
PAGE = 40
NOTE = "[Classical Arabic original: explain or translate it in the user's language. This is the Maliki school's position, not a fatwa.]"


def register(prefix: str, repo: str, label: str, desc: str, min_sections: int, bookmark_key: str, cross: str):
    log = get_logger(prefix.upper())

    def _check(q) -> None:
        secs, rows = q("SELECT count(DISTINCT n), count(*) FROM t")[0]
        if secs < min_sections:
            raise RuntimeError(f"{repo} has only {secs} sections (expected >= {min_sections})")
        log.info(f"{repo} sections={secs} parts={rows}")

    fb = FastBook(repo, label, {"t": "SELECT r, CAST(doc_id AS INTEGER) AS n, bab, title, part, parts, dl FROM {src}"}, on_ready=_check)
    q_ = fb.q

    def _sec(n: int, p: int, mark: bool) -> str:
        rows = q_("SELECT r, bab, title, parts FROM t WHERE n = ? AND part = ?", [n, p])
        if not rows:
            m = q_("SELECT max(parts) FROM t WHERE n = ?", [n])[0][0]
            if m is None:
                lo, hi = q_("SELECT min(n), max(n) FROM t")[0]
                raise ValueError(f"doc_id {n} is out of range: {label} has sections {lo} to {hi}. Use {prefix}_contents().")
            raise ValueError(f"part {p} is out of range: section {n} has parts 1 to {m}.")
        r, bab, title, m = rows[0]
        txt = fb.texts([r], deadline())[r]["text"]
        note(n)
        last = q_("SELECT max(n) FROM t")[0][0]
        if p < m:
            nxt, args = f"{prefix}_read(doc_id='{n}', part={p + 1})", {"doc_id": str(n), "part": p + 1}
        else:
            nn = q_("SELECT min(n) FROM t WHERE n > ?", [n])[0][0]
            nxt, args = (f"{prefix}_read(doc_id='{nn}')", {"doc_id": str(nn)}) if nn is not None else ("end of book", None)
        if mark:
            bookmarks.record(bookmark_key, f"section {n}, part {p} of {m}", args)
        head = bab if (bab and bab != title) else ""
        return f"{NOTE}\n{label}. {head + ': ' if head else ''}{title} (section {n}/{last}). Part {p}/{m}:\n{txt}\nNext: {nxt}"

    def _parse(doc_id) -> int:
        s = str(doc_id).strip()
        if not re.fullmatch(r"\d+", s):
            raise ValueError(f"doc_id {doc_id!r} must be a section number. Use {prefix}_contents() to find one.")
        return int(s)

    def _contents(query: str | None, page: int) -> str:
        pg = int(page)
        if pg < 1:
            raise ValueError("page must be 1 or more.")
        f, rows = "", None
        allrows = q_("SELECT n, any_value(bab), any_value(title), max(parts) FROM t GROUP BY n ORDER BY n")
        if query and query.strip():
            qs = query.strip()
            groups = ms.ar_groups(qs)[0]
            if not groups:
                raise ValueError(f"query {query!r} has no searchable words (use Arabic words, or English topic words such as zakat, sales, divorce).")
            rows = [r for r in allrows if any(g.text_rx.search(ms.norm_ar(f"{r[1]} {r[2]}")) for g in groups)]
            if not rows:
                return f"No {label} section title matches {query!r}. Try {prefix}_search() to search the full text."
        else:
            rows = allrows
        pages = (len(rows) + PAGE - 1) // PAGE
        if pg > pages:
            raise ValueError(f"page {pg} is out of range: 1 to {pages}.")
        out = []
        for n, bab, title, m in rows[(pg - 1) * PAGE: pg * PAGE]:
            t = (bab + ": " + title) if bab and bab != title else title
            out.append(f"{n}. {t[:110]} ({m} parts)")
        more = f"\nMore: {prefix}_contents(page={pg + 1}{', query=' + repr(query) if query else ''})" if pg < pages else ""
        return f"{NOTE}\n{label}: {len(rows)} sections{' matching ' + repr(query) if query else ''}, page {pg}/{pages}. Open with {prefix}_read(doc_id='N').\n" + "\n".join(out) + more

    def _search(query: str, limit: int) -> str:
        qs = (query or "").strip()
        if not qs:
            raise ValueError("query must be non-empty: Arabic keywords or English topic words such as zakat on gold, divorce waiting period, sales, inheritance.")
        if not 1 <= int(limit) <= MAX_LIMIT:
            raise ValueError(f"limit {limit} is out of range: use 1 to {MAX_LIMIT}.")
        groups, ignored = ms.ar_groups(qs)
        if not groups:
            raise ValueError(f"query {query!r} has no words I can search: write Arabic keywords (e.g. الزكاة، الطلاق) or English fiqh topic words (zakat, divorce, sale, inheritance, prayer, hajj...). "
                             f"Ignored: {', '.join(ignored) or 'none'}.")
        meta = {r: (n, bab, title, p, m, dl) for r, n, bab, title, p, m, dl in q_("SELECT r, n, bab, title, part, parts, dl FROM t")}
        titles = {r: ms.norm_ar(f"{v[1]} {v[2]}") for r, v in meta.items()}
        dl = deadline()
        top, matched, _ = ms.rank(fb, "nt", groups, meta, lambda r: meta[r][5] or 1, titles, dl, int(limit), lambda r: meta[r][0],
                                babs={r: ms.norm_ar(v[1]) for r, v in meta.items()})
        if not top:
            return f"No passage in {label} matches {qs!r}. Try other words, {prefix}_contents(query=...), or {cross}."
        txt = fb.texts(top, dl)
        note(*[meta[r][0] for r in top])
        out = []
        for r, mt in zip(top, matched):
            n, bab, title, p, m, _ = meta[r]
            sn = ms.snippet(ms.norm_ar(txt[r]["text"]), groups)
            cov = "" if mt >= len(groups) else f" [matches {mt} of {len(groups)} terms]"
            head = (bab[:50] + ": " if bab and bab != title else "") + title[:60]
            out.append(f"- {head} (section {n}), part {p}/{m}{cov}: {sn} -> {prefix}_read(doc_id='{n}', part={p})")
        skipped = f"\n[Not searched: {', '.join(ignored)} (no Arabic mapping known).]" if ignored else ""
        return f"{NOTE}\n{label}, searched for {' + '.join(g.label for g in groups)}:\n" + "\n".join(out) + skipped

    @mcp.tool(name=f"{prefix}_contents", description=f"{desc} Lists the sections (abwab and fusul), optionally those whose title matches a word.")
    @logged(log)
    def contents(query: str | None = None, page: int = 1) -> str:
        return _contents(query, page)

    @mcp.tool(name=f"{prefix}_read", description=f"{desc} Read a section by doc_id (a number from {prefix}_search or {prefix}_contents), in parts.")
    @logged(log)
    def read(doc_id: str | int = "1", part: int = 1) -> str:
        return _sec(_parse(doc_id), int(part), True)

    @mcp.tool(name=f"{prefix}_search", description=f"{desc} Search the whole text in Arabic keywords or English topic words (e.g. 'zakat on gold', 'divorce waiting period', 'sales and riba').")
    @logged(log)
    def search(query: str, limit: int = 3) -> str:
        return _search(query, limit)

    return types.SimpleNamespace(fb=fb, search=_search, read=lambda doc_id, part=1: _sec(_parse(doc_id), int(part), False), contents=_contents)
