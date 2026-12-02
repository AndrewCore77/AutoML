"""Shared RDF store and transactional ingestion of cited, additive observations."""

import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import struct
from urllib.parse import urlsplit


LPWC = "https://linkedpaperswithcode.com/"
PROP = LPWC + "property/"
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
TITLE = "http://purl.org/dc/terms/title"
ABSTRACT = "http://purl.org/dc/terms/abstract"
ARXIV = "http://purl.org/spar/fabio/hasArXivId"
CLAIM_KINDS = {"principle", "assumption", "limitation", "applicability", "result", "method",
               "formula", "architecture", "hyperparameter", "recommendation"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS terms(id INTEGER PRIMARY KEY,term TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS triples(s INTEGER NOT NULL,p INTEGER NOT NULL,o INTEGER NOT NULL,
 PRIMARY KEY(s,p,o)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS triples_ops ON triples(o,p,s);
CREATE INDEX IF NOT EXISTS triples_pso ON triples(p,s,o);
CREATE TABLE IF NOT EXISTS relation_sources(s INTEGER,p INTEGER,o INTEGER,source TEXT,
 PRIMARY KEY(s,p,o,source)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS docs(id INTEGER PRIMARY KEY,uri TEXT NOT NULL UNIQUE,title TEXT NOT NULL,
 body TEXT NOT NULL,kind TEXT NOT NULL,url TEXT NOT NULL,source TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS docs_kind_title ON docs(kind,title COLLATE NOCASE);
CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5(title,body,content='docs',content_rowid='id',
 tokenize='unicode61 remove_diacritics 2');
CREATE TRIGGER IF NOT EXISTS docs_ai AFTER INSERT ON docs BEGIN
 INSERT INTO docs_fts(rowid,title,body) VALUES(new.id,new.title,new.body); END;
CREATE TRIGGER IF NOT EXISTS docs_ad AFTER DELETE ON docs BEGIN
 INSERT INTO docs_fts(docs_fts,rowid,title,body) VALUES('delete',old.id,old.title,old.body); END;
CREATE TRIGGER IF NOT EXISTS docs_au AFTER UPDATE OF title,body ON docs
 WHEN old.title!=new.title OR old.body!=new.body BEGIN
 INSERT INTO docs_fts(docs_fts,rowid,title,body) VALUES('delete',old.id,old.title,old.body);
 INSERT INTO docs_fts(rowid,title,body) VALUES(new.id,new.title,new.body);
 DELETE FROM vectors WHERE doc_id=new.id; END;
CREATE TABLE IF NOT EXISTS aliases(arxiv TEXT PRIMARY KEY,uri TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS vectors(doc_id INTEGER REFERENCES docs(id) ON DELETE CASCADE,
 model TEXT NOT NULL,dim INTEGER NOT NULL,data BLOB NOT NULL,PRIMARY KEY(doc_id,model));
CREATE INDEX IF NOT EXISTS vector_space ON vectors(model,dim,doc_id);
CREATE TABLE IF NOT EXISTS claims(id INTEGER PRIMARY KEY,doc_id INTEGER NOT NULL REFERENCES docs(id) ON DELETE CASCADE,
 kind TEXT NOT NULL,text TEXT NOT NULL,quote TEXT NOT NULL,source TEXT NOT NULL,section TEXT NOT NULL,
 passage TEXT NOT NULL, UNIQUE(doc_id,kind,text,quote,source,section));
CREATE VIRTUAL TABLE IF NOT EXISTS claims_fts USING fts5(text,quote,content='claims',content_rowid='id');
CREATE TRIGGER IF NOT EXISTS claims_ai AFTER INSERT ON claims BEGIN
 INSERT INTO claims_fts(rowid,text,quote) VALUES(new.id,new.text,new.quote); END;
CREATE TRIGGER IF NOT EXISTS claims_ad AFTER DELETE ON claims BEGIN
 INSERT INTO claims_fts(claims_fts,rowid,text,quote) VALUES('delete',old.id,old.text,old.quote); END;
CREATE TABLE IF NOT EXISTS evaluations(doc_id INTEGER REFERENCES docs(id) ON DELETE CASCADE,
 identity TEXT NOT NULL,source TEXT NOT NULL,details TEXT NOT NULL,PRIMARY KEY(doc_id,identity));
CREATE TABLE IF NOT EXISTS claim_vectors(claim_id INTEGER PRIMARY KEY REFERENCES claims(id) ON DELETE CASCADE,
 model TEXT NOT NULL,dim INTEGER NOT NULL,data BLOB NOT NULL);
CREATE INDEX IF NOT EXISTS claim_vector_space ON claim_vectors(model,dim,claim_id);
CREATE TABLE IF NOT EXISTS paper_dates(doc_id INTEGER PRIMARY KEY REFERENCES docs(id) ON DELETE CASCADE,
 published TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS paper_screenings(arxiv_id TEXT PRIMARY KEY,title TEXT NOT NULL,
 abstract TEXT NOT NULL,published TEXT NOT NULL,source TEXT NOT NULL,metadata TEXT NOT NULL,
 relevant INTEGER NOT NULL,topics TEXT NOT NULL,scores TEXT NOT NULL,
 classifier_version TEXT NOT NULL,model TEXT NOT NULL,dim INTEGER NOT NULL,data BLOB NOT NULL);
"""


def connect(path, *, initialize=True):
    if str(path) != ":memory:":
        Path(path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(Path(path).expanduser()), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA cache_size=-32768")
    if initialize:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
    return conn


def field(obj, key, limit, *, required=True):
    value = obj.get(key, "")
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise ValueError(f"Invalid {key}")
    return value.strip()


def iri(value, *, citation=False):
    if not isinstance(value, str) or len(value) > 8192 or re.search(r'[\x00-\x20<>"{}|^\\\x7f]', value):
        raise ValueError("Invalid IRI")
    u = urlsplit(value)
    if u.scheme in {"http", "https"} and u.hostname and not (u.username or u.password):
        return value
    if not citation and u.scheme == "urn" and u.path:
        return value
    raise ValueError("Expected an absolute IRI")


def arxiv_id(value):
    value = re.sub(r"v[0-9]+$", "", value.strip(), flags=re.I)
    if not re.fullmatch(r"(?:\d{4}\.\d{4,5}|[A-Za-z][A-Za-z0-9.-]*/\d{7})", value):
        raise ValueError("Invalid arXiv identifier")
    return value.lower()


def entity_uri(conn, arxiv):
    key = arxiv_id(arxiv)
    row = conn.execute("SELECT uri FROM aliases WHERE arxiv=?", (key,)).fetchone()
    return row[0] if row else "https://arxiv.org/abs/" + key


def term_id(conn, term):
    row = conn.execute("SELECT id FROM terms WHERE term=?", (term,)).fetchone()
    if row:
        return row[0]
    return conn.execute("INSERT INTO terms(term) VALUES(?)", (term,)).lastrowid


def triple(conn, subject, predicate, obj, source, *, literal=False):
    tokens = [f"<{subject}>", f"<{predicate}>", json.dumps(obj, ensure_ascii=False) if literal else f"<{obj}>"]
    ids = tuple(term_id(conn, t) for t in tokens)
    conn.execute("INSERT OR IGNORE INTO triples VALUES(?,?,?)", ids)
    conn.execute("INSERT OR IGNORE INTO relation_sources VALUES(?,?,?,?)", (*ids, source))


def merge_entity(conn, old_uri, new_uri):
    """Fold a synthetic paper into its LPWC entity, inside the caller's transaction."""
    if old_uri == new_uri:
        return
    old = conn.execute("SELECT id FROM terms WHERE term=?", (f"<{old_uri}>",)).fetchone()
    if old:
        a, b = old[0], term_id(conn, f"<{new_uri}>")
        for table, extra in (("triples", ""), ("relation_sources", ",source")):
            conn.execute(f"""INSERT OR IGNORE INTO {table}
                SELECT CASE WHEN s=? THEN ? ELSE s END,p,CASE WHEN o=? THEN ? ELSE o END{extra}
                FROM {table} WHERE s=? OR o=?""", (a,b,a,b,a,a))
            conn.execute(f"DELETE FROM {table} WHERE s=? OR o=?", (a,a))
    old_doc = conn.execute("SELECT * FROM docs WHERE uri=?", (old_uri,)).fetchone()
    new_doc = conn.execute("SELECT * FROM docs WHERE uri=?", (new_uri,)).fetchone()
    if old_doc and new_doc:
        a, b = old_doc["id"], new_doc["id"]
        for table in ("claims", "evaluations"):
            conn.execute(f"UPDATE OR IGNORE {table} SET doc_id=? WHERE doc_id=?", (b,a))
        if (old_doc["title"],old_doc["body"]) == (new_doc["title"],new_doc["body"]):
            conn.execute("UPDATE OR IGNORE vectors SET doc_id=? WHERE doc_id=?", (b,a))
        conn.execute("DELETE FROM docs WHERE id=?", (a,))
    elif old_doc:
        conn.execute("UPDATE docs SET uri=? WHERE id=?", (new_uri,old_doc["id"]))
    conn.execute("UPDATE aliases SET uri=? WHERE uri=?", (new_uri,old_uri))


def collection(payload, key, maximum):
    items = payload.get(key, [])
    if not isinstance(items, list) or len(items) > maximum or not all(isinstance(i,dict) for i in items):
        raise ValueError(f"Invalid {key}")
    return items


def clean_vector(embedding):
    if not isinstance(embedding, dict):
        raise ValueError("Expected an embedding object")
    model = field(embedding,"model",200)
    values = embedding.get("vector")
    if not isinstance(values,list) or not 1 <= len(values) <= 8192:
        raise ValueError("Invalid embedding dimension")
    if not all(type(v) in (int,float) and abs(v) <= 1e20 and math.isfinite(v) for v in values):
        raise ValueError("Invalid embedding values")
    norm = math.sqrt(sum(float(v)**2 for v in values))
    if norm == 0:
        raise ValueError("Zero embedding")
    return model, len(values), struct.pack(f"<{len(values)}f", *(v/norm for v in values))


def save_vector(conn, doc_id, embedding):
    model, dim, data = clean_vector(embedding)
    first = conn.execute("SELECT dim FROM vectors WHERE model=? LIMIT 1", (model,)).fetchone()
    if first and first[0] != dim:
        raise ValueError("Embedding dimension changed. Give the new model a separate name.")
    conn.execute("""INSERT INTO vectors VALUES(?,?,?,?) ON CONFLICT(doc_id,model) DO UPDATE
                    SET dim=excluded.dim,data=excluded.data""", (doc_id,model,dim,data))


def save_claim_vector(conn, claim_id, embedding):
    model, dim, data = clean_vector(embedding)
    first = conn.execute("SELECT dim FROM claim_vectors WHERE model=? LIMIT 1", (model,)).fetchone()
    if first and first[0] != dim:
        raise ValueError("Embedding dimension changed. Give the new model a separate name.")
    conn.execute("""INSERT INTO claim_vectors VALUES(?,?,?,?) ON CONFLICT(claim_id)
                    DO UPDATE SET model=excluded.model,dim=excluded.dim,data=excluded.data""",
                 (claim_id,model,dim,data))


def add_evaluation(conn, doc_id, uri, paper_key, record):
    source = iri(field(record,"source",8192), citation=True)
    clean = {k: field(record,k,2000,required=k in ("metric","value")) for k in ("dataset","task","metric","value")}
    clean["source"] = source
    for key in ("method","split","methodology","harness","reported_source","id","model"):
        if record.get(key) not in (None,""):
            clean[key] = field(record,key,8192)
    if record.get("uses_additional_data") is not None:
        if not isinstance(record["uses_additional_data"], bool):
            raise ValueError("Invalid uses_additional_data")
        clean["uses_additional_data"] = record["uses_additional_data"]
    details = json.dumps(clean,ensure_ascii=False,sort_keys=True,separators=(",",":"))
    identity = hashlib.sha256(details.encode()).hexdigest()
    conn.execute("INSERT OR IGNORE INTO evaluations VALUES(?,?,?,?)", (doc_id,identity,source,details))
    # One observation per paper, protocol and reported value. Never pool benchmark scales.
    node = "urn:experience:evaluation:" + hashlib.sha256((paper_key+"|"+identity).encode()).hexdigest()
    result = node + ":result"
    triple(conn,uri,PROP+"hasEvaluation",node,source)
    triple(conn,node,RDF_TYPE,LPWC+"class/evaluation",source)
    triple(conn,node,PROP+"hasEvaluationResult",result,source)
    triple(conn,result,RDF_TYPE,LPWC+"class/evaluationresult",source)
    for key, predicate, parent in (("metric","metricName",result),("value","metricValue",result)):
        triple(conn,parent,PROP+predicate,clean[key],source,literal=True)
    for key, predicate in (("dataset","hasDataset"),("task","hasTask"),("model","hasModel"),("method","hasMethod")):
        if not clean.get(key):
            continue
        candidates = conn.execute("SELECT uri FROM docs WHERE kind=? AND title=? COLLATE NOCASE LIMIT 2",
                                  (key,clean[key])).fetchall()
        if len(candidates) == 1:
            triple(conn,node,PROP+predicate,candidates[0][0],source)
        else:
            # The API sometimes gives only a name. Use a local named resource until disambiguated.
            named = "urn:experience:"+key+":"+hashlib.sha256(clean[key].encode()).hexdigest()
            conn.execute("INSERT OR IGNORE INTO docs(uri,title,body,kind,url,source) VALUES(?,?,'',?,?,?)",
                         (named,clean[key],key,source,source))
            triple(conn,node,PROP+predicate,named,source)
            triple(conn,named,TITLE,clean[key],source,literal=True)


def save_screening(conn, key, title, abstract, published, source, screening, metadata=None):
    """Store classification evidence without adding rejected papers to graph search."""
    if not isinstance(screening, dict) or type(screening.get("relevant")) is not bool:
        raise ValueError("Invalid paper screening decision")
    topics, scores = screening.get("topics"), screening.get("scores")
    if (not isinstance(topics, list) or len(topics) > 32 or
            any(not isinstance(topic, str) or len(topic) > 200 for topic in topics)):
        raise ValueError("Invalid paper screening topics")
    if (not isinstance(scores, dict) or not 1 <= len(scores) <= 32 or
            any(not isinstance(topic, str) or len(topic) > 200 or
                type(score) not in (int, float) or not math.isfinite(score) or
                not -1 <= score <= 1 for topic, score in scores.items())):
        raise ValueError("Invalid paper screening scores")
    model, dim, data = clean_vector(screening.get("embedding"))
    version = field(screening, "classifier_version", 200)
    published = field({"published": published}, "published", 100, required=False)
    if metadata is None:
        metadata = {}
    if not isinstance(metadata, dict):
        raise ValueError("Invalid paper screening metadata")
    metadata_json = json.dumps(metadata, ensure_ascii=False, allow_nan=False)
    if len(metadata_json) > 200000:
        raise ValueError("Paper screening metadata is too large")
    conn.execute("""INSERT INTO paper_screenings VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(arxiv_id) DO UPDATE SET title=excluded.title,abstract=excluded.abstract,
        published=excluded.published,source=excluded.source,metadata=excluded.metadata,
        relevant=excluded.relevant,
        topics=excluded.topics,scores=excluded.scores,
        classifier_version=excluded.classifier_version,model=excluded.model,
        dim=excluded.dim,data=excluded.data""",
                 (key, title, abstract, published, source, metadata_json, int(screening["relevant"]),
                  json.dumps(topics, ensure_ascii=False), json.dumps(scores, ensure_ascii=False,
                  allow_nan=False), version, model, dim, data))


def ingest(conn, paper):
    """Atomically apply a paper. Missing optional enrichment never erases existing evidence."""
    if not isinstance(paper, dict):
        raise ValueError("Expected a paper object")
    key = arxiv_id(field(paper,"arxiv_id",100))
    title = field(paper,"title",5000)
    body = field(paper,"abstract",200000,required=False)
    url = iri(field(paper,"url",8192), citation=True)
    source = iri(field(paper,"source",8192), citation=True)
    if paper.get("screening_only") is True:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            save_screening(conn, key, title, body, paper.get("published", ""), source,
                           paper.get("screening"), paper.get("metadata"))
        return {"arxiv_id": key}
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if paper.get("screening") is not None:
            save_screening(conn, key, title, body, paper.get("published", ""), source,
                           paper["screening"], paper.get("metadata"))
        uri = entity_uri(conn,key)
        conn.execute("INSERT OR IGNORE INTO aliases VALUES(?,?)", (key,uri))
        conn.execute("""INSERT INTO docs(uri,title,body,kind,url,source) VALUES(?,?,?,'paper',?,?)
            ON CONFLICT(uri) DO UPDATE SET title=excluded.title,
            body=CASE WHEN excluded.body='' THEN docs.body ELSE excluded.body END,
            url=CASE WHEN excluded.body='' AND docs.body<>'' THEN docs.url ELSE excluded.url END,
            source=CASE WHEN excluded.body='' AND docs.body<>'' THEN docs.source ELSE excluded.source END""",
                     (uri,title,body,url,source))
        doc_id = conn.execute("SELECT id FROM docs WHERE uri=?", (uri,)).fetchone()[0]
        published = field(paper,"published",100,required=False)
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[T ].*)?", published):
            conn.execute("INSERT INTO paper_dates VALUES(?,?) ON CONFLICT(doc_id) DO UPDATE SET published=excluded.published",
                         (doc_id,published[:10]))
        triple(conn,uri,RDF_TYPE,LPWC+"class/paper",source)
        for pred,value in ((TITLE,title),(ABSTRACT,body),(ARXIV,key),
                           ("http://purl.org/dc/terms/issued",field(paper,"published",100,required=False))):
            if value:
                triple(conn,uri,pred,value,source,literal=True)
        authors = paper.get("authors", [])
        if not isinstance(authors,list) or len(authors)>5000:
            raise ValueError("Invalid authors")
        for author in authors:
            triple(conn,uri,PROP+"creatorName",
                   field({"author":author},"author",2000),source,literal=True)
        for rel in collection(paper,"relations",1000):
            pred, target = iri(field(rel,"predicate",8192)), iri(field(rel,"target",8192))
            link = iri(rel.get("source",source),citation=True)
            triple(conn,uri,pred,target,link)
            target_url = iri(rel["url"],citation=True) if rel.get("url") else None
            if target_url:
                triple(conn,target,"http://purl.org/spar/fabio/hasURL",target_url,link,literal=True)
            label = field(rel,"label",5000,required=False)
            if label:
                kind = field(rel,"kind",100,required=False) or "entity"
                conn.execute("""INSERT OR IGNORE INTO docs(uri,title,body,kind,url,source)
                    VALUES(?,?,'',?,?,?)""", (target,label,kind,target_url or (target if target.startswith("http") else link),link))
                if target_url:
                    conn.execute("UPDATE docs SET url=? WHERE uri=? AND (url=uri OR url='')",(target_url,target))
                triple(conn,target,TITLE,label,link,literal=True)
        for claim in collection(paper,"claims",300):
            kind = field(claim,"kind",32)
            text, quote = field(claim,"text",8000),field(claim,"quote",8000)
            passage = field(claim,"passage",32000)
            if kind not in CLAIM_KINDS or quote not in passage:
                raise ValueError("Claim needs a known kind and a verbatim quote from its passage")
            link = iri(field(claim,"source",8192), citation=True)
            section = field(claim,"section",2000)
            conn.execute("""INSERT OR IGNORE INTO claims(doc_id,kind,text,quote,source,section,passage)
                          VALUES(?,?,?,?,?,?,?)""", (doc_id,kind,text,quote,link,section,passage))
            if claim.get("embedding") is not None:
                claim_id = conn.execute("""SELECT id FROM claims WHERE doc_id=? AND kind=? AND text=?
                    AND quote=? AND source=? AND section=?""", (doc_id,kind,text,quote,link,section)).fetchone()[0]
                save_claim_vector(conn,claim_id,claim["embedding"])
        for record in collection(paper,"evaluations",1500):
            add_evaluation(conn,doc_id,uri,key,record)
        if paper.get("embedding") is not None:
            stored_body = conn.execute("SELECT body FROM docs WHERE id=?", (doc_id,)).fetchone()[0]
            if body == stored_body:
                save_vector(conn,doc_id,paper["embedding"])
    return {"uri":uri, "arxiv_id":key}
