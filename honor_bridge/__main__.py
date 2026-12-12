"""Mac-side campaign using Kapso's native search nodes and candidate ranking."""
import argparse
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import subprocess
import time
from uuid import uuid4

from kapso.execution.honor_result import read_honor_result
from kapso.execution.search_strategies.base import SearchNode
from kapso.execution.search_strategies.generic.strategy import DEFAULT_COST_CONFIG, rank_candidates


def write(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    tmp.replace(path)


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def submit(job):
    command = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
               "-o", "ServerAliveInterval=20", "-o", "ServerAliveCountMax=3"]
    socket = Path.home()/".ssh/honor-dot.sock"
    if socket.is_socket():
        command += ["-S", str(socket)]
    command += ["honor-kapso", "cd ~/kapso-remote && .venv/bin/python worker.py"]
    result = subprocess.run(command, input=json.dumps(job).encode(), stdout=subprocess.PIPE,
                            check=True, timeout=900)
    manifest = read_honor_result(result.stdout, job_id=job["job_id"], parent_id=job["parent_id"],
                                 evaluation_id="churn-v1", metric="roc_auc", direction="maximize")
    if manifest["status"] == "ok" and not (0 <= manifest["score"] <= 1 and
            0 <= manifest["baseline"] <= 1 and manifest["fold_scores"] == [manifest["score"]]):
        raise ValueError("Invalid holdout AUC")
    return manifest


def now():
    return datetime.now(timezone.utc).isoformat()


def audit(state, key, event, **fields):
    try:
        folder = state / "monitor-jobs"
        folder.mkdir(exist_ok=True, mode=0o700)
        with (folder / (key + ".jsonl")).open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(dict(at=time.time(), event=event, **fields)) + "\n")
    except (OSError, TypeError, ValueError):
        pass


def cycle(root, limit, knowledge, once=False):
    state = root/".kapso"
    checkpoint = state/"run_state.json"
    if state.exists() and not (state/"honor.json").exists():
        raise ValueError("Choose a new directory specifically for Honor")
    state.mkdir(parents=True, exist_ok=True)
    with (state/"lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        config = state/"honor.json"
        if not config.exists():
            write(config, dict(started_at=now(), profile="churn-v1"))
        started = load(config)["started_at"]
        def status(phase, **fields):
            stamp = now()
            write(state/"status.json", dict(phase=phase, state="done" if phase=="done" else "running",
                  started_at=started, phase_started_at=stamp, heartbeat_at=stamp, heartbeat_seconds=300,
                  iteration=len(history)+1, **fields))
        history = load(checkpoint)["results"] if checkpoint.exists() else []
        nodes = [SearchNode.from_dict(n) for n in load(checkpoint)["strategy_state"]["node_history"]] if checkpoint.exists() else []
        while len(history) < limit:
            ranked = rank_candidates(nodes, {"maximize_scoring":True, "cost":DEFAULT_COST_CONFIG})
            parent = ranked[0].node_id if ranked and ranked[0].score >= history[ranked[0].node_id]["baseline"] else None
            parent_id = history[parent]["job_id"] if parent is not None else None
            request = root/"request.json"
            if not request.exists() or load(request)["iteration"] <= len(history):
                task = dict(iteration=len(history)+1, job_id=uuid4().hex, parent_id=parent_id,
                            goal="Maximize churn holdout ROC AUC. Suggest one sklearn classifier and parameters.",
                            choices=["LogisticRegression","RandomForestClassifier","ExtraTreesClassifier","HistGradientBoostingClassifier"],
                            history=history[-10:], parent=history[parent] if parent is not None else None)
                if knowledge:
                    status("knowledge")
                    from Experience.experience.kapso import research_context
                    task["evidence"] = research_context("tabular binary classification churn tree ensemble regularization",limit=3)
                write(request, task)
            task = load(request)
            if task["parent_id"] != parent_id or task["iteration"] != len(history)+1:
                raise ValueError("Unexpected campaign request")
            key = task["job_id"]
            if not isinstance(key,str) or len(key)!=32 or any(c not in "0123456789abcdef" for c in key):
                raise ValueError("Invalid job ID")
            from honor_bridge.worker import OPTIONS
            audit(state, key, "waiting", request=task, bounds=OPTIONS)
            answer = root/(key+".json")
            status("ideation", recent=["Ожидание стратегии Dot · "+key])
            print("Waiting for Dot:", request, "->", answer, flush=True)
            if once and not answer.exists():
                return
            while not answer.exists():
                time.sleep(3)
                if time.time()-(state/"status.json").stat().st_mtime>60:
                    record=load(state/"status.json")
                    write(state/"status.json",dict(record,heartbeat_at=now()))
            audit(state, key, "reply")
            reply = load(answer)
            instruction = reply.get("instruction")
            if reply.get("job_id")!=key or not isinstance(instruction,str) or not 1<=len(instruction.strip())<=600:
                audit(state, key, "invalid_reply")
                raise ValueError("Invalid Dot response")
            job = dict(job_id=key, parent_id=parent_id, instruction=instruction)
            status("honor",recent=["Honor · Qwen / обучение / оценка"])
            for attempt in range(4):
                try:
                    audit(state, key, "send", attempt=attempt+1, instruction=instruction)
                    result = submit(job)
                    audit(state, key, "returned", status=result["status"])
                    break
                except (subprocess.CalledProcessError,subprocess.TimeoutExpired):
                    audit(state, key, "connection_error", attempt=attempt+1)
                    if attempt==3:
                        raise
                    time.sleep(10*(attempt+1))
                except ValueError:
                    audit(state, key, "invalid_result")
                    raise
            good = result["status"]=="ok"
            node = SearchNode(node_id=len(history), parent_node_id=parent, iteration=len(history)+1,
                              solution=instruction, evaluation_valid=good, score=result.get("score"),
                              had_error=not good, error_message=result.get("failure",""),
                              duration_seconds=result["seconds"], branch_name=key,
                              metrics={"roc_auc":result["score"]} if good else {})
            nodes.append(node)
            history.append(dict(result, instruction=instruction))
            write(checkpoint,dict(results=history,maximize_scoring=True,
                  strategy_state=dict(node_history=[n.to_dict() for n in nodes])))
            audit(state, key, "saved")
            print(json.dumps(result),flush=True)
        status("done",finished_at=now())
        (root/"request.json").unlink(missing_ok=True)


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("directory",type=Path)
    parser.add_argument("--limit",type=int,default=3)
    parser.add_argument("--experience",action="store_true")
    parser.add_argument("--once", action="store_true", help="Return when the next strategy is needed")
    args=parser.parse_args()
    if not 1<=args.limit<=100:
        parser.error("Choose 1 to 100 attempts")
    cycle(args.directory.resolve(), args.limit, args.experience, args.once)
