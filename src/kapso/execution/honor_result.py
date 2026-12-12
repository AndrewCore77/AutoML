"""Strict manifest for one remote experiment result, not a local candidate ref."""

from __future__ import annotations

import json
import math
import re
from typing import Any

MAX_RESULT_BYTES = 4096
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", re.ASCII)
_SHA = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", re.ASCII)
_FAILURES = {"coder_failed", "test_failed", "training_failed", "timeout", "oom", "evaluation_failed"}
_COMMON = {"version", "job_id", "parent_id", "status", "seconds"}
_SCORE = {"remote_commit", "evaluation_id", "metric", "direction", "score", "baseline", "fold_scores"}


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, entry in pairs:
        if key in value:
            raise ValueError(f"duplicate result key: {key}")
        value[key] = entry
    return value


def _identifier(value: object, field: str) -> None:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError(f"invalid {field}")


def _number(value: object, field: str) -> None:
    if type(value) not in {int, float}:
        raise ValueError(f"invalid {field}")
    try:
        if math.isfinite(value):
            return
    except OverflowError:
        pass
    raise ValueError(f"invalid {field}")


def read_honor_result(
    payload: bytes, *, job_id: str, parent_id: str | None,
    evaluation_id: str, metric: str, direction: str,
) -> dict[str, Any]:
    """Accept only a bounded manifest correlated to the submitted job and evaluator.

    The returned remote commit is provenance on Honor, not a Git object to
    materialize on the Mac. Nothing here changes the search tree or runs code.
    """
    if len(payload) > MAX_RESULT_BYTES:
        raise ValueError("result exceeds size limit")
    result = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique_pairs)
    if not isinstance(result, dict):
        raise ValueError("result must be a JSON object")
    if type(result.get("version")) is not int or result["version"] != 1:
        raise ValueError("unsupported result version")
    if result.get("status") not in ("ok", "failed"):
        raise ValueError("invalid result status")
    ok = result["status"] == "ok"
    fields = _COMMON | (_SCORE if ok else {"failure"})
    if set(result) != fields:
        raise ValueError("unexpected or missing result fields")
    _identifier(result["job_id"], "job_id")
    if result["parent_id"] is not None:
        _identifier(result["parent_id"], "parent_id")
    if (result["job_id"], result["parent_id"]) != (job_id, parent_id):
        raise ValueError("result belongs to another job or parent")
    _number(result["seconds"], "seconds")
    if result["seconds"] < 0:
        raise ValueError("invalid seconds")
    if not ok:
        if not isinstance(result["failure"], str) or result["failure"] not in _FAILURES:
            raise ValueError("invalid failure code")
        return result
    sha = result["remote_commit"]
    if not isinstance(sha, str) or not _SHA.fullmatch(sha):
        raise ValueError("invalid remote commit")
    _identifier(result["evaluation_id"], "evaluation_id")
    _identifier(result["metric"], "metric")
    if result["direction"] not in ("maximize", "minimize"):
        raise ValueError("invalid metric direction")
    if (result["evaluation_id"], result["metric"], result["direction"]) != (
        evaluation_id, metric, direction
    ):
        raise ValueError("result uses a different evaluation protocol")
    _number(result["score"], "score")
    _number(result["baseline"], "baseline")
    if not isinstance(result["fold_scores"], list) or not 1 <= len(result["fold_scores"]) <= 64:
        raise ValueError("invalid fold_scores")
    for score in result["fold_scores"]:
        _number(score, "fold score")
    return result
