"""Stream the pinned LPWC graph into the local dictionary-encoded triple store."""

import contextlib
import hashlib
import re
import sqlite3
import sys
import urllib.error
import urllib.request
from collections import defaultdict
from pathlib import Path
from urllib.parse import unquote

RECORD = "https://zenodo.org/records/13881433"
SNAPSHOT = "linkedpaperswithcode_2024-09-05.nt"
FILES = {
    SNAPSHOT: "3512477cd716ef8c1cf71b184b3a16ca",
    "linkedpaperswithcode-ontology.owl": "9323ca49f35a2c63926c3156a1b9a758",
    "linkedpaperswithcode-void.ttl": "a6de489f6a98e11891fab480ee07e41b",
}
LPWC = "https://linkedpaperswithcode.com/"
PROP = LPWC + "property/"
DC = "http://purl.org/dc/terms/"
FOAF = "http://xmlns.com/foaf/0.1/"
FABIO = "http://purl.org/spar/fabio/"
TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
ARXIV = FABIO + "hasArXivId"
ARXIV_FIELDS = (ARXIV, FABIO + "hasArXivID")
TITLES = (DC + "title", FOAF + "name", "http://www.w3.org/2000/01/rdf-schema#label",
          "http://www.w3.org/2004/02/skos/core#prefLabel", "http://dbpedia.org/property/fullname")
BODIES = (DC + "abstract", DC + "description", "http://dbpedia.org/property/acronym",
          "http://dbpedia.org/property/fullname", PROP + "creatorName", PROP + "hasVariant",
          PROP + "hasFramework", PROP + "metricName", PROP + "metricValue")
URLS = (PROP + "hasURLAbstract", FOAF + "homepage", FABIO + "hasURL", DC + "source")
FIELDS = set((TYPE, *ARXIV_FIELDS, *TITLES, *BODIES, *URLS))
CHUNK_LINES = 8000
CHUNK_BYTES = 8 * 1024 * 1024
PROJECTION_SIZE = 1000
CHUNK_IO = 1024 * 1024

# Keep the RDF term spelling (including language and datatype), independent of
# the plain-text values used in FTS. An N-Triples record occupies one line.
_UCHAR = r"\\(?:u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8})"
_IRI_CHARS = r'[^<>"{}|^\x60\\\x00-\x20]*'
_IRI = "<" + _IRI_CHARS + "(?:" + _UCHAR + _IRI_CHARS + ")*>"
_BLANK = r"_:[\w:\-.]+(?<!\.)"
_STRING = r'"[^"\\\r\n]*(?:(?:\\[tbnrf"\'\\]|' + _UCHAR + r')[^"\\\r\n]*)*"'
_LITERAL = _STRING + r"(?:@[a-zA-Z]+(?:-[a-zA-Z0-9]+)*|\^\^" + _IRI + r")?"
_TRIPLE = re.compile(
    rf"[ \t]*({_IRI}|{_BLANK})[ \t]+({_IRI})[ \t]+({_IRI}|{_BLANK}|{_LITERAL})[ \t]*\.[ \t]*(?:#[^\r\n]*)?[\r\n]*"
)
_ESCAPES = {"t": "\t", "b": "\b", "n": "\n", "r": "\r", "f": "\f", "\\": "\\", '"': '"', "'": "'"}
_ESCAPE = re.compile(r"""\\(?:([tbnrf\\"'])|u([0-9A-Fa-f]{4})|U([0-9A-Fa-f]{8}))""")
_ARXIV_ID = re.compile(r"(?:arxiv:\s*|https?://arxiv\.org/(?:abs|pdf)/)?"
                       r"(\d{4}\.\d{4,5}|[a-z][a-z0-9.-]+/\d{7})(?:v\d+)?(?:\.pdf)?", re.I)


def _md5(path):
    digest = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as f:
        while block := f.read(CHUNK_IO):
            digest.update(block)
    return digest.hexdigest()


@contextlib.contextmanager
def _download_lock(path):
    # Kernel locks are released even when the process is killed. The sidecar
    # persists so a second process never locks a different inode by accident.
    with path.open("a+b") as handle:
        if sys.platform == "win32":
            import msvcrt
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def _download(directory, name, checksum):
    target = directory / name
    if target.exists():
        if _md5(target) != checksum:
            raise ValueError(f"Checksum mismatch in {target}. Move it aside and retry.")
        return
    part = directory / (name + ".part")
    offset = part.stat().st_size if part.exists() else 0
    if offset and _md5(part) == checksum:
        part.replace(target)
        return
    headers = {"User-Agent": "Experience-LPWC/1", "Accept-Encoding": "identity"}
    if offset:
        headers["Range"] = f"bytes={offset}-"
    request = urllib.request.Request(f"{RECORD}/files/{name}?download=1", headers=headers)
    try:
        response = urllib.request.urlopen(request, timeout=120)
    except urllib.error.HTTPError as exc:
        if exc.code == 416 and offset:
            part.unlink()
            return _download(directory, name, checksum)
        raise
    with response:
        append = response.status == 206
        if append and not response.headers.get("Content-Range", "").startswith(f"bytes {offset}-"):
            raise OSError("Zenodo returned a range starting at the wrong offset")
        with part.open("ab" if append else "wb") as out:
            while block := response.read(CHUNK_IO):
                out.write(block)
    if _md5(part) != checksum:
        size = part.stat().st_size
        # Servers sometimes terminate a response early without raising. Retain
        # the prefix when its declared transfer length confirms a short read.
        expected = response.headers.get("Content-Length")
        if expected and size < (offset if append else 0) + int(expected):
            raise OSError(f"Incomplete download of {name}. Retry to resume from byte {size}.")
        part.unlink()
        raise ValueError(f"Zenodo checksum mismatch for {name}. Retry the download.")
    part.replace(target)


def download_snapshot(directory):
    """Download and verify the original v3 N-Triples, ontology, and VoID files."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    with _download_lock(directory / ".lpwc-download.lock"):
        for name, checksum in FILES.items():
            _download(directory, name, checksum)
    return directory / SNAPSHOT


def _decode(term):
    if not term.startswith('"'):
        return term[1:-1] if term.startswith("<") else term
    text = term[1:term.rfind('"')]
    if "\\" not in text:
        return text

    def replace(match):
        char, short, long = match.groups()
        return _ESCAPES[char] if char else chr(int(short or long, 16))

    return _ESCAPE.sub(replace, text)


def parse_line(raw):
    line = raw.decode("utf-8")
    if not line.strip() or line.lstrip().startswith("#"):
        return None
    match = _TRIPLE.fullmatch(line)
    if not match:
        raise ValueError("Expected a UTF-8 N-Triples statement")
    return match.groups()


@contextlib.contextmanager
def _write(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _store_rows(conn, rows, source):
    terms = list(dict.fromkeys(term for row in rows for term in row))
    conn.executemany("INSERT OR IGNORE INTO terms(term) VALUES(?)", ((t,) for t in terms))
    ids = {}
    for start in range(0, len(terms), 400):
        group = terms[start:start + 400]
        marks = ",".join("?" for _ in group)
        ids.update(conn.execute(f"SELECT term,id FROM terms WHERE term IN ({marks})", group))
    mapped = [(ids[s], ids[p], ids[o]) for s, p, o in rows]
    conn.executemany("INSERT OR IGNORE INTO triples(s,p,o) VALUES(?,?,?)", mapped)
    if source != "LPWC":
        conn.executemany("INSERT OR IGNORE INTO relation_sources(s,p,o,source) VALUES(?,?,?,?)",
                         ((s, p, o, source) for s, p, o in mapped))


def _triple_stage(conn, f, digest, offset, total, source):
    f.seek(offset)
    end = offset
    while True:
        rows = []
        start = end
        while len(rows) < CHUNK_LINES and end - start < CHUNK_BYTES:
            pos = end
            raw = f.readline()
            if not raw:
                break
            end += len(raw)
            try:
                row = parse_line(raw)
            except (ValueError, UnicodeError) as exc:
                raise ValueError(f"Invalid N-Triples at byte {pos}: {exc}") from exc
            if row:
                # Blank node labels have document scope. Keep the published
                # snapshot spelling; independent local excerpts get their scope.
                if digest != FILES[SNAPSHOT] and any(t.startswith("_:") for t in row):
                    row = tuple("_:h" + digest + "_" + t[2:] if t.startswith("_:") else t for t in row)
                rows.append(row)
        if start == end:
            break
        with _write(conn):
            old_offset = conn.execute("SELECT offset FROM lpwc_import WHERE digest=?", (digest,)).fetchone()[0]
            if old_offset != start:
                raise RuntimeError("Another process is importing this file")
            _store_rows(conn, rows, source)
            total += len(rows)
            conn.execute("UPDATE lpwc_import SET offset=?,statements=? WHERE digest=?", (end, total, digest))
        if start // (64 * CHUNK_IO) != end // (64 * CHUNK_IO):
            print(f"LPWC: {end // CHUNK_IO} MiB, {total:,} statements", file=sys.stderr, flush=True)
    return total


def _first(values, fields):
    return next((value for field in fields for value in values.get(field, ()) if value), "")


def _project_entity(conn, term, values, source):
    if not term.startswith("<" + LPWC):
        return None
    uri = term[1:-1]
    segments = uri[len(LPWC):].split("/")
    if len(segments) < 2 or segments[0] in {"class", "property", "ontology"}:
        return None
    kind = next((v.rsplit("/", 1)[-1] for v in values.get(TYPE, ()) if v.startswith(LPWC + "class/")), segments[0])
    arxiv = _first(values, ARXIV_FIELDS)
    match = _ARXIV_ID.fullmatch(arxiv.strip())
    if match and kind == "paper":
        arxiv = match.group(1).lower()
        mapped = conn.execute("SELECT uri FROM aliases WHERE arxiv=?", (arxiv,)).fetchone()
        if mapped and mapped[0] != uri and mapped[0].startswith("https://arxiv.org/abs/"):
            from .db import merge_entity
            merge_entity(conn, mapped[0], uri)
            conn.execute("UPDATE aliases SET uri=? WHERE arxiv=?", (uri, arxiv))
        else:
            conn.execute("INSERT OR IGNORE INTO aliases(arxiv,uri) VALUES(?,?)", (arxiv, uri))
    fallback = unquote("/".join(segments[1:])).replace("-", " ")
    title = _first(values, TITLES) or fallback
    body = "\n".join(dict.fromkeys(v for field in BODIES for v in values.get(field, ()) if v))
    url = next((v for field in URLS for v in values.get(field, ()) if v.startswith(("https://", "http://"))), "")
    if not url:
        url = f"https://arxiv.org/abs/{arxiv}" if match and kind == "paper" else uri
    return uri, title, body, kind, url, source


def _project(conn, digest, source):
    fields = tuple(f"<{uri}>" for uri in sorted(FIELDS))
    marks = ",".join("?" for _ in fields)
    mapping = dict(conn.execute(f"SELECT id,term FROM terms WHERE term IN ({marks})", fields))
    previous = conn.execute("SELECT projected FROM lpwc_import WHERE digest=?", (digest,)).fetchone()[0]
    # Bound both the query and working set by subject IDs. A class with a
    # million incoming edges never expands into a million search documents.
    while True:
        with _write(conn):
            if source == "LPWC":
                rows = conn.execute("SELECT DISTINCT s FROM triples WHERE s>? ORDER BY s LIMIT ?",
                                    (previous, PROJECTION_SIZE)).fetchall()
            else:
                rows = conn.execute("SELECT DISTINCT s FROM relation_sources WHERE source=? AND s>? ORDER BY s LIMIT ?",
                                    (source, previous, PROJECTION_SIZE)).fetchall()
            if not rows:
                conn.execute("UPDATE lpwc_import SET complete=1 WHERE digest=?", (digest,))
                return
            last = rows[-1][0]
            subjects = [r[0] for r in rows]
            labels = {}
            for i in range(0, len(subjects), 400):
                group = subjects[i:i + 400]
                slots = ",".join("?" for _ in group)
                labels.update(conn.execute(f"SELECT id,term FROM terms WHERE id IN ({slots})", group))
            by_subject = defaultdict(lambda: defaultdict(list))
            if mapping:
                slots = ",".join("?" for _ in mapping)
                # One bounded range scan. SQLite otherwise sometimes selects
                # the object-first index using inaccurate pre-ANALYZE stats.
                table = "triples" if source == "LPWC" else "relation_sources"
                filter_source = "" if source == "LPWC" else " AND t.source=?"
                args = (previous, last, *mapping) if source == "LPWC" else (previous, last, *mapping, source)
                sql = (f"SELECT t.s,t.p,o.term FROM {table} AS t CROSS JOIN terms AS o ON o.id=t.o "
                       f"WHERE t.s>? AND t.s<=? AND t.p IN ({slots}) {filter_source} ORDER BY t.s")
                for subject_id, pred_id, obj in conn.execute(sql, args):
                    by_subject[subject_id][mapping[pred_id][1:-1]].append(_decode(obj))
            docs = (_project_entity(conn, labels[s], by_subject[s], source) for s in subjects)
            conn.executemany(
                "INSERT INTO docs(uri,title,body,kind,url,source) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(uri) DO UPDATE SET "
                "title=CASE WHEN docs.source=excluded.source OR docs.title='' THEN excluded.title ELSE docs.title END,"
                "body=CASE WHEN docs.source=excluded.source OR docs.body='' THEN excluded.body ELSE docs.body END,"
                "kind=CASE WHEN docs.kind='entity' OR docs.source=excluded.source THEN excluded.kind ELSE docs.kind END,"
                "url=CASE WHEN docs.url='' OR docs.source=excluded.source THEN excluded.url ELSE docs.url END "
                "WHERE docs.source=excluded.source OR docs.body='' OR docs.title='' OR docs.kind='entity' OR docs.url=''",
                (doc for doc in docs if doc is not None),
            )
            conn.execute("UPDATE lpwc_import SET projected=? WHERE digest=?", (last, digest))
            previous = last


def import_history(conn: sqlite3.Connection, path):
    """Load local N-Triples in bounded transactions; rerunning resumes a checkpoint."""
    path = Path(path)
    digest = _md5(path)
    source = "LPWC" if digest == FILES[SNAPSHOT] else "urn:md5:" + digest
    if path.name == SNAPSHOT and digest != FILES[SNAPSHOT]:
        raise ValueError(f"Expected Zenodo MD5 {FILES[SNAPSHOT]} for {path.name}, got {digest}")
    conn.execute("CREATE TABLE IF NOT EXISTS lpwc_import (digest TEXT PRIMARY KEY, "
                 "offset INTEGER NOT NULL DEFAULT 0, statements INTEGER NOT NULL DEFAULT 0,"
                 "projected INTEGER NOT NULL DEFAULT 0, complete INTEGER NOT NULL DEFAULT 0)")
    conn.execute("INSERT OR IGNORE INTO lpwc_import(digest) VALUES(?)", (digest,))
    if source != "LPWC":
        conn.execute("CREATE INDEX IF NOT EXISTS rdf_source_subject ON relation_sources(source,s)")
    conn.commit()
    offset, count, complete = conn.execute(
        "SELECT offset,statements,complete FROM lpwc_import WHERE digest=?", (digest,)
    ).fetchone()
    if not complete:
        before = path.stat()
        with path.open("rb") as f:
            count = _triple_stage(conn, f, digest, offset, count, source)
        after = path.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise OSError("The source file changed during import; restore the original snapshot.")
        if digest == FILES[SNAPSHOT] and count != 10_496_849:
            print(f"LPWC: the checksum matches. Parsed {count} statements; v3 VoID lists 10,496,849.",
                  file=sys.stderr)
        _project(conn, digest, source)
    return {"md5": digest, "statements": count, "complete": True}
