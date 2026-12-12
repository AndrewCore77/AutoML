"""One serial, replayable job on Honor. Only a validated sklearn constructor is accepted."""
import ast
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent
SOURCE = Path.home() / "AutoML/examples/churn-first-build"
OPTIONS = {
    "LogisticRegression": {"C": (.001, 100), "max_iter": (100, 1500)},
    "RandomForestClassifier": {"n_estimators": (10, 300), "max_depth": (2, 30), "min_samples_leaf": (1, 200)},
    "ExtraTreesClassifier": {"n_estimators": (10, 300), "max_depth": (2, 30), "min_samples_leaf": (1, 200)},
    "HistGradientBoostingClassifier": {"max_iter": (10, 300), "learning_rate": (.005, .5),
                                       "max_leaf_nodes": (2, 100), "l2_regularization": (0, 100)},
}


SYSTEM = "Write only the requested Python expression."


def coder_prompt(previous, instruction):
    return ("Write one sklearn classifier constructor expression. Named numeric arguments only. "
              "No imports, markdown, comments, random_state or n_jobs. Allowed names and bounds: "
              + json.dumps(OPTIONS) + ". Previous expression: " + previous + ". Task: " + instruction)


def constructor(text):
    code = re.sub(r"^\x60\x60\x60(?:python)?\s*|\s*\x60\x60\x60$", "", text.strip())
    tree = ast.parse(code.strip(), mode="eval").body
    if not isinstance(tree, ast.Call) or not isinstance(tree.func, ast.Name) or tree.args:
        raise ValueError("Expected one sklearn constructor")
    name = tree.func.id
    options = OPTIONS[name]
    values = {}
    for arg in tree.keywords:
        if arg.arg in values:
            raise ValueError("Repeated parameter")
        lo, hi = options[arg.arg]
        value = ast.literal_eval(arg.value)
        if type(value) not in (int, float) or not lo <= value <= hi:
            raise ValueError("Parameter out of range")
        if type(lo) is int and arg.arg != "l2_regularization" and type(value) is not int:
            raise ValueError("Expected integer")
        values[arg.arg] = value
    values["random_state"] = 42
    if "Forest" in name or "Trees" in name:
        values["n_jobs"] = 2
    return name + "(" + ", ".join(f"{k}={v}" for k, v in values.items()) + ")"


def run(args, cwd, timeout=180, **kwargs):
    return subprocess.run(args, cwd=cwd, check=True, timeout=timeout, capture_output=True,
                          text=True, **kwargs).stdout.strip()


def evaluate(folder):
    run([sys.executable, "kapso_evaluation/evaluate.py", "--timeout", "150"], folder)
    return json.loads((folder / "kapso_evaluation/result.json").read_text())["score"]


def prepare():
    fixture = ROOT / "churn-v1"
    if not (fixture / "baseline.json").exists():
        fixture.mkdir(exist_ok=True)
        shutil.copytree(SOURCE / "evaluation", fixture / "evaluation", dirs_exist_ok=True)
        run([sys.executable, str(SOURCE / "generate.py"), "--root", str(fixture)], fixture)
        shutil.copy2(SOURCE / "repo/predict.py", fixture / "predict.py")
        if not (fixture / "kapso_datasets").exists():
            (fixture / "kapso_datasets").symlink_to("data")
        if not (fixture / "kapso_evaluation").exists():
            (fixture / "kapso_evaluation").symlink_to("evaluation")
        score = evaluate(fixture)
        save(fixture / "baseline.json", score)
    return fixture


def save(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, allow_nan=False))
    tmp.replace(path)


def record(folder, event, **fields):
    """Optional local audit trail. Keep stdout reserved for the result manifest."""
    try:
        with (folder / "monitor.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(dict(at=time.time(), event=event, **fields)) + "\n")
    except (OSError, ValueError, TypeError):
        pass


def execute(job):
    key, parent = job["job_id"], job["parent_id"]
    for value in [key] + ([parent] if parent is not None else []):
        if not re.fullmatch("[a-f0-9]{32}", value):
            raise ValueError("Unexpected job ID")
    folder = ROOT / key
    folder.mkdir(exist_ok=True)
    spec = folder / "job.json"
    if spec.exists() and json.loads(spec.read_text()) != job:
        raise ValueError("Job identity conflict")
    save(spec, job)
    terminal = folder / "result.json"
    if terminal.exists():
        return json.loads(terminal.read_text())
    record(folder, "received")
    fixture = prepare()
    previous = "LogisticRegression(max_iter=1000)"
    if parent:
        previous = (ROOT / parent / "model.txt").read_text()
    prompt = coder_prompt(previous, job["instruction"])
    start = time.monotonic()
    result = dict(version=1, job_id=key, parent_id=parent, status="failed")
    failure = "coder_failed"
    try:
        model = folder / "model.txt"
        if not model.exists():
            record(folder, "coding", system=SYSTEM, prompt=prompt)
            answer = run([str(Path.home()/".local/bin/claude-qwen"), "--bare", "-p", "--tools", "",
                          "--no-session-persistence", "--system-prompt", SYSTEM,
                          "--output-format", "text"], folder, 480, input=prompt)
            (folder / "answer.txt").write_text(answer)
            record(folder, "answered")
            constructor(answer)
            model.write_text(answer)
        expression = constructor(model.read_text())
        record(folder, "validated", expression=expression)
        source = (fixture / "predict.py").read_text()
        if source.count("LogisticRegression(max_iter=1000)") != 1:
            raise ValueError("Baseline changed")
        imports = "from sklearn.ensemble import ExtraTreesClassifier, RandomForestClassifier, HistGradientBoostingClassifier\n"
        source = source.replace("LogisticRegression(max_iter=1000)", expression)
        if "HistGradient" in expression:
            source = source.replace("OneHotEncoder(", "OneHotEncoder(sparse_output=False, ")
        (folder / "predict.py").write_text(imports + source)
        for link, target in [("kapso_datasets", "data"), ("kapso_evaluation", "evaluation")]:
            if not (folder/link).exists():
                (folder/link).symlink_to(fixture / target)
        failure = "training_failed"
        record(folder, "train_eval")
        score = evaluate(folder)
        record(folder, "scored", score=score)
        failure = "evaluation_failed"
        run(["git", "init", "-q"], folder)
        run(["git", "add", "predict.py"], folder)
        run(["git", "-c", "user.name=Kapso", "-c", "user.email=kapso@localhost",
             "commit", "-qm", key, "--allow-empty"], folder)
        commit = run(["git", "rev-parse", "HEAD"], folder)
        result.update(status="ok", remote_commit=commit, evaluation_id="churn-v1", metric="roc_auc",
                      direction="maximize", score=score, baseline=json.loads((fixture/"baseline.json").read_text()),
                      fold_scores=[score])
    except subprocess.TimeoutExpired:
        result["failure"] = "timeout"
    except (ValueError, KeyError, SyntaxError, OSError, subprocess.CalledProcessError) as exc:
        (folder / "failure.log").write_text(str(exc) + str(getattr(exc, "stderr", ""))[-2000:])
        result["failure"] = failure
    result["seconds"] = round(time.monotonic() - start, 3)
    save(terminal, result)
    record(folder, "finished", status=result["status"], failure=result.get("failure"))
    return result


if __name__ == "__main__":
    os.environ.update(CLAUDE_CODE_MAX_OUTPUT_TOKENS="256", MAX_THINKING_TOKENS="0",
                      OMP_NUM_THREADS="2", OPENBLAS_NUM_THREADS="2", MKL_NUM_THREADS="2")
    with (ROOT / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        print(json.dumps(execute(json.load(sys.stdin))))
