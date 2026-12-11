"""Optional measurements for explicit training/retrieval calls in a custom harness."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import time
from uuid import uuid4


@contextmanager
def measure(campaign, phase):
    """Record wall time for one block. The caller's result and exceptions propagate."""
    started = time.time()
    clock = time.monotonic()
    path = Path(campaign) / ".kapso" / "monitor-spans" / (uuid4().hex + ".json")

    def record(duration):
        try:
            path.parent.mkdir(exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(dict(phase=phase, start=started, seconds=duration,
                                           pid=os.getpid())), encoding="utf-8")
            tmp.replace(path)
        except OSError:
            pass

    record(None)
    try:
        yield
    finally:
        record(time.monotonic() - clock)
