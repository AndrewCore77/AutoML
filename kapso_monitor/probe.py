"""One read-only Linux sample. Sent to Honor over SSH, no service or pip required."""
import json
from pathlib import Path
import platform
import re
import time
from urllib.request import urlopen


def cpu():
    ticks = list(map(int, Path("/proc/stat").read_text().splitlines()[0].split()[1:9]))
    return sum(ticks), sum(ticks[3:5])


def sensor(path, scale=1):
    try:
        return float(path.read_text()) / scale
    except (ValueError, OSError):
        return None


def sample():
    start, idle = cpu()
    mem = {line.split(":")[0]: int(line.split()[1])
           for line in Path("/proc/meminfo").read_text().splitlines()}
    gpu = [v for path in sorted(Path("/sys/class/drm").glob("card*/device/gpu_busy_percent"))
           if (v := sensor(path)) is not None]
    temp = None
    for name in Path("/sys/class/hwmon").glob("*/name"):
        try:
            if name.read_text().strip() == "k10temp":
                temp = sensor(name.parent / "temp1_input", 1000)
        except OSError:
            pass
    time.sleep(.25)
    end, rest = cpu()
    result = dict(host=platform.node(), at=time.time(), gpu=gpu, temperature=temp,
                  cpu=round(100*(1-(rest-idle)/(end-start)), 1) if end > start else None,
                  ram=round(100*(1-mem["MemAvailable"]/mem["MemTotal"]), 1),
                  available=round(mem["MemAvailable"]/1048576, 2),
                  total=round(mem["MemTotal"]/1048576, 2))
    try:
        with urlopen("http://127.0.0.1:11434/api/ps", timeout=1) as response:
            result["models"] = [dict(name=m["name"], context=m.get("context_length"))
                                for m in json.load(response)["models"]]
    except (OSError, ValueError, KeyError):
        pass
    return result


def artifacts(root, key):
    if not re.fullmatch("[0-9a-f]{32}", key) or (root/key).is_symlink():
        return {}
    files = {}
    for name in ("job.json", "answer.txt", "predict.py", "result.json", "monitor.jsonl"):
        path = root/key/name
        try:
            if not path.is_symlink() and path.is_file() and path.stat().st_size <= 131072:
                files[name] = dict(text=path.read_text(encoding="utf-8"), at=path.stat().st_mtime)
        except (OSError, UnicodeError):
            pass
    return files


if __name__ == "__main__":
    import sys
    root = Path.home() / "kapso-remote"
    print(json.dumps(dict(hardware=sample(), jobs={k: artifacts(root, k) for k in sys.argv[1:]})))
