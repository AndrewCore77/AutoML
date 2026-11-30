import unittest

from experience import db
from experience.paper_sources import paper_record


class IngestIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.conn = db.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.record = paper_record({"id": "2611.12345", "title": "Example publication",
                                    "summary": "The complete abstract of the paper."})

    def test_sparse_metadata_update_keeps_vector_for_stored_text(self):
        self.record["embedding"] = {"model": "test", "vector": [1, 0]}
        db.ingest(self.conn, self.record)
        original = self.conn.execute("SELECT data FROM vectors").fetchone()[0]
        # The worker's later embedding represents only the title. The graph
        # still has the longer abstract, whose vector was already indexed.
        sparse = dict(self.record, abstract="", embedding={"model": "test", "vector": [0, 1]})
        db.ingest(self.conn, sparse)
        self.assertEqual(self.conn.execute("SELECT body FROM docs").fetchone()[0], self.record["abstract"])
        self.assertEqual(self.conn.execute("SELECT data FROM vectors").fetchone()[0], original)

    def test_fresh_repository_exposes_its_actual_download_location(self):
        url = "https://github.com/ResearchLab/ExampleMethod"
        self.record = paper_record({"id": "2611.12345", "title": "Example publication", "githubRepo": url})
        db.ingest(self.conn, self.record)
        row = self.conn.execute("SELECT uri,url FROM docs WHERE kind='repository'").fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["url"], url)
        self.assertTrue(row["uri"].startswith(db.LPWC + "repository/"))
