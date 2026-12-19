"""WikiLeaks Vault 7 CIA Archive MCP: search and read the publicly released 2017 WikiLeaks Vault 7 CIA Center for
Cyber Intelligence documentation corpus (Year Zero Confluence wiki + PDF attachments + all 23 subsequent 2017 releases
from Dark Matter through Protego: 24 releases, 8,002 readable text documents, 45,658 passages; no binary payloads or
archives), held on Hugging Face at mohammedtj/vault7-archive and read live via fast_book.py (parallel HTTP byte-range
reads; only the 0.84 MB metadata/vocab layout is kept in RAM).
Tools: vault7_search, vault7_read. Every call logs one stderr line via mcp_tool_log; an unreachable dataset fails the
call aloud."""
from __future__ import annotations

import math
import os
import re

from app import mcp
from fast_book import FastBook, deadline
from mcp_tool_log import get_logger, logged, note

REPO = os.environ.get("VAULT7_HF_REPO", "mohammedtj/vault7-archive")
MAX_LIMIT = 5
MIN_RELEASES = 24
MIN_DOCS = 7500
SNIPPET_CHARS = 220
OVERVIEW_CHARS = 450
LABEL = "WikiLeaks Vault 7 CIA Archive (24 releases, 2017)"

STOP = set("""a an the and or of on in at to for from with without by about as is are was were be been am do does did
not no what when where which who whom whose why how if then than that this these those there here it its i me my we our
you your he she they them his her their can could should would may might must shall will tell give find search please
document documents doc docs file files page pages part parts vault7 vault cia wikileaks leak leaks archive say says
said any some all also very much many more most""".split())

log = get_logger("VAULT7")


def _check(q) -> None:
    rels, docs = q("SELECT count(DISTINCT release), count(DISTINCT doc_id) FROM t")[0]
    if rels < MIN_RELEASES or docs < MIN_DOCS:
        raise RuntimeError(f"{REPO} has {rels} releases and {docs} docs (expected >= {MIN_RELEASES} and >= {MIN_DOCS})")
    log.info(f"{REPO} releases={rels} docs={docs}")


_fb = FastBook(
    REPO,
    "WikiLeaks Vault 7 Archive",
    {"t": "SELECT r, doc_id, release, space, title, doc_type, part, parts, dl FROM {src}"},
    on_ready=_check,
)
_q = _fb.q


def _terms(query: str) -> list[str]:
    raw = re.findall(r"[a-z0-9_]+", query.lower())
    seen: list[str] = []
    for w in raw:
        if len(w) < 2 or w in STOP:
            continue
        if w not in seen:
            seen.append(w)
    if not seen:
        for w in raw:
            if w and w not in seen:
                seen.append(w)
    return seen[:8]


def _word_pattern(w: str) -> str:
    if w.isdigit() or len(w) <= 3:
        return r"(?<=\n)" + re.escape(w) + r"(?=\n)"
    stem = w[:-1] if len(w) > 4 and w.endswith("s") and not w.endswith(("ss", "us", "is")) else w
    return r"(?<=\n)" + re.escape(stem) + r"(?:s|es|ed|ing)?(?=\n)"


def _snippet(text: str, terms: list[str]) -> str:
    low = text.lower()
    pos = -1
    for w in terms:
        i = low.find(w)
        if i >= 0 and (pos < 0 or i < pos):
            pos = i
    if pos < 0:
        s = re.sub(r"\s+", " ", text[:SNIPPET_CHARS]).strip()
        return (s + "...") if len(text) > SNIPPET_CHARS else s
    start = max(0, pos - 60)
    if start > 0:
        sp = text.find(" ", start)
        if 0 < sp < pos:
            start = sp + 1
    end = min(len(text), start + SNIPPET_CHARS)
    if end < len(text):
        sp = text.rfind(" ", start, end)
        if sp > start + 80:
            end = sp
    snip = re.sub(r"\s+", " ", text[start:end]).strip()
    return ("..." if start > 0 else "") + snip + ("..." if end < len(text) else "")


def _list_releases() -> str:
    rows = _q("SELECT release, count(DISTINCT doc_id) AS docs FROM t GROUP BY release ORDER BY docs DESC, release")
    total_docs = sum(r[1] for r in rows)
    lines = [f"{LABEL}: {len(rows)} releases, {total_docs:,} text documents."]
    lines.append(", ".join(f"{rel} ({docs})" for rel, docs in rows))
    lines.append("Use vault7_search(query='...', release='...') to search, then vault7_read(doc_id='...', part=0).")
    return "\n".join(lines)


def _search_impl(query: str = "", release: str = "", limit: int = 5) -> str:
    q = (query or "").strip()
    rel_filter = (release or "").strip()
    if (not q or q.lower() in ("releases", "list", "all")) and not rel_filter:
        note("releases")
        return _list_releases()

    lim = max(1, min(int(limit), MAX_LIMIT))
    dl = deadline()

    if rel_filter:
        pat = f"%{rel_filter.lower()}%"
        meta_rows = _q(
            "SELECT r, doc_id, release, space, title, doc_type, part, parts, dl FROM t WHERE lower(release) LIKE ?",
            [pat],
        )
        if not meta_rows:
            rels = [r[0] for r in _q("SELECT DISTINCT release FROM t ORDER BY release")]
            raise ValueError(f"release {release!r} did not match any Vault 7 release. Available: {', '.join(rels)}.")
    else:
        meta_rows = _q("SELECT r, doc_id, release, space, title, doc_type, part, parts, dl FROM t")

    if not q or q.lower() in ("releases", "list", "all"):
        # List top documents in the requested release (overview first, then distinct docs)
        seen_d: set[str] = set()
        picked = []
        for row in sorted(meta_rows, key=lambda x: (0 if x[5] == "overview" else 1, x[6], x[0])):
            if row[1] in seen_d:
                continue
            seen_d.add(row[1])
            picked.append(row)
            if len(picked) >= lim:
                break
        note(f"rel:{rel_filter}:{len(seen_d)}")
        out = [f"{LABEL} ({rel_filter}): showing {len(picked)} documents."]
        for i, row in enumerate(picked, 1):
            _, doc, rel, space, title, dtype, _, parts, _ = row
            out.append(f"{i}. [{rel}] {title} ({doc}, {dtype}, {parts} parts) — vault7_read(doc_id='{doc}', part=0)")
        return "\n".join(out)

    terms = _terms(q)
    if not terms:
        raise ValueError(f"query {query!r} has no searchable words.")

    meta = {row[0]: row for row in meta_rows}
    n_scope = len(meta)
    avgdl = (sum(row[8] for row in meta_rows) / n_scope) if n_scope else 1.0

    patterns = [_word_pattern(w) for w in terms]
    postings = _fb.find("lt", patterns, dl)
    usable = [(terms[i], p) for i, p in enumerate(postings) if p is not None and len(p) > 0]
    if not usable:
        scope_note = f" in release {release!r}" if rel_filter else ""
        return f"No Vault 7 documents{scope_note} matched {query!r}."

    cov: dict[int, int] = {}
    scores: dict[int, float] = {}
    for w, p in usable:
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
            if w in row[4].lower():
                s += 2.0
            if w in row[2].lower():
                s += 1.0
            if row[5] == "overview":
                s += 0.3
            scores[r] = scores.get(r, 0.0) + s

    if not scores:
        scope_note = f" in release {release!r}" if rel_filter else ""
        return f"No Vault 7 documents{scope_note} matched {query!r}."

    max_cov = max(cov.values())
    ranked = sorted(scores.keys(), key=lambda r: (-cov[r], -scores[r], r))

    chosen: list[int] = []
    seen_docs: set[str] = set()
    for r in ranked:
        d = meta[r][1]
        if d in seen_docs:
            continue
        seen_docs.add(d)
        chosen.append(r)
        if len(chosen) >= lim:
            break

    texts = _fb.texts(chosen, dl)
    note(f"{q}:{len(scores)}")
    scope_lbl = f" ({rel_filter})" if rel_filter else ""
    cov_note = f" (matched {max_cov}/{len(terms)} terms)" if max_cov < len(terms) else ""
    out = [f"{LABEL}: top {len(chosen)} of {len(scores)} matches for {query!r}{scope_lbl}{cov_note}."]
    for i, r in enumerate(chosen, 1):
        _, doc, rel, _, title, _, part, parts, _ = meta[r]
        snip = _snippet(texts[r]["text"], terms)
        out.append(f"{i}. [{rel}] {title} [{doc}, part {part}/{parts}]: {snip}\n   Read: vault7_read(doc_id='{doc}', part={part})")
    return "\n".join(out)


def _read_impl(doc_id: str, part: int = 0) -> str:
    did = (doc_id or "").strip()
    if not did:
        raise ValueError("doc_id is required. Use vault7_search(query='...') to find a document id.")
    p = int(part)
    dl = deadline()

    if p == 0:
        rows = _q(
            "SELECT r, doc_id, release, space, title, doc_type, parts FROM t WHERE lower(doc_id) = lower(?) AND part = 1",
            [did],
        )
        if not rows:
            raise ValueError(f"Vault 7 document {doc_id!r} was not found. Use vault7_search(query='...') to find valid doc_ids.")
        r, real_id, rel, space, title, dtype, parts = rows[0]
        text = _fb.texts([r], dl)[r]["text"]
        opening = re.sub(r"\s+", " ", text[:OVERVIEW_CHARS]).strip()
        if len(text) > OVERVIEW_CHARS:
            opening += "..."
        note(f"{real_id}:0")
        return (
            f"[{rel}] {title} ({real_id})\n"
            f"Section: {space} | Type: {dtype} | Parts: {parts}\n"
            f"Opening: {opening}\n"
            f"Next: vault7_read(doc_id='{real_id}', part=1)"
        )

    rows = _q(
        "SELECT r, doc_id, release, space, title, doc_type, parts FROM t WHERE lower(doc_id) = lower(?) AND part = ?",
        [did, p],
    )
    if not rows:
        any_p = _q("SELECT max(parts), any_value(doc_id) FROM t WHERE lower(doc_id) = lower(?)", [did])[0]
        if any_p[0] is None:
            raise ValueError(f"Vault 7 document {doc_id!r} was not found. Use vault7_search(query='...') to find valid doc_ids.")
        raise ValueError(f"part {p} is out of range for {any_p[1]}: valid parts are 0 (overview) or 1 to {any_p[0]}.")
    r, real_id, rel, space, title, dtype, parts = rows[0]
    text = _fb.texts([r], dl)[r]["text"]
    note(f"{real_id}:{p}/{parts}")
    nxt = f"Next: vault7_read(doc_id='{real_id}', part={p + 1})" if p < parts else "[End of document]"
    return f"[{rel}] {title} ({real_id}) — Part {p}/{parts}\n\n{text}\n\n{nxt}"


@mcp.tool()
@logged(log)
def vault7_search(query: str = "", release: str = "", limit: int = 5) -> str:
    """Search the publicly released 2017 WikiLeaks Vault 7 CIA archive (24 releases: Year Zero Confluence wiki,
    Weeping Angel, Dark Matter, Marble Framework, Grasshopper, Hive, Scribbles, Archimedes, AfterMidnight, Athena,
    Pandemic, Cherry Blossom, Brutal Kangaroo, Elsa, OutlawCountry, BothanSpy, Highrise, UCL/Raytheon, Imperial,
    Dumbo, CouchPotato, ExpressLane, Angelfire, Protego; 8,002 readable text documents, no binary payloads). Call with
    empty query to list all 24 releases, or pass query and optional release filter."""
    return _search_impl(query, release, limit)


@mcp.tool()
@logged(log)
def vault7_read(doc_id: str, part: int = 0) -> str:
    """Read a WikiLeaks Vault 7 CIA document by doc_id from vault7_search. Use part=0 for a document overview
    (release, section, part count, opening excerpt) or part=1..N to read sequential passages."""
    return _read_impl(doc_id, part)

