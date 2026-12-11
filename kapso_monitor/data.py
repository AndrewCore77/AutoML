"""Project campaign artifacts to a small browser-facing snapshot."""
import json
import math
import os
import time
from collections import Counter
from pathlib import Path


def number(value):
    return value if type(value) in (float, int) and math.isfinite(value) else None


def project_node(row):
    fields = ("node_id", "parent_node_id", "iteration", "branch_name", "started_at",
              "primary_metric", "evaluation_valid", "duration_seconds")
    node = {key: row.get(key) for key in fields}
    node["score"] = number(row.get("score"))
    node["metrics"] = {k: v for k, v in (row.get("metrics") or {}).items() if number(v) is not None}
    node["idea"] = str(row.get("solution") or "")[:6000]
    node["errors"] = [str(row[k])[:1200] for k in ("error_message", "evaluation_integrity_error",
                      "external_evaluation_error", "unjudged") if row.get(k)]
    node["state"] = ("Ошибка" if row.get("had_error") else "Приостановлена" if row.get("suspended")
                     else "Оценка отклонена" if row.get("evaluation_valid") is False
                     else "Без вердикта" if row.get("unjudged") else "Оценена"
                     if node["score"] is not None else "Без оценки")
    return node


def checkpoint(data):
    nodes, durations, calls = [], Counter(), Counter()
    for row in (data.get("strategy_state") or {}).get("node_history", []):
        nodes.append(project_node(row))
        for phase, values in row.get("phase_telemetry", {}).items():
            duration = number(values.get("duration_seconds"))
            if duration is not None:
                durations[phase] += duration
            for key, value in values.items():
                if key.endswith("_calls") and number(value) is not None:
                    calls[key] += value
    setup = number((data.get("harness_setup") or {}).get("duration_seconds"))
    if setup is not None:
        durations["harness_setup"] += setup
    return dict(nodes=nodes, durations=dict(durations), knowledge=dict(calls),
                maximize=data.get("maximize_scoring"), goal=(data.get("goal") or "")[:700])


def session(data):
    result = []
    for run in data.get("runs", []):
        usage = run.get("usage") or {}
        result.append(dict(model=run.get("model"), phase=data.get("module"), end=run.get("ended"),
                           inp=number(usage.get("input_tokens")), out=number(usage.get("output_tokens")),
                           cost=number(run.get("cost_usd")), exit=run.get("exit"), error=run.get("error")))
    return result


def recent_pulls(path):
    """Tail the serving log without reading its growing card payload history."""
    try:
        with path.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            offset = max(0, size - 65536)
            stream.seek(offset)
            lines = stream.read(65536).splitlines()[int(offset > 0):]
    except OSError:
        return []
    events = []
    for line in lines[-12:]:
        try:
            event = json.loads(line)
            events.append({key: event[key] for key in ("ts", "tool", "session")})
        except (ValueError, KeyError, TypeError):
            continue
    return events


class Campaign:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.root = self.path / ".kapso"
        self.cache = {}

    def read(self, path, convert, default, warnings):
        try:
            st = path.stat()
            stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
            if path not in self.cache or self.cache[path][0] != stamp:
                value = convert(json.loads(path.read_bytes()))
                self.cache[path] = stamp, value
        except FileNotFoundError:
            self.cache.pop(path, None)
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            warnings.append(f"{path.relative_to(self.root)} · {exc}")
        return self.cache.get(path, (None, default))[1]

    def snapshot(self):
        warnings = []
        status = self.read(self.root / "status.json", lambda s: {k: s.get(k) for k in
            ("state", "phase", "phase_started_at", "heartbeat_at", "heartbeat_seconds", "iteration",
             "recent", "error", "started_at", "finished_at", "stopped_reason")}, {}, warnings)
        campaign = self.read(self.root / "run_state.json", checkpoint, checkpoint({}), warnings)
        runs = []
        for path in sorted((self.root / "sessions").rglob("session.json")):
            runs.extend(self.read(path, session, [], warnings))
        # Union intervals from overlapping workers separately for each substage.
        spans, active = {}, set()
        for path in (self.root / "monitor-spans").glob("*.json"):
            item = self.read(path, dict, {}, warnings)
            phase, start = item.get("phase"), number(item.get("start"))
            if phase not in ("knowledge", "training") or start is None:
                continue
            seconds = number(item.get("seconds"))
            if seconds is None:
                if status.get("state") not in ("starting", "running"):
                    continue
                try:
                    pid = item["pid"]
                    if type(pid) is not int or pid <= 0 or os.name == "nt":
                        # psutil is portable and never sends a signal on Windows.
                        import psutil
                        if type(pid) is not int or not psutil.pid_exists(pid):
                            continue
                    else:
                        os.kill(pid, 0)
                except (ImportError, OSError, KeyError, OverflowError):
                    continue
                active.add(phase)
                seconds = max(0, time.time() - start)
            spans.setdefault(phase, []).append((start, start + seconds))
        measured = {}
        for phase, entries in spans.items():
            total, last = 0, 0
            for start, end in sorted(entries):
                total += max(0, end - max(last, start))
                last = max(last, end)
            measured[phase] = total
        return dict(substages=measured, active=sorted(active), name=self.path.name,
                    pulls=recent_pulls(self.root / "serving" / "serving-pull.jsonl"),
                    status=status, warnings=warnings, runs=runs, **campaign)
