"""Exercise the HTTP handlers, worker mapping, SQLite graph and Kapso client together."""

import hashlib
import io
import tempfile
import unittest
from argparse import Namespace
from http.client import HTTPResponse
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from experience import kapso, worker
from experience.db import connect, ingest
from experience.history import import_history
from experience.paper_sources import daily_records, paper_record, request
from experience.search import search
from experience.server import make_server


class ByteStream:
    """Socket-shaped stream so the production HTTP parser can run without a network."""

    def __init__(self, data=b""):
        self.reader = io.BytesIO(data)
        self.written = bytearray()

    def makefile(self, *args):
        return self.reader

    def sendall(self, data):
        self.written.extend(data)

    def settimeout(self, seconds):
        pass


class InProcessHTTP:
    def __init__(self, server):
        self.server = server

    def open(self, req, timeout=None):
        headers = dict(req.header_items())
        data = req.data or b""
        headers["Content-Length"] = str(len(data))
        headers["Connection"] = "close"
        lines = [f"{req.get_method()} {req.selector} HTTP/1.1", "Host: localhost"]
        lines.extend(f"{key}: {value}" for key, value in headers.items())
        wire = ByteStream(("\r\n".join(lines) + "\r\n\r\n").encode() + data)
        self.server.RequestHandlerClass(wire, ("127.0.0.1", 33000), self.server)
        response = HTTPResponse(ByteStream(bytes(wire.written)))
        response.begin()
        if response.status >= 400:
            raise HTTPError(req.full_url, response.status, response.reason, response.headers, response)
        return response


URI = "https://linkedpaperswithcode.com/paper/the-lovasz-softmax-loss-a-tractable-surrogate"
LPWC = "https://linkedpaperswithcode.com/"
XSD = "http://www.w3.org/2001/XMLSchema#"
ARTICLE = "https://arxiv.org/abs/1705.08790"


def historic_fixture():
    # Small test projection generated using the fields of LPWC 01_papers.py.
    # The paper URI comes from the upstream LPWC app's About page.
    terms = [
        ("http://www.w3.org/1999/02/22-rdf-syntax-ns#type", f"<{LPWC}class/paper>"),
        ("http://purl.org/dc/terms/title", f'"The Lovász-Softmax loss"^^<{XSD}string>'),
        ("http://purl.org/spar/fabio/hasArXivId", f'"1705.08790"^^<{XSD}string>'),
        (LPWC + "property/hasURLAbstract", f'"{ARTICLE}"^^<{XSD}anyURI>'),
        (LPWC + "property/hasTask", f"<{LPWC}task/semantic-segmentation>"),
    ]
    return "".join(f"<{URI}> <{p}> {o} .\n" for p, o in terms)


class KnowledgeFlow(unittest.TestCase):
    def test_screening_endpoint_keeps_rejected_paper_out_of_search_graph(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "graph.sqlite"
            server = make_server(path, host="127.0.0.1", port=0, token="test-token")
            self.addCleanup(server.server_close)
            packet = {"arxiv_id": "2611.12345", "title": "IrisMix μ", "abstract": "Image editing",
                      "published": "2026-11-01", "url": "https://arxiv.org/abs/2611.12345",
                      "source": "https://huggingface.co/api/papers/2611.12345",
                      "screening": {"relevant": False, "topics": [],
                                    "scores": {"deep learning": 0.4},
                                    "classifier_version": "semantic-embedding-v1",
                                    "embedding": {"model": "embeddinggemma", "vector": [1.0, 0.0]}}}
            with patch("experience.paper_sources.build_opener", return_value=InProcessHTTP(server)):
                response = request("http://localhost:8765/v1/screenings", packet, token="test-token")
            self.assertEqual(response["arxiv_id"], packet["arxiv_id"])
            conn = connect(path)
            self.assertEqual(conn.execute("SELECT count(*) FROM paper_screenings").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM docs").fetchone()[0], 0)
            conn.close()

    def test_existing_claims_gain_vectors_without_deep_analysis(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "graph.sqlite"
            conn = connect(path)
            paper = paper_record({"id": "2611.12345", "title": "Tabular ensemble method",
                                  "summary": "The method combines predictions."})
            text = "The ensemble combines three predictors with learned weights."
            paper["claims"] = [{"kind": "method", "text": text, "quote": text,
                                "source": paper["url"], "section": "Method", "passage": text}]
            ingest(conn, paper)
            self.assertEqual(conn.execute("SELECT count(*) FROM claim_vectors").fetchone()[0], 0)
            conn.close()
            server = make_server(path, host="127.0.0.1", port=0, token="test-token")
            self.addCleanup(server.server_close)
            transport = InProcessHTTP(server)
            base = "http://localhost:8765"
            calls = []
            def io_call(url, payload=None, **kwargs):
                if url.endswith("/api/embed"):
                    calls.append(payload["input"])
                    return {"embeddings": [[1.0, 0.0] for _ in payload["input"]]}
                with patch("experience.paper_sources.build_opener", return_value=transport):
                    return request(url, payload, **kwargs)
            args = Namespace(command="embed-claims", server=base, ollama="http://localhost:11434",
                             model="embeddinggemma", limit=10)
            self.assertEqual(worker.embed_history(args, "test-token", io_call), 0)
            self.assertEqual(calls, [[text]])
            conn = connect(path)
            try:
                self.assertEqual(conn.execute("SELECT count(*) FROM claim_vectors").fetchone()[0], 1)
                self.assertEqual(conn.execute("SELECT count(*) FROM vectors").fetchone()[0], 0)
                result = search(conn, "unrelated words", embedding={"model": "embeddinggemma",
                                                             "vector": [1.0, 0.0]})
                self.assertEqual(result[0]["channels"]["claim_semantic"], 1)
            finally:
                conn.close()
            # A second pass sees no missing claims and cannot invoke Ollama again.
            calls.clear()
            self.assertEqual(worker.embed_history(args, "test-token", io_call), 0)
            self.assertEqual(calls, [])

    def test_import_after_worker_preserves_shared_task_paths_in_both_directions(self):
        task = LPWC + "task/semantic-segmentation"
        old = paper_record({"id": "1705.08790v2", "title": "The Lovász-Softmax loss"})
        new = paper_record({"id": "1505.04597", "title": "U-Net: Convolutional Networks for Biomedical Image Segmentation"})
        new["relations"] = [{"predicate": LPWC + "property/hasTask", "target": task,
                             "label": "Semantic segmentation", "kind": "task", "source": new["url"]}]
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "test.nt"
            path.write_text(historic_fixture(), encoding="utf-8")
            conn = connect(":memory:")
            self.addCleanup(conn.close)
            synthetic = ingest(conn, old)["uri"]
            fresh = ingest(conn, new)["uri"]
            self.assertNotEqual(synthetic, URI)
            import_history(conn, path)
            self.assertEqual(ingest(conn, old)["uri"], URI)
            self.assertIsNone(conn.execute("SELECT 1 FROM docs WHERE uri=?", (synthetic,)).fetchone())
            for identifier, origin, other in [(old["arxiv_id"], URI, fresh), (new["arxiv_id"], fresh, URI)]:
                hits = search(conn, identifier)
                self.assertEqual(hits[0]["uri"], origin)
                connected = next(hit for hit in hits if hit["uri"] == other)
                self.assertTrue(any(len(path) == 2 and {e["from"] for e in path} == {URI, fresh}
                                    and all(e["to"] == task for e in path) for path in connected["paths"]))
            node = next(hit for hit in search(conn, "Semantic segmentation") if hit["uri"] == task)
            citing = {e["target"]: e["source"] for e in node["neighbors"] if e["direction"] == "in"}
            self.assertEqual(citing[fresh], new["url"])
            self.assertEqual(citing[URI], "urn:md5:" + hashlib.md5(path.read_bytes()).hexdigest())

    def test_snapshot_worker_delivery_and_kapso_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "graph.sqlite"
            nt = Path(temp) / "test.nt"
            nt.write_text(historic_fixture(), encoding="utf-8")
            conn = connect(db)
            try:
                import_history(conn, nt)
            finally:
                conn.close()
            server = make_server(db, host="127.0.0.1", port=0, token="test-token")
            self.addCleanup(server.server_close)
            transport = InProcessHTTP(server)
            sample = [
                # Metadata-only HF wire shape. The short FantasyEvo excerpt is from
                # the public Daily Papers feed dated 2026-11-30 (arXiv:2611.37090).
                {"paper": {"id": "2611.37090", "title": "FantasyEvo",
                           "publishedAt": "2026-11-27T00:00:00.000Z",
                           "summary": "Video diffusion models (VDMs) generate visually convincing footage but routinely violate physical laws."}},
                {"paper": {"id": "1705.08790v2", "title": "The Lovász-Softmax loss",
                           "publishedAt": "2017-05-24T00:00:00.000Z",
                           "summary": "The authors optimize a segmentation loss based on the Jaccard index."}},
            ]
            feed = daily_records("2026-11-30", get=lambda url: sample)
            packets = [paper_record(paper) for paper in feed]
            quote = "routinely violate physical laws"
            packets[0]["claims"].append({
                "kind": "limitation", "text": quote, "quote": quote,
                "source": packets[0]["url"], "section": "Abstract", "passage": packets[0]["abstract"],
            })
            base = "http://localhost:8765"
            with patch("experience.paper_sources.build_opener", return_value=transport):
                with self.assertRaises(HTTPError) as error:
                    request(base + "/v1/ingest", packets[0], token="invalid")
                self.assertEqual(error.exception.code, 401)
                for paper in packets + packets:
                    request(base + "/v1/ingest", paper, token="test-token")
            with patch("experience.kapso.build_opener", return_value=transport):
                context = kapso.research_context("Jaccard segmentation", base_url=base,
                                                 token="test-token", lessons="Compare IoU on held-out images.")
                self.assertEqual(context["local_experiment_notes"], "Compare IoU on held-out images.")
                paper = next(row for row in context["literature"] if row["uri"] == URI)
                self.assertTrue(any(c["source"].startswith(ARTICLE) for c in paper["citations"]))
                context = kapso.research_context("physical laws video", base_url=base, token="test-token")
                evidence = context["literature"][0]["citations"]
                self.assertTrue(any(c["excerpt"] == quote and c["section"] == "Abstract" for c in evidence))
            conn = connect(db)
            try:
                self.assertEqual(conn.execute("SELECT count(*) FROM docs WHERE kind='paper'").fetchone()[0], 2)
                self.assertEqual(conn.execute("SELECT count(*) FROM claims").fetchone()[0], 1)
                self.assertEqual(conn.execute("SELECT uri FROM aliases WHERE arxiv='1705.08790'").fetchone()[0], URI)
            finally:
                conn.close()
