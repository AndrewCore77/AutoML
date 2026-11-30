import json
import unittest
from unittest.mock import patch

from experience.kapso import propose_hypothesis, research_context


URI = "https://example.org/paper"
QUOTE = "The method assumes a stationary target distribution."
ROW = {
    "uri": URI, "kind": "Paper", "title": "A method", "body": "A published abstract.",
    "url": URI, "claims": [{"kind": "assumption", "text": "Stationarity",
                            "quote": QUOTE, "source": URI, "section": "4.1"}],
    "evaluations": [{"dataset": "Example", "metric": "MAE", "value": "1.2",
                     "split": "held-out", "source": URI}],
    "neighbors": [{"predicate": "uses", "target": "urn:method", "direction": "out"}],
    "paths": [[{"from": URI, "predicate": "uses", "to": "urn:method"}]],
}


class KapsoAdapterTests(unittest.TestCase):
    def context(self):
        with patch("experience.kapso._post", return_value={"results": [ROW]}) as post:
            pack = research_context("stationarity", token="test-token", lessons="Our baseline drifted.")
        self.assertEqual(post.call_args.args[1], {"query": "stationarity", "limit": 4})
        self.assertEqual(post.call_args.args[2], "test-token")
        return pack

    def test_preserves_scientific_and_local_provenance(self):
        pack = self.context()
        card = pack["literature"][0]
        self.assertEqual(card["uri"], URI)
        self.assertEqual(card["paths"], ROW["paths"])
        self.assertEqual(card["evaluations"], ROW["evaluations"])
        self.assertEqual(pack["local_experiment_notes"], "Our baseline drifted.")
        self.assertEqual(card["citations"][1], {
            "id": "S1.2", "kind": "assumption", "excerpt": QUOTE, "source": URI,
            "section": "4.1"})
        self.assertIn('"split": "held-out"', card["citations"][2]["excerpt"])

    def test_resolves_exact_quote_and_requires_falsifiable_test(self):
        pack = self.context()
        proposal = {"status": "proposal", "prediction": "Windowing could reduce error.",
                    "evidence": [{"citation": "S1.2", "quote": QUOTE}],
                    "caveats": ["Archived observations may drift."],
                    "experiment": {"baseline": "unchanged estimator", "intervention": "window",
                                   "metric": "MAE", "split": "forward", "falsification": "equal MAE"}}

        def generate():
            response = {"message": {"content": json.dumps(proposal)}}
            with patch("experience.kapso._post", return_value=response) as post:
                result = propose_hypothesis(pack, "local")
            self.assertNotIn("token", post.call_args.kwargs)
            self.assertEqual(len(post.call_args.args), 2)
            payload = post.call_args.args[1]["messages"][1]["content"]
            self.assertIn(ROW["paths"][0], json.loads(payload)["graph_paths"])
            self.assertLessEqual(len(payload.encode("utf-8")), 6100)
            return result

        self.assertEqual(generate()["evidence"][0]["section"], "4.1")
        proposal["evidence"][0]["citation"] = "LOCAL"
        with self.assertRaisesRegex(ValueError, "unknown source"):
            generate()
        proposal["evidence"][0] = {"citation": "S1.2", "quote": "Invented numerical result"}
        with self.assertRaisesRegex(ValueError, "quote absent"):
            generate()
        proposal["evidence"][0]["quote"] = QUOTE
        del proposal["experiment"]["split"]
        with self.assertRaisesRegex(ValueError, "incomplete"):
            generate()

    def test_empty_literature_skips_model(self):
        with patch("experience.kapso._post") as post:
            result = propose_hypothesis({"literature": [], "local_experiment_notes": "x"}, "local")
        self.assertEqual(result["status"], "insufficient_evidence")
        post.assert_not_called()

    def test_invalid_inputs_stop_before_transport(self):
        with patch("experience.kapso._post") as post:
            for query, limit in [("", 4), ("q", 0), ("q", 11), ("q", True)]:
                with self.subTest(query=query, limit=limit), self.assertRaises(ValueError):
                    research_context(query, limit=limit)
        post.assert_not_called()
