"""Measurements on the machine serving the dashboard."""
import platform
import plistlib
import shutil
import subprocess

try:
    import psutil
except ImportError:
    psutil = None


def gpu_load():
    try:
        if shutil.which("nvidia-smi"):
            values = subprocess.check_output(["nvidia-smi", "--query-gpu=utilization.gpu",
                                              "--format=csv,noheader,nounits"], timeout=2, text=True)
            return [float(v) for v in values.splitlines()]
        if platform.system() == "Darwin":
            raw = subprocess.check_output(["ioreg", "-a", "-r", "-d", "1", "-c", "IOAccelerator"], timeout=2)
            return [entry["PerformanceStatistics"]["Device Utilization %"]
                    for entry in plistlib.loads(raw)
                    if "Device Utilization %" in entry.get("PerformanceStatistics", {})]
    except (OSError, ValueError, subprocess.SubprocessError, plistlib.InvalidFileException):
        pass
    return []


def sample():
    return dict(host=platform.node(), cpu=psutil.cpu_percent(interval=0.1) if psutil else None,
                ram=psutil.virtual_memory().percent if psutil else None, gpu=gpu_load())
