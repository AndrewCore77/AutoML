"""Regression checks for automatic, cited daily-paper ingestion."""

from datetime import date
from argparse import Namespace
from contextlib import redirect_stdout
import io
import json
import struct
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from urllib.error import HTTPError
from unittest.mock import patch

from experience import worker, deep_read
from experience.__main__ import main as experience_main
from experience.db import connect, ingest
from experience.search import search


PAPER = {"id": "2601.01234", "title": "Tabular ensemble learning",
         "summary": "A method for combining tabular predictors.", "publishedAt": "2026-01-02"}
QUOTE = "The ensemble combines three predictors with learned weights."


class AutonomousTest(unittest.TestCase):
    def test_sync_deep_read_default_is_ten_passages(self):
        with TemporaryDirectory() as tmp:
            observed = []
            def cycle(db, args, token, **kwargs):
                observed.append(args.max_passages)
                return 0, 0
            with patch.dict("os.environ", {"EXPERIENCE_TOKEN": "test-token"}), \
                 patch.object(worker, "refresh", side_effect=cycle), \
                 patch.object(worker, "delivery_loop", return_value=None):
                self.assertEqual(worker.main(["sync", "--state", str(Path(tmp) / "state.sqlite")]), 0)
            self.assertEqual(observed, [10])

    def test_stats_separates_document_and_claim_vectors(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "graph.sqlite"
            conn = connect(path)
            claim = {"kind": "method", "text": QUOTE, "quote": QUOTE,
                     "passage": QUOTE, "source": "https://arxiv.org/abs/2601.01234",
                     "section": "Method", "embedding": {"model": "embeddinggemma", "vector": [1, 0]}}
            second = {"kind": "result", "text": "The validation error decreased.",
                      "quote": "The validation error decreased.",
                      "passage": "The validation error decreased.", "source": claim["source"],
                      "section": "Results"}
            ingest(conn, {"arxiv_id": PAPER["id"], "title": PAPER["title"],
                          "abstract": PAPER["summary"], "url": claim["source"],
                          "source": claim["source"], "claims": [claim, second]})
            ingest(conn, {"arxiv_id": "2601.01235", "title": "Rejected image paper",
                          "abstract": "Image restoration", "url": "https://arxiv.org/abs/2601.01235",
                          "source": "https://huggingface.co/api/papers/2601.01235",
                          "screening_only": True,
                          "screening": {"relevant": False, "topics": [],
                                        "scores": {"deep learning": 0.4},
                                        "classifier_version": "semantic-embedding-v1",
                                        "embedding": {"model": "embeddinggemma", "vector": [1.0, 0.0]}}})
            conn.close()
            output = io.StringIO()
            with patch("sys.argv", ["experience", "--db", str(path), "stats"]), redirect_stdout(output):
                experience_main()
            result = json.loads(output.getvalue())
            self.assertEqual(result["vectors"], 0)
            self.assertEqual(result["document_vectors"], 0)
            self.assertEqual(result["claim_vectors"], 1)
            self.assertEqual(result["claims"], 2)
            self.assertEqual(result["claim_vector_coverage_percent"], 50.0)
            self.assertEqual(result["claim_vector_models"], {"embeddinggemma": 1})
            self.assertEqual((result["screened_papers"], result["screened_rejected"]), (1, 1))

    def test_semantic_vectors_are_batched_cached_and_separate_from_search_vectors(self):
        from experience import semantic_filter as sf
        with TemporaryDirectory() as tmp:
            db = worker.open_state(Path(tmp) / "state.sqlite", "http://mac:8765", "embeddinggemma")
            calls = []
            def post(url, payload, **kwargs):
                self.assertEqual(url, "http://localhost:11434/api/embed")
                self.assertEqual(payload["model"], "embeddinggemma")
                calls.append(len(payload["input"]))
                return {"embeddings": [[1.0, 0.0] for _ in payload["input"]]}
            texts = [sf.input_text("Title " + str(i), "Abstract") for i in range(5)]
            self.assertEqual(len(worker.classification_vectors(db, texts, "embeddinggemma",
                                                              "http://localhost:11434", post, 2)), 5)
            self.assertEqual(calls, [2, 2, 1])
            worker.classification_vectors(db, texts, "embeddinggemma", "http://localhost:11434", post, 2)
            self.assertEqual(calls, [2, 2, 1])
            self.assertEqual(db.execute("SELECT count(*) FROM vectors").fetchone()[0], 0)
            db.close()

    def test_cosine_filter_and_topic_priority(self):
        from experience import semantic_filter as sf
        profiles = [[1.0, 0.0] for _ in sf.profile_texts()]
        scores = sf.scores([1.0, 0.0], profiles)
        self.assertTrue(all(value == 1 for value in scores.values()))
        thresholds = {topic: 0.8 for topic in sf.TOPICS}
        accepted = sf.decide(scores, thresholds)
        self.assertTrue(accepted["relevant"])
        self.assertGreaterEqual(accepted["priority"], 1000)
        self.assertFalse(sf.decide(sf.scores([0.0, 1.0], profiles), thresholds)["relevant"])
        self.assertEqual(len(sf.TOPICS), 8)
        self.assertTrue(all(5 <= len(sf.PROFILES[topic]) <= 10 for topic in sf.TOPICS))

    def test_rejected_screening_is_stored_on_mac_without_graph_document(self):
        conn = connect(":memory:")
        self.addCleanup(conn.close)
        packet = {"arxiv_id": PAPER["id"], "title": "IrisMix μ", "abstract": "Image editing",
                  "published": "2026-01-02", "url": "https://arxiv.org/abs/2601.01234",
                  "source": "https://huggingface.co/api/papers/2601.01234",
                  "metadata": {"authors": [{"name": "A. Author"}]},
                  "screening_only": True,
                  "screening": {"relevant": False, "topics": [],
                                "scores": {topic: 0.3 for topic in worker.TOPICS},
                                "classifier_version": "semantic-embedding-v1",
                                "embedding": {"model": "embeddinggemma", "vector": [1.0, 0.0]}}}
        self.assertEqual(ingest(conn, packet)["arxiv_id"], PAPER["id"])
        self.assertEqual(ingest(conn, packet)["arxiv_id"], PAPER["id"])
        self.assertEqual(conn.execute("SELECT count(*) FROM docs").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT count(*) FROM paper_screenings").fetchone()[0], 1)
        row = conn.execute("SELECT title,relevant,dim,data,scores,metadata FROM paper_screenings").fetchone()
        self.assertEqual((row["title"], row["relevant"], row["dim"]), ("IrisMix μ", 0, 2))
        self.assertEqual(struct.unpack("<2f", row["data"]), (1.0, 0.0))
        self.assertEqual(len(json.loads(row["scores"])), 8)
        self.assertEqual(json.loads(row["metadata"])["authors"][0]["name"], "A. Author")

    def test_utf8_logging_survives_legacy_windows_pipe(self):
        sink = io.BytesIO()
        stream = io.TextIOWrapper(sink, encoding="cp1251", write_through=True)
        with redirect_stdout(stream):
            worker.log("μ in title")
        self.assertIn(b"\\u03bc", sink.getvalue())
        sink = io.BytesIO()
        stream = io.TextIOWrapper(sink, encoding="cp1251", write_through=True)
        with redirect_stdout(stream):
            worker.utf8_console()
            worker.log("μ in title")
        self.assertIn("μ in title", sink.getvalue().decode("utf-8"))

    def test_classifier_thresholds_are_calibrated_and_model_specific(self):
        from experience import semantic_filter as sf
        data = json.loads(sf.DEFAULT_THRESHOLDS.read_text())
        self.assertEqual(data["calibration"]["overall"]["papers"], 70)
        self.assertEqual(data["calibration"]["overall"]["accepted_irrelevant"], 0)
        self.assertEqual(set(sf.thresholds(model="embeddinggemma")), set(sf.TOPICS))
        with self.assertRaises(ValueError):
            sf.thresholds(model="another-model")

    def test_classifier_version_rechecks_negative_cache_without_losing_analysis(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.sqlite"
            db = worker.open_state(path, "http://mac:8765", "", "old-policy")
            with db:
                db.execute("INSERT INTO queue(id,hf,seen,relevant,analysis,due) VALUES(?,?,?,?,?,?)",
                           (PAPER["id"], worker.encoded(PAPER), "2026-01-02", 0,
                            '{"claims":[{"text":"saved"}]}', 253402300799.0))
            db.close()
            db = worker.open_state(path, "http://mac:8765", "", "new-policy")
            row = db.execute("SELECT relevant,analysis,due FROM queue").fetchone()
            self.assertIsNone(row["relevant"])
            self.assertIn("saved", row["analysis"])
            self.assertEqual(row["due"], 0)
            db.close()

    def test_legacy_classification_stages_screening_without_deep_read(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.sqlite"
            db = worker.open_state(path, "http://mac", "embeddinggemma")
            with db:
                db.execute("INSERT INTO queue(id,hf,seen,relevant,topics,scores,classifier_version,"
                           "deep_done,analysis,delivered) VALUES(?,?,?,?,?,?,?,?,?,?)",
                           (PAPER["id"], worker.encoded(PAPER), "2026-01-02", 0, "[]",
                            worker.encoded({topic: 0.3 for topic in worker.TOPICS}), "old-version", 1,
                            '{"claims":[{"text":"saved"}]}', "confirmed"))
            calls = []
            def post(url, payload, **kwargs):
                calls.append(url)
                return {"embeddings": [[1.0, 0.0] for _ in payload["input"]]}
            args = Namespace(limit=1, ollama="http://localhost:11434", classifier_model="embeddinggemma",
                             classifier_batch=16)
            self.assertEqual(worker.stage_screenings(db, args, post), 1)
            row = db.execute("SELECT screening_pending,screening_vector,analysis,deep_done,delivered FROM queue").fetchone()
            self.assertTrue(json.loads(row["screening_pending"])["screening_only"])
            self.assertEqual(json.loads(row["screening_pending"])["metadata"]["id"], PAPER["id"])
            self.assertEqual(json.loads(row["screening_vector"]), [1.0, 0.0])
            self.assertIn("saved", row["analysis"])
            self.assertEqual((row["deep_done"], row["delivered"]), (1, "confirmed"))
            self.assertEqual(len(calls), 1)
            db.close()
            db = worker.open_state(path, "http://mac", "embeddinggemma")
            self.assertIsNotNone(db.execute("SELECT screening_pending FROM queue").fetchone()[0])
            self.assertEqual(worker.deliver(db, "http://mac", "token",
                                            lambda *a, **k: (_ for _ in ()).throw(OSError("offline"))),
                             (0, False))
            self.assertIsNotNone(db.execute("SELECT screening_pending FROM queue").fetchone()[0])
            with db:
                db.execute("UPDATE queue SET screening_retry_at=0")
            uploads = []
            def acknowledge(url, payload, **kwargs):
                uploads.append(payload)
                return {"arxiv_id": payload["arxiv_id"]}
            self.assertEqual(worker.deliver(db, "http://mac", "token", acknowledge), (1, True))
            self.assertTrue(uploads[0]["screening_only"])
            self.assertEqual(db.execute("SELECT screening_sent FROM queue").fetchone()[0], 1)
            db.close()

    def test_one_paper_embedding_error_does_not_stop_next_paper(self):
        with TemporaryDirectory() as tmp:
            db = worker.open_state(Path(tmp) / "state.sqlite", "http://mac", "embeddinggemma")
            first = {**PAPER, "title": "Broken μ model"}
            second = {**PAPER, "id": "2601.01235", "title": "Useful model"}
            with db:
                for paper in (first, second):
                    db.execute("INSERT INTO queue(id,hf,seen,relevant,deep_done,topics) VALUES(?,?,?,?,?,?)",
                               (paper["id"], worker.encoded(paper), "2026-01-02", 1, 1, "[]"))
            args = Namespace(server="http://mac", ollama="http://localhost:11434", days=1,
                             date=None, limit=2, embed_model="embeddinggemma", llm_model="qwen3.5:4b",
                             max_passages=10, budget_minutes=5)
            def embed(record, *args, **kwargs):
                if record["title"].startswith("Broken"):
                    raise UnicodeError("μ cannot encode")
                return {"model": "embeddinggemma", "vector": [1.0, 0.0]}
            with patch.object(worker, "discover", return_value=0), \
                 patch.object(worker, "catalog_details", return_value=True), \
                 patch.object(worker, "embedding", side_effect=embed):
                errors, _ = worker.refresh(db, args, "token")
            self.assertEqual(errors, 1)
            rows = {r["id"]: r for r in db.execute("SELECT id,pending,due FROM queue")}
            self.assertIsNone(rows[first["id"]]["pending"])
            self.assertGreater(rows[first["id"]]["due"], 0)
            self.assertIsNotNone(rows[second["id"]]["pending"])
            db.close()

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

    def test_old_undelivered_decisions_are_rechecked_before_delivery(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.sqlite"
            db = worker.open_state(path, "http://mac:8765", "")
            packet = worker.encoded({"arxiv_id": PAPER["id"]})
            with db:
                db.execute("INSERT INTO queue(id,hf,seen,relevant,pending,due) VALUES(?,?,?,?,?,?)",
                           (PAPER["id"], worker.encoded(PAPER), "2026-01-02", 1, packet, 9999999999))
                db.execute("DELETE FROM settings WHERE k='relevance_policy'")
            db.close()
            db = worker.open_state(path, "http://mac:8765", "")
            row = db.execute("SELECT relevant,pending,due FROM queue").fetchone()
            self.assertIsNone(row["relevant"])
            self.assertEqual(row["pending"], packet)
            self.assertEqual(row["due"], 0)
            self.assertEqual(worker.deliver(db, "http://mac:8765", "token",
                                            lambda *a, **k: self.fail("unreviewed packet sent")), (0, None))
            args = Namespace(server="http://mac:8765", ollama="http://localhost:11434",
                             days=1, date=None, limit=1, embed_model="", llm_model="qwen3.5:4b",
                             max_passages=10, budget_minutes=5)
            with patch.object(worker, "discover", return_value=0), \
                 patch.object(worker, "classification_vectors", return_value=[[0.0, 1.0]] * 48), \
                 patch.object(worker.sf, "scores", return_value={topic: 0.0 for topic in worker.TOPICS}), \
                 patch.object(worker, "read_full_text", side_effect=AssertionError("deep read started")):
                worker.refresh(db, args, "token")
            row = db.execute("SELECT relevant,pending FROM queue").fetchone()
            self.assertEqual(row["relevant"], 0)
            self.assertEqual(row["pending"], packet)
            db.close()

    def test_delivered_irismix_cached_acceptance_is_rechecked(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.sqlite"
            db = worker.open_state(path, "http://mac:8765", "")
            paper = {**PAPER, "title": "IrisMix: Compositional Makeup Transfer and Editing with Layered Diffusion"}
            with db:
                db.execute("INSERT INTO queue(id,hf,seen,relevant,deep_done,delivered,due) "
                           "VALUES(?,?,?,?,?,?,?)", (PAPER["id"], worker.encoded(paper),
                           "2026-01-02", 1, 1, "confirmed-packet", 0))
                db.execute("DELETE FROM settings WHERE k='relevance_policy'")
            db.close()
            db = worker.open_state(path, "http://mac:8765", "")
            self.assertIsNone(db.execute("SELECT relevant FROM queue").fetchone()[0])
            args = Namespace(server="http://mac:8765", ollama="http://localhost:11434",
                             days=1, date=None, limit=1, embed_model="", llm_model="qwen3.5:4b",
                             max_passages=10, budget_minutes=5)
            with patch.object(worker, "classification_vectors", return_value=[[0.0, 1.0]] * 48), \
                 patch.object(worker.sf, "scores", return_value={topic: 0.0 for topic in worker.TOPICS}), \
                 patch.object(worker, "discover", return_value=0), \
                 patch.object(worker, "read_full_text", side_effect=AssertionError("deep read repeated")), \
                 patch.object(worker, "catalog_details", side_effect=AssertionError("catalog repeated")):
                worker.refresh(db, args, "token")
            row = db.execute("SELECT relevant,deep_done,delivered FROM queue").fetchone()
            self.assertEqual((row["relevant"], row["deep_done"], row["delivered"]),
                             (0, 1, "confirmed-packet"))
            db.close()

    def test_failed_embed_keeps_article_unclassified(self):
        with TemporaryDirectory() as tmp:
            db = worker.open_state(Path(tmp) / "state.sqlite", "http://mac:8765", "")
            with db:
                db.execute("INSERT INTO queue(id,hf,seen) VALUES(?,?,?)",
                           (PAPER["id"], worker.encoded(PAPER), "2026-01-02"))
            args = Namespace(server="http://mac:8765", ollama="http://localhost:11434",
                             days=1, date=None, limit=1, embed_model="", llm_model="qwen3.5:4b",
                             max_passages=10, budget_minutes=5)
            with patch.object(worker, "discover", return_value=0), \
                 patch.object(worker, "classification_vectors", side_effect=OSError("Ollama offline")):
                errors, _ = worker.refresh(db, args, "token")
            self.assertEqual(errors, 1)
            self.assertIsNone(db.execute("SELECT relevant FROM queue").fetchone()[0])
            db.close()

    def test_irrelevant_image_paper_never_enters_deep_read(self):
        with TemporaryDirectory() as tmp:
            db = worker.open_state(Path(tmp) / "state.sqlite", "http://mac:8765", "")
            image_paper = {**PAPER, "title": "RawMoment: Generative RAW-to-RGB Deblurring",
                           "summary": "A deep image restoration model."}
            with db:
                db.execute("INSERT INTO queue(id,hf,seen) VALUES(?,?,?)",
                           (PAPER["id"], worker.encoded(image_paper), "2026-01-02"))
            args = Namespace(server="http://mac:8765", ollama="http://localhost:11434",
                             days=1, date=None, limit=1, embed_model="embeddinggemma",
                             llm_model="qwen3.5:4b", max_passages=10, budget_minutes=5)
            def post(url, payload, **kwargs):
                self.assertTrue(url.endswith("/api/embed"))
                vector = [0.0, 1.0] if any("RawMoment" in text for text in payload["input"]) else [1.0, 0.0]
                return {"embeddings": [vector for _ in payload["input"]]}
            with patch.object(worker.sf, "thresholds", return_value={topic: 0.8 for topic in worker.TOPICS}), \
                 patch.object(worker, "discover", return_value=0), \
                 patch.object(worker, "read_full_text", side_effect=AssertionError("full text downloaded")), \
                 patch.object(worker, "extract", side_effect=AssertionError("Qwen deep read started")):
                cycle_log = io.StringIO()
                with redirect_stdout(cycle_log):
                    worker.refresh(db, args, "token", post=post)
            self.assertIn("accepted=0 rejected=1", cycle_log.getvalue())
            self.assertIn("deep_analysis_s=0.0", cycle_log.getvalue())
            row = db.execute("SELECT relevant,pending FROM queue").fetchone()
            self.assertEqual(row["relevant"], 0)
            self.assertIsNone(row["pending"])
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
                 patch.object(worker.sf, "thresholds", return_value={topic: 0.8 for topic in worker.TOPICS}), \
                 patch.object(worker, "catalog_details", return_value=True), \
                 patch.object(worker, "read_full_text", return_value=(QUOTE, claim["source"])), \
                 patch.object(worker, "extract", return_value=[claim]):
                cycle_log = io.StringIO()
                with redirect_stdout(cycle_log):
                    errors, _ = worker.refresh(db, args, "token", post=post)
                self.assertEqual(errors, 0)
                self.assertIn("accepted=1 rejected=0", cycle_log.getvalue())
                self.assertIn("score_min_median_max=", cycle_log.getvalue())
                self.assertIn("classification_s=", cycle_log.getvalue())
                self.assertIn("deep_analysis_s=", cycle_log.getvalue())
                self.assertEqual(db.execute("SELECT deep_done FROM queue").fetchone()[0], 1)
                self.assertEqual(len(uploads), 0)
                queued = json.loads(db.execute("SELECT pending FROM queue").fetchone()[0])
                self.assertEqual(queued["claims"][0]["embedding"],
                                 {"model": "embeddinggemma", "vector": [1.0, 0.0]})
                self.assertEqual(worker.deliver(db, args.server, "token", post), (2, True))
                self.assertTrue(uploads[0]["screening_only"])
                self.assertEqual(uploads[1]["claims"][0]["embedding"]["model"], "embeddinggemma")
                worker.refresh(db, args, "token", post=post)
                self.assertEqual(worker.deliver(db, args.server, "token", post), (0, None))
            self.assertEqual(len(uploads), 2)
            db.close()

    def test_claims_survive_catalog_record_replacement_and_failure(self):
        for failure in (False, True):
            with self.subTest(failure=failure), TemporaryDirectory() as tmp:
                db = worker.open_state(Path(tmp) / "state.sqlite", "http://mac:8765", "")
                with db:
                    db.execute("INSERT INTO queue(id,hf,seen,relevant,topics,priority) VALUES(?,?,?,?,?,?)",
                               (PAPER["id"], worker.encoded(PAPER), "2026-01-02", 1, "[]", 20))
                args = Namespace(server="http://mac:8765", ollama="http://localhost:11434",
                                 days=1, date=None, limit=1, embed_model="", llm_model="qwen3.5:4b",
                                 max_passages=8, budget_minutes=5)
                claim = {"kind": "method", "text": QUOTE, "quote": QUOTE, "passage": QUOTE,
                         "source": "https://arxiv.org/abs/2601.01234", "section": "Method"}
                uploads = []
                def post(url, payload, **kwargs):
                    uploads.append(payload)
                    return {"arxiv_id": payload["arxiv_id"]}
                def detail(*args, **kwargs):
                    if failure:
                        raise OSError("PWC offline")
                    return False
                with patch.object(worker, "discover", return_value=0), \
                     patch.object(worker, "catalog_details", side_effect=detail), \
                     patch.object(worker, "read_full_text", return_value=(QUOTE, claim["source"])), \
                     patch.object(worker, "extract", return_value=[claim]):
                    worker.refresh(db, args, "token", get=lambda *a, **k: {**PAPER, "title": "Detailed title"}, post=post)
                worker.deliver(db, args.server, "token", post)
                self.assertEqual(uploads[0]["claims"], [claim])
                self.assertEqual(db.execute("SELECT deep_done FROM queue").fetchone()[0], 1)
                db.close()

    def test_passage_checkpoint_resumes_after_budget(self):
        text = "## Method\n" + (QUOTE + "\n\n") * 100
        calls, progress = [], []
        def post(url, payload, **kwargs):
            calls.append(payload)
            return {"message": {"content": '{"items":[]}'}}
        with patch.object(deep_read.time, "monotonic", side_effect=[100, 200]):
            with self.assertRaises(deep_read.BudgetExhausted):
                deep_read.extract(text, "https://arxiv.org/abs/2601.01234", "qwen3.5:4b",
                                  "http://localhost:11434", post=post, deadline=150,
                                  on_progress=lambda n, total, claims: progress.append(n))
        self.assertEqual(progress, [1])
        self.assertIs(calls[0]["think"], False)
        self.assertEqual(calls[0]["options"]["num_ctx"], 4096)

    def test_worker_resumes_saved_claims_without_refetching_text(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.sqlite"
            db = worker.open_state(path, "http://mac:8765", "")
            with db:
                db.execute("INSERT INTO queue(id,hf,seen,relevant,topics,priority) VALUES(?,?,?,?,?,?)",
                           (PAPER["id"], worker.encoded(PAPER), "2026-01-02", 1, "[]", 20))
            args = Namespace(server="http://mac:8765", ollama="http://localhost:11434",
                             days=1, date=None, limit=1, embed_model="", llm_model="qwen3.5:4b",
                             max_passages=8, budget_minutes=5)
            claim = {"kind": "method", "text": QUOTE, "quote": QUOTE, "passage": QUOTE,
                     "source": "https://arxiv.org/abs/2601.01234", "section": "Method"}
            def interrupted(*a, **kw):
                kw["on_progress"](1, 2, [claim])
                raise deep_read.BudgetExhausted()
            with patch.object(worker, "discover", return_value=0), \
                 patch.object(worker, "read_full_text", return_value=(QUOTE * 30, claim["source"])) as reader, \
                 patch.object(worker, "extract", side_effect=interrupted):
                worker.refresh(db, args, "token")
                self.assertEqual(reader.call_count, 1)
            db.close()
            db = worker.open_state(path, "http://mac:8765", "")
            self.assertEqual(json.loads(db.execute("SELECT analysis FROM queue").fetchone()[0])["claims"], [claim])
            uploads = []
            def resumed(*a, **kw):
                self.assertEqual(kw["start"], 1)
                self.assertEqual(kw["claims"], [claim])
                return kw["claims"]
            def post(url, payload, **kw):
                uploads.append(payload)
                return {"arxiv_id": payload["arxiv_id"]}
            with patch.object(worker, "discover", return_value=0), \
                 patch.object(worker, "read_full_text", side_effect=AssertionError("text refetched")), \
                 patch.object(worker, "extract", side_effect=resumed), \
                 patch.object(worker, "catalog_details", return_value=True):
                worker.refresh(db, args, "token", post=post)
            worker.deliver(db, args.server, "token", post)
            self.assertEqual(uploads[0]["claims"], [claim])
            db.close()

    def test_unavailable_full_text_is_deferred_without_upload(self):
        with TemporaryDirectory() as tmp:
            db = worker.open_state(Path(tmp) / "state.sqlite", "http://mac:8765", "")
            with db:
                db.execute("INSERT INTO queue(id,hf,seen,relevant,topics,priority) VALUES(?,?,?,?,?,?)",
                           (PAPER["id"], worker.encoded(PAPER), "2026-01-02", 1, "[]", 20))
            args = Namespace(server="http://mac:8765", ollama="http://localhost:11434",
                             days=1, date=None, limit=1, embed_model="", llm_model="qwen3.5:4b",
                             max_passages=8, budget_minutes=5)
            with patch.object(worker, "discover", return_value=0), \
                 patch.object(worker, "read_full_text", side_effect=ValueError("no full text")):
                errors, _ = worker.refresh(db, args, "token", post=lambda *a, **k: self.fail("unexpected upload"))
            row = db.execute("SELECT text_failures,due,pending FROM queue").fetchone()
            self.assertEqual(errors, 1)
            self.assertEqual(row["text_failures"], 1)
            self.assertIsNone(row["pending"])
            self.assertGreater(row["due"], 0)
            db.close()

    def test_indexing_continues_offline_and_backlog_delivers_after_reconnect(self):
        with TemporaryDirectory() as tmp:
            db = worker.open_state(Path(tmp) / "state.sqlite", "http://mac:8765", "")
            second = {**PAPER, "id": "2601.01235", "title": "A newer ensemble", "publishedAt": "2026-01-03"}
            with db:
                for paper, seen in ((PAPER, "2026-01-02"), (second, "2026-01-03")):
                    db.execute("INSERT INTO queue(id,hf,seen,relevant,topics,priority) VALUES(?,?,?,?,?,?)",
                               (paper["id"], worker.encoded(paper), seen, 1, "[]", 20))
            args = Namespace(server="http://mac:8765", ollama="http://localhost:11434",
                             days=1, date=None, limit=2, embed_model="", llm_model="qwen3.5:4b",
                             max_passages=8, budget_minutes=5)
            claim = {"kind": "method", "text": QUOTE, "quote": QUOTE, "passage": QUOTE,
                     "source": "https://arxiv.org/abs/2601.01234", "section": "Method"}
            read_order = []
            def read(identifier):
                read_order.append(identifier)
                return QUOTE * 30, claim["source"]
            with patch.object(worker, "discover", return_value=0), \
                 patch.object(worker, "catalog_details", return_value=True), \
                 patch.object(worker, "read_full_text", side_effect=read), \
                 patch.object(worker, "extract", return_value=[claim]):
                worker.refresh(db, args, "token", post=lambda *a, **k: self.fail("Mac called during indexing"))
            self.assertEqual(read_order, [second["id"], PAPER["id"]])
            self.assertEqual(db.execute("SELECT count(*) FROM queue WHERE pending IS NOT NULL").fetchone()[0], 2)
            retained = db.execute("SELECT id,pending FROM queue ORDER BY id").fetchall()
            def disconnected(*a, **kw):
                self.assertLessEqual(kw["timeout"], 5)
                self.assertEqual(kw["retries"], 1)
                raise OSError("Mac offline")
            self.assertEqual(worker.deliver(db, args.server, "token", disconnected), (0, False))
            self.assertEqual([r["pending"] for r in db.execute("SELECT pending FROM queue ORDER BY id")],
                             [r["pending"] for r in retained])
            with db:
                db.execute("UPDATE queue SET due=0 WHERE id=?", (PAPER["id"],))
                changed = {**PAPER, "title": "Updated while Mac is offline"}
                db.execute("UPDATE queue SET hf=? WHERE id=?", (worker.encoded(changed), PAPER["id"]))
            with patch.object(worker, "discover", return_value=0), \
                 patch.object(worker, "catalog_details", return_value=True):
                worker.refresh(db, args, "token", post=lambda *a, **k: self.fail("Mac called during indexing"))
            self.assertEqual([r["pending"] for r in db.execute("SELECT pending FROM queue ORDER BY id")],
                             [r["pending"] for r in retained])
            with db:
                db.execute("UPDATE queue SET retry_at=0")
            delivered = []
            def online(url, payload, **kw):
                delivered.append(payload["arxiv_id"])
                return {"arxiv_id": payload["arxiv_id"]}
            self.assertEqual(worker.deliver(db, args.server, "token", online), (2, True))
            self.assertEqual(set(delivered), {PAPER["id"], second["id"]})
            self.assertEqual(db.execute("SELECT count(*) FROM queue WHERE pending IS NOT NULL").fetchone()[0], 0)
            self.assertEqual(worker.deliver(db, args.server, "token", online), (0, None))
            with patch.object(worker, "discover", return_value=0), \
                 patch.object(worker, "catalog_details", return_value=True):
                worker.refresh(db, args, "token", post=lambda *a, **k: self.fail("Mac called during indexing"))
            self.assertEqual(db.execute("SELECT count(*) FROM queue WHERE pending IS NOT NULL").fetchone()[0], 1)
            db.close()


if __name__ == "__main__":
    unittest.main()
