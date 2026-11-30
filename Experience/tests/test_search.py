"""Offline relevance and evidence regression queries on a synthetic research graph."""

import unittest
from unittest.mock import patch

from experience.db import connect, save_vector, triple
from experience.search import LP, search


class RetrievalTest(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        self.addCleanup(self.conn.close)

    def document(self, key, title, body="", kind="paper"):
        uri = "https://example.org/" + key
        doc_id = self.conn.execute(
            "INSERT INTO docs(uri,title,body,kind,url,source) VALUES(?,?,?,?,?,?)",
            (uri, title, body, kind, uri, "test-fixture"),
        ).lastrowid
        return uri, doc_id

    def edge(self, left, prop, right, literal=False):
        triple(self.conn, left, LP + prop, right, "https://example.org/test", literal=literal)

    def test_evidence_and_two_hop_discovery(self):
        pivot, _ = self.document("method", "Quantile alignment", kind="method")
        first, _ = self.document("first", "Monotone interpolation for daily temperatures")
        second, _ = self.document("second", "Adaptive error bands on small samples")
        task, _ = self.document("task", "Interval forecasting", kind="task")
        self.document("noise", "Speech recognition")
        self.edge(first, "hasMethod", pivot)
        self.edge(second, "hasMethod", pivot)
        self.edge(first, "hasTask", task)
        self.edge(first, "hasEvaluation", "urn:test:eval")
        self.edge("urn:test:eval", "hasTask", task)
        self.edge("urn:test:eval", "hasEvaluationResult", "urn:test:result")
        self.edge("urn:test:result", "metricName", "Coverage (%)", literal=True)
        self.edge("urn:test:result", "metricValue", "92.1", literal=True)

        answers = search(self.conn, "Monotone interpolation")
        by_uri = {hit["uri"]: hit for hit in answers}
        self.assertEqual(first, answers[0]["uri"])
        self.assertEqual({"graph"}, by_uri[second]["channels"].keys())
        self.assertTrue(any(len(route) == 2 for route in by_uri[second]["paths"]))
        fact = by_uri[first]["evaluations"][0]
        self.assertEqual(("Interval forecasting", "Coverage (%)", "92.1", "urn:test:result"),
                         (fact["task"], fact["metric"], fact["value"], fact["result_uri"]))

    def test_graph_recalls_joint_method_despite_lexical_distractors(self):
        partial, _ = self.document("method-a", "Copula", kind="method")
        other, _ = self.document("method-b", "Conformal", kind="method")
        joint, _ = self.document("joint", "Adaptive prediction intervals")
        for i in range(15):
            self.document(f"noise-{i}", f"Experiment {i}", "copula diagnostics")
        self.edge(joint, "hasMethod", partial)
        self.edge(joint, "hasMethod", other)
        found = search(self.conn, "conformal copula", 3)
        joint_hit = next(h for h in found if h["uri"] == joint)
        self.assertEqual({"graph"}, joint_hit["channels"].keys())
        self.assertEqual({partial, other}, {p[0]["to"] for p in joint_hit["paths"]})

    def test_numbers_keep_their_own_metric_protocol_and_paper(self):
        paper, _ = self.document("control-study", "Ablation of regularization")
        dataset, _ = self.document("dataset", "Protocol corpus", kind="dataset")
        evaluation, _ = self.document("evaluation", "Comparison table", kind="evaluation")
        result, _ = self.document("rmse", "RMSE row", kind="evaluationresult")
        other, _ = self.document("acc", "Accuracy row", kind="evaluationresult")
        self.edge(paper, "hasEvaluation", evaluation)
        self.edge(evaluation, "hasDataset", dataset)
        for uri, metric, value in ((result, "RMSE (°F)", "2.310 ± 0.023"),
                                   (other, "Accuracy (%)", "96.20")):
            self.edge(evaluation, "hasEvaluationResult", uri)
            self.edge(uri, "metricName", metric, literal=True)
            self.edge(uri, "metricValue", value, literal=True)
        self.edge(result, "usesExtraTrainingData", "false", literal=True)
        specific = search(self.conn, "RMSE row")[0]["evaluations"]
        self.assertEqual(1, len(specific))
        self.assertEqual(("RMSE (°F)", "2.310 ± 0.023", False, "Protocol corpus", paper),
                         tuple(specific[0][k] for k in ("metric","value","uses_additional_data",
                                                        "dataset","source")))
        dataset_hit = search(self.conn, "Protocol corpus")[0]
        self.assertEqual({("Accuracy (%)", "96.20"), ("RMSE (°F)", "2.310 ± 0.023")},
                         {(e["metric"], e["value"]) for e in dataset_hit["evaluations"]})

    def test_exact_id_and_quoted_claim_without_term_in_abstract(self):
        uri, doc = self.document("p", "Evaluation protocols")
        self.conn.execute("INSERT INTO aliases VALUES(?,?)", ("2501.01234", uri))
        for index in range(9):
            self.conn.execute(
                "INSERT INTO claims(doc_id,kind,text,quote,source,section,passage) VALUES(?,?,?,?,?,?,?)",
                (doc, "principle", f"Control {index}", f"Control {index}", uri, "Methods", f"Control {index}"),
            )
        text = "Calibration requires exchangeability."
        self.conn.execute(
            "INSERT INTO claims(doc_id,kind,text,quote,source,section,passage) VALUES(?,?,?,?,?,?,?)",
            (doc, "assumption", text, text, uri, "Limitations", text),
        )
        hit = search(self.conn, "exchangeability")[0]
        self.assertEqual({"claims"}, hit["channels"].keys())
        self.assertEqual(text, hit["claims"][0]["quote"])
        self.assertEqual("Limitations", hit["claims"][0]["section"])
        exact = search(self.conn, "https://arxiv.org/pdf/2501.01234v2.pdf")[0]
        self.assertEqual(1, exact["channels"]["exact"])
        self.assertEqual(uri, exact["uri"])
        self.assertEqual([], search(self.conn, '" OR *'))

    def test_semantics_uses_only_matching_vector_space(self):
        uri, doc = self.document("s", "Transfer across stations")
        _, wrong = self.document("different-model", "Trial")
        _, opposite = self.document("opposite", "Ablation")
        save_vector(self.conn, doc, {"model": "fixture-v1", "vector": [2, 0]})
        save_vector(self.conn, wrong, {"model": "fixture-v2", "vector": [2, 0]})
        save_vector(self.conn, opposite, {"model": "fixture-v1", "vector": [-2, 0]})
        embedding = {"model": "fixture-v1", "vector": [3, 0]}
        normal = search(self.conn, "географический перенос", embedding=embedding)
        with patch.dict("sys.modules", {"numpy": None}):
            portable = search(self.conn, "географический перенос", embedding=embedding)
        self.assertEqual([uri], [h["uri"] for h in normal])
        self.assertEqual(normal, portable)
        self.assertEqual({"semantic"}, normal[0]["channels"].keys())
        embedding["vector"].append(0)
        self.assertEqual([], search(self.conn, "географический перенос", embedding=embedding))
        with self.assertRaises(ValueError):
            search(self.conn, "a", embedding={"model": "fixture-v1", "vector": [float("nan")]})

    def test_specific_excerpt_beats_generic_connected_title(self):
        task, _ = self.document("task", "Calibration", kind="task")
        study, doc = self.document("study", "Protocols for interval prediction")
        for index in range(5):
            paper, _ = self.document(f"paper-{index}", f"Calibration study {index}")
            self.edge(paper, "hasTask", task)
        self.edge(study, "hasTask", task)
        quote = "Calibration under covariate shift requires density ratios."
        self.conn.execute(
            "INSERT INTO claims(doc_id,kind,text,quote,source,section,passage) VALUES(?,?,?,?,?,?,?)",
            (doc, "assumption", quote, quote, study, "Methods", quote),
        )
        best = search(self.conn, "calibration covariate shift density ratios", 1)[0]
        self.assertEqual(study, best["uri"])
        self.assertEqual(quote, best["claims"][0]["quote"])


if __name__ == "__main__":
    unittest.main()
