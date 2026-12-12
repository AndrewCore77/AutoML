import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from honor_bridge import worker
from kapso_monitor.honor import Honor
from kapso_monitor.probe import artifacts


class HonorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.monitor = Honor(self.root)
        self.monitor.state.mkdir()
        self.key = "a"*32
        self.job = {"job_id":self.key, "parent_id":None, "instruction":"Test trees."}
        (self.root/"request.json").write_text(json.dumps(self.job))
        self.folder = self.root/self.key
        self.folder.mkdir()

    def test_exact_prompt_code_and_times(self):
        audit = self.monitor.state/"monitor-jobs"
        audit.mkdir()
        (audit/(self.key+".jsonl")).write_text(json.dumps(dict(at=1, event="waiting", request=self.job))+
            '\n{"at":4,"event":"reply"}\n{')
        worker.record(self.folder,"coding",system=worker.SYSTEM,prompt="original")
        worker.record(self.folder,"answered")
        (self.folder/"predict.py").write_text("print('μ')")
        (self.folder/"failure.log").write_text("private")
        (self.folder/"answer.txt").symlink_to(self.folder/"failure.log")
        files = artifacts(self.root,self.key)
        self.assertEqual(set(files),{"monitor.jsonl","predict.py"})
        self.monitor.jobs[self.key]=files
        snap = self.monitor.snapshot()
        self.assertEqual(snap["durations"]["ideation"],3)
        self.assertEqual(len(snap["journal"]),4)
        detail = self.monitor.detail(self.key)
        self.assertEqual(detail["prompt"],"original")
        self.assertEqual(detail["request"],self.job)
        self.assertFalse(detail["legacy"])
        self.assertEqual(detail["code"],"print('μ')")
        self.assertIsNone(self.monitor.detail("../"))
        self.assertIsNone(self.monitor.detail("b"*32))

    def test_disconnect_and_recovery(self):
        packet = dict(hardware={"cpu":11}, jobs={self.key:{"result.json":{"text":"{}","at":1}}})
        with patch("kapso_monitor.honor.collect",side_effect=[packet,OSError(),packet]) as collect:
            with patch.object(self.monitor.stop,"wait",return_value=True):
                self.monitor.poll()
                self.monitor.poll()
                self.assertFalse(self.monitor.live["online"])
                self.assertEqual(self.monitor.live["hardware"]["cpu"],11)
                self.monitor.poll()
                self.assertTrue(self.monitor.live["online"])
                collect.assert_called_with([])
                self.assertEqual(len(self.monitor.live["samples"]),2)

    def test_worker_audit_does_not_change_manifest_or_prompt(self):
        fixture = self.root/"fixture"
        fixture.mkdir()
        (fixture/"predict.py").write_text("LogisticRegression(max_iter=1000)")
        (fixture/"baseline.json").write_text("0.8")
        with patch.object(worker,"ROOT",self.root), patch.object(worker,"prepare",return_value=fixture), \
                patch.object(worker,"evaluate",return_value=.85), \
                patch.object(worker,"run",side_effect=["RandomForestClassifier(max_depth=7)","","","","c"*40]) as run:
            result = worker.execute(self.job)
            self.assertEqual(result["score"],.85)
            self.assertNotIn("prompt",result)
            self.assertEqual(run.call_args_list[0].kwargs["input"],
                             worker.coder_prompt("LogisticRegression(max_iter=1000)","Test trees."))
            self.assertEqual(worker.execute(self.job),result)
            self.assertEqual(run.call_count,5)
            self.assertEqual(len((self.folder/"monitor.jsonl").read_text().splitlines()),7)
        worker.record(self.root/"missing","test")

    def test_bridge_archives_request_after_completion(self):
        from honor_bridge import __main__ as bridge
        from honor_bridge.dot import exchange
        path = self.root/"campaign"
        bridge.cycle(path,1,False,once=True)
        request = exchange(path)["request"]
        key = request["job_id"]
        exchange(path,key,"Test trees.")
        with patch.object(bridge,"submit",return_value=dict(job_id=key, parent_id=None,
                          status="ok",score=.84,baseline=.8,seconds=12)):
            bridge.cycle(path,1,False,once=True)
        self.assertFalse((path/"request.json").exists())
        self.assertEqual(Honor(path).detail(key)["request"],request)
        self.assertEqual(Honor(path).snapshot()["journal"][0]["event"],"saved")
