"""Read saved output for a single job on the machine that ran it."""

import json
import math
import os
import re
import stat
import time
import tomllib
from contextlib import ExitStack
from pathlib import Path

from pasar import remote

LOG_BYTES = 64 * 1024
METRIC_BYTES = 4 * 1024 * 1024


def _tail(root: Path, parts: tuple[str, ...], name: str, limit: int) -> tuple[bytes, bool]:
    # Only descend through fixed components below the operator-configured root.
    # Open relative to each directory descriptor so a renamed link cannot redirect a read.
    try:
        with ExitStack() as stack:
            directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            stack.callback(os.close, directory)
            for part in parts:
                directory = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                stack.callback(os.close, directory)
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return b"", False
            start = max(0, info.st_size - limit)
            return os.pread(fd, limit, start), start > 0
    except OSError:
        return b"", False


def _project(project: str | None, run: str | None) -> tuple[Path, tuple[str, ...]] | None:
    registry = os.environ.get("PASAR_PROJECTS_FILE")
    if not registry or not project or not run or not re.fullmatch(r"[RP]-[0-9]+", run):
        return None
    try:
        with open(registry, "rb") as stream:
            path = tomllib.load(stream)["projects"][project]["path"]
        if isinstance(path, str) and Path(path).is_absolute() and "\x00" not in path:
            return Path(path), ("runs", run) if run.startswith("R-") else ("pilots", "out", run)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _number(value) -> bool:
    return type(value) in (float, int) and abs(value) < 1e308 and math.isfinite(value)


def _metrics(data: bytes) -> dict:
    series = {}
    for line in data.splitlines():
        try:
            row = json.loads(line)
            name, step, value = row["name"], row["step"], row["value"]
        except (ValueError, KeyError, TypeError, RecursionError):
            continue  # includes an incomplete line at either end of a live file
        if (not isinstance(name, str) or not name or len(name) > 120 or not name.isprintable()
                or type(step) is not int or abs(step) >= 2**53 or not _number(value)):
            continue
        if name in series or len(series) < 64:
            series.setdefault(name, []).append((step, value))
    # Keep both endpoints, including the last reported value, on long curves.
    return {name: pts if len(pts) <= 500 else [pts[i * (len(pts) - 1) // 499] for i in range(500)]
            for name, pts in series.items()}


def queue_detail(job: dict, record: dict | None = None) -> dict:
    result = {"metrics": {}, "logs": "", "truncated": False, "started_at": None,
              "ended_at": None, "exit_code": None}
    if record is not None:
        ref = record.get("ref")
        if isinstance(ref, str) and re.fullmatch("[0-9a-f]{12}", ref):
            data, result["truncated"] = _tail(remote.default_directory(), (ref,), remote.LOG_NAME, LOG_BYTES)
            result["logs"] = data.decode(errors="replace")
        return result
    location = _project(job.get("project"), job.get("run"))
    if not location:
        return result
    logs = []
    for name in ("stdout.log", "stderr.log"):
        data, cut = _tail(*location, name, LOG_BYTES // 2)
        if data:
            logs.append(f"── {name} ──\n" + data.decode(errors="replace"))
            result["truncated"] |= cut
    result["logs"] = "\n".join(logs)
    data, result["metrics_truncated"] = _tail(*location, "metrics.jsonl", METRIC_BYTES)
    result["metrics"] = _metrics(data)
    if job.get("modal"):
        try:
            receipt = json.loads(_tail(*location, "modal.json", 16384)[0])
            start, end = receipt["remote_started_at"], receipt["remote_ended_at"]
            if _number(start) and _number(end) and 0 < start <= end <= time.time():
                result.update(started_at=start, ended_at=end)
        except (ValueError, KeyError, TypeError, RecursionError):
            pass
    return result
