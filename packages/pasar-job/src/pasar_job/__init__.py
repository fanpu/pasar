"""Helpers for jobs running under pasar.

Every function is a no-op outside pasar, so scripts can call them unconditionally. The reporting
functions (`checkpoint`, `resumed`, `progress`, `note`) never raise: a bad argument or a failed
write is dropped with one warning on stderr, so reporting can never crash a training run.
"""

from __future__ import annotations

import json
import math
import os
import signal
import sys
from collections.abc import Callable

__all__ = [
    "apply_memory_limit",
    "attempt",
    "checkpoint",
    "job_dir",
    "job_id",
    "memory_limit_bytes",
    "note",
    "on_preempt",
    "persist_dir",
    "progress",
    "resumed",
    "resuming",
]


def job_id() -> int | None:
    value = os.environ.get("PASAR_JOB_ID")
    return int(value) if value else None


def attempt() -> int:
    return int(os.environ.get("PASAR_ATTEMPT", "1"))


def resuming() -> bool:
    """True if an earlier attempt of this job ran (so a checkpoint may exist)."""
    return os.environ.get("PASAR_RESUMING") == "1"


def job_dir() -> str | None:
    return os.environ.get("PASAR_JOB_DIR")


def persist_dir() -> str:
    """A directory that outlives this attempt: write checkpoints here.

    In the cloud it is a volume shared by every attempt of this job, so the attempt after a pause
    or a reclaim finds what this one wrote. Locally it falls back to the job's own directory
    (PASAR_JOB_DIR), which is one per job and likewise outlives every attempt; without pasar at
    all it falls back to the working directory, which outlives the job anyway. A plain working
    directory is skipped whenever PASAR_JOB_DIR is set, so two local jobs run from the same
    checkout never share one checkpoint file.
    """
    path = os.environ.get("PASAR_PERSIST_DIR") or os.environ.get("PASAR_JOB_DIR") or os.getcwd()
    os.makedirs(path, exist_ok=True)
    return path


_warned: set[str] = set()


def _warn(key: str, message: str) -> None:
    """Print `message` to stderr the first time `key` comes up in this process."""
    if key in _warned:
        return
    _warned.add(key)
    try:
        print(f"pasar_job: {message}", file=sys.stderr, flush=True)
    except Exception:
        pass


def _emit(event: str, **fields) -> None:
    try:
        path = os.environ.get("PASAR_EVENTS")
        if not path:
            return
        record = {"event": event, **{k: v for k, v in fields.items() if v is not None}}
        line = json.dumps(record, allow_nan=False) + "\n"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(fd, line.encode())
        finally:
            os.close(fd)
    except Exception as e:
        _warn(f"emit {event}", f"could not report a {event} event ({e!r}); dropped it")


def checkpoint(step: int | None = None) -> None:
    """Report that a checkpoint was just saved."""
    _emit("checkpoint", step=step)


def resumed(step: int | None = None) -> None:
    """Report that the job loaded its checkpoint and is doing useful work again."""
    _emit("resumed", step=step)


_RESERVED = {"event", "step", "total_steps"}


def progress(step: int, total_steps: int, **metrics: float) -> None:
    """Report progress out of `total_steps` (pasar projects the finish time from it), optionally
    with numeric metrics (e.g. loss=1.84) the UI can chart. A metric that is not a finite number
    (a diverged run's NaN loss) is left out, and a `total_steps` that is not a positive integer
    is left out too; the rest is still reported."""
    try:
        if isinstance(total_steps, bool) or not isinstance(total_steps, int) or total_steps <= 0:
            _warn("progress total_steps",
                  f"total_steps must be a positive integer, got {total_steps!r}; left it out")
            total_steps = None
        kept = {}
        for name, value in metrics.items():
            if name in _RESERVED:
                _warn(f"progress reserved {name}", f"reserved metric name {name!r}; left it out")
            elif (isinstance(value, bool) or not isinstance(value, (int, float))
                  or not math.isfinite(value)):
                _warn(f"progress metric {name}",
                      f"metric {name} must be a finite number, got {value!r}; left it out")
            else:
                kept[name] = value
    except Exception as e:
        _warn("progress", f"could not check a progress report ({e!r}); dropped its metrics")
        kept = {}
    _emit("progress", step=step, total_steps=total_steps, **kept)


def note(text: str) -> None:
    _emit("note", text=text)


def on_preempt(fn: Callable[[], None], exit_code: int = 143) -> None:
    """Run `fn` (e.g. save a checkpoint) when pasar stops this job, then exit.

    pasar sends SIGTERM and waits $PASAR_GRACE_SECONDS before SIGKILL. Call from the main thread.
    """

    def handler(signum, frame):
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        try:
            fn()
        finally:
            sys.exit(exit_code)

    signal.signal(signal.SIGTERM, handler)


def memory_limit_bytes() -> int | None:
    value = os.environ.get("PASAR_MEM_LIMIT_BYTES")
    return int(value) if value else None


def apply_memory_limit(device: int = 0) -> float | None:
    """Cap PyTorch's allocator at this job's pasar limit, so it raises OutOfMemoryError itself.

    Returns the fraction that was set, or None for whole-GPU jobs and outside pasar.
    """
    limit = memory_limit_bytes()
    if limit is None:
        return None
    import torch

    total = torch.cuda.get_device_properties(device).total_memory
    fraction = min(1.0, limit / total)
    torch.cuda.set_per_process_memory_fraction(fraction, device)
    return fraction
