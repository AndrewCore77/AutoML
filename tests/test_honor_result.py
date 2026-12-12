import json
import unittest

from kapso.execution.honor_result import read_honor_result


class HonorResultTests(unittest.TestCase):
    def setUp(self):
        self.scope = dict(job_id="exp-2", parent_id="exp-1",
                          evaluation_id="cv-v1", metric="roc_auc", direction="maximize")
        self.result = dict(version=1, job_id="exp-2", parent_id="exp-1",
                           status="ok", seconds=42, remote_commit="a" * 40,
                           evaluation_id="cv-v1", metric="roc_auc", direction="maximize",
                           score=.81, baseline=.80, fold_scores=[.80, .82])

    def parse(self, payload):
        return read_honor_result(json.dumps(payload).encode(), **self.scope)

    def test_metrics_and_remote_provenance(self):
        self.assertEqual(self.parse(self.result), self.result)

    def test_failure_does_not_invent_a_score(self):
        failure = {k: self.result[k] for k in ("version", "job_id", "parent_id", "seconds")}
        failure.update(status="failed", failure="oom")
        self.assertNotIn("score", self.parse(failure))

    def test_wrong_job_parent_or_evaluator_rejected(self):
        for field in ("job_id", "parent_id", "evaluation_id", "metric"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.parse(self.result | {field: "other"})
        with self.assertRaises(ValueError):
            self.parse(self.result | {"direction": "minimize"})

    def test_no_code_logs_weights_or_extra_payload(self):
        for field in ("code", "diff", "logs", "weights", "data"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.parse(self.result | {field: "not allowed"})
        with self.assertRaises(ValueError):
            read_honor_result(b" " * 4097, **self.scope)

    def test_duplicate_keys_and_invalid_values(self):
        with self.assertRaises(ValueError):
            read_honor_result(b'{"version":1,"version":2}', **self.scope)
        for field, value in (("score", float("nan")), ("baseline", True),
                             ("seconds", -1), ("fold_scores", [{}])):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.parse(self.result | {field: value})
