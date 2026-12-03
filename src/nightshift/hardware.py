"""What this computer is, and what it used during a night: for benchmarks, never sent anywhere.

Anything that can't be measured is left as None and shown as "unavailable", never guessed.
"""
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from time import monotonic

NVIDIA_SMI = ("nvidia-smi", "/usr/lib/wsl/lib/nvidia-smi")


def run(argv: list[str], timeout: float = 5) -> str:
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def nvidia_smi() -> str | None:
    for name in NVIDIA_SMI:
        if path := shutil.which(name) or (Path(name).is_file() and name):
            return str(path)
    return None


def windows_memory() -> tuple[int, int] | None:
    """(total bytes, percent in use) from GlobalMemoryStatusEx."""
    try:
        import ctypes

        class Status(ctypes.Structure):
            _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong),
                        ("total", ctypes.c_ulonglong), ("available", ctypes.c_ulonglong),
                        ("total_page", ctypes.c_ulonglong), ("available_page", ctypes.c_ulonglong),
                        ("total_virtual", ctypes.c_ulonglong), ("available_virtual", ctypes.c_ulonglong),
                        ("extended", ctypes.c_ulonglong)]

        status = Status()
        status.length = ctypes.sizeof(Status)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
        return status.total, status.load
    except (OSError, AttributeError):
        return None


def total_memory() -> int | None:
    if sys.platform == "darwin":
        value = run(["sysctl", "-n", "hw.memsize"])
        return int(value) if value.isdigit() else None
    if sys.platform == "win32":
        memory = windows_memory()
        return memory[0] if memory else None
    try:
        match = re.search(r"^MemTotal:\s+(\d+) kB", Path("/proc/meminfo").read_text(), re.M)
        return int(match.group(1)) * 1024 if match else None
    except OSError:
        return None


def used_memory() -> int | None:
    """Bytes in use right now, by the whole system."""
    if sys.platform == "darwin":
        output = run(["vm_stat"])
        size = re.search(r"page size of (\d+) bytes", output)
        pages = {key: int(value) for key, value in re.findall(r"^Pages (\w[\w ]*?):\s+(\d+)\.", output, re.M)}
        if not size or not pages:
            return None
        used = sum(pages.get(key, 0) for key in ("active", "wired down", "occupied by compressor"))
        return used * int(size.group(1))
    if sys.platform == "win32":
        memory = windows_memory()
        return memory[0] * memory[1] // 100 if memory else None
    try:
        info = dict(re.findall(r"^(\w+):\s+(\d+) kB", Path("/proc/meminfo").read_text(), re.M))
        return (int(info["MemTotal"]) - int(info["MemAvailable"])) * 1024
    except (OSError, KeyError, ValueError):
        return None


def cpu_name() -> str:
    if sys.platform == "darwin":
        return run(["sysctl", "-n", "machdep.cpu.brand_string"]) or platform.processor()
    if sys.platform.startswith("linux"):
        try:
            match = re.search(r"^model name\s*:\s*(.+)$", Path("/proc/cpuinfo").read_text(), re.M)
            if match:
                return " ".join(match.group(1).split())
        except OSError:
            pass
    return platform.processor() or platform.machine()


def gpus() -> list[dict]:
    if smi := nvidia_smi():
        output = run([smi, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"])
        found = []
        for line in output.splitlines():
            name, _, memory = line.partition(",")
            found.append({"name": name.strip(), "memory_gb": round(int(memory) / 1024, 1)
                          if memory.strip().isdigit() else None})
        if found:
            return found
    if sys.platform == "darwin" and platform.machine() == "arm64":
        return [{"name": f"{cpu_name()} GPU (unified memory)", "memory_gb": None}]
    return []


def os_name() -> str:
    if sys.platform == "darwin":
        return f"macOS {platform.mac_ver()[0]}".strip()
    if sys.platform == "win32":
        return f"Windows {platform.release()} ({platform.version()})"
    name = "Linux"
    try:
        match = re.search(r'^PRETTY_NAME="?([^"\n]+)', Path("/etc/os-release").read_text(), re.M)
        name = match.group(1) if match else name
    except OSError:
        pass
    return name + (" on WSL" if os.environ.get("WSL_DISTRO_NAME") else "")


def machine_model() -> str:
    if sys.platform == "darwin":
        return run(["sysctl", "-n", "hw.model"])
    return ""


def collect() -> dict:
    memory = total_memory()
    return {
        "os": os_name(), "architecture": platform.machine(), "model": machine_model() or None,
        "cpu": cpu_name() or None, "cores": os.cpu_count(),
        "memory_gb": round(memory / 1024 ** 3, 1) if memory else None,
        "gpus": gpus(),
    }


def summary(hardware: dict) -> str:
    """A short, anonymous description such as "Apple M2 · 16 GB" for reports and share cards."""
    parts = []
    gpu = next((gpu["name"] for gpu in hardware.get("gpus") or [] if "unified" not in gpu["name"]), None)
    parts.append(hardware.get("model") or hardware.get("cpu") or "Unknown computer")
    if gpu:
        parts.append(gpu)
    if hardware.get("memory_gb"):
        parts.append(f"{hardware['memory_gb']:g} GB")
    return " · ".join(parts)


class Sampler:
    """Samples memory in use and NVIDIA GPU power in the background while a night runs."""

    def __init__(self, interval: float = 15):
        self.interval = interval
        self.peak_memory = None
        self.gpu_energy_wh = None
        self.peak_gpu_memory = None
        self.samples = 0
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.smi = nvidia_smi()

    def __enter__(self):
        self.sample(0)
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stop_event.set()
        self.thread.join(timeout=10)

    def loop(self):
        last = monotonic()
        while not self.stop_event.wait(self.interval):
            now = monotonic()
            self.sample(now - last)
            last = now

    def sample(self, seconds: float):
        self.samples += 1
        if (used := used_memory()) is not None:
            self.peak_memory = max(self.peak_memory or 0, used)
        if self.smi:
            output = run([self.smi, "--query-gpu=power.draw,memory.used", "--format=csv,noheader,nounits"])
            watts = vram = 0.0
            seen = False
            for line in output.splitlines():
                try:
                    power, memory = (float(value) for value in line.split(","))
                except ValueError:
                    continue
                seen = True
                watts += power
                vram += memory
            if seen:
                self.gpu_energy_wh = (self.gpu_energy_wh or 0) + watts * seconds / 3600
                self.peak_gpu_memory = max(self.peak_gpu_memory or 0, vram / 1024)

    def results(self) -> dict:
        return {
            "peak_memory_gb": round(self.peak_memory / 1024 ** 3, 1) if self.peak_memory else None,
            "peak_gpu_memory_gb": round(self.peak_gpu_memory, 1) if self.peak_gpu_memory else None,
            "gpu_energy_wh": round(self.gpu_energy_wh, 1) if self.gpu_energy_wh is not None else None,
        }
