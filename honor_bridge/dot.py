"""Read the pending request or publish one reply for the local Dot."""
import argparse
import json
import os
from pathlib import Path
import tempfile

from .worker import OPTIONS


def exchange(root, job_id=None, instruction=None):
    request = root / "request.json"
    if not request.exists():
        return {"status": "idle"}
    task = json.loads(request.read_text(encoding="utf-8"))
    key = task["job_id"]
    if not isinstance(key, str) or len(key) != 32 or any(c not in "0123456789abcdef" for c in key):
        raise ValueError("Invalid job ID")
    answer = root / (key + ".json")
    if job_id is None:
        if answer.exists():
            return {"status": "submitted", "job_id": key}
        return {"status": "waiting", "bounds": OPTIONS, "request": task}
    if job_id != key or not instruction or not 1 <= len(instruction.strip()) <= 600:
        raise ValueError("Expected the current job ID and 1–600 characters")
    with tempfile.NamedTemporaryFile(dir=root, mode="w", encoding="utf-8", delete=False) as tmp:
        json.dump({"job_id": key, "instruction": instruction.strip()}, tmp)
    try:
        os.link(tmp.name, answer)
    except FileExistsError:
        return {"status": "already submitted", "job_id": key}
    finally:
        Path(tmp.name).unlink()
    return {"status": "submitted", "job_id": key}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("--job")
    parser.add_argument("--instruction")
    args = parser.parse_args()
    if bool(args.job) != bool(args.instruction):
        parser.error("Use --job and --instruction together")
    print(json.dumps(exchange(args.directory, args.job, args.instruction), ensure_ascii=False))
