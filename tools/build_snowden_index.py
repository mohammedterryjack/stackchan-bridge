"""Build the on-disk SQLite index of the published Snowden documents that snowden_server.py searches and reads.
Run at image build time (Dockerfile). Downloads the Snowchive metadata + extracted-text archive (Libroot's Snowchive,
https://snowchive.org: every Snowden document published by news outlets, The Intercept's SIDtoday release and related
FOIA releases) pinned to one revision, checks its content hash, and writes /opt/snowden/snowden.sqlite:
  docs      one row per document: title, collection, dates, publisher(s), curator description, short code
  texts     the extracted text, cleaned of repeated classification banners and page rules (read in parts with substr)
  docs_fts  contentless FTS5 index (bm25 ranking) over title, tags/programs/people/publishers, descriptions and text
  glossary  Snowchive's glossary of codenames and terms
Fails loudly on any download, hash or count problem. Nothing is fetched at run time."""
import glob, hashlib, io, json, os, re, sqlite3, sys, tarfile, urllib.request

REV = "0d903631163c8a33d988b5529b9d8d76049f4b2a"  # snowchive-meta, 2026-11-19
REV_DATE = "2026-11-19"
CONTENT_SHA256 = "a79dbd54094196ba66179f6063bf1f0e8c8a5b6b5240bd987aaa1a9693b3b5e1"  # all files, sorted paths
URL = f"https://git.disroot.org/libroot/snowchive-meta/archive/{REV}.tar.gz"
EXPECT_DOCS = 3190
OUT = sys.argv[1] if len(sys.argv) > 1 else "/opt/snowden/snowden.sqlite"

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


def main() -> None:
    files = fetch()
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    if os.path.exists(OUT):
        os.remove(OUT)
    db = sqlite3.connect(OUT)
    db.executescript("""
    CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE docs (
      rowid INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, code TEXT NOT NULL UNIQUE, title TEXT, collection TEXT,
      doc_date TEXT, creator TEXT, classification TEXT, pages INTEGER, description TEXT, publication TEXT,
      n_versions INTEGER);
    CREATE VIRTUAL TABLE docs_fts USING fts5(title, tags, description, text, content = '',
      tokenize = 'unicode61 remove_diacritics 2');
    CREATE TABLE texts (rowid INTEGER PRIMARY KEY, text TEXT);
    CREATE TABLE aliases (alias TEXT, doc_rowid INTEGER);
    CREATE TABLE glossary (term TEXT PRIMARY KEY, aka TEXT, definition TEXT, see TEXT);
    """)
    metas = sorted(p for p in files if p.startswith("data/") and p.endswith("/metadata.json"))
    codes: dict[str, str] = {}
    for m in metas:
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
        cur = db.execute(
            "INSERT INTO docs (id, code, title, collection, doc_date, creator, classification, pages, description, "
            "publication, n_versions) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (did, code, (j.get("title") or did).strip(), collection(rel, j), s(doc.get("date_created")),
             s(doc.get("creator")), s(doc.get("banner")) or s(doc.get("classification")), j.get("pages"),
             (j.get("description") or "").strip(), json.dumps(pubs, ensure_ascii=False), n_versions))
        rid = cur.lastrowid
        db.execute("INSERT INTO texts (rowid, text) VALUES (?,?)", (rid, text))
        aka = [a.get("id") for a in j.get("aka_id") or [] if a.get("id")]
        db.executemany("INSERT INTO aliases VALUES (?,?)", [(a.lower(), rid) for a in aka])
        tags = " ".join([s(j.get("tags")), s(doc.get("programs")), s(doc.get("countries")), s(doc.get("people")),
                         s(doc.get("creator")), " ".join(aka),
                         " ".join(f"{p.get('publisher', '')} {p.get('title', '')}" for p in pubs)])
        db.execute("INSERT INTO docs_fts (rowid, title, tags, description, text) VALUES (?,?,?,?,?)",
                   (rid, j.get("title") or did, tags,
                    (j.get("description") or "") + "\n" + (j.get("long_description") or ""), text))
    n = len(metas)
    if n != EXPECT_DOCS:
        raise SystemExit(f"ERROR: expected {EXPECT_DOCS} documents, found {n}")
    g = json.loads(files["project/glossary.json"])
    for e in g:
        db.execute("INSERT OR REPLACE INTO glossary VALUES (?,?,?,?)",
                   (e["term"], json.dumps(e.get("aka") or [], ensure_ascii=False), e.get("definition") or "",
                    json.dumps(e.get("see") or [], ensure_ascii=False)))
    chars = db.execute("SELECT SUM(LENGTH(text)) FROM texts").fetchone()[0]
    db.executemany("INSERT INTO meta VALUES (?,?)", [
        ("source", "Snowchive (Libroot) snowchive-meta"), ("source_rev", REV), ("source_date", REV_DATE),
        ("docs", str(n)), ("glossary", str(len(g))), ("text_chars", str(chars))])
    db.commit()
    db.execute("INSERT INTO docs_fts(docs_fts) VALUES ('optimize')")
    db.commit()
    db.execute("VACUUM")
    db.close()
    print(f"snowden index: {n} docs, {chars / 1e6:.1f} M chars of text, {len(g)} glossary terms, "
          f"source snowchive-meta@{REV[:12]} ({REV_DATE}), {os.path.getsize(OUT) / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
