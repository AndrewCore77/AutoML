"""Regression checks for automatic, cited daily-paper ingestion."""

from datetime import date
from argparse import Namespace
from contextlib import redirect_stdout
import io
import json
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

    def test_relevance_uses_configured_local_model(self):
        record = {"title": PAPER["title"], "abstract": PAPER["summary"]}
        def post(url, payload, **kwargs):
            self.assertEqual(payload["model"], "qwen3.5:4b")
            self.assertEqual(url, "http://localhost:11434/api/chat")
            self.assertIs(payload["think"], False)
            self.assertEqual(payload["options"]["num_ctx"], 2048)
            self.assertEqual(payload["options"]["num_predict"], 180)
            return {"message": {"content": '{"topics":["tabular machine learning"],"utility":4,"applicable":true}'}}
        decision = worker.relevant(record, "qwen3.5:4b", "http://localhost:11434", post)
        self.assertIs(decision["applicable"], True)
        self.assertEqual(decision["priority"], 140)
        with self.assertRaises(worker.InvalidClassification):
            worker.relevant(record, "qwen3.5:4b", "http://localhost:11434",
                            lambda *a, **k: {"message": {"content": '{"topics":[],"utility":0}'}})
        def secondary(url, payload, **kwargs):
            return {"message": {"content": '{"topics":["deep learning"],"utility":5,"applicable":true}'}}
        self.assertGreater(decision["priority"], worker.relevant(
            record, "qwen3.5:4b", "http://localhost:11434", secondary)["priority"])

    def test_domain_specific_deep_learning_and_decision_ensembles_are_rejected(self):
        examples = [
            "RawMoment: Recovering the Sharp Moment via Generative RAW-to-RGB Deblurring",
            "IrisMix: Compositional Makeup Transfer and Editing with Layered Diffusion",
            "MaLiang: Painting Playable Game Worlds from Numbers",
            "ArtReveal: Articulated Object Generation with Progressive Updates",
            "DecisionReplay: A Corpus and Offline Simulator for Ensembling Decision Models",
        ]
        def overly_broad(url, payload, **kwargs):
            self.assertIn("domain-specific", payload["messages"][0]["content"])
            return {"message": {"content": json.dumps({"topics": [worker.TOPICS[4], worker.TOPICS[6]],
                                                         "utility": 5, "applicable": True})}}
        for title in examples:
            with self.subTest(title=title):
                result = worker.relevant({"title": title, "abstract": "A domain-specific neural model."},
                                         "qwen3.5:4b", "http://localhost:11434", overly_broad)
                self.assertFalse(result["relevant"])
        useful = worker.relevant({"title": "General optimizer for predictive deep learning",
                                  "abstract": "Improves training across tabular and forecasting tasks."},
                                 "qwen3.5:4b", "http://localhost:11434", overly_broad)
        self.assertTrue(useful["relevant"])

    def test_low_utility_or_no_direct_applicability_is_rejected(self):
        record = {"title": "General optimizer", "abstract": "Training deep models."}
        for utility, applicable in ((2, True), (5, False)):
            def post(url, payload, **kwargs):
                return {"message": {"content": json.dumps({"topics": [worker.TOPICS[7]],
                                                             "utility": utility, "applicable": applicable})}}
            self.assertFalse(worker.relevant(record, "qwen3.5:4b", "http://localhost:11434", post)["relevant"])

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
                 patch.object(worker, "relevant", return_value={"relevant": False, "topics": [],
                                                                "utility": 0, "applicable": False,
                                                                "priority": 0}), \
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
            def post(url, payload, **kwargs):
                return {"message": {"content": json.dumps({"topics": [worker.TOPICS[6]],
                                                             "utility": 5, "applicable": True})}}
            with patch.object(worker, "discover", return_value=0), \
                 patch.object(worker, "read_full_text", side_effect=AssertionError("deep read repeated")), \
                 patch.object(worker, "catalog_details", side_effect=AssertionError("catalog repeated")):
                worker.refresh(db, args, "token", post=post)
            row = db.execute("SELECT relevant,deep_done,delivered FROM queue").fetchone()
            self.assertEqual((row["relevant"], row["deep_done"], row["delivered"]),
                             (0, 1, "confirmed-packet"))
            # A stale accepted row from any later trigger is stopped before catalog work too.
            with db:
                db.execute("UPDATE queue SET relevant=1,due=0")
            with patch.object(worker, "discover", return_value=0), \
                 patch.object(worker, "catalog_details", side_effect=AssertionError("catalog repeated")):
                worker.refresh(db, args, "token")
            self.assertEqual(db.execute("SELECT relevant FROM queue").fetchone()[0], 0)
            db.close()

    def test_invalid_classifier_response_is_retried_and_counted(self):
        with TemporaryDirectory() as tmp:
            db = worker.open_state(Path(tmp) / "state.sqlite", "http://mac:8765", "")
            with db:
                db.execute("INSERT INTO queue(id,hf,seen) VALUES(?,?,?)",
                           (PAPER["id"], worker.encoded(PAPER), "2026-01-02"))
            args = Namespace(server="http://mac:8765", ollama="http://localhost:11434",
                             days=1, date=None, limit=1, embed_model="", llm_model="qwen3.5:4b",
                             max_passages=10, budget_minutes=5)
            output = io.StringIO()
            def truncated(url, payload, **kwargs):
                return {"message": {"content": '{"topics":['}, "done_reason": "length"}
            with patch.object(worker, "discover", return_value=0), redirect_stdout(output):
                worker.refresh(db, args, "token", post=truncated)
            row = db.execute("SELECT relevant,due FROM queue").fetchone()
            self.assertIsNone(row["relevant"])
            self.assertGreater(row["due"], 0)
            self.assertIn("invalid_responses=1/1", output.getvalue())
            self.assertIn("invalid_responses_percent=100.0", output.getvalue())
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
                self.assertTrue(url.endswith("/api/chat"))
                return {"message": {"content": json.dumps({"topics": [worker.TOPICS[6]],
                                                             "utility": 5, "applicable": True})}}
            with patch.object(worker, "discover", return_value=0), \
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
                 patch.object(worker, "relevant", return_value={"relevant": True, "topics": [worker.TOPICS[3]],
                                                                    "utility": 4, "applicable": True,
                                                                    "priority": 60}), \
                 patch.object(worker, "catalog_details", return_value=True), \
                 patch.object(worker, "read_full_text", return_value=(QUOTE, claim["source"])), \
                 patch.object(worker, "extract", return_value=[claim]):
                cycle_log = io.StringIO()
                with redirect_stdout(cycle_log):
                    errors, _ = worker.refresh(db, args, "token", post=post)
                self.assertEqual(errors, 0)
                self.assertIn("accepted=1 rejected=0", cycle_log.getvalue())
                self.assertIn("applicable=True", cycle_log.getvalue())
                self.assertIn("classification_s=", cycle_log.getvalue())
                self.assertIn("deep_analysis_s=", cycle_log.getvalue())
                self.assertEqual(db.execute("SELECT deep_done FROM queue").fetchone()[0], 1)
                self.assertEqual(len(uploads), 0)
                queued = json.loads(db.execute("SELECT pending FROM queue").fetchone()[0])
                self.assertEqual(queued["claims"][0]["embedding"],
                                 {"model": "embeddinggemma", "vector": [1.0, 0.0]})
                self.assertEqual(worker.deliver(db, args.server, "token", post), (1, True))
                self.assertEqual(uploads[0]["claims"][0]["embedding"]["model"], "embeddinggemma")
                worker.refresh(db, args, "token", post=post)
                self.assertEqual(worker.deliver(db, args.server, "token", post), (0, None))
            self.assertEqual(len(uploads), 1)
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
