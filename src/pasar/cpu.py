"""Host-local CPU admission using advisory file locks on macOS and Linux."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path

from pasar.admission import allocation_lock
from pasar.units import fmt_gib

MAX_SLOTS = 64
WAITER_IDLE_S = 15
POLL_INTERVAL_S = 0.25
DEFAULT_BID = 1000
_MAINTENANCE = "maintenance"  # while this file exists, nothing new starts on this host
_BIDS = "bids.json"  # live bid changes, {ticket token: bid}; they win over a label's `bid`
THREAD_VARIABLES = (
    "OMP_NUM_THREADS", "OMP_THREAD_LIMIT", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS",
    "BLIS_NUM_THREADS", "VECLIB_MAXIMUM_THREADS", "NUMEXPR_NUM_THREADS", "NUMEXPR_MAX_THREADS",
)


class CommandError(Exception):
    def __init__(self, error: OSError):
        super().__init__(str(error))
        self.exit_code = 127 if isinstance(error, FileNotFoundError) else 126


def validate_limit(limit: int) -> int:
    if type(limit) is not int or not 1 <= limit <= MAX_SLOTS:
        raise ValueError(f"limit must be an integer from 1 to {MAX_SLOTS}")
    return limit


def default_directory() -> Path:
    state_home = os.environ.get("XDG_STATE_HOME")
    return (Path(state_home) if state_home else Path.home() / ".local/state") / "pasar/cpu"


def maintenance_since(directory: Path) -> float | None:
    """When this host went into maintenance, or None. A file, so it survives a reboot and is seen
    by `pasar cpu run` clients, which never talk to pasard."""
    try:
        return (directory / _MAINTENANCE).stat().st_mtime
    except FileNotFoundError:
        return None


def set_maintenance(directory: Path, on: bool) -> float | None:
    with allocation_lock(directory):
        path = directory / _MAINTENANCE
        if not on:
            path.unlink(missing_ok=True)
        elif not path.exists():
            path.touch()
    return maintenance_since(directory)


@dataclass(frozen=True)
class Capacity:
    max_jobs: int
    threads_per_job: int


def read_capacity(directory: Path) -> Capacity | None:
    """Read an optional per-pool ceiling, raising on invalid settings."""
    path = directory / "capacity.json"
    try:
        with path.open(encoding="utf-8") as stream:
            value = json.load(stream)
        if not isinstance(value, dict) or value.keys() != {"max_jobs", "threads_per_job"}:
            raise ValueError("expected max_jobs and threads_per_job")
        return Capacity(validate_limit(value["max_jobs"]), validate_limit(value["threads_per_job"]))
    except FileNotFoundError:
        return None
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc


def memory_budget(directory: Path) -> int | None:
    """Return the optional shared CPU reservation budget in bytes.

    Older clients require exactly two keys in capacity.json. Keep that file readable
    during a rolling upgrade, including for processes already waiting for a slot.
    """
    return _memory_policy(directory)[0]


def _memory_policy(directory: Path) -> tuple[int | None, list[str]]:
    path = directory / "memory.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, []
    if not isinstance(value, dict) or not _valid_size(value.get("memory_bytes")):
        raise ValueError(f"{path}: expected a positive integer memory_bytes")
    legacy = value.get("grandfathered", [])
    if not isinstance(legacy, list) or not all(isinstance(token, str) for token in legacy):
        raise ValueError(f"{path}: expected a list of grandfathered ticket tokens")
    return value["memory_bytes"], legacy


def _valid_size(value) -> bool:
    return type(value) is int and 0 < value < 2**63


def _validate_request(budget: int | None, request: int | None) -> None:
    if request is None:
        if budget is not None:
            raise ValueError("this CPU pool requires an estimated peak RAM request, e.g. --mem 2G")
    elif not _valid_size(request):
        raise ValueError("--mem must be a positive number of bytes below 2^63")
    elif budget is not None and request > budget:
        raise ValueError(f"--mem exceeds this CPU pool's RAM budget of {fmt_gib(budget)}")


def validate_memory(directory: Path, mem_request: int | None) -> None:
    """Reject an impossible reservation before recording or queueing a job."""
    _validate_request(memory_budget(directory), mem_request)


def reserved_memory(holders: list[dict], budget: int | None) -> int:
    # A pre-upgrade worker has no reliable estimate. Wait for its release before
    # admitting estimated jobs, without assigning it a fictional size.
    reserved = 0
    for row in holders:
        if _valid_size(row.get("mem_request")):
            reserved += row["mem_request"]
        elif budget is not None:
            return budget
    return reserved


def memory_blocker(label: dict, budget: int | None, reserved: int) -> str | None:
    if budget is None:
        return None
    request = label.get("mem_request")
    if not _valid_size(request):
        return "RAM unknown for an earlier job" if reserved else None
    if request > budget - reserved:
        return f"RAM needed {fmt_gib(request)}, {fmt_gib(max(0, budget - reserved))} available"
    return None


def thread_environment(threads: int, environment: Mapping[str, str] | None = None) -> dict[str, str]:
    """Set advisory math library limits, preserving smaller positive integer settings."""
    validate_limit(threads)
    env = dict(os.environ if environment is None else environment)
    for variable in THREAD_VARIABLES:
        try:
            existing = int(env.get(variable, ""))
        except ValueError:
            existing = 0
        env[variable] = str(min(threads, existing) if existing > 0 else threads)
    return env


def _slot_paths(directory: Path) -> Iterator[tuple[int, Path]]:
    paths = []
    for path in directory.glob("slot-*.lock"):
        suffix = path.stem.removeprefix("slot-")
        if suffix.isascii() and suffix.isdecimal():
            index = int(suffix)
            if index < MAX_SLOTS and suffix == str(index):
                paths.append((index, path))
    yield from sorted(paths)


def _try_lock(path: Path) -> int | None:
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise
    return fd


@dataclass
class Slot:
    index: int
    fd: int | None
    path: Path

    def release(self) -> None:
        """Close this reference. Any child that inherited the descriptor retains the lease."""
        if self.fd is not None:
            fd, self.fd = self.fd, None
            os.close(fd)


def try_acquire(
    directory: Path,
    limit: int,
    label: dict,
    *,
    waiter_path: Path | None,
    first_eligible: Callable[[int], Path | None] | None = None,
    on_acquired: Callable[[], None] | None = None,
    renew: Callable[[], None] | None = None,
) -> Slot | None:
    """Take a lease if occupancy is below ``limit`` and the caller is next in line.

    ``renew``, ``first_eligible`` and ``on_acquired`` run under the allocation lock.
    By default, select the first live ticket below its pool and project limits. A custom
    ``first_eligible`` receives the total occupancy and returns the next eligible ticket
    path, or None to admit a caller with no ticket. A caller can pass the returned file
    descriptor to a foreground worker with ``subprocess.Popen(pass_fds=(slot.fd,))``.
    """
    validate_limit(limit)
    with allocation_lock(directory):
        if renew is not None:
            renew()
        if maintenance_since(directory) is not None:
            return None
        capacity = read_capacity(directory)
        if capacity is not None:
            limit = min(limit, capacity.max_jobs)
        budget, legacy = _memory_policy(directory)
        request = label.get("mem_request")
        # Only tickets already present at setup can omit the new estimate.
        if not (request is None and legacy and waiter_path is not None
                and waiter_path.name.count("-") >= 2 and ticket_token(waiter_path.name) in legacy):
            _validate_request(budget, request)
        slots = max((index + 1 for index, _ in _slot_paths(directory)), default=0)
        free = []
        locked = []
        try:
            for index in range(max(slots, limit)):
                path = directory / f"slot-{index}.lock"
                fd = _try_lock(path)
                if fd is None:
                    # Free slots can still have old labels, even while we hold their locks.
                    locked.append(path)
                else:
                    free.append((index, fd, path))
            if len(locked) >= limit or not free:
                return None
            holders = []
            if first_eligible is None or budget is not None:
                for path in locked:
                    with path.open("rb") as stream:
                        holders.append(_read_label(stream))
            reserved = reserved_memory(holders, budget)
            # A client-provided selector can change ordering, never the RAM ceiling.
            if memory_blocker(label, budget, reserved):
                return None
            selected = (first_eligible(len(locked)) if first_eligible is not None
                        else _first_eligible(directory, holders, budget, reserved))
            if selected != waiter_path:
                return None
            slot = Slot(*free.pop(0))
            try:
                with os.fdopen(os.dup(slot.fd), "w", encoding="utf-8") as stream:
                    stream.truncate(0)
                    json.dump({**label, "pid": os.getpid(), "acquired_at": time.time()}, stream)
                if on_acquired is not None:
                    on_acquired()
            except BaseException:
                slot.release()
                raise
            return slot
        finally:
            for _, fd, _ in free:
                os.close(fd)


def _read_label(stream) -> dict:
    try:
        value = json.load(stream)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


class _Ticket:
    def __init__(self, directory: Path, limit: int, label: dict):
        with allocation_lock(directory):
            waiting = directory / "waiting"
            waiting.mkdir(exist_ok=True)
            prefix = f"{time.monotonic_ns():020d}-{limit}-"
            fd, path = tempfile.mkstemp(dir=waiting, prefix=prefix, suffix=".json")
            self.path, self.fd = Path(path), fd
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                with os.fdopen(os.dup(fd), "w", encoding="utf-8") as stream:
                    json.dump({**label, "queued_at": time.time()}, stream)
            except BaseException:
                self.release()
                raise

    def renew(self) -> None:
        os.utime(self.fd, None)

    def release(self) -> None:
        if self.fd is not None:
            fd, self.fd = self.fd, None
            try:
                self.path.unlink(missing_ok=True)
            finally:
                os.close(fd)


def ticket_token(name: str) -> str:
    """The part of a ticket's file name that stays the same when a client renames its limit."""
    return name.split("-", 2)[2]


def _is_bid(value) -> bool:
    return type(value) is int and abs(value) < 2**62


def _read_bids(directory: Path) -> dict[str, int]:
    try:
        value = json.loads((directory / _BIDS).read_text())
    except (FileNotFoundError, ValueError):
        return {}
    return {k: v for k, v in value.items() if _is_bid(v)} if isinstance(value, dict) else {}


def _bid(bids: Mapping[str, int], path: Path, label: dict) -> int:
    if (bid := bids.get(ticket_token(path.name))) is not None:
        return bid
    return label["bid"] if _is_bid(label.get("bid")) else DEFAULT_BID


def admission_order(directory: Path, paths: list[Path]) -> list[Path]:
    """Ticket paths in admission order: highest bid first, ties in file name order. Bids only
    order tickets; a ticket is still admitted only within its own limit and the pool's."""
    bids = _read_bids(directory)

    def label(path: Path) -> dict:
        try:
            with path.open("rb") as stream:
                return _read_label(stream) if path.suffix == ".json" else {}
        except OSError:
            return {}

    return sorted(paths, key=lambda path: (-_bid(bids, path, label(path)), path.name))


def set_bids(directory: Path, updates: Mapping[str, int]) -> None:
    """Record live bids by ticket token, dropping entries for tickets that have gone."""
    if not all(_is_bid(bid) for bid in updates.values()):
        raise ValueError("a bid must be an integer")
    with allocation_lock(directory):
        present = {ticket_token(p.name) for p in (directory / "waiting").glob("*-*-*")}
        bids = {k: v for k, v in {**_read_bids(directory), **updates}.items() if k in present}
        fd, path = tempfile.mkstemp(dir=directory, prefix=".bids-", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(bids, stream)
        os.replace(path, directory / _BIDS)


def _waiting(directory: Path, *, cleanup: bool = False) -> Iterator[tuple[Path, int, dict]]:
    """Live tickets in admission order (see `admission_order`)."""
    bids = _read_bids(directory)
    live = list(_scan(directory, cleanup=cleanup))
    yield from sorted(live, key=lambda row: (-_bid(bids, row[0], row[2]), row[0].name))


def project_occupancy(holders: list[dict]) -> Counter[str]:
    """Count live leases by the exact root string supplied by the client."""
    return Counter(row["root"] for row in holders if isinstance(row.get("root"), str) and row["root"])


def project_blocker(ticket: dict, occupied: Counter[str]) -> str | None:
    limit = ticket.get("max_project_local_parallel")
    root = ticket.get("root")
    if type(limit) is int and limit > 0 and isinstance(root, str) and occupied[root] >= limit:
        if ticket.get("mps"):
            return "Mac GPU in use"
        return f"project limit, {occupied[root]}/{limit} running"
    return None


def _first_eligible(directory: Path, holders: list[dict], budget: int | None, reserved: int) -> Path | None:
    occupied = project_occupancy(holders)
    for path, maximum, label in _waiting(directory, cleanup=True):
        if (len(holders) < maximum and project_blocker(label, occupied) is None
                and memory_blocker(label, budget, reserved) is None):
            return path
    return None


def _scan(directory: Path, *, cleanup: bool) -> Iterator[tuple[Path, int, dict]]:
    now = time.time()
    for path in sorted((directory / "waiting").glob("*")):
        parts = path.name.split("-", 2)
        if len(parts) != 3 or not parts[0].isascii() or not parts[0].isdecimal():
            continue
        try:
            limit = min(int(parts[1]), MAX_SLOTS)
            if limit < 1:
                continue
            with path.open("rb") as stream:
                try:
                    fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    if path.suffix != ".json":
                        yield path, limit, {}
                    elif now - os.fstat(stream.fileno()).st_mtime < WAITER_IDLE_S:
                        yield path, limit, _read_label(stream)
                else:
                    if cleanup:
                        path.unlink(missing_ok=True)
        except (FileNotFoundError, IsADirectoryError, ValueError):
            continue


def status(directory: Path) -> dict:
    """Return currently held leases and live tickets in admission order."""
    capacity = read_capacity(directory)
    snapshot = {"capacity": asdict(capacity) if capacity else None, "holders": [], "waiters": [],
                "memory_bytes": memory_budget(directory), "memory_reserved": 0}
    try:
        lock = (directory / "allocate.lock").open("rb")
    except FileNotFoundError:
        return snapshot
    with lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        holders = []
        for index, path in _slot_paths(directory):
            with path.open("rb") as stream:
                try:
                    fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    holders.append({**_read_label(stream), "slot": index})
        bids = _read_bids(directory)
        waiters = [
            {**label, "ticket": path.name, "limit": limit, "bid": _bid(bids, path, label)}
            for path, limit, label in _waiting(directory)
        ]
    return {**snapshot, "holders": holders, "waiters": waiters,
            "memory_reserved": reserved_memory(holders, snapshot["memory_bytes"])}


def _setting(value: int | None, ceiling: int | None, flag: str) -> int:
    if value is None:
        return ceiling if ceiling is not None else 1
    try:
        validate_limit(value)
    except ValueError as exc:
        raise ValueError(f"{flag}: {exc}") from exc
    if ceiling is not None and value > ceiling:
        raise ValueError(f"{flag} cannot exceed this queue's ceiling of {ceiling}")
    return value


def run(
    directory: Path, limit: int | None, name: str, command: list[str], *, threads: int | None = None,
    est_runtime: int | None = None, mem_request: int | None = None, mps: bool = False,
) -> None:
    """Wait for a CPU lease and replace this process with the foreground command.

    ``mps`` jobs run one at a time, through a project limit of one on a root they share."""
    capacity = read_capacity(directory)
    limit = _setting(limit, capacity.max_jobs if capacity else None, "--limit")
    expected = _setting(threads, capacity.threads_per_job if capacity else None, "--threads")
    label = {"client": "pasar", "name": name, "project": "Pasar", "run": name, "pid": os.getpid(),
             "threads": expected, "limit": limit}
    validate_memory(directory, mem_request)
    if mem_request is not None:
        label["mem_request"] = mem_request
    if est_runtime is not None:
        label["est_runtime"] = est_runtime
    root = str(directory.resolve())
    if mps:
        root += "/mps"
        # Coresearch applies project limits only to tickets whose client is not "pasar".
        label.update(client="pasar-mps", mps=True, root=root, max_project_local_parallel=1)
    ticket = _Ticket(directory, limit, {**label, "root": root})
    slot = None

    try:
        while slot is None:
            slot = try_acquire(
                directory, limit, label, waiter_path=ticket.path,
                on_acquired=ticket.release, renew=ticket.renew,
            )
            if slot is None:
                time.sleep(POLL_INTERVAL_S)
        capacity = read_capacity(directory)
        threads = _setting(threads, capacity.threads_per_job if capacity else None, "--threads")
        if threads != expected:
            # The pool's thread ceiling changed while this command waited.
            with (allocation_lock(directory),
                  os.fdopen(os.dup(slot.fd), "r+", encoding="utf-8") as stream):
                written = _read_label(stream)
                stream.seek(0)
                stream.truncate()
                json.dump({**written, "threads": threads}, stream)
        env = thread_environment(threads)
        os.set_inheritable(slot.fd, True)
        # Python ignores these signals. Restore the usual dispositions for the command.
        reset = []
        try:
            for signame in ("SIGPIPE", "SIGXFZ", "SIGXFSZ"):
                signum = getattr(signal, signame, None)
                if signum is not None and signal.getsignal(signum) == signal.SIG_IGN:
                    signal.signal(signum, signal.SIG_DFL)
                    reset.append(signum)
            os.execvpe(command[0], command, env)
        except OSError as exc:
            # No worker took over this lease. Release the lock now: on macOS another
            # reader can briefly still see it held after close following a failed exec.
            fcntl.flock(slot.fd, fcntl.LOCK_UN)
            raise CommandError(exc) from exc
        finally:
            for signum in reset:
                signal.signal(signum, signal.SIG_IGN)
    finally:
        ticket.release()
        if slot is not None:
            slot.release()
