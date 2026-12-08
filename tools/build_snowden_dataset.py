r"""Build the Hugging Face dataset that snowden_server.py queries live (nothing is baked into the bridge image).
Downloads Libroot's Snowchive metadata + extracted-text archive (https://snowchive.org: every Snowden document published
by news outlets, The Intercept's SIDtoday release and related FOIA releases) pinned to one revision, checks its content
hash, and writes OUT/data/*.parquet and OUT/README.md, ready for `hf upload`:
  data/train.parquet  the cleaned full text, one row per document in n order, 256 documents per row group (n, code, text)
  data/index.parquet  word and word-pair index, one row per term: delta-coded document lists (see its README)
  data/meta.parquet   document cards (metadata, opening, part count) and Snowchive's glossary, one row group
Fails loudly on any download, hash or count problem."""
import hashlib, io, json, os, re, sys, tarfile, unicodedata, urllib.request
from collections import Counter

import pyarrow as pa
import pyarrow.parquet as pq
import duckdb

REV = "0d903631163c8a33d988b5529b9d8d76049f4b2a"  # snowchive-meta, 2026-11-19
REV_DATE = "2026-11-19"
CONTENT_SHA256 = "a79dbd54094196ba66179f6063bf1f0e8c8a5b6b5240bd987aaa1a9693b3b5e1"  # all files, sorted paths
URL = f"https://git.disroot.org/libroot/snowchive-meta/archive/{REV}.tar.gz"
EXPECT_DOCS = 3190
OUT = sys.argv[1] if len(sys.argv) > 1 else "snowden-dataset"

BANNER = re.compile(
    r"^\s*(?:DYNAMIC PAGE\s*--\s*)?(?:HIGHEST POSSIBLE CLASSIFICATION IS\s*)?"
    r"\(?(?:TOP SECRET|SECRET|CONFIDENTIAL|UNCLASSIFIED)(?:\s*//\s*[A-Z0-9 ,/()\-]+)*\)?\s*$", re.I)

FOOTER = re.compile(  # per-page classification footer lines
    r"^\s*(?:derived from:\s*NSA/CSSM\b.*|(?:dated|declassify on):\s*[\d\sA-Za-z]{4,20}|"
    r"classification:\s*(?:top secret|secret|confidential|unclassified)\b.*)\s*$", re.I)


def clean(text: str) -> str:
    """Drop repeated per-page classification banners, page rules and code fences; tidy markdown for speech."""
    out: list[str] = []
    for line in text.replace("\r", "").split("\n"):
        s = line.strip()
        if s in ("---", "```") or BANNER.match(s) or FOOTER.match(s):
            continue
        s = re.sub(r"<br\s*/?>", " ", s, flags=re.I)
        s = re.sub(r"^#{1,6}\s+", "", s)
        s = s.replace("**", "")
        s = re.sub(r"[ \t]+", " ", s)
        if not s and (not out or not out[-1]):
            continue
        out.append(s)
    return "\n".join(out).strip()


def fetch() -> dict[str, bytes]:
    if os.environ.get("SNOWDEN_SRC"):  # a copy of the pinned archive already downloaded
        blob = open(os.environ["SNOWDEN_SRC"], "rb").read()
    else:
        req = urllib.request.Request(URL, headers={"User-Agent": "stackchan-bridge-build"})
        with urllib.request.urlopen(req, timeout=180) as r:
            blob = r.read()
    files: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tf:
        for m in tf.getmembers():
            if m.isfile():
                rel = m.name.split("/", 1)[1] if "/" in m.name else m.name
                files[rel] = tf.extractfile(m).read()
    h = hashlib.sha256()
    for rel in sorted(files, key=lambda p: p.encode()):
        h.update(f"{hashlib.sha256(files[rel]).hexdigest()}  snowchive-meta/{rel}\n".encode())
    if h.hexdigest() != CONTENT_SHA256:
        raise SystemExit(f"ERROR: snowchive-meta@{REV[:12]} content hash {h.hexdigest()} != pinned {CONTENT_SHA256}")
    return files


def collection(rel: str, j: dict) -> str:
    top = rel.split("/")[0]
    if top == "FOIA":
        return "foia"
    if top == "SIDtoday-archive":
        return "sidtoday"
    return "foia" if str(j.get("type") or "").upper() == "FOIA" else "reported"


def s(v) -> str:
    if isinstance(v, list):
        return ", ".join(str(x) for x in v if x)
    return str(v or "")


_TOK = re.compile(r"\w+")
SEP = "\x1f"


def tokens(s: str) -> list[str]:
    r"""Words of a text: NFKD, accents dropped, lower-cased, \w+ runs of 2 to 40 characters. snowden_server.py uses the
    same rule for queries."""
    s = "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c)).lower()
    return [t for t in _TOK.findall(s) if 2 <= len(t) <= 40]


OPENING_CHARS = 1500
PART_CHARS = 700  # same as snowden_server.py


def split_parts(text: str) -> list[str]:
    """The ~PART_CHARS parts snowden_server.py reads; same cut rule."""
    out, start, n = [], 0, len(text)
    while start < n:
        if n - start <= PART_CHARS:
            out.append(text[start:n])
            break
        cut = max(text.rfind(" ", start + PART_CHARS // 2, start + PART_CHARS),
                  text.rfind("\n", start + PART_CHARS // 2, start + PART_CHARS))
        end = cut if cut > start else start + PART_CHARS
        out.append(text[start:end])
        start = end
        while start < n and text[start].isspace():
            start += 1
    return out


def main() -> None:
    files = fetch()
    metas = sorted(p for p in files if p.startswith("data/") and p.endswith("/metadata.json"))
    codes: dict[str, str] = {}
    docs, texts, post, big = [], [], [], []
    for n, m in enumerate(metas):
        d = m[: -len("/metadata.json")]
        rel = d[len("data/"):]
        did = d.rsplit("/", 1)[-1]
        j = json.loads(files[m])
        raw = files.get(f"{d}/{did}.md")
        if raw is None:
            raise SystemExit(f"ERROR: no extracted text for {rel}")
        text = clean(raw.decode("utf-8"))
        code = hashlib.sha1(did.encode()).hexdigest()[:6]
        if code in codes:
            raise SystemExit(f"ERROR: short code collision {code}: {did} and {codes[code]}")
        codes[code] = did
        doc = j.get("document") or {}
        pubs = [{k: p.get(k) for k in ("publisher", "date_published", "title") if p.get(k)}
                for p in j.get("publication") or [] if not p.get("reporting_only")]
        n_versions = len({p[len(d) + 10:].split("/")[0] for p in files if p.startswith(f"{d}/versions/")})
        title = (j.get("title") or did).strip()
        aka = [a.get("id") for a in j.get("aka_id") or [] if a.get("id")]
        tags = " ".join([s(j.get("tags")), s(doc.get("programs")), s(doc.get("countries")), s(doc.get("people")),
                         s(doc.get("creator")), " ".join(aka),
                         " ".join(f"{p.get('publisher', '')} {p.get('title', '')}" for p in pubs)])
        desc = (j.get("description") or "").strip()
        toks = tokens(" \n".join([title, tags, desc, (j.get("long_description") or ""), text]))
        for t, c in Counter(toks).items():
            post.append((t, n, c))
        for b in set(zip(toks, toks[1:])):
            big.append((b[0] + SEP + b[1], n))
        docs.append(dict(n=n, id=did, code=code, title=title, collection=collection(rel, j), doc_date=s(doc.get("date_created")),
                         creator=s(doc.get("creator")), classification=s(doc.get("banner")) or s(doc.get("classification")),
                         pages=j.get("pages"), description=desc, publication=json.dumps(pubs, ensure_ascii=False),
                         n_versions=n_versions, aliases=json.dumps([a.lower() for a in aka], ensure_ascii=False),
                         tokens=len(toks)))
        texts.append(dict(n=n, code=code, text=text))
    if len(metas) != EXPECT_DOCS:
        raise SystemExit(f"ERROR: expected {EXPECT_DOCS} documents, found {len(metas)}")
    g = json.loads(files["project/glossary.json"])
    gl = {}
    for e in g:
        gl[e["term"]] = dict(term=e["term"], aka=json.dumps(e.get("aka") or [], ensure_ascii=False),
                             definition=e.get("definition") or "", see=json.dumps(e.get("see") or [], ensure_ascii=False))
    out = os.path.join(OUT, "data")
    os.makedirs(out, exist_ok=True)
    tmp = os.path.join(OUT, ".stage")
    os.makedirs(tmp, exist_ok=True)
    i32, s_ = pa.int32(), pa.string()

    def w(path, rows, schema, rg):
        t = pa.Table.from_pylist(rows, schema=schema) if rows and isinstance(rows[0], dict) \
            else pa.table({f.name: [r[i] for r in rows] for i, f in enumerate(schema)}, schema=schema)
        pq.write_table(t, path, compression="zstd", row_group_size=rg)

    w(os.path.join(tmp, "docs.parquet"), docs, pa.schema([("n", i32), ("id", s_), ("code", s_), ("title", s_), ("collection", s_),
        ("doc_date", s_), ("creator", s_), ("classification", s_), ("pages", i32), ("description", s_), ("publication", s_),
        ("n_versions", i32), ("aliases", s_), ("tokens", i32)]), 4000)
    w(os.path.join(tmp, "postings.parquet"), sorted(post), pa.schema([("term", s_), ("n", i32), ("tf", i32)]), 100000)
    w(os.path.join(tmp, "bigrams.parquet"), sorted(big), pa.schema([("term", s_), ("n", i32)]), 100000)
    w(os.path.join(tmp, "glossary.parquet"), list(gl.values()), pa.schema([("term", s_), ("aka", s_), ("definition", s_),
                                                                          ("see", s_)]), 4000)
    # train: whole texts, 256 documents per row group (small parquet footer, so a read is a few remote requests)
    w(os.path.join(out, "train.parquet"), texts, pa.schema([("n", i32), ("code", s_), ("text", pa.large_string())]), 256)

    c = duckdb.connect()
    T = lambda n: "'" + os.path.join(tmp, n).replace("'", "''") + "'"
    # index: one row per word (delta-coded docs + tf) and per word pair (delta-coded docs, tf NULL)
    c.execute(f"""CREATE TEMP TABLE p AS WITH x AS (SELECT term, n, tf, n - lag(n, 1, 0) OVER (PARTITION BY term ORDER BY n) AS d
                  FROM read_parquet({T('postings.parquet')}))
                  SELECT term, list(d ORDER BY n) AS dd, list(tf ORDER BY n) AS tt FROM x GROUP BY term""")
    c.execute(f"""CREATE TEMP TABLE b AS WITH x AS (SELECT DISTINCT term, n FROM read_parquet({T('bigrams.parquet')})),
                  y AS (SELECT term, n, n - lag(n, 1, 0) OVER (PARTITION BY term ORDER BY n) AS d FROM x)
                  SELECT term, list(d ORDER BY n) AS dd FROM y GROUP BY term""")
    c.execute(f"""COPY (SELECT coalesce(p.term, b.term) AS term, CASE WHEN p.dd IS NULL THEN b.dd ELSE p.dd END AS docs, p.tt AS tf
                  FROM p FULL OUTER JOIN b ON p.term = b.term ORDER BY term)
                  TO '{os.path.join(out, 'index.parquet')}' (FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE 16000)""")
    # meta: document cards + glossary, one row group
    FS = "\x1e"
    nparts = {t["n"]: len(split_parts(t["text"])) for t in texts}
    cards = []
    for d, t in zip(docs, texts):
        assert d["n"] == t["n"]
        fields = [d["id"], d["code"], d["title"], d["collection"], d["doc_date"], d["creator"], d["classification"],
                  "" if d["pages"] is None else str(d["pages"]), d["description"], d["publication"], str(d["n_versions"]),
                  d["aliases"], str(d["tokens"]), t["text"][:OPENING_CHARS], str(nparts[d["n"]])]
        if any(FS in (f or "") for f in fields):
            raise SystemExit(f"ERROR: U+001E separator found in document {d['id']}")
        cards.append((d["n"], "d", FS.join(f or "" for f in fields)))
    for g_ in gl.values():
        cards.append((-1, "g", FS.join([g_["term"], g_["aka"], g_["definition"]])))
    c.execute("CREATE TEMP TABLE m (n int, kind varchar, card varchar)")
    c.executemany("INSERT INTO m VALUES (?,?,?)", cards)
    c.execute(f"COPY (SELECT * FROM m ORDER BY kind DESC, n) TO '{os.path.join(out, 'meta.parquet')}' (FORMAT parquet, COMPRESSION zstd)")
    for f in os.listdir(tmp):
        os.remove(os.path.join(tmp, f))
    os.rmdir(tmp)
    n_index = pq.ParquetFile(os.path.join(out, "index.parquet")).metadata.num_rows
    chars = sum(len(t["text"]) for t in texts)
    readme = rf"""---
license: other
language: [en]
pretty_name: Snowden documents (Snowchive text + search index)
tags: [snowden, nsa, leaks, sidtoday, foia]
---

# Snowden documents

Metadata and extracted text of the published Snowden documents from Libroot's [Snowchive](https://snowchive.org)
(`snowchive-meta`, revision `{REV}`, {REV_DATE}): {len(docs):,} documents = {sum(d['collection'] == 'reported' for d in docs)} reported Snowden
documents as published by news outlets, {sum(d['collection'] == 'sidtoday' for d in docs):,} SIDtoday newsletters (The Intercept's bulk release) and
{sum(d['collection'] == 'foia' for d in docs)} related FOIA releases; {chars / 1e6:.1f} M characters of text. Used by the Stack-chan
`snowden_search` / `snowden_read` tools, queried live with DuckDB like the book datasets (remote parquet, nothing stored on the bridge).

The layout keeps each tool call to two small remote reads (one statement per file), because every HTTP range request to
Hugging Face costs about a second from the bridge.

| file | rows | contents |
|---|---|---|
| `data/train.parquet` | {len(texts):,} | `n`, `code`, `text`: the extracted text with repeated classification banners, page rules and code fences removed; 256 documents per row group |
| `data/index.parquet` | {n_index:,} | one row per word and per adjacent word pair (`term` = w1 U+001F w2), sorted by term, row groups of 16,000: `docs` (delta-coded document numbers `n`), `tf` (count in that document; NULL for pairs). Words from title, tags, descriptions and text |
| `data/meta.parquet` | {len(cards):,} | one row group: `kind` = `d` for a document, `g` for a glossary entry. A document `card` is 15 fields joined by U+001E: id, 6-character code, title, collection (reported / sidtoday / foia), date, creator, marking, pages, curator description, publication (JSON), other-copies count, aliases (JSON), tokens, opening (first {OPENING_CHARS:,} characters of the text), parts (number of ~700-character parts). A glossary card: term, aka (JSON), definition |

Words: NFKD, accents dropped, lower-cased, `\w+` runs of 2 to 40 characters.

Source: [snowchive-meta](https://git.disroot.org/libroot/snowchive-meta). Metadata is CC0 1.0; the document texts are
reproduced as published by the outlets listed in each document's metadata. Only documents already published are included.
"""
    open(os.path.join(OUT, "README.md"), "w").write(readme)
    print(f"snowden dataset: {len(docs)} docs, {chars / 1e6:.1f} M chars, {n_index:,} index rows, {len(gl)} glossary terms, "
          f"snowchive-meta@{REV[:12]} -> {OUT}")


if __name__ == "__main__":
    main()
