"""Female awliya MCP: al-Sulami Dhikr al-Niswa and Ibn al-Jawzi Sifat al-Safwa (women), original Arabic, from
hf://datasets/mohammedtj/female-awliya (fast byte-range copy of MTerryJack/female-awliya, OpenITI-derived, CC BY-NC-SA 4.0;
read live via fast_book.py: names and numbers in RAM, text read on demand).
Tools: sulami_women_people/read/search/random and safwa_women_people/read/search/random. Each call logs via
mcp_tool_log; an unreachable dataset fails the call aloud. Replies are short parts (~800 chars) for spoken audio."""

from __future__ import annotations

import re

from app import mcp
from fast_book import FastBook, deadline, IN_ROWS, rows_arg

import bookmarks

from mcp_tool_log import get_logger, logged, note

REPO = "mohammedtj/female-awliya"
MAX_LIMIT = 5
PEOPLE_PAGE = 40
SNIPPET_CHARS = 180
MIN_SULAMI = 80
MIN_SAFWA = 100
NOTE = "[Classical Arabic original: explain or translate it in the user's language.]"
_DIAC = "[\u064B-\u0652\u0670\u0640]"
_FROM, _TO = "أإآٱىةؤئ", "اااايهوي"
NORM_SQL = "translate(regexp_replace({c}, '" + _DIAC + "', '', 'g'), '" + _FROM + "', '" + _TO + "')"

NAMES = {
    "rabia": "رابعه العدويه", "rabi'a": "رابعه العدويه", "rabia al-adawiyya": "رابعه العدويه",
    "rabia al adawiyya": "رابعه العدويه", "rabia adawiya": "رابعه العدويه",
    "fatima of nishapur": "فاطمه النيسابوريه", "fatima nishapur": "فاطمه النيسابوريه",
    "umm haram": "ام حرام", "umm kulthum": "ام كلثوم", "aisha": "عائشه", "aysha": "عائشه",
    "hafsa": "حفصه", "zaynab": "زينب", "safiyya": "صفيه", "maymuna": "ميمونه",
    "umm salama": "ام سلمه", "umm ayman": "ام ايمن", "nufaysa": "نفيسه", "nafisa": "نفيسه",
    "sha'wana": "شعوانه", "shawana": "شعوانه", "fatima": "فاطمه", "maryam": "مريم", "mariam": "مريم",
    "rukayya": "رقيه", "ruqayya": "رقيه",
}
EN_AR = {
    "patience": "الصبر", "gratitude": "الشكر", "repentance": "التوبه", "asceticism": "الزهد", "zuhd": "الزهد",
    "piety": "الورع", "fear": "الخوف", "hope": "الرجاء", "love": "المحبه", "weeping": "البكاء", "crying": "البكاء",
    "death": "الموت", "prayer": "الصلاه", "night": "الليل", "fasting": "الصوم", "quran": "القران",
    "remembrance": "الذكر", "dhikr": "الذكر", "knowledge": "العلم", "sincerity": "الاخلاص", "trust": "التوكل",
    "contentment": "الرضا", "poverty": "الفقر", "heart": "القلب", "soul": "النفس", "sufi": "الصوفي",
    "saint": "الوليه", "saints": "الاولياء", "god": "الله", "allah": "الله", "prophet": "النبي",
    "women": "النساء", "woman": "المراه", "worship": "العباده", "tears": "الدموع",
}

BOOKS = {
    "sulami": {
        "key": "sulami",
        "label": "al-Sulami (السلمي), Dhikr al-Niswa al-Muta'abbidat as-Sufiyyat (ذكر النسوة المتعبدات الصوفيات)",
        "prefix": "sulami_women",
        "min": MIN_SULAMI,
        "A": "Al-Sulami's Dhikr al-Niswa (early Sufi women)",
    },
    "safwa": {
        "key": "safwa",
        "label": "Ibn al-Jawzi (ابن الجوزي), Sifat al-Safwa (صفة الصفوة) — women biographies",
        "prefix": "safwa_women",
        "min": MIN_SAFWA,
        "A": "Ibn al-Jawzi's Sifat al-Safwa women (pious women saints)",
    },
}
H = "Text is classical Arabic: explain or translate it in the user's language. Replies are short parts for spoken audio; call again with part=N+1 for more."

log = get_logger("FEMALE_AWLIYA")


def _check(q) -> None:
    rows = q("SELECT count(*) FROM t")[0][0]
    for bk, meta in BOOKS.items():
        ents = q("SELECT count(DISTINCT number) FROM t WHERE book_key = ?", [bk])[0][0]
        if ents < meta["min"]:
            raise RuntimeError(f"{REPO} book {bk} has only {ents} entries (expected >= {meta['min']})")
    rabia = q("SELECT count(DISTINCT book_key || '-' || cast(number as varchar)) FROM t WHERE contains(nn, 'رابعه')")[0][0]
    if rabia < 2:
        raise RuntimeError(f"{REPO} is missing Rabia entries (found {rabia} distinct biographies containing رابعه)")
    log.info(f"{REPO} rows={rows} rabia_bios={rabia}")


_fb = FastBook(REPO, "women saints", {"t": "SELECT r, id, book_key, book, book_ar, author, number, name_ar, part, len_text_ar, "
               + NORM_SQL.format(c="name_ar") + " AS nn FROM {src}"}, on_ready=_check)
_q = _fb.q


def _norm(s: str) -> str:
    return re.sub(_DIAC, "", s).translate(str.maketrans(_FROM, _TO))


def _map(q: str, extra: dict) -> str:
    s = _norm(q.lower()).replace("’", "'")
    for en in sorted(extra, key=len, reverse=True):
        s = re.sub(rf"(?<![a-z']){re.escape(en)}(?![a-z'])", " " + extra[en] + " ", s)
    return s


def _name_query(q: str) -> str:
    s = _map(q, NAMES)
    left = re.findall(r"[a-z]{2,}", s)
    if left:
        raise ValueError(
            f"name words {left} are not known; write the name in Arabic (e.g. رابعة العدوية) or a known name such as: "
            + ", ".join(sorted(NAMES)[:20])
        )
    return re.sub(r"\s+", " ", re.sub(r"[^\u0621-\u064A ]", " ", s)).strip()


def _terms(q: str) -> list[str]:
    s = _map(q, {**EN_AR, **NAMES})
    left = re.findall(r"[a-z]{2,}", s)
    if left:
        raise ValueError(
            f"query words {left} are not known in English; use Arabic keywords (e.g. الزهد, التوبه) or one of: "
            + ", ".join(sorted(EN_AR))
        )
    return list(dict.fromkeys(re.findall(r"[\u0621-\u064A0-9]+", s)))


def _find(book: str, person: str) -> int:
    p = str(person).strip()
    if re.fullmatch(r"\d+", p):
        n, last = int(p), _q("SELECT max(number) FROM t WHERE book_key = ?", [book])[0][0]
        if not 1 <= n <= last:
            raise ValueError(f"number {n} is out of range for {book}: entries are 1 to {last}.")
        return n
    nq = _name_query(p)
    if not nq:
        raise ValueError("person must be an entry number or a name.")
    toks = nq.split()
    rows = _q("SELECT number FROM t WHERE book_key = ? AND nn = ? GROUP BY 1 ORDER BY 1 LIMIT 1", [book, nq]) or _q(
        "SELECT number FROM t WHERE book_key = ? AND "
        + " AND ".join("contains(nn, ?)" for _ in toks)
        + " GROUP BY 1 ORDER BY min(length(nn)), 1 LIMIT 1",
        [book] + toks,
    )
    if not rows:
        raise ValueError(
            f"No biography named {nq!r} in {book}. Try {BOOKS[book]['prefix']}_people(query=...) or search."
        )
    return rows[0][0]


def _read_impl(book: str, person: str, part: int, mark: bool = False) -> str:
    meta = BOOKS[book]
    n, p = _find(book, person), int(part)
    last = _q("SELECT max(number) FROM t WHERE book_key = ?", [book])[0][0]
    rows = _q(
        "SELECT id, name_ar, r, (SELECT max(part) FROM t WHERE book_key = ? AND number = ?) "
        "FROM t WHERE book_key = ? AND number = ? AND part = ?",
        [book, n, book, n, p],
    )
    if not rows:
        m = _q("SELECT max(part) FROM t WHERE book_key = ? AND number = ?", [book, n])[0][0]
        raise ValueError(f"part {p} is out of range: entry {n} has parts 1 to {m}.")
    rid, name, r, m = rows[0]
    txt = _fb.texts([r], deadline())[r]["text_ar"]
    note(rid)
    pref = meta["prefix"]
    nxt = f"{pref}_read(person='{n}', part={p + 1})" if p < m else (
        f"{pref}_read(person='{n + 1}')" if n < last else "end of book"
    )
    if mark:
        bookmarks.record(f"{book}_women", f"entry {n}, part {p} of {m}",
                         {"person": str(n), "part": p + 1} if p < m else ({"person": str(n + 1)} if n < last else None))
    return f"{NOTE}\n{meta['label']}. Entry {n}: {name}. Part {p} of {m}:\n{txt}\nNext: {nxt}"


def _people_impl(book: str, query: str | None, page: int) -> str:
    meta = BOOKS[book]
    pg = int(page)
    if pg < 1:
        raise ValueError("page must be 1 or more.")
    f, fp = " WHERE book_key = ?", [book]
    if query and query.strip():
        nq = _name_query(query)
        if not nq:
            raise ValueError(f"query {query!r} has no Arabic letters or known names.")
        f += " AND " + " AND ".join("contains(nn, ?)" for _ in nq.split())
        fp += nq.split()
    rows = _q(f"SELECT number, any_value(name_ar), max(part) FROM t{f} GROUP BY 1 ORDER BY 1", fp)
    if not rows:
        return f"No biography name matches {query!r} in {book}. Try {meta['prefix']}_search()."
    pages = (len(rows) + PEOPLE_PAGE - 1) // PEOPLE_PAGE
    if pg > pages:
        raise ValueError(f"page {pg} is out of range: 1 to {pages}.")
    out = [f"{n}. {nm[:80]} ({k} parts)" for n, nm, k in rows[(pg - 1) * PEOPLE_PAGE : pg * PEOPLE_PAGE]]
    more = (
        f"\nMore: {meta['prefix']}_people(page={pg + 1}{', query=' + repr(query) if query else ''})"
        if pg < pages
        else ""
    )
    return (
        f"{NOTE}\n{meta['label']}: {len(rows)} entries{' matching ' + repr(query) if query else ''}, "
        f"page {pg}/{pages}. Open with {meta['prefix']}_read(person='N').\n"
        + "\n".join(out)
        + more
    )


def _search_impl(book: str, query: str, limit: int) -> str:
    meta = BOOKS[book]
    if not (query or "").strip():
        raise ValueError("query must be non-empty: Arabic keywords, a common English topic word, or a famous name.")
    if not 1 <= int(limit) <= MAX_LIMIT:
        raise ValueError(f"limit {limit} is out of range: use 1 to {MAX_LIMIT}.")
    terms = _terms(query)
    if not terms:
        raise ValueError(f"query {query!r} has no Arabic letters or known English words.")
    dl = deadline()
    hits = _fb.find("nt", [re.escape(x) for x in terms], dl)
    if None in hits:
        raise ValueError(f"{terms[hits.index(None)]!r} is in almost every passage; add a rarer word.")
    common = set.intersection(*(set(h) for h in hits))
    found = {r[0]: r[1:] for r in _q("SELECT r, id, number, part, name_ar FROM t WHERE book_key = ? AND " + IN_ROWS,
                                     [book, rows_arg(common)])}
    top = sorted(found, key=lambda r: (-sum(h[r] for h in hits), found[r][1], found[r][2]))[:int(limit)]
    txt = _fb.texts(top, dl)
    rows = [(*found[r], _norm(txt[r]["text_ar"])) for r in top]
    note(*[r[0] for r in rows])
    if not rows:
        return f"No passage in {book} contains all of {terms}. Try fewer words or {meta['prefix']}_read()."
    out = []
    for _, n, p, name, nt in rows:
        t = re.sub(r"\s+", " ", nt)
        i = max(0, t.find(terms[0]) - 60)
        out.append(
            f"- Entry {n} ({name[:50]}), part {p}: …{t[i:i + SNIPPET_CHARS]}… "
            f"-> {meta['prefix']}_read(person='{n}', part={p})"
        )
    return f"{NOTE}\n{meta['label']}, searched for {' '.join(terms)}:\n" + "\n".join(out)


def _random_impl(book: str) -> str:
    n, p = _q(
        "SELECT number, part FROM t WHERE book_key = ? AND len_text_ar > 400 ORDER BY random() LIMIT 1",
        [book],
    )[0]
    return _read_impl(book, str(n), p)


def _register(book: str) -> None:
    meta = BOOKS[book]
    pref, A = meta["prefix"], meta["A"]

    name = A.split(":")[0]

    def people(query: str | None = None, page: int = 1) -> str:
        return _people_impl(book, query, page)

    def read(person: str | None = None, part: int = 1) -> str:
        return _random_impl(book) if not person else _read_impl(book, person, part, True)

    def search(query: str, limit: int = 3) -> str:
        return _search_impl(book, query, limit)

    for fn, desc in [(people, f"{name}: list the women saints, optionally filtered by name, e.g. Rabia."),
                     (read, f"{name} (Arabic; translate when speaking): read a woman saint's biography by entry number or name, in parts, or a random passage with no person."),
                     (search, f"{name}: find passages about a topic or a woman saint (Arabic or English words).")]:
        fn.__name__ = f"{pref}_{fn.__name__}"
        mcp.tool(name=fn.__name__, description=desc)(logged(log)(fn))


for _bk in BOOKS:
    _register(_bk)
