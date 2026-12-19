"""Al-Tabari History MCP: Abu Ja'far Muhammad b. Jarir al-Tabari's Tarikh al-Rusul wa al-Muluk (The History of
al-Tabari), complete 39 volumes in English (SUNY Press translation series, Creation to 302 AH / 915 CE + Vol. 39
Biographies), from hf://datasets/mohammedtj/tabari-history (fast byte-range layout, read through fast_book.py:
volume/section metadata and word list in RAM, passage text read on demand).
Tools: tabari_contents, tabari_read, tabari_search. Every call logs one stderr line via mcp_tool_log; an unreachable
dataset fails the call aloud."""
from __future__ import annotations

import math
import re

from app import mcp
from fast_book import FastBook, deadline

import bookmarks

from mcp_tool_log import get_logger, logged, note

REPO = "mohammedtj/tabari-history"
MAX_LIMIT = 5
MIN_VOLUMES = 39
MIN_SECTIONS = 450
SNIPPET_CHARS = 240
LABEL = "al-Tabari, The History of al-Tabari (Tarikh al-Rusul wa al-Muluk, 39 vols., English)"
NOTE = "[Classical Islamic universal history (d. 310/923). Numbers in [brackets] are Leiden edition page references.]"

STOP = set("""a an the and or of on in at to for from with without by about as is are was were be been am do does did
not no what when where which who whom whose why how if then than that this these those there here it its i me my we our
you your he she they them his her their can could should would may might must shall will tell give find search please
book history tabari al volume volumes section sections part parts say says said any some all also very much many more
most""".split())

log = get_logger("TABARI")


def _check(q) -> None:
    vols, secs = q("SELECT count(DISTINCT volume), count(DISTINCT doc_id) FROM t")[0]
    if vols < MIN_VOLUMES or secs < MIN_SECTIONS:
        raise RuntimeError(f"{REPO} has {vols} volumes and {secs} sections (expected >= {MIN_VOLUMES} and >= {MIN_SECTIONS})")
    log.info(f"{REPO} volumes={vols} sections={secs}")


_fb = FastBook(
    REPO,
    "History of al-Tabari",
    {"t": "SELECT r, doc_id, volume, volume_title, translator, period, section, section_title, part, parts, dl FROM {src}"},
    on_ready=_check,
)
_q = _fb.q


def _parse_doc_id(doc_id) -> tuple[int, int | None]:
    s = str(doc_id).strip().lower().lstrip("v")
    m = re.fullmatch(r"(\d+)(?:\.(\d+))?", s)
    if not m:
        raise ValueError(f"doc_id {doc_id!r} must look like '15.2' (volume.section) or '15' (a volume). Use tabari_contents() to browse.")
    return int(m.group(1)), (None if m.group(2) is None else int(m.group(2)))


def _read_passage(v: int, s: int | None, p: int, mark: bool) -> str:
    if s is None:
        # Default to first main-text section (section > 0) so reading a volume skips Translator's Foreword unless V.0 is requested
        row = _q("SELECT min(section) FROM t WHERE volume = ? AND section > 0", [v])[0][0]
        if row is None:
            row = _q("SELECT min(section) FROM t WHERE volume = ?", [v])[0][0]
        if row is None:
            raise ValueError(f"volume {v} is out of range: The History of al-Tabari has volumes 1 to 39. Use tabari_contents().")
        s = row
    rows = _q("SELECT r, doc_id, volume_title, translator, period, section_title, parts FROM t WHERE volume = ? AND section = ? AND part = ?", [v, s, p])
    if not rows:
        any_p = _q("SELECT max(parts) FROM t WHERE volume = ? AND section = ?", [v, s])[0][0]
        if any_p is None:
            secs = _q("SELECT min(section), max(section) FROM t WHERE volume = ?", [v])[0]
            if secs[0] is None:
                raise ValueError(f"volume {v} is out of range: The History of al-Tabari has volumes 1 to 39. Use tabari_contents().")
            raise ValueError(f"section {v}.{s} does not exist: volume {v} has sections {secs[0]} to {secs[1]}. Use tabari_contents(volume={v}).")
        raise ValueError(f"part {p} is out of range: section {v}.{s} has parts 1 to {any_p}.")
    r, doc, vtitle, trans, period, stitle, m = rows[0]
    txt = _fb.texts([r], deadline())[r]["text"]
    note(doc)
    if p < m:
        nxt, args = f"tabari_read(doc_id='{doc}', part={p + 1})", {"doc_id": doc, "part": p + 1}
    else:
        nr = _q("SELECT doc_id FROM t WHERE part = 1 AND r > ? ORDER BY r LIMIT 1", [r])
        nxt, args = (f"tabari_read(doc_id='{nr[0][0]}')", {"doc_id": nr[0][0]}) if nr else ("end of book", None)
    if mark:
        bookmarks.record("tabari", f"volume {v}, section {doc}, part {p} of {m}", args)
    return (
        f"{NOTE}\n{LABEL}. Volume {v}: {vtitle} ({period}, tr. {trans}). "
        f"Section {doc}: {stitle}. Part {p}/{m}:\n{txt}\nNext: {nxt}"
    )


def _read_impl(doc_id="", part: int = 1, random: bool = False, mark: bool = False) -> str:
    if random:
        v, s = _q("SELECT volume, section FROM t WHERE part = 1 AND section > 0 ORDER BY random() LIMIT 1")[0]
        return _read_passage(v, s, 1, False)
    if not str(doc_id).strip():
        raise ValueError("Pass a doc_id like '15.2' (volume.section) or '15' (volume), or set random=True. Use tabari_contents() to browse.")
    v, s = _parse_doc_id(doc_id)
    return _read_passage(v, s, int(part), mark)


def _contents_impl(volume: int | None = None, query: str | None = None) -> str:
    if query and query.strip():
        q = query.strip()
        terms = [w for w in re.findall(r"[a-z0-9]+", q.lower()) if w not in STOP] or re.findall(r"[a-z0-9]+", q.lower())
        if not terms:
            raise ValueError(f"query {query!r} has no searchable words.")
        rows = _q("SELECT doc_id, volume, volume_title, period, section_title, parts FROM t WHERE part = 1 ORDER BY r")
        rxs = [re.compile(r"\b" + re.escape(w), re.I) for w in terms]
        hit = []
        for row in rows:
            hay = f"vol {row[1]} {row[2]} {row[3]} {row[4]}"
            matched = sum(1 for rx in rxs if rx.search(hay))
            if matched:
                hit.append((matched, row))
        hit.sort(key=lambda x: (-x[0], x[1][1]))
        if not hit:
            return f"No History of al-Tabari volume or section title matches {query!r}. Try tabari_search() to search the full text."
        out = [f"{d}: Vol. {v} ({vt}) — {st} ({m} parts)" for _, (d, v, vt, _, st, m) in hit[:25]]
        more = f"\n({len(hit) - 25} more: use a more specific query)" if len(hit) > 25 else ""
        return f"{LABEL}: {len(hit)} sections with a title matching {query!r}. Open with tabari_read(doc_id='V.S').\n" + "\n".join(out) + more
    if volume is None:
        rows = _q("SELECT volume, any_value(volume_title), any_value(period), count(DISTINCT doc_id) FROM t GROUP BY volume ORDER BY volume")
        out = [f"{v}. {vt} ({per}, {n} sections)" for v, vt, per, n in rows]
        return f"{LABEL}: {len(rows)} volumes. Open one with tabari_contents(volume=N), read with tabari_read(doc_id='V.S').\n" + "\n".join(out)
    v = int(volume)
    rows = _q("SELECT doc_id, volume_title, translator, period, section_title, parts FROM t WHERE volume = ? AND part = 1 ORDER BY section", [v])
    if not rows:
        raise ValueError(f"volume {v} is out of range: The History of al-Tabari has volumes 1 to 39. Use tabari_contents().")
    _, vt, tr, per, _, _ = rows[0]
    out = [f"{d}: {st} ({m} parts)" for d, _, _, _, st, m in rows]
    return f"Volume {v}: {vt} ({per}, tr. {tr}) — {len(rows)} sections. Open with tabari_read(doc_id='V.S').\n" + "\n".join(out)


def _terms(query: str) -> list[str]:
    raw = re.findall(r"[a-z0-9]+", query.lower())
    seen, out = set(), []
    for w in raw:
        if w in STOP or len(w) < 2:
            continue
        if w not in seen:
            seen.add(w)
            out.append(w)
    if not out:
        out = [w for w in raw if len(w) >= 2]
    return out[:8]


def _word_pattern(w: str) -> str:
    if w.isdigit() or len(w) <= 3:
        return r"(?<=\n)" + re.escape(w) + r"(?=\n)"
    stem = w[:-1] if len(w) > 4 and w.endswith("s") and not w.endswith(("ss", "us", "is")) else w
    return r"(?<=\n)" + re.escape(stem) + r"(?:s|es|ed|ing|er|ian|ite|ites)?(?=\n)"


def _snippet(text: str, terms: list[str]) -> str:
    low = text.lower()
    pos = -1
    for w in terms:
        i = low.find(w)
        if i >= 0 and (pos < 0 or i < pos):
            pos = i
    if pos < 0:
        s = text[:SNIPPET_CHARS].replace("\n", " ")
        return (s + "...") if len(text) > SNIPPET_CHARS else s
    start = max(0, pos - 70)
    if start > 0:
        sp = text.find(" ", start)
        if 0 < sp < pos:
            start = sp + 1
    end = min(len(text), start + SNIPPET_CHARS)
    if end < len(text):
        sp = text.rfind(" ", start, end)
        if sp > start + 100:
            end = sp
    snip = re.sub(r"\s+", " ", text[start:end]).strip()
    return ("..." if start > 0 else "") + snip + ("..." if end < len(text) else "")


def _search_impl(query: str, volume: int | None = None, limit: int = 3) -> str:
    q = (query or "").strip()
    if not q:
        raise ValueError("query must not be empty.")
    lim = max(1, min(int(limit), MAX_LIMIT))
    terms = _terms(q)
    if not terms:
        raise ValueError(f"query {query!r} has no searchable words.")
    dl = deadline()

    # Load rows in scope (all 39 volumes or one volume) from in-memory DuckDB
    if volume is not None:
        v = int(volume)
        if not (1 <= v <= 39):
            raise ValueError(f"volume {v} is out of range: The History of al-Tabari has volumes 1 to 39.")
        meta_rows = _q("SELECT r, doc_id, volume, volume_title, section, section_title, part, parts, dl FROM t WHERE volume = ?", [v])
    else:
        meta_rows = _q("SELECT r, doc_id, volume, volume_title, section, section_title, part, parts, dl FROM t")

    meta = {row[0]: row for row in meta_rows}
    n_scope = len(meta)
    avgdl = (sum(row[8] for row in meta_rows) / n_scope) if n_scope else 1.0

    patterns = [_word_pattern(w) for w in terms]
    postings = _fb.find("lt", patterns, dl)
    usable = [(terms[i], p) for i, p in enumerate(postings) if p is not None and len(p) > 0]
    if not usable:
        return f"No passages in The History of al-Tabari matched {query!r}."

    # Score every row matching at least one term; rank by (concept count, BM25 + title bonus + main-text bias)
    cov: dict[int, int] = {}
    scores: dict[int, float] = {}
    for w, p in usable:
        # Filter to scope
        df = sum(1 for r in p if r in meta)
        if df == 0:
            continue
        idf = math.log(1.0 + (n_scope - df + 0.5) / (df + 0.5))
        for r, tf in p.items():
            row = meta.get(r)
            if row is None:
                continue
            cov[r] = cov.get(r, 0) + 1
            s = idf * tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * row[8] / avgdl))
            if w in row[5].lower():
                s += 1.5
            elif w in row[3].lower():
                s += 0.35
            scores[r] = scores.get(r, 0.0) + s

    if not scores:
        scope_note = f" in volume {volume}" if volume is not None else ""
        return f"No passages in The History of al-Tabari{scope_note} matched {query!r}."

    # Prefer rows with highest concept coverage, then BM25 (+0.15 for main text over foreword)
    max_cov = max(cov.values())
    ranked = sorted(
        scores.keys(),
        key=lambda r: (-cov[r], -(scores[r] + (0.15 if meta[r][4] > 0 else 0.0)), r),
    )
    # Deduplicate by doc_id if more than 2 hits from same section, keeping top diversity
    chosen: list[int] = []
    per_doc: dict[str, int] = {}
    for r in ranked:
        d = meta[r][1]
        if per_doc.get(d, 0) >= 2:
            continue
        chosen.append(r)
        per_doc[d] = per_doc.get(d, 0) + 1
        if len(chosen) >= lim:
            break

    texts = _fb.texts(chosen, dl)
    note(f"{q}:{len(scores)}")
    scope_lbl = f" (Vol. {volume})" if volume is not None else ""
    cov_note = f" (matched {max_cov}/{len(terms)} terms)" if max_cov < len(terms) else ""
    out = [f"{LABEL}: top {len(chosen)} of {len(scores)} matches for {query!r}{scope_lbl}{cov_note}."]
    for i, r in enumerate(chosen, 1):
        _, doc, vol, vtitle, _, stitle, part, parts, _ = meta[r]
        snip = _snippet(texts[r]["text"], terms)
        out.append(f"{i}. Vol. {vol} ({vtitle}) — {stitle} [{doc}, part {part}/{parts}]: {snip}\n   Read: tabari_read(doc_id='{doc}', part={part})")
    return "\n".join(out)


@mcp.tool()
@logged(log)
def tabari_contents(volume: int | None = None, query: str | None = None) -> str:
    """List volumes or sections of The History of al-Tabari (39 volumes, Creation to 302 AH / 915 CE + Vol. 39
    Biographies). Call with no args for all 39 volumes, volume=N for its sections/years, or query='...' to filter titles."""
    return _contents_impl(volume, query)


@mcp.tool()
@logged(log)
def tabari_read(doc_id: str | int = "", part: int = 1, random: bool = False) -> str:
    """Read a passage of The History of al-Tabari by doc_id ('15.2' = volume 15 section 2, or '15' for volume 15's
    opening) and part (1..parts), or set random=True. Saves the 'tabari' reading bookmark on normal reads."""
    return _read_impl(doc_id, part, random, mark=True)


@mcp.tool()
@logged(log)
def tabari_search(query: str, volume: int | None = None, limit: int = 3) -> str:
    """Search the full English text of all 39 volumes of The History of al-Tabari (Tarikh al-Rusul wa al-Muluk) for
    events, people, battles, caliphs, prophets, or Hijri years. Optional volume=1..39 restricts to one volume."""
    return _search_impl(query, volume, limit)
