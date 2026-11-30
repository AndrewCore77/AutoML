"""One document representation on both hosts. The model name identifies the space."""

import hashlib
import json
from urllib.request import Request, urlopen


def document_text(title, body):
    return (title + "\n" + body).strip()


def fingerprint(text):
    return hashlib.sha256(text.encode()).hexdigest()


def index_warning(conn, embedding):
    row = conn.execute("""SELECT dim FROM vectors WHERE model=? UNION ALL
        SELECT dim FROM claim_vectors WHERE model=? LIMIT 1""",
                       (embedding["model"],embedding["model"])).fetchone()
    if row is None:
        return "This model has no indexed documents yet; used text and graph retrieval."
    if row[0] != len(embedding["vector"]):
        return "Query and index dimensions differ; used text and graph retrieval."
    return None


def embed(text, model, base="http://127.0.0.1:11434"):
    data = json.dumps({"model":model, "input":text}).encode()
    req = Request(base.rstrip("/")+"/api/embed", data, {"Content-Type":"application/json"})
    with urlopen(req, timeout=120) as response:
        result = json.load(response)
    return {"model":model, "vector":result["embeddings"][0]}
