"""Read-only Honor campaign projection. No SSH on the HTTP request path."""
import json
from pathlib import Path
import re
import subprocess
import threading
import time

ID = re.compile("[0-9a-f]{32}")
PROBE = Path(__file__).with_name("probe.py")


def parse(raw, default=None):
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


def read(path):
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def events(raw):
    for line in raw.splitlines():
        item = parse(line)
        if isinstance(item, dict) and isinstance(item.get("at"), (float, int)) and item.get("event"):
            yield item


def collect(keys):
    if not all(ID.fullmatch(k) for k in keys):
        raise ValueError("Invalid job")
    cmd = ["ssh", "-T", "-oBatchMode=yes", "-oConnectTimeout=4", "-oStrictHostKeyChecking=yes"]
    socket = Path.home()/".ssh/honor-dot.sock"
    if socket.is_socket():
        cmd.extend(["-S", str(socket)])
    cmd.extend(["honor-kapso", "python3", "-", *keys])
    return json.loads(subprocess.check_output(cmd, input=PROBE.read_bytes(), timeout=12,
                                              stderr=subprocess.DEVNULL))


class Honor:
    def __init__(self, path):
        self.path = Path(path)
        self.state = self.path / ".kapso"
        self.jobs = {}
        self.live = {"online": None, "samples": []}
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.poll, daemon=True)

    def inputs(self):
        history = parse(read(self.state/"run_state.json"), {}).get("results", [])
        task = parse(read(self.path/"request.json"), {})
        return history, task

    def refresh(self):
        history, task = self.inputs()
        keys = [j.get("job_id") for j in [task, *reversed(history)]]
        pending = [k for k in dict.fromkeys(keys) if isinstance(k, str) and ID.fullmatch(k)
                   and "result.json" not in self.jobs.get(k, {})]
        packet = collect(pending[:12])
        hw = packet["hardware"]
        self.jobs = {**self.jobs, **{k: v for k, v in packet["jobs"].items() if v}}
        samples = self.live["samples"][-59:] + [hw]
        self.live = dict(online=True, hardware=hw, samples=samples)

    def poll(self):
        while not self.stop.is_set():
            try:
                self.refresh()
            except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
                self.live = dict(self.live, online=False)
            if self.stop.wait(10 if self.live["online"] else 25):
                break

    def snapshot(self):
        history, task = self.inputs()
        rows = [dict(key=r["job_id"], index=i, status=r["status"], score=r.get("score"))
                for i, r in enumerate(history)]
        key = task.get("job_id")
        if key and ID.fullmatch(key) and key not in {r["key"] for r in rows}:
            rows.append(dict(key=key, index=len(rows), status="pending"))
        journal, durations = [], {}
        for row in rows:
            key = row["key"]
            if not ID.fullmatch(key):
                continue
            files = self.jobs.get(key, {})
            local = list(events(read(self.state/"monitor-jobs"/(key+".jsonl"))))
            remote = list(events(files.get("monitor.jsonl", {}).get("text", "")))
            for group, source in ((local, "Mac"), (remote, "Honor")):
                for item in group:
                    journal.append(dict(key=key, index=row["index"], source=source,
                                        **{k:item[k] for k in ("at","event","score","attempt","status","failure")
                                           if k in item}))
                for a, b in zip(group, group[1:]):
                    phase = {("waiting","reply"):"ideation", ("coding","answered"):"implementation",
                             ("train_eval","scored"):"train_eval"}.get((a["event"], b["event"]))
                    if phase:
                        durations[phase] = durations.get(phase, 0) + max(0, b["at"]-a["at"])
            if not remote:
                for name in files:
                    journal.append(dict(key=key, index=row["index"], source="Honor",
                                        event=name, at=files[name]["at"]))
            row["revision"] = [len(local), len(remote), len(files),
                               (self.path/(key+".json")).is_file()]
        return dict(self.live, rows=rows, journal=sorted(journal, key=lambda x:x["at"], reverse=True),
                    durations=durations)

    def detail(self, key):
        if not ID.fullmatch(key):
            return None
        history, task = self.inputs()
        index = next((i for i, r in enumerate(history) if r["job_id"] == key), len(history))
        if index == len(history) and task.get("job_id") != key:
            return None
        result = history[index] if index < len(history) else {}
        local = list(events(read(self.state/"monitor-jobs"/(key+".jsonl"))))
        saved = next((e for e in local if "request" in e), {})
        request = saved.get("request") or (task if task.get("job_id") == key else None)
        files = self.jobs.get(key, {})
        def content(name):
            return files.get(name, {}).get("text")
        remote = list(events(content("monitor.jsonl") or ""))
        coding = next((e for e in reversed(remote) if e["event"] == "coding"), {})
        reply = parse(read(self.path/(key+".json")))
        parent = next((r for r in history if r["job_id"] == result.get("parent_id")), None)
        # Legacy checkpoints contain only the fields below. Never invent missing evidence.
        context = request or dict(job_id=key, iteration=index+1, parent=parent, history=history[:index][-10:])
        legacy = False
        if not remote and content("answer.txt") and result.get("instruction"):
            from honor_bridge.worker import SYSTEM, coder_prompt
            previous = (self.jobs.get(parent["job_id"], {}).get("answer.txt", {}).get("text")
                        if parent else "LogisticRegression(max_iter=1000)")
            if previous:
                coding = dict(system=SYSTEM, prompt=coder_prompt(previous, result["instruction"]))
                legacy = True
        return dict(legacy=legacy, request=context,
                    guide=read(PROBE.parent.parent/"honor_bridge"/"DOT.md") or None, reconstructed=not request, bounds=saved.get("bounds"),
                    reply=reply, sent=parse(content("job.json")), system=coding.get("system"),
                    prompt=coding.get("prompt"), answer=content("answer.txt"),
                    expression=next((e["expression"] for e in reversed(remote) if "expression" in e), None),
                    code=content("predict.py"), result=result or parse(content("result.json")))
