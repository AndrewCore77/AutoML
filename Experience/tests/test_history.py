import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from experience import db, history


PAPER = history.LPWC + "paper/example"
METHOD = history.LPWC + "method/example-method"
ARXIV = "2401.01234"
XSD = "http://www.w3.org/2001/XMLSchema#"


def statement(s, p, o):
    return f"<{s}> <{p}> {o} .\n"


def fixture():
    return "".join((
        statement(PAPER, history.DC + "title", r'"Using \"CAF\u00c9\""' + "@en"),
        statement(PAPER, history.DC + "abstract", r'"first line\nsecond line"'),
        statement(PAPER, history.TYPE, f"<{history.LPWC}class/paper>"),
        statement(PAPER, history.ARXIV, f'"{ARXIV}v2"^^<{XSD}string>'),
        statement(METHOD, history.FOAF + "name", '"Fourier transform"'),
        statement(PAPER, history.PROP + "hasMethod", f"<{METHOD}>"),
        statement(METHOD, history.TYPE, f"<{history.LPWC}class/method>"),
        statement(METHOD, "urn:other:raw", f'"00042"^^<{XSD}integer>'),
        statement(METHOD, "urn:other:blank", "_:note"),
        '_:note <urn:other:label> "你好"@zh . # trailing comment\n',
    ))


class HistoricalGraph(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name, "excerpt.nt")
        self.path.write_text(fixture(), encoding="utf-8")
        self.db = db.connect(":memory:")
        self.addCleanup(self.db.close)

    def test_roundtrip_idempotence_and_projection(self):
        result = history.import_history(self.db, self.path)
        self.assertEqual(result["statements"], 10)
        self.assertEqual(history.import_history(self.db, self.path), result)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM triples").fetchone()[0], 10)
        self.assertTrue(self.db.execute("SELECT 1 FROM terms WHERE term=?", (f'"00042"^^<{XSD}integer>',)).fetchone())
        self.assertTrue(self.db.execute(
            "SELECT 1 FROM triples a JOIN triples b ON a.o=b.s JOIN terms t ON t.id=b.o WHERE t.term=?",
            ('"你好"@zh',),
        ).fetchone())
        doc = self.db.execute("SELECT * FROM docs WHERE uri=?", (PAPER,)).fetchone()
        self.assertEqual(doc["source"], "urn:md5:" + result["md5"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM relation_sources WHERE source=?",
                                         (doc["source"],)).fetchone()[0], 10)
        self.assertEqual(doc["title"], 'Using "CAFÉ"')
        self.assertEqual(doc["body"], "first line\nsecond line")
        self.assertEqual(doc["url"], "https://arxiv.org/abs/" + ARXIV)
        self.assertEqual(db.entity_uri(self.db, ARXIV), PAPER)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM docs_fts WHERE docs_fts MATCH 'fourier'").fetchone()[0], 1)

    def test_resume_after_interruption(self):
        store = history._store_rows
        calls = 0

        def interrupt(conn, rows, source):
            nonlocal calls
            calls += 1
            store(conn, rows, source)
            if calls == 2:
                raise RuntimeError("simulated power loss")

        with patch.object(history, "CHUNK_LINES", 2), patch.object(history, "_store_rows", interrupt):
            with self.assertRaisesRegex(RuntimeError, "power loss"):
                history.import_history(self.db, self.path)
        progress = self.db.execute("SELECT offset,statements,complete FROM lpwc_import").fetchone()
        self.assertGreater(progress["offset"], 0)
        self.assertEqual((progress["statements"], progress["complete"]), (2, 0))
        history.import_history(self.db, self.path)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM triples").fetchone()[0], 10)

    def test_late_import_merges_source_evidence(self):
        fresh = {"arxiv_id": ARXIV + "v3", "title": "An updated title", "abstract": "Updated evidence.",
                 "url": "https://arxiv.org/abs/" + ARXIV, "source": "https://huggingface.co/papers/" + ARXIV,
                 "claims": [{"kind": "limitation", "text": "Bounded inputs", "quote": "bounded",
                             "passage": "The inputs are bounded.", "section": "3", "source": "https://arxiv.org/html/" + ARXIV}]}
        db.ingest(self.db, fresh)
        history.import_history(self.db, self.path)
        self.assertEqual(db.entity_uri(self.db, ARXIV), PAPER)
        doc = self.db.execute("SELECT id,title FROM docs WHERE uri=?", (PAPER,)).fetchone()
        self.assertEqual(doc["title"], "An updated title")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM claims WHERE doc_id=?", (doc["id"],)).fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM docs WHERE kind='paper'").fetchone()[0], 1)

    def test_rejects_wrong_official_file_before_mutation(self):
        path = self.path.with_name(history.SNAPSHOT)
        path.write_bytes(self.path.read_bytes())
        with self.assertRaisesRegex(ValueError, "Expected Zenodo MD5"):
            history.import_history(self.db, path)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM triples").fetchone()[0], 0)

    def test_prior_placeholder_receives_method_description(self):
        self.db.execute("INSERT INTO docs(uri,title,body,kind,url,source) VALUES(?,?,'','method',?,?)",
                        (METHOD, "Fourier", METHOD, "https://arxiv.org/abs/" + ARXIV))
        self.db.commit()
        self.path.write_text(fixture() + statement(METHOD, history.DC + "description", '"Spectral basis."'),
                             encoding="utf-8")
        history.import_history(self.db, self.path)
        self.assertEqual(tuple(self.db.execute("SELECT title,body FROM docs WHERE uri=?", (METHOD,)).fetchone()),
                         ("Fourier", "Spectral basis."))

    def test_download_resumes_and_checks_md5(self):
        import hashlib
        data = b"original test snapshot"
        checksum = hashlib.md5(data).hexdigest()
        directory = Path(self.tmp.name)
        part = directory / "sample.nt.part"
        part.write_bytes(data[:5])

        def download(req, timeout):
            self.assertEqual(req.get_header("Range"), "bytes=5-")
            response = io.BytesIO(data[5:])
            response.status = 206
            response.headers = {"Content-Range": f"bytes 5-{len(data)-1}/{len(data)}"}
            return response

        with patch.object(history.urllib.request, "urlopen", download):
            history._download(directory, "sample.nt", checksum)
        self.assertEqual((directory / "sample.nt").read_bytes(), data)
        self.assertFalse(part.exists())


if __name__ == "__main__":
    unittest.main()
