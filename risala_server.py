"""Risala MCP: Ibn Abi Zayd al-Qayrawani's al-Risala, the classic manual of Maliki fiqh, complete in English (Aisha Bewley's translation,
chapters and sections as in her text) with the Arabic matn by chapter, from hf://datasets/mohammedtj/maliki-risala (fast byte-range layout,
read through fast_book.py: titles and word lists in RAM, text read on demand).
Tools: risala_contents, risala_read, risala_search. Every call logs one stderr line via mcp_tool_log; an unreachable dataset fails the call aloud."""
from __future__ import annotations

import re

from app import mcp
from fast_book import FastBook, deadline

import bookmarks
import maliki_search as ms

from mcp_tool_log import get_logger, logged, note

REPO = "mohammedtj/maliki-risala"
MAX_LIMIT = 5
MIN_SECTIONS = 500
LABEL = "Ibn Abi Zayd al-Qayrawani, al-Risala (Maliki fiqh), English translation by Aisha Bewley"
LABEL_AR = "Ibn Abi Zayd al-Qayrawani, al-Risala (Maliki fiqh), Arabic text"
NOTE = "[Maliki fiqh manual. Square brackets are the translator's commentary from ath-Thamr ad-Dani. This is the Maliki school's position, not a fatwa.]"
NOTE_AR = "[Classical Arabic original: explain or translate it in the user's language.]"

log = get_logger("RISALA")


def _check(q) -> None:
    secs, chapters = q("SELECT count(DISTINCT doc_id), count(DISTINCT chapter) FROM t WHERE lang = 'en'")[0]
    ar = q("SELECT count(DISTINCT chapter) FROM t WHERE lang = 'ar'")[0][0]
    if secs < MIN_SECTIONS or ar < 45:
        raise RuntimeError(f"{REPO} has {secs} English sections and {ar} Arabic chapters (expected >= {MIN_SECTIONS} and >= 45)")
    log.info(f"{REPO} sections={secs} chapters={chapters} arabic_chapters={ar}")


_fb = FastBook(REPO, "Risala", {"t": "SELECT r, doc_id, chapter, chapter_title, section, section_title, part, parts, lang, dl FROM {src}"}, on_ready=_check)
_q = _fb.q


def _parse(doc_id) -> tuple[int, int | None, bool]:
    s = str(doc_id).strip().lower().lstrip("§")
    m = re.fullmatch(r"(\d+)(?:\.(\d+|ar))?", s)
    if not m:
        raise ValueError(f"doc_id {doc_id!r} must look like '25.3' (chapter.section) or '25' (a chapter). Use risala_contents() to see them.")
    return int(m.group(1)), (None if m.group(2) in (None, "ar") else int(m.group(2))), m.group(2) == "ar"


def _read_en(c: int, k: int | None, p: int, mark: bool) -> str:
    if k is None:
        k = _q("SELECT min(section) FROM t WHERE lang = 'en' AND chapter = ?", [c])[0][0]
        if k is None:
            lo, hi = _q("SELECT min(chapter), max(chapter) FROM t WHERE lang = 'en'")[0]
            raise ValueError(f"chapter {c} is out of range: the Risala has chapters {lo} to {hi}. Use risala_contents().")
    rows = _q("SELECT r, doc_id, chapter_title, section_title, parts FROM t WHERE lang = 'en' AND chapter = ? AND section = ? AND part = ?", [c, k, p])
    if not rows:
        any_ = _q("SELECT max(parts) FROM t WHERE lang = 'en' AND chapter = ? AND section = ?", [c, k])[0][0]
        if any_ is None:
            secs = _q("SELECT min(section), max(section) FROM t WHERE lang = 'en' AND chapter = ?", [c])[0]
            if secs[0] is None:
                lo, hi = _q("SELECT min(chapter), max(chapter) FROM t WHERE lang = 'en'")[0]
                raise ValueError(f"chapter {c} is out of range: the Risala has chapters {lo} to {hi}. Use risala_contents().")
            raise ValueError(f"section {c}.{k} does not exist: chapter {c} has sections {secs[0]} to {secs[1]}. Use risala_contents(chapter={c}).")
        raise ValueError(f"part {p} is out of range: section {c}.{k} has parts 1 to {any_}.")
    r, doc, ctitle, stitle, m = rows[0]
    txt = _fb.texts([r], deadline())[r]["text"]
    note(doc)
    if p < m:
        nxt, args = f"risala_read(doc_id='{doc}', part={p + 1})", {"doc_id": doc, "part": p + 1}
    else:
        nr = _q("SELECT doc_id FROM t WHERE lang = 'en' AND part = 1 AND r > ? ORDER BY r LIMIT 1", [r])
        nxt, args = (f"risala_read(doc_id='{nr[0][0]}')", {"doc_id": nr[0][0]}) if nr else ("end of book", None)
    if mark:
        bookmarks.record("risala", f"section {doc}, part {p} of {m}", args)
    return (f"{NOTE}\n{LABEL}. Chapter {c}: {ctitle}. Section {doc}: {stitle}. Part {p}/{m}:\n{txt}\nNext: {nxt}\n"
            f"Arabic original of chapter {c}: risala_read(doc_id='{c}', lang='ar')")


def _read_ar(c: int, p: int, mark: bool) -> str:
    rows = _q("SELECT r, chapter_title, section_title, parts FROM t WHERE lang = 'ar' AND chapter = ? AND part = ?", [c, p])
    if not rows:
        m = _q("SELECT max(parts) FROM t WHERE lang = 'ar' AND chapter = ?", [c])[0][0]
        if m is None:
            raise ValueError(f"There is no Arabic text for chapter {c} (the Arabic has chapters 0 to 45; the epilogue is the end of chapter 45).")
        raise ValueError(f"part {p} is out of range: the Arabic of chapter {c} has parts 1 to {m}.")
    r, ctitle, atitle, m = rows[0]
    txt = _fb.texts([r], deadline())[r]["text"]
    note(f"{c}.ar")
    if p < m:
        nxt, args = f"risala_read(doc_id='{c}', part={p + 1}, lang='ar')", {"doc_id": f"{c}.ar", "part": p + 1}
    else:
        nc = _q("SELECT min(chapter) FROM t WHERE lang = 'ar' AND chapter > ?", [c])[0][0]
        nxt, args = (f"risala_read(doc_id='{nc}', lang='ar')", {"doc_id": f"{nc}.ar"}) if nc is not None else ("end of book", None)
    if mark:
        bookmarks.record("risala", f"Arabic chapter {c}, part {p} of {m}", args)
    return (f"{NOTE_AR}\n{LABEL_AR}. Chapter {c} ({ctitle}): {atitle}. Part {p}/{m}:\n{txt}\nNext: {nxt}\n"
            f"English of this chapter: risala_contents(chapter={c})")


def _read_impl(doc_id, part: int, lang: str, mark: bool = False) -> str:
    p = int(part)
    lg = (lang or "en").strip().lower()
    if lg not in ("en", "ar"):
        raise ValueError("lang must be 'en' (English) or 'ar' (the Arabic original).")
    c, k, ar = _parse(doc_id)
    return _read_ar(c, p, mark) if (lg == "ar" or ar) else _read_en(c, k, p, mark)


def _random_impl() -> str:
    c, k = _q("SELECT chapter, section FROM t WHERE lang = 'en' AND part = 1 AND section > 0 ORDER BY random() LIMIT 1")[0]
    return _read_en(c, k, 1, False)


def _contents_impl(chapter: int | None, query: str | None) -> str:
    if query and query.strip():
        q = query.strip()
        if ms.is_arabic(q):
            raise ValueError("risala_contents(query=...) searches the English titles; for Arabic use risala_search with Arabic words.")
        groups = ms.en_groups(q)
        if not groups:
            raise ValueError(f"query {query!r} has no searchable words.")
        rows = _q("SELECT doc_id, chapter_title, section_title, parts FROM t WHERE lang = 'en' AND part = 1 ORDER BY r")
        hit = [r for r in rows if any(g.text_rx.search(f"{r[1]} {r[2]}") for g in groups)]
        if not hit:
            return f"No Risala chapter or section title matches {query!r}. Try risala_search() to search the full text."
        out = [f"{d}: {ct}: {st} ({m} parts)" for d, ct, st, m in hit[:25]]
        more = f"\n({len(hit) - 25} more: use a more specific query)" if len(hit) > 25 else ""
        return f"{LABEL}: {len(hit)} sections with a title matching {query!r}. Open with risala_read(doc_id='N.K').\n" + "\n".join(out) + more
    if chapter is None:
        rows = _q("SELECT chapter, any_value(chapter_title), count(DISTINCT doc_id) FROM t WHERE lang = 'en' GROUP BY chapter ORDER BY chapter")
        out = [f"{c}. {t} ({n} sections)" for c, t, n in rows]
        return f"{LABEL}: {len(rows)} chapters. Open one with risala_contents(chapter=N), read with risala_read(doc_id='N.K').\n" + "\n".join(out)
    c = int(chapter)
    rows = _q("SELECT doc_id, any_value(chapter_title), any_value(section_title), max(parts) FROM t WHERE lang = 'en' AND chapter = ? GROUP BY doc_id, section ORDER BY section", [c])
    if not rows:
        lo, hi = _q("SELECT min(chapter), max(chapter) FROM t WHERE lang = 'en'")[0]
        raise ValueError(f"chapter {c} is out of range: the Risala has chapters {lo} to {hi}.")
    out = [f"{d}: {st} ({m} parts)" for d, _, st, m in rows]
    return f"{LABEL}. Chapter {c}: {rows[0][1]}, {len(rows)} sections. Read with risala_read(doc_id='N.K'); Arabic: risala_read(doc_id='{c}', lang='ar').\n" + "\n".join(out)


def _search_impl(query: str, limit: int) -> str:
    q = (query or "").strip()
    if not q:
        raise ValueError("query must be non-empty: English or Arabic words about a Maliki fiqh topic, e.g. 'zakat on gold' or 'divorce waiting period'.")
    if not 1 <= int(limit) <= MAX_LIMIT:
        raise ValueError(f"limit {limit} is out of range: use 1 to {MAX_LIMIT}.")
    arabic = ms.is_arabic(q)
    ignored: list[str] = []
    if arabic:
        groups, ignored = ms.ar_groups(q)
    else:
        groups = ms.en_groups(q)
    if not groups:
        raise ValueError(f"query {query!r} has no searchable words (very common words are ignored); name the topic, e.g. 'zakat on livestock'.")
    lang = "ar" if arabic else "en"
    field = "nt" if arabic else "lt"
    meta = {r: (d, c, ct, st, p, m, dl) for r, d, c, ct, st, p, m, dl in
            _q("SELECT r, doc_id, chapter, chapter_title, section_title, part, parts, dl FROM t WHERE lang = ?", [lang])}
    titles = {r: (ms.norm_ar(f"{v[3]}") if arabic else f"{v[2]} {v[3]}") for r, v in meta.items()}
    dl = deadline()
    top, matched, _ = ms.rank(_fb, field, groups, meta, lambda r: meta[r][6] or 1, titles, dl, int(limit), lambda r: meta[r][0])
    if not top:
        return f"No passage in the Risala matches {q!r}. Try other words, risala_contents(query=...), or fawakih_search / khalil_search for the commentary and the Mukhtasar."
    txt = _fb.texts(top, dl)
    note(*[meta[r][0] for r in top])
    out = []
    for r, mt in zip(top, matched):
        d, c, ct, st, p, m, _ = meta[r]
        t = txt[r]["text"]
        sn = ms.snippet(ms.norm_ar(t) if arabic else t, groups)
        cov = "" if mt >= len(groups) else f" [matches {mt} of {len(groups)} terms]"
        if arabic:
            out.append(f"- {ct}: Arabic text ({st[:60]}), chapter {c}, part {p}/{m}{cov}: {sn} -> risala_read(doc_id='{c}', part={p}, lang='ar')")
        else:
            out.append(f"- {ct}: {st} ({d}), part {p}/{m}{cov}: {sn} -> risala_read(doc_id='{d}', part={p})")
    skipped = f"\n[Not searched: {', '.join(ignored)} (no Arabic mapping known).]" if ignored else ""
    head = (NOTE_AR + "\n" + LABEL_AR) if arabic else (NOTE + "\n" + LABEL)
    return f"{head}, searched for {' + '.join(g.label for g in groups)}:\n" + "\n".join(out) + skipped


A = ("Maliki fiqh, the Risala of Ibn Abi Zayd al-Qayrawani (complete, English; Arabic matn too). Use it for ANY Maliki fiqh or Islamic law question: "
     "wudu, ghusl, prayer, combining or shortening prayers when travelling, funerals, zakat (rules; use zakat_calculate for amounts), fasting, hajj, oaths, "
     "slaughter and food, marriage, divorce and waiting periods ('idda), sales, riba, loans, partnership, hire, gifts, waqf, wills, inheritance shares, "
     "crimes and diya, judges and testimony, manners.")


@mcp.tool(name="risala_contents", description=f"{A} Lists the 46 chapters, the sections of one chapter, or sections whose title matches a word.")
@logged(log)
def risala_contents(chapter: int | None = None, query: str | None = None) -> str:
    return _contents_impl(chapter, query)


@mcp.tool(name="risala_read", description=f"{A} Read a section by doc_id (e.g. '26.3' = Zakat on livestock, section 3, or '39.1'), in parts; lang='ar' reads the Arabic of the chapter; no doc_id gives a random section.")
@logged(log)
def risala_read(doc_id: str | int | None = None, part: int = 1, lang: str = "en") -> str:
    return _random_impl() if doc_id is None or str(doc_id).strip() == "" else _read_impl(doc_id, part, lang, True)


@mcp.tool(name="risala_search", description=f"{A} Search the whole book in English (or Arabic): e.g. 'combining prayers when travelling', 'zakat on gold', 'divorce waiting period', 'inheritance shares of daughters'. Each hit names its chapter and section.")
@logged(log)
def risala_search(query: str, limit: int = 3) -> str:
    return _search_impl(query, limit)
