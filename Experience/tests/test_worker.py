from argparse import Namespace
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse
from unittest.mock import patch

from experience import deep_read, paper_sources as src, worker


PAPER = {"id": "2601.01234", "title": "Example model", "summary": "A test abstract.",
         "authors": [{"name": "An Author"}], "githubRepo": "https://github.com/Org/Repo"}


class SourcesTest(unittest.TestCase):
    def test_pwc_request_has_bounded_timeout_and_retries(self):
        attempts = []
        def fail(_request, *, timeout):
            attempts.append(timeout)
            raise URLError("offline")
        with patch.object(src, "urlopen", side_effect=fail), \
             patch.object(src.time, "sleep"), patch.object(src.random, "random", return_value=0):
            with self.assertRaises(OSError):
                src.request(src.PWC + "/papers/2601.01234", timeout=60, retries=5)
        self.assertEqual(attempts, [12, 12])

    def test_bad_hf_entry_does_not_block_valid_paper(self):
        with TemporaryDirectory() as tmp:
            db = worker.open_state(Path(tmp) / "state.sqlite", "test", None)
            bad = {**PAPER, "id": "invalid", "title": "Bad"}
            with patch.object(worker, "daily_records", return_value=[bad, PAPER]):
                self.assertEqual(worker.discover(db, date(2026, 1, 2), 1, date(2026, 1, 2)), 1)
            self.assertEqual(db.execute("SELECT id FROM queue").fetchone()[0], PAPER["id"])
            db.close()

    def test_existing_screening_columns_do_not_block_old_ingest_delivery(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.sqlite"
            db = worker.open_state(path, "http://mac", "embeddinggemma")
            with db:
                db.execute("ALTER TABLE queue ADD COLUMN screening_pending TEXT")
                db.execute("ALTER TABLE queue ADD COLUMN screening_sent INTEGER DEFAULT 0")
                db.execute("INSERT INTO queue(id,hf,seen,relevant,pending,screening_pending) VALUES(?,?,?,?,?,?)",
                           (PAPER["id"], worker.encoded(PAPER), "2026-01-02", 1,
                            worker.encoded(src.paper_record(PAPER)), '{"obsolete":true}'))
            db.close()
            db = worker.open_state(path, "http://mac", "embeddinggemma")
            urls = []
            def post(url, record, **kwargs):
                urls.append(url)
                return {"arxiv_id": record["arxiv_id"]}
            self.assertEqual(worker.deliver(db, "http://mac", "token", post), (1, True))
            self.assertEqual(urls, ["http://mac/v1/ingest"])
            self.assertIsNone(db.execute("SELECT pending FROM queue").fetchone()[0])
            db.close()

    def test_cohort_pagination_dedup_and_late_failure(self):
        page_1 = [{"paper": {"id": f"2601.{x:05d}"}} for x in range(50)]
        page_2 = [page_1[0], {"paper": PAPER}]
        def get(url):
            query = parse_qs(urlparse(url).query)
            self.assertEqual(query["sort"], ["publishedAt"])
            return [page_1, page_2][int(query["p"][0])]
        self.assertEqual(len(src.daily_records("2026-01-01", get)), 51)
        with self.assertRaises(ValueError):
            src.daily_records("2026-01-01", lambda _: page_1)

    def test_catalog_with_two_evaluation_pages(self):
        record = src.paper_record(PAPER)
        def get(url):
            if "/papers/" in url:
                return {"arxiv_id": PAPER["id"], "id": "7", "methods": [{"slug": "adam", "name": "Adam"}],
                        "repositories": [{"url": PAPER["githubRepo"], "is_official": True}]}
            page = int(parse_qs(urlparse(url).query)["page"][0])
            return {"next_page": 2 if page == 1 else None, "results": [{
                "id": page, "paper_id": 7, "task_id": 1, "dataset_id": 2, "task_name": "Classification",
                "dataset_name": "Example", "dataset_slug": "example", "model_name": "Example model",
                "uses_additional_data": False, "metrics": {"acc": "91.00 ± 0.12" if page == 1 else "0.00"},
                "source_url": "https://arxiv.org/abs/2601.01234"}]}
        self.assertTrue(src.catalog_details(record, get))
        self.assertEqual([r["value"] for r in record["evaluations"]], ["91.00 ± 0.12", "0.00"])
        self.assertFalse(record["evaluations"][0]["uses_additional_data"])
        self.assertEqual(record["authors"], ["An Author"])
        edges = {(r["predicate"].split("/")[-1], r["target"]) for r in record["relations"]}
        self.assertIn(("hasMethod", src.LPWC + "method/adam"), edges)
        self.assertIn(("hasOfficialRepository", src.LPWC + "repository/github.com/org/repo"), edges)

    def test_partial_cohort_does_not_move_checkpoint(self):
        with TemporaryDirectory() as tmp:
            db = worker.open_state(Path(tmp) / "state.sqlite", "test", None)
            with db:
                db.execute("INSERT INTO settings VALUES('backfill_day','2026-01-03')")
            def fail(day, get):
                if day == "2026-01-03":
                    raise ValueError("Partial upstream")
                return [PAPER]
            with patch.object(worker, "daily_records", fail), self.assertRaises(ValueError):
                worker.discover(db, date(2026, 1, 10), 2, None)
            self.assertEqual(db.execute("SELECT v FROM settings WHERE k='backfill_day'").fetchone()[0], "2026-01-03")
            self.assertEqual(db.execute("SELECT count(*) FROM queue").fetchone()[0], 1)
            db.close()

    def test_newest_cohorts_first_and_backfill_cursor_survives_restart(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.sqlite"
            db = worker.open_state(path, "test", None)
            dates = []
            def daily(day, get):
                dates.append(day)
                return []
            with patch.object(worker, "daily_records", daily):
                worker.discover(db, date(2026, 1, 10), 2, None)
            self.assertEqual(dates, ["2026-01-10", "2026-01-09", "2026-01-08"])
            db.close()
            db = worker.open_state(path, "test", None)
            dates.clear()
            with patch.object(worker, "daily_records", daily):
                worker.discover(db, date(2026, 1, 10), 2, None)
            self.assertEqual(dates, ["2026-01-10", "2026-01-09", "2026-01-07"])
            db.close()

    def test_explicit_rescan_invalidates_cached_relevance_even_without_metadata_change(self):
        with TemporaryDirectory() as tmp:
            db = worker.open_state(Path(tmp) / "state.sqlite", "test", None)
            with patch.object(worker, "daily_records", return_value=[PAPER]):
                worker.discover(db, date(2026, 1, 2), 1, None)
                with db:
                    db.execute("UPDATE queue SET relevant=1,due=9999999999")
                worker.discover(db, date(2026, 1, 2), 1, date(2026, 1, 2))
            row = db.execute("SELECT relevant,due FROM queue").fetchone()
            self.assertIsNone(row["relevant"])
            self.assertEqual(row["due"], 0)
            db.close()

    def test_upload_replayed_from_outbox_after_disconnect(self):
        with TemporaryDirectory() as tmp:
            db = worker.open_state(Path(tmp) / "state.sqlite", "test", None)
            with db:
                db.execute("INSERT INTO queue(id,hf,seen,relevant,pending) VALUES(?,?,?,?,?)",
                           (PAPER["id"], "{}", "", 1, worker.encoded(src.paper_record(PAPER))))
            def fail(*args, **kw):
                raise OSError("network unavailable")
            self.assertEqual(worker.deliver(db, "test", "token", fail), (0, False))
            self.assertIsNotNone(db.execute("SELECT pending FROM queue").fetchone()[0])
            with db:
                db.execute("UPDATE queue SET retry_at=0")
            def ok(url, record, **kwargs):
                token = kwargs["token"]
                self.assertEqual(token, "token")
                return {"arxiv_id": record["arxiv_id"]}
            self.assertEqual(worker.deliver(db, "test", "token", ok), (1, True))
            self.assertEqual(worker.deliver(db, "test", "token", ok), (0, None))
            db.close()

    def test_delivery_thread_recovers_without_indexer_restart(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.sqlite"
            db = worker.open_state(path, "http://mac", None)
            with db:
                db.execute("INSERT INTO queue(id,hf,seen,relevant,pending) VALUES(?,?,?,?,?)",
                           (PAPER["id"], "{}", "2026-01-02", 1, worker.encoded(src.paper_record(PAPER))))
            online = {"value": False}
            def post(url, payload, **kw):
                if not online["value"]:
                    raise OSError("offline")
                return {"arxiv_id": payload["arxiv_id"]}
            stop, wakeup = threading.Event(), threading.Event()
            status = {"connection": "checking", "delivered": 0}
            thread = threading.Thread(target=worker.delivery_loop,
                                      args=(str(path), "http://mac", "token", stop, wakeup, status, post))
            thread.start()
            try:
                until = time.monotonic() + 2
                while status["connection"] != "offline" and time.monotonic() < until:
                    time.sleep(0.01)
                self.assertEqual(status["connection"], "offline")
                self.assertIsNotNone(db.execute("SELECT pending FROM queue").fetchone()[0])
                with db:
                    db.execute("UPDATE queue SET retry_at=0")
                online["value"] = True
                wakeup.set()
                until = time.monotonic() + 2
                while status["delivered"] != 1 and time.monotonic() < until:
                    time.sleep(0.01)
                self.assertEqual(status, {"connection": "online", "delivered": 1})
                self.assertIsNone(db.execute("SELECT pending FROM queue").fetchone()[0])
            finally:
                stop.set()
                wakeup.set()
                thread.join(timeout=2)
                db.close()

    def test_embedding_model_change_keeps_undelivered_package(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.sqlite"
            db = worker.open_state(path, "http://mac", "embeddinggemma")
            pending = worker.encoded(src.paper_record(PAPER))
            with db:
                db.execute("INSERT INTO queue(id,hf,seen,relevant,pending) VALUES(?,?,?,?,?)",
                           (PAPER["id"], "{}", "2026-01-02", 1, pending))
            db.close()
            db = worker.open_state(path, "http://mac", "new-embedding-model")
            self.assertEqual(db.execute("SELECT pending FROM queue").fetchone()[0], pending)
            db.close()

    def test_full_text_chunks_and_verbatim_filter(self):
        good = "The method assumes that observations are independent."
        def get(url, **kw):
            query = parse_qs(urlparse(url).query)
            if query["offset"] == ["0"]:
                return "# Assumptions\n", {"X-PwC-Next-Offset": "14", "X-PwC-Content-Version": "a"}
            self.assertEqual(query["content_version"], ["a"])
            return good, {"X-PwC-Content-Version": "a"}
        text, source = deep_read.read_markdown(PAPER["id"], get)
        self.assertIn("content_version=a", source)
        def model(url, payload, **kw):
            return {"message": {"content": worker.encoded({"items": [
                {"kind": "assumption", "quote": good},
                {"kind": "result", "quote": "The method always outperformed all existing methods."}]})}}
        claims = deep_read.extract(text, source, "local", "http://localhost", post=model)
        self.assertEqual(len(claims), 1)
        self.assertEqual(claims[0]["text"], good)
        self.assertIn(claims[0]["quote"], claims[0]["passage"])

    def test_stale_history_job_is_skipped(self):
        args = Namespace(server="http://host", model="local", ollama="http://ollama", limit=2)
        def io(url, payload=None, **kw):
            if "embedding-jobs" in url:
                return {"jobs": [{"id": i, "text": "title", "sha256": "example"} for i in (1, 2)]}
            if url.endswith("/api/embed"):
                return {"embeddings": [[1.0], [1.0]]}
            if payload["id"] == 1:
                raise HTTPError(url, 409, "stale", {}, None)
            self.assertEqual(payload["embedding"]["model"], "local")
            return {"stored": True}
        self.assertEqual(worker.embed_history(args, "token", io), 0)


if __name__ == "__main__":
    unittest.main()
