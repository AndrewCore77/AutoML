"""Regression checks for automatic, cited daily-paper ingestion."""

from datetime import date
from argparse import Namespace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from urllib.error import HTTPError
from unittest.mock import patch

from experience import worker, deep_read
from experience.db import connect, ingest
from experience.search import search


PAPER = {"id": "2601.01234", "title": "Tabular ensemble learning",
         "summary": "A method for combining tabular predictors.", "publishedAt": "2026-01-02"}
QUOTE = "The ensemble combines three predictors with learned weights."


class AutonomousTest(unittest.TestCase):
    def test_relevance_uses_configured_local_model(self):
        record = {"title": PAPER["title"], "abstract": PAPER["summary"]}
        def post(url, payload, **kwargs):
            self.assertEqual(payload["model"], "qwen3.5:4b")
            self.assertEqual(url, "http://localhost:11434/api/chat")
            return {"message": {"content": '{"relevant":true}'}}
        self.assertTrue(worker.relevant(record, "qwen3.5:4b", "http://localhost:11434", post))

    def test_full_text_falls_back_to_arxiv_html(self):
        def get(url, **kwargs):
            if "paperswithcode" in url:
                raise HTTPError(url, 404, "missing", {}, None)
            self.assertEqual(url, "https://arxiv.org/html/2601.01234")
            return "<h2>Method</h2><p>" + QUOTE * 20 + "</p>"
        text, source = deep_read.read_full_text(PAPER["id"], get)
        self.assertIn(QUOTE, text)
        self.assertEqual(source, "https://arxiv.org/html/2601.01234")

    def test_queue_survives_restart_and_deduplicates_daily_paper(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.sqlite"
            db = worker.open_state(path, "http://mac:8765", "embeddinggemma")
            with patch.object(worker, "daily_records", return_value=[PAPER]):
                worker.discover(db, date(2026, 1, 2), 1, None)
                worker.discover(db, date(2026, 1, 2), 1, None)
            self.assertEqual(db.execute("SELECT count(*) FROM queue").fetchone()[0], 1)
            db.close()
            db = worker.open_state(path, "http://mac:8765", "embeddinggemma")
            self.assertEqual(db.execute("SELECT id FROM queue").fetchone()[0], PAPER["id"])
            db.close()

    def test_claim_vector_is_searchable_with_source_and_freshness_is_bounded(self):
        conn = connect(":memory:")
        self.addCleanup(conn.close)
        source = "https://arxiv.org/abs/2601.01234"
        ingest(conn, {"arxiv_id": PAPER["id"], "title": PAPER["title"],
                      "abstract": PAPER["summary"], "url": source, "source": source,
                      "published": "2026-01-02", "claims": [{"kind": "principle", "text": QUOTE,
                      "quote": QUOTE, "passage": QUOTE, "section": "Method", "source": source,
                      "embedding": {"model": "fixture", "vector": [1, 0]}}]})
        result = search(conn, "непохожие слова", embedding={"model": "fixture", "vector": [1, 0]})
        self.assertEqual(result[0]["channels"]["claim_semantic"], 1)
        self.assertEqual(result[0]["claims"][0]["source"], source)
        with self.assertRaises(ValueError):
            search(conn, "ensemble", freshness_weight=0.1)

    def test_sync_reads_and_uploads_relevant_paper_only_once(self):
        with TemporaryDirectory() as tmp:
            db = worker.open_state(Path(tmp) / "state.sqlite", "http://mac:8765", "embeddinggemma")
            with db:
                db.execute("INSERT INTO queue(id,hf,seen) VALUES(?,?,?)",
                           (PAPER["id"], worker.encoded(PAPER), "2026-01-02"))
            args = Namespace(server="http://mac:8765", ollama="http://localhost:11434",
                             days=1, date=None, limit=1, embed_model="embeddinggemma",
                             llm_model="qwen3.5:4b", max_passages=8, budget_minutes=5)
            uploads = []
            def post(url, payload, **kwargs):
                if url.endswith("/api/embed"):
                    return {"embeddings": [[1.0, 0.0] for _ in payload["input"]]}
                uploads.append(payload)
                return {"arxiv_id": payload["arxiv_id"]}
            claim = {"kind": "method", "text": QUOTE, "quote": QUOTE,
                     "passage": QUOTE, "source": "https://arxiv.org/abs/2601.01234",
                     "section": "Method"}
            with patch.object(worker, "discover", return_value=0), \
                 patch.object(worker, "relevant", return_value=True), \
                 patch.object(worker, "catalog_details", return_value=True), \
                 patch.object(worker, "read_full_text", return_value=(QUOTE, claim["source"])), \
                 patch.object(worker, "extract", return_value=[claim]):
                errors, _ = worker.refresh(db, args, "token", post=post)
                self.assertEqual(errors, 0)
                self.assertEqual(db.execute("SELECT deep_done FROM queue").fetchone()[0], 1)
                self.assertEqual(uploads[0]["claims"][0]["embedding"]["model"], "embeddinggemma")
                worker.refresh(db, args, "token", post=post)
            self.assertEqual(len(uploads), 1)
            db.close()


if __name__ == "__main__":
    unittest.main()
