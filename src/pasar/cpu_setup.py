"""Recommend and install a portable CPU pool capacity."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import asdict
from pathlib import Path

from pasar.admission import allocation_lock
from pasar.cpu import MAX_SLOTS, Capacity, read_capacity, ticket_token, validate_limit

GIB = 1024**3
MEMORY_PER_JOB = 8 * GIB


def reserved_cpus(cpus: int) -> int:
    return max(1, (cpus + 3) // 4)


def reserved_memory(memory: int) -> int:
    return max(2 * GIB, memory // 4)


def _read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def _mount_path(value: str) -> Path:
    return Path(re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value))


def _cgroups() -> Iterator[tuple[str, Path]]:
    memberships = {}
    for line in _read(Path("/proc/self/cgroup")).splitlines():
        fields = line.split(":", 2)
        if len(fields) != 3:
            continue
        _, controllers, group = fields
        for controller in controllers.split(","):
            memberships[controller or "v2"] = Path(group)
    for line in _read(Path("/proc/self/mountinfo")).splitlines():
        head, _, tail = line.partition(" - ")
        fields, details = head.split(), tail.split()
        if len(fields) < 5 or len(details) < 3 or details[0] not in {"cgroup", "cgroup2"}:
            continue
        root, mount = map(_mount_path, fields[3:5])
        controllers = ["v2"] if details[0] == "cgroup2" else details[2].split(",")
        for controller in controllers:
            if controller not in memberships or controller not in {"v2", "cpu", "memory"}:
                continue
            group = memberships[controller]
            try:
                relative = group.relative_to(root)
            except ValueError:
                continue
            if ".." in relative.parts:
                continue
            path = mount / relative
            while path != mount:
                yield controller, path
                path = path.parent
            yield controller, mount


def _cgroup_limits() -> tuple[list[int], list[int]]:
    cpu_limits = []
    memory_limits = []
    for controller, path in _cgroups():
        if controller in {"v2", "cpu"}:
            quota_period = _read(path / "cpu.max").split() if controller == "v2" else [
                _read(path / "cpu.cfs_quota_us"), _read(path / "cpu.cfs_period_us"),
            ]
            try:
                quota, period = map(int, quota_period)
            except ValueError:
                pass
            else:
                if quota > 0 and period > 0:
                    cpu_limits.append(max(1, quota // period))
        if controller in {"v2", "memory"}:
            filename = "memory.max" if controller == "v2" else "memory.limit_in_bytes"
            try:
                limit = int(_read(path / filename))
            except ValueError:
                continue
            if 0 < limit < 2**60:
                memory_limits.append(limit)
    return cpu_limits, memory_limits


def _physical_memory() -> int | None:
    try:
        physical = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
        if physical > 0:
            return physical
    except (AttributeError, OSError, ValueError):
        pass
    if sys.platform == "darwin":
        try:
            result = subprocess.run(["/usr/sbin/sysctl", "-n", "hw.memsize"],
                                    capture_output=True, text=True, check=True, timeout=2)
            return int(result.stdout)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return None


def detect_resources() -> tuple[int | None, int | None]:
    """Return CPU count and physical memory accessible to this process, where available."""
    count = getattr(os, "process_cpu_count", os.cpu_count)()
    physical = _physical_memory()
    cpu_limits = [count] if count else []
    memory_limits = [physical] if physical else []
    if sys.platform == "linux":
        try:
            affinity = len(os.sched_getaffinity(0))
        except (AttributeError, OSError):
            affinity = 0
        if affinity > 0:
            cpu_limits.append(affinity)
        group_cpu, group_memory = _cgroup_limits()
        cpu_limits.extend(group_cpu)
        memory_limits.extend(group_memory)
    return min(cpu_limits, default=None), min(memory_limits, default=None)


def recommend(cpus: int | None, memory: int | None) -> tuple[Capacity, str]:
    if not cpus or not memory:
        return Capacity(1, 1), "CPU count or memory limit unavailable; using one job and one thread."
    usable_cpus = max(1, cpus - reserved_cpus(cpus))
    usable_memory = max(0, memory - reserved_memory(memory))
    threads = 2 if usable_cpus >= 4 and usable_memory >= MEMORY_PER_JOB else 1
    jobs = max(1, min(MAX_SLOTS, usable_cpus // threads, usable_memory // MEMORY_PER_JOB))
    rationale = (f"Detected {cpus} available CPU(s) and {memory / GIB:.1f} GiB of memory. "
                 f"After host headroom, budgeted {usable_cpus} CPU(s) and "
                 f"{usable_memory / GIB:.1f} GiB, at 8 GiB per job with a one-job minimum.")
    return Capacity(jobs, threads), rationale


def install(
    directory: Path, recommendation: Capacity, *, update: bool = False,
    limit: int | None = None, threads: int | None = None, memory: int | None = None,
) -> tuple[Capacity, bool]:
    """Atomically install settings, preserving existing manual settings without update."""
    chosen = Capacity(
        recommendation.max_jobs if limit is None else validate_limit(limit),
        recommendation.threads_per_job if threads is None else validate_limit(threads),
    )
    if memory is not None and (type(memory) is not int or not 0 < memory < 2**63):
        raise ValueError("--memory must be a positive RAM budget in bytes below 2^63")
    with allocation_lock(directory):
        if not update and (existing := read_capacity(directory)) is not None:
            if limit is not None or threads is not None or memory is not None:
                raise ValueError("capacity.json already exists; use --update to replace it")
            return existing, False
        if memory is not None:
            # Capture existing tickets before increasing concurrency. The token
            # remains stable when a client refreshes its individual slot limit.
            tokens = sorted(ticket_token(p.name) for p in (directory / "waiting").glob("*-*-*"))
            _write(directory / "memory.json", {"memory_bytes": memory, "grandfathered": tokens})
        _write(directory / "capacity.json", asdict(chosen))
    return chosen, True


def _write(path: Path, value: dict) -> None:
    fd, filename = tempfile.mkstemp(dir=path.parent, prefix=".capacity-")
    temp = Path(filename)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, indent=2)
            stream.write("\n")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
