"""Build the fast byte-range layout of one of Mo's book datasets (read by fast_book.py on the bridge).

  python tools/build_fast_book.py <name> <source.parquet> <out_dir>

Writes <out_dir>/data/:
  layout.bin    b"FBK1" + uint32 header length + zlib(JSON header) + meta parquet bytes + per-field vocab blobs.
                The header has the row count, the byte offset of every rows.bin block and every postings.bin chunk, and per
                indexed field the vocab blob position, token count and the first token of each postings chunk.
                The meta parquet holds every short column (ids, numbers, names, titles) plus r (row number), text lengths and
                word counts; the bridge keeps it, and the vocab, in RAM (no body text).
  rows.bin      zlib blocks of ~32 KB: JSON list of rows, each a list of the long text columns, rows in r order.
  postings.bin  per field, zlib chunks of consecutive tokens (vocab is sorted): uint32 n_tokens, uint32 counts[n_tokens],
                then per token uint32 rows[count] and uint16 tf[count] (occurrences of the token in that row).
Field strings are computed with the same DuckDB SQL the tools used before (normalisation, lower()), then cut into tokens:
maximal runs of the field's token class, so any match of a pattern made of that class lies inside one token."""
from __future__ import annotations

import array
import collections
import io
import json
import os
import re
import struct
import sys
import zlib

import duckdb

DIAC = "[\u064B-\u0652\u0670\u0640]"
FROM, TO = "أإآٱىةؤئ", "اااايهوي"


def norm_sql(c: str) -> str:
    return "translate(regexp_replace(" + c + ", '" + DIAC + "', '', 'g'), '" + FROM + "', '" + TO + "')"


TOKENS = {  # token class per field (a run of these is one token)
    "ar": r"[\u0621-\u064A0-9]+",
    "ascii": r"[a-z0-9_]+",
    "word": r"[\w']+",
    "asciiword": r"[A-Za-z0-9_']+",
    "alnum": r"[a-z0-9]+",
}
AR = lambda c: norm_sql(c)  # noqa: E731

SPECS = {
    "aesop-fables": dict(order="id", meta="id, title", text=["text", "moral"],
                         fields={"lt": ("lower(title || '. ' || text || ' ' || moral)", "ascii")},
                         derived={"dl": "len(string_split(lower(title || '. ' || text || ' ' || moral), ' '))"}),
    "rumi-mathnawi": dict(order="book, verse_start, id", meta="id, book, section, verse_start, verse_end", text=["text_en"],
                          fields={"lt": ("lower(text_en)", "ascii")},
                          derived={"dl": "len(string_split(lower(text_en), ' '))", "len_text_en": "length(text_en)"}),
    "bahjat-al-nufus": dict(order="hadith_number, id",
                            meta="id, hadith_number, covers, bukhari_number, volume, alignment_confidence, quote_overlap, align_score",
                            text=["hadith_ar", "commentary_ar"],
                            fields={"nt": (AR("hadith_ar || ' ' || commentary_ar"), "ar")},
                            derived={"dl": "len(string_split(" + AR("hadith_ar || ' ' || commentary_ar") + ", ' '))"}),
    "prophet-dreams": dict(order="source, dream_number, id",
                           meta="id, source, book_ar, dream_number, covers, dreamer, topic, ref_ar, section_ar, page, licence, source_url",
                           text=["text_ar"], fields={"nt": (AR("text_ar"), "ar")},
                           derived={"dl": "len(string_split(" + AR("text_ar") + ", ' '))", "len_text_ar": "length(text_ar)"}),
    "female-awliya": dict(order="book_key, number, part, id",
                          meta="id, book_key, book, book_ar, author, number, name_ar, part, licence, source_url",
                          text=["text_ar"], fields={"nt": (AR("text_ar"), "ar")}, derived={"len_text_ar": "length(text_ar)"}),
    "hilyat-al-awliya": dict(order="number, part, id", meta="id, volume, number, name_ar, section_ar, part, licence, source_url",
                             text=["text_ar"], fields={"nt": (AR("text_ar"), "ar")}, derived={"len_text_ar": "length(text_ar)"}),
    "sufi-classics": dict(order="book_key, chapter_number, part, id",
                          meta="id, book_key, book, book_ar, author, volume_ar, chapter_number, chapter_title_ar, part, licence, source_url",
                          text=["text_ar"], fields={"nt": (AR("text_ar"), "ar")}, derived={"len_text_ar": "length(text_ar)"}),
    "gospels": dict(order="id", meta="id, book_key, book, chapter, verse, source", text=["text"],
                    fields={"lt": ("lower(text)", "word")}, derived={"len_text": "length(text)"}),
    "ethiopian-canon": dict(order="id", meta="id, book_key, book, chapter, verse, source, language, licence", text=["text"],
                            fields={"lt": ("lower(text)", "word")}, derived={"len_text": "length(text)"}),
    "japanese-phrases": dict(order="id", meta="id, topic, level, eng_id, source", text=["english", "romaji", "japanese"],
                             fields={"le": ("lower(english)", "asciiword"), "romaji": ("romaji", "asciiword")},
                             derived={"len_english": "length(english)", "romaji_ascii": "regexp_full_match(romaji, '[\\x20-\\x7E]+')"}),
    # Maliki fiqh books (Risala: English by Aisha Bewley + Arabic matn; Khalil and Nafrawi: Arabic, OpenITI/Shamela)
    "maliki-risala": dict(order="id", meta="id, doc_id, chapter, chapter_title, section, section_title, part, parts, lang, source_url",
                          text=["text"],
                          fields={"lt": ("lower(CASE WHEN lang = 'en' THEN text ELSE '' END)", "ascii"),
                                  "nt": (AR("CASE WHEN lang = 'ar' THEN text ELSE '' END"), "ar")},
                          derived={"dl": "len(string_split(text, ' '))", "len_text": "length(text)"}),
    "maliki-khalil": dict(order="id", meta="id, doc_id, bab, title, part, parts, source_url", text=["text"],
                          fields={"nt": (AR("text"), "ar")},
                          derived={"dl": "len(string_split(text, ' '))", "len_text": "length(text)"}),
    "maliki-fawakih": dict(order="id", meta="id, doc_id, bab, title, part, parts, source_url", text=["text"],
                           fields={"nt": (AR("text"), "ar")},
                           derived={"dl": "len(string_split(text, ' '))", "len_text": "length(text)"}),
    "tabari-history": dict(order="id", meta="id, doc_id, volume, volume_title, translator, period, section, section_title, part, parts, source_url", text=["text"],
                           fields={"lt": ("lower(volume_title || ' ' || section_title || ' ' || text)", "ascii")},
                           derived={"dl": "len(string_split(text, ' '))", "len_text": "length(text)"}),
    "vault7-archive": dict(order="id", meta="id, doc_id, release, space, title, doc_type, part, parts, source_url", text=["text"],
                           fields={"lt": ("lower(release || ' ' || space || ' ' || title || ' ' || text)", "ascii")},
                           derived={"dl": "len(string_split(text, ' '))", "len_text": "length(text)"}),
    # zine_search answers the first sections that match, so its rows keep the source's order
    "hacker-zines": dict(order="file_row_number", meta="id, zine, issue, article, title, author, chunk_idx, source_url",
                         text=["text"], fields={"lt": ("lower(text)", "alnum")}, derived={"len_text": "length(text)"}),
}
BLOCK_RAW = 32 * 1024
CHUNK_RAW = 32 * 1024


def build(name: str, src: str, out: str) -> dict:
    spec = SPECS[name]
    os.makedirs(f"{out}/data", exist_ok=True)
    db = duckdb.connect()
    db.execute(f"CREATE TABLE s AS SELECT * FROM read_parquet('{src}', file_row_number = true)")  # file_row_number: source order
    db.execute(f"CREATE TABLE o AS SELECT row_number() OVER (ORDER BY {spec['order']}) - 1 AS r, * EXCLUDE (file_row_number) FROM s")
    n = db.execute("SELECT count(*) FROM o").fetchone()[0]
    der = "".join(f", {sql} AS {col}" for col, sql in spec["derived"].items())
    mpath = f"{out}/meta.parquet"
    db.execute(f"COPY (SELECT r, {spec['meta']}{der} FROM o ORDER BY r) TO '{mpath}' (FORMAT parquet, COMPRESSION zstd)")
    meta = open(mpath, "rb").read()
    os.remove(mpath)
    # every source column must land in meta or rows.bin
    cols = [d[0] for d in db.execute("DESCRIBE s").fetchall()]
    metacols = [c.strip() for c in spec["meta"].split(",")]
    lost = set(cols) - set(metacols) - set(spec["text"]) - {"file_row_number"}
    if lost:
        raise SystemExit(f"{name}: columns in neither meta nor text: {sorted(lost)}")

    # rows.bin
    texts = db.execute(f"SELECT {', '.join(spec['text'])} FROM o ORDER BY r").fetchall()
    block_off, block_first, buf, size = [0], [0], [], 0
    with open(f"{out}/data/rows.bin", "wb") as f:
        def flush():
            nonlocal buf, size
            z = zlib.compress(json.dumps(buf, ensure_ascii=False).encode(), 9)
            f.write(z)
            block_off.append(block_off[-1] + len(z))
            buf, size = [], 0
        for i, row in enumerate(texts):
            if buf and size + sum(len(x or "") * 2 for x in row) > BLOCK_RAW:
                flush()
                block_first.append(i)
            buf.append(list(row))
            size += sum(len(x or "") * 2 for x in row)
        flush()
    del texts

    # postings.bin + vocab
    fields, vocab_blobs, post_off = {}, [], 0
    pf = open(f"{out}/data/postings.bin", "wb")
    for fname, (sql, tok) in spec["fields"].items():
        rx = re.compile(TOKENS[tok], re.ASCII if tok in ("asciiword",) else 0)
        post: dict[str, list] = collections.defaultdict(list)
        for r, s in db.execute(f"SELECT r, {sql} FROM o ORDER BY r").fetchall():
            if s is None:
                continue
            for t, c in collections.Counter(rx.findall(s)).items():
                post[t].append((r, min(c, 65535)))
        vocab = sorted(post)
        if any("\n" in t for t in vocab):
            raise SystemExit("newline inside a token")
        chunk_first, chunk_off = [], []
        i = 0
        while i < len(vocab):
            j, raw = i, 0
            while j < len(vocab) and (j == i or raw + 6 * len(post[vocab[j]]) + 4 <= CHUNK_RAW):
                raw += 6 * len(post[vocab[j]]) + 4
                j += 1
            toks = vocab[i:j]
            body = io.BytesIO()
            body.write(struct.pack("<I", len(toks)))
            body.write(array.array("I", [len(post[t]) for t in toks]).tobytes())
            for t in toks:
                body.write(array.array("I", [r for r, _ in post[t]]).tobytes())
                body.write(array.array("H", [c for _, c in post[t]]).tobytes())
            z = zlib.compress(body.getvalue(), 9)
            chunk_first.append(i)
            chunk_off.append(post_off)
            pf.write(z)
            post_off += len(z)
            i = j
        chunk_off.append(post_off)
        vblob = zlib.compress("\n".join(vocab).encode(), 9)
        vocab_blobs.append(vblob)
        fields[fname] = {"tokens": tok, "ntok": len(vocab), "vocab_len": len(vblob),
                         "chunk_first": chunk_first, "chunk_off": chunk_off}
    pf.close()

    header = {"version": 1, "name": name, "n": n, "text_cols": spec["text"], "block_first": block_first, "block_off": block_off,
              "meta_len": len(meta), "fields": fields, "field_order": list(fields)}
    hz = zlib.compress(json.dumps(header, separators=(",", ":")).encode(), 9)
    with open(f"{out}/data/layout.bin", "wb") as f:
        f.write(b"FBK1" + struct.pack("<I", len(hz)) + hz + meta + b"".join(vocab_blobs))
    sizes = {fn: os.path.getsize(f"{out}/data/{fn}") for fn in ("layout.bin", "rows.bin", "postings.bin")}
    print(name, "rows", n, "blocks", len(block_first), {k: v["ntok"] for k, v in fields.items()}, sizes, flush=True)
    return sizes


if __name__ == "__main__":
    build(sys.argv[1], sys.argv[2], sys.argv[3])
