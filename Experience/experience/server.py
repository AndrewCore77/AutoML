"""Small synchronous-per-request HTTP API for a local or Tailscale deployment."""

import hmac
import ipaddress
import json
import os
import sqlite3
import sys
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit

from . import db
from .embedding import document_text, embed, fingerprint, index_warning
from .search import search


def loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class Handler(BaseHTTPRequestHandler):
    server_version = "Experience/1"

    def setup(self):
        super().setup()
        self.connection.settimeout(60)

    def reply(self, status, data):
        body = json.dumps(data,ensure_ascii=False,allow_nan=False).encode()
        self.send_response(status)
        self.send_header("Content-Type","application/json; charset=utf-8")
        self.send_header("Content-Length",str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def authorized(self, required):
        if not required:
            return True
        key = self.server.token
        auth = self.headers.get("Authorization","")
        return bool(key and hmac.compare_digest(auth.encode(),("Bearer "+key).encode()))

    def dispatch(self):
        url = urlsplit(self.path)
        path = url.path
        post = self.command == "POST"
        paths = {"/v1/search","/v1/ingest","/v1/screenings","/v1/embeddings"} if post else {"/health","/v1/embedding-jobs"}
        if path not in paths:
            return self.reply(404,{"error":"Unknown endpoint"})
        private = path in {"/v1/ingest","/v1/screenings","/v1/embedding-jobs","/v1/embeddings"}
        if not self.authorized(private or not self.server.local_only):
            return self.reply(401,{"error":"Bearer token required"})
        if path == "/health":
            return self.reply(200,{"status":"ok","api_version":1})
        data = {}
        if post:
            size = int(self.headers.get("Content-Length","0"))
            if not 0 < size <= 8*1024*1024:
                return self.reply(413,{"error":"Expected a JSON body of at most 8 MiB"})
            data = json.loads(self.rfile.read(size))
            if not isinstance(data,dict):
                raise ValueError("Expected a JSON object")
        with closing(db.connect(self.server.db_path,initialize=False)) as conn:
            if path == "/v1/ingest":
                result = db.ingest(conn,data)
            elif path == "/v1/screenings":
                result = db.ingest(conn,{**data,"screening_only":True})
            elif path == "/v1/search":
                result = self.find(conn,data)
            elif path == "/v1/embedding-jobs":
                params = {k:v[0] for k,v in parse_qs(url.query).items()}
                after, limit = int(params.get("after",0)), int(params.get("limit",8))
                model = db.field(params,"model",200)
                if after < 0 or not 1 <= limit <= 32:
                    raise ValueError("Invalid pagination")
                jobs = []
                kind = params.get("kind", "documents")
                if kind == "documents":
                    rows = conn.execute("""SELECT id,title,body FROM docs d WHERE id>? AND
                        kind IN ('paper','method','task','dataset') AND NOT EXISTS
                        (SELECT 1 FROM vectors v WHERE v.doc_id=d.id AND v.model=?) ORDER BY id LIMIT ?""",
                                        (after,model,limit))
                    for row in rows:
                        text = document_text(row["title"],row["body"])
                        jobs.append({"id":row["id"],"text":text,"sha256":fingerprint(text)})
                elif kind == "claims":
                    rows = conn.execute("""SELECT c.id,c.text FROM claims c LEFT JOIN claim_vectors v
                        ON v.claim_id=c.id WHERE c.id>? AND (v.claim_id IS NULL OR v.model<>?)
                        ORDER BY c.id LIMIT ?""", (after,model,limit))
                    jobs = [{"id":row["id"],"text":row["text"],"sha256":fingerprint(row["text"])}
                            for row in rows]
                else:
                    raise ValueError("Unknown embedding job kind")
                result = {"jobs":jobs}
            else:
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    kind = data.get("kind", "document")
                    if kind == "claim":
                        row = conn.execute("SELECT text FROM claims WHERE id=?", (data.get("id"),)).fetchone()
                        if not row or fingerprint(row["text"]) != data.get("sha256"):
                            return self.reply(409,{"error":"Claim changed; fetch it again"})
                        db.save_claim_vector(conn,data["id"],data.get("embedding"))
                    elif kind == "document":
                        row = conn.execute("SELECT title,body FROM docs WHERE id=?", (data.get("id"),)).fetchone()
                        if not row or fingerprint(document_text(*row)) != data.get("sha256"):
                            return self.reply(409,{"error":"Document changed; fetch it again"})
                        db.save_vector(conn,data["id"],data.get("embedding"))
                    else:
                        raise ValueError("Unknown embedding kind")
                result = {"stored":True}
        self.reply(200,result)

    def find(self, conn, data):
        query = db.field(data,"query",4096)
        vector = data.get("embedding")
        warning = None
        if vector is not None:
            db.clean_vector(vector)
        elif self.server.embed_model:
            try:
                vector = embed(query,self.server.embed_model,self.server.ollama)
                db.clean_vector(vector)
            except (URLError,TimeoutError,ValueError,KeyError,IndexError,OSError):
                vector = None
                warning = "Query embedding unavailable; used text and graph retrieval."
        # A search, including its provenance, sees one committed snapshot.
        conn.execute("BEGIN")
        if vector is not None:
            warning = index_warning(conn,vector)
            if warning:
                vector = None
        hits = search(conn,query,limit=data.get("limit",10),embedding=vector,
                      freshness_weight=self.server.freshness_weight)
        result = {"results":hits}
        if warning:
            result["warning"] = warning
        return result

    def handle_api(self):
        try:
            self.dispatch()
        except (ValueError,TypeError,OverflowError) as exc:
            self.reply(400,{"error":str(exc)})
        except sqlite3.OperationalError as exc:
            print(f"SQLite: {exc}",file=sys.stderr)
            self.reply(503,{"error":"Database unavailable; retry the request"})
        except (BrokenPipeError,ConnectionResetError,TimeoutError):
            pass

    do_GET = do_POST = handle_api


def make_server(db_path,host="127.0.0.1",port=8765,token=None,embed_model=None,
                ollama="http://127.0.0.1:11434",freshness_weight=0.002):
    token = token or os.environ.get("EXPERIENCE_TOKEN")
    if not loopback(host) and not token:
        raise ValueError("Set EXPERIENCE_TOKEN before binding to a Tailscale or network address")
    db.connect(db_path).close()
    server = ThreadingHTTPServer((host,port),Handler)
    server.token = token
    server.db_path = db_path
    server.local_only = loopback(host)
    server.embed_model = embed_model
    server.ollama = ollama
    server.freshness_weight = freshness_weight
    return server
