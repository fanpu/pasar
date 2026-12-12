"""Record the host-local CPU queue for the dashboard: stable job ids, a day of ended jobs and
observed CPU use. The record lives in Pasar's own state directory, never in the shared queue."""

from __future__ import annotations

import json
import logging
import math
import os
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path

from pasar import cpu, cpu_setup

log = logging.getLogger("pasard")
RETENTION_S = 86400
SAMPLE_INTERVAL_S = 2.0

Processes = dict[int, tuple[int, float]]  # pid -> (ppid, cumulative CPU seconds)


def default_path() -> Path:
    return cpu.default_directory().parent / "cpu-jobs.json"


def _cpu_identity(row: dict) -> dict:
    # Admission clients own their lock metadata. Project only the user-facing identifiers.
    labels = {
        key: row[key] if isinstance(row.get(key), str) else None for key in ("name", "run", "project", "question")
    }
    # Older clients label tickets with a checkout root and a run ID, without a project title.
    root = row.get("root")
    if labels["run"] and not labels["project"] and isinstance(root, str):
        path = Path(root)
        if path.is_absolute() and path.name not in ("", ".."):
            labels["project"] = path.name
    return labels


def _number(value) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return value
    return None


def _count(value) -> int | None:
    return value if type(value) is int and 1 <= value <= cpu.MAX_SLOTS else None


def _cpu_seconds(text: str) -> float:
    """Parse ps TIME: `[[dd-]hh:]mm:ss` on Linux, `m:ss.cc` or `h:mm:ss.cc` on macOS."""
    days, _, clock = text.rpartition("-")
    total = 0.0
    for part in clock.split(":"):
        total = total * 60 + float(part)
    return total + int(days or 0) * 86400


def read_processes() -> Processes | None:
    try:
        output = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,time="], capture_output=True,
                                text=True, check=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    processes = {}
    for line in output.splitlines():
        fields = line.split()
        if len(fields) == 3:
            try:
                processes[int(fields[0])] = (int(fields[1]), _cpu_seconds(fields[2]))
            except ValueError:
                continue
    return processes


def _tree_seconds(processes: Processes, children: dict[int, list[int]], root: int) -> float | None:
    if root not in processes:
        return None
    total, stack, seen = 0.0, [root], set()
    while stack:
        pid = stack.pop()
        if pid not in seen:
            seen.add(pid)
            total += processes[pid][1]
            stack.extend(children.get(pid, ()))
    return total


def _match(record: dict) -> tuple | None:
    """A queued ticket and the lease it becomes share a project, run or name, and pid."""
    run = record.get("run") or record.get("name")
    return None if run is None else (record.get("project"), run, record.get("pid"))


class CpuRecorder:
    def __init__(self, directory: Path | None = None, path: Path | None = None, *,
                 clock: Callable[[], float] = time.time,
                 processes: Callable[[], Processes | None] = read_processes,
                 resources: tuple[int | None, int | None] | None = None):
        self.directory = cpu.default_directory() if directory is None else directory
        self.path = default_path() if path is None else path
        self.clock, self.processes = clock, processes
        self.cpus, self.memory = cpu_setup.detect_resources() if resources is None else resources
        self.memory_bytes: int | None = None
        self.memory_reserved = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._next_id, self._jobs = 1, []
        self._written = None
        self._cpu: dict[int, float | None] = {}
        self._previous: dict[int, tuple[float, float]] = {}  # job id -> (CPU seconds, time)
        self._host_previous: tuple[float, float] | None = None
        self.host_cpu_pct: float | None = None
        self._load()

    def _load(self) -> None:
        try:
            state = json.loads(self.path.read_text())
            self._next_id, self._jobs = int(state["next_id"]), list(state["jobs"])
        except FileNotFoundError:
            self._written = json.dumps({"next_id": 1, "jobs": []})  # nothing to save yet
        except (OSError, ValueError, KeyError, TypeError):
            log.warning("ignoring unreadable CPU job history at %s", self.path)

    def _save(self) -> None:
        text = json.dumps({"next_id": self._next_id, "jobs": self._jobs})
        if text == self._written:
            return
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=self.path.parent, prefix=".cpu-jobs-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(text)
            os.replace(name, self.path)
        finally:
            Path(name).unlink(missing_ok=True)
        self._written = text

    def _new(self, key: str, state: str) -> dict:
        record = {"id": self._next_id, "key": key, "state": state, "slot": None, "position": None,
                  "limit": None, "queued_at": None, "started_at": None, "ended_at": None}
        self._next_id += 1
        self._jobs.append(record)
        return record

    @staticmethod
    def _update(record: dict, row: dict) -> None:
        record.update(_cpu_identity(row))
        record["pid"] = row["pid"] if type(row.get("pid")) is int else None
        record["limit"] = _count(row.get("limit")) or record.get("limit")
        record["threads"] = _count(row.get("threads"))
        if type(row.get("mem_request")) is int and row["mem_request"] > 0:
            record["mem_request"] = row["mem_request"]
        if (estimate := _number(row.get("est_runtime"))) is not None:
            record["est_runtime"], record["est_kind"] = estimate, "estimate"
        elif (timeout := _number(row.get("timeout_s"))) is not None:
            record["est_runtime"], record["est_kind"] = timeout, "timeout"
        else:
            record["est_runtime"], record["est_kind"] = None, None

    def sample(self) -> None:
        """Read the queue once, assigning ids to new jobs and ending those that left it."""
        with self._lock:
            now = self.clock()
            snapshot = cpu.status(self.directory)
            self.memory_bytes = snapshot["memory_bytes"]
            self.memory_reserved = snapshot["memory_reserved"]
            processes = self.processes()
            active = {r["key"]: r for r in self._jobs if r["state"] != "ended"}
            tickets = {f"ticket:{row['ticket']}" for row in snapshot["waiters"]}
            seen = set()
            for row in snapshot["holders"]:
                identity = _cpu_identity(row)
                key = "lease:" + json.dumps([row["slot"], row.get("pid"), row.get("acquired_at"),
                                             identity["name"], identity["run"], identity["project"]])
                record = active.get(key)
                if record is None:
                    match = _match({**identity, "pid": row.get("pid")})
                    record = next((r for r in active.values()
                                   if r["state"] == "queued" and r["key"] not in tickets
                                   and r["key"] not in seen and match and _match(r) == match), None)
                    if record is None:
                        record = self._new(key, "running")
                    record.update(key=key, state="running", position=None,
                                  started_at=_number(row.get("acquired_at")) or now)
                self._update(record, row)
                record["slot"] = row["slot"]
                seen.add(key)
            occupied = cpu.project_occupancy(snapshot["holders"])
            for position, row in enumerate(snapshot["waiters"], 1):
                key = f"ticket:{row['ticket']}"
                record = active.get(key)
                if record is None:
                    record = self._new(key, "queued")
                    record["queued_at"] = _number(row.get("queued_at")) or now
                self._update(record, row)
                record["position"], record["bid"] = position, row.get("bid")
                record["blocked"] = (cpu.project_blocker(row, occupied)
                                     or cpu.memory_blocker(row, self.memory_bytes, self.memory_reserved))
                seen.add(key)
            for record in active.values():
                if record["key"] not in seen:
                    record.update(state="ended", ended_at=now, position=None)
            self._jobs = [r for r in self._jobs
                          if r["state"] != "ended" or r["ended_at"] >= now - RETENTION_S]
            self._measure(now, processes)
            self._save()

    def _measure(self, now: float, processes: Processes | None) -> None:
        running = [r for r in self._jobs if r["state"] == "running"]
        pids = [r["pid"] for r in running]
        children: dict[int, list[int]] = {}
        for pid, (ppid, _) in (processes or {}).items():
            children.setdefault(ppid, []).append(pid)
        previous, self._previous, self._cpu = self._previous, {}, {}
        for record in running:
            seconds = None
            # A runner that holds several leases in one process cannot split its CPU time.
            if processes is not None and record["pid"] is not None and pids.count(record["pid"]) == 1:
                seconds = _tree_seconds(processes, children, record["pid"])
            pct = None
            if seconds is not None:
                self._previous[record["id"]] = (seconds, now)
                if record["id"] in previous:
                    before, then = previous[record["id"]]
                    if now > then:
                        pct = max(0.0, (seconds - before) / (now - then) * 100)
            self._cpu[record["id"]] = pct
        self.host_cpu_pct = None
        if processes is None:
            self._host_previous = None
            return
        total = sum(seconds for _, seconds in processes.values())
        if self._host_previous is not None and self.cpus and now > self._host_previous[1]:
            before, then = self._host_previous
            self.host_cpu_pct = max(0.0, (total - before) / (self.cpus * (now - then)) * 100)
        self._host_previous = (total, now)

    def jobs(self) -> list[dict]:
        with self._lock:
            return [{
                "id": r["id"], "name": r.get("name"), "run": r.get("run"),
                "project": r.get("project"), "question": r.get("question"), "state": r["state"],
                "slot": r["slot"] if r["state"] != "queued" else None,
                "position": r["position"] if r["state"] == "queued" else None,
                "blocked": r.get("blocked") if r["state"] == "queued" else None,
                "limit": r.get("limit"), "threads": r.get("threads"),
                "queued_at": r["queued_at"], "started_at": r["started_at"],
                "ended_at": r["ended_at"], "est_runtime": r.get("est_runtime"),
                "est_kind": r.get("est_kind"), "cpu_pct": self._cpu.get(r["id"]),
                "bid": r.get("bid"),
                **({"mem_request": r["mem_request"]} if "mem_request" in r else {}),
            } for r in self._jobs]

    def record(self, job_id: int) -> dict | None:
        """The stored record behind job `job_id`, pid included."""
        with self._lock:
            return next((dict(r) for r in self._jobs if r["id"] == job_id), None)

    def add_ended(self, label: dict, started_at: float, ended_at: float) -> dict:
        """Record a job that came and went between two samples, so it still gets an id."""
        with self._lock:
            record = self._new(f"exited:{label.get('pid')}:{started_at}", "ended")
            self._update(record, label)
            record.update(queued_at=started_at, started_at=started_at, ended_at=ended_at)
            self._save()
            return dict(record)

    def record_for_pid(self, pid: int) -> dict | None:
        with self._lock:
            return next((dict(r) for r in reversed(self._jobs) if r.get("pid") == pid), None)

    def host(self) -> dict:
        cpus, memory = self.cpus, self.memory
        return {
            "cpus": cpus, "memory_bytes": memory, "cpu_pct": self.host_cpu_pct,
            "reserved_cpus": cpu_setup.reserved_cpus(cpus) if cpus else None,
            "reserved_memory_bytes": cpu_setup.reserved_memory(memory) if memory else None,
            "memory_per_job_bytes": cpu_setup.MEMORY_PER_JOB,
        }

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="cpu-recorder", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.sample()
            except Exception:
                log.exception("CPU queue sample failed")
            self._stop.wait(SAMPLE_INTERVAL_S)
