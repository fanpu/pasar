"""What every rented-machine provider shares, so a new one writes only the calls that differ.

Everything the daemon asks for on a tick (a phase, some output, a price) is answered out of
memory. One watcher thread per attempt does all the talking to the provider, because
`Daemon.tick()` runs on the same asyncio loop that serves the web UI, and starting a sandbox or a
job is slow: a cold image build is minutes.

Handles are pasar's own (`h-<job>-<attempt>-<random>`), stored on the remote sandbox or job as a
tag or label. That lets `launch()` return before anything exists remotely, and lets a restarted
pasard find each attempt again through `_find`.

A provider subclasses `RemoteProvider`, sets `name`, `caps` and `gpu_names`, and implements:

    prepare_image(env) -> key          local work only: this runs on the daemon's tick
    _start(box) -> remote              create the sandbox/job for `box.req`; raise to refuse
    _find(handle) -> remote | None     the one carrying `handle`, after a restart
    _follow(box, remote)               copy output into `box.write`, then end in EXITED or GONE
    _signal(handle, remote)            ask the job to save a checkpoint and stop
    _end(remote)                       terminate now; raise if the provider refuses
    _classify(e) -> str | None         whether a launch error is the account's, not the job's
    _get_rates() -> dict               the live price list (a network call, made off the tick)
    _persist_root(job_id) -> str       a job's persist dir, as the provider's own paths spell it
    _persist_files(job_id)             the files under it, as `PersistFile`s with those paths
    _download_file(path, out)          one remote file to a local path
    _delete_paths(job_id, paths)       exactly these remote files, skipping ones already gone
    _delete_persist(job_id)            the whole dir
    list(), credit(), gpus(rates), upload(paths, key)

`remote` is whatever object the provider's SDK hands back; this module never looks inside it.
"""

from __future__ import annotations

import importlib.util
import logging
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from pasar.cloud.base import Capabilities, CloudLaunch, CloudStatus, Credit, GpuRow, PersistFile, Phase
from pasar.cloud.bundle import EnvSpec
from pasar.config import CloudTarget

RATE_TTL = 300          # seconds a price list is served from memory before a thread refreshes it
RATE_RETRY = 30         # seconds after a failed price-list fetch before another is started
# Seconds after the provider is built before an account none of whose price-list fetches has
# succeeded stops counting as "still loading" (`rates_ready`): a few `RATE_RETRY` cycles.
RATE_WARMUP = 180
JOIN_TIMEOUT = 10       # seconds close() waits for every watcher thread, in total
MAX_DEAD_BOXES = 64     # finished attempts kept around before the oldest are dropped
POLL_INTERVAL = 0.05    # seconds a watcher sleeps between checks it cannot block on
# Seconds an account that refused to launch stays out of the rotation before one launch is let
# through to find out whether it still does. Nothing else would ever clear it: a refusal is only
# undone by a success, and nothing is launched on an account out of the rotation. A retry that is
# refused again costs nothing (nothing remote exists) and moves that job on to a sibling.
HEALTH_RETRY = 3600
TERMINAL = (Phase.EXITED, Phase.GONE)


@dataclass
class _Snapshot:
    """What the watcher thread has learned, read by the daemon without touching the network."""
    phase: Phase = Phase.PENDING
    exit_code: int | None = None
    ended_by_provider: bool = False
    console_url: str = ""
    times: dict[str, float] = field(default_factory=dict)
    unusable: str | None = None  # the account refused to start it; see `AccountUnusable`


class Box:
    """One attempt: its output so far, what phase it is in, and the thread maintaining both."""

    def __init__(self, handle: str, req: CloudLaunch | None):
        self.handle = handle
        self.req = req            # None when re-attaching to an attempt this process never launched
        self.lock = threading.Lock()
        self.buf = bytearray()
        self.base = 0             # byte offset buf[0] sits at, from the first byte ever written
        self.snap = _Snapshot()
        self.remote = None        # the provider's own sandbox/job object, once it exists
        self.cancelled = False
        self.stop_requested = False
        self.dropped = False      # nothing is following this attempt any more; see close()
        self.thread: threading.Thread | None = None

    def write(self, data: bytes) -> None:
        with self.lock:
            if self.dropped:
                return
            self.buf += data

    def phase(self, phase: Phase, clock, **fields) -> None:
        with self.lock:
            self.snap.phase = phase
            self.snap.times.setdefault(phase.value, clock())
            for key, value in fields.items():
                setattr(self.snap, key, value)

    def finished(self) -> bool:
        with self.lock:
            return self.snap.phase in TERMINAL


class RemoteProvider:
    """The `Provider` protocol, minus the provider's own SDK calls; see the module docstring."""

    name = "remote"
    caps = Capabilities(graceful_stop=True, replay_output=True, billing=False, credit=True)
    gpu_names: dict[str, str] = {}
    box_type = Box
    # The phase an attempt is in once `_start` returns: Modal's sandbox is already running, a
    # Hugging Face job is still being scheduled.
    started_phase = Phase.RUNNING

    def __init__(self, target: CloudTarget, state_dir: Path, clock=time.time, sleep=time.sleep):
        self.target = target
        self.state_dir = Path(state_dir)
        self.clock = clock
        # Injected alongside the clock, and always used with it: a caller that freezes `clock`
        # and leaves `sleep` real would have every wait against a deadline spin instead.
        self.sleep = sleep
        # Named after the subclass's module, so a log line says which provider wrote it.
        self.log = logging.getLogger(type(self).__module__)
        self._lock = threading.Lock()
        self._boxes: dict[str, Box] = {}
        self._rates: dict[str, float] = {}
        self._rates_at = 0.0
        self._rates_loaded = False  # see `rates_ready`
        self._rates_failed_at: float | None = None  # the last fetch, while fetches keep failing
        self._rates_error: str | None = None        # and why it failed; see `rates_error`
        self._built_at = clock()
        self._rates_thread: threading.Thread | None = None
        self._closing = False
        # (why, when) for the last launch this account refused as an account; see `health`.
        self._refused: tuple[str, float] | None = None
        # Only a test sets this, to hold a launch in the window between handing back a handle and
        # the remote attempt existing: the one window where a terminate has nothing to terminate.
        self._pause_before_create = threading.Event()

    def _start_rates(self) -> None:
        """Start fetching the price list now, off whatever thread built the provider: `rates()`
        is read on the daemon's tick and never fetches for itself. A subclass calls this last in
        its own `__init__`, once `_get_rates` has everything it needs."""
        self._refresh_rates_soon()

    # ---- what a provider implements
    def prepare_image(self, env: EnvSpec) -> str:
        raise NotImplementedError

    def _start(self, box: Box):
        raise NotImplementedError

    def _find(self, handle: str):
        raise NotImplementedError

    def _follow(self, box: Box, remote) -> None:
        raise NotImplementedError

    def _signal(self, handle: str, remote) -> None:
        raise NotImplementedError

    def _end(self, remote) -> None:
        raise NotImplementedError

    def _classify(self, e: Exception) -> str | None:
        return None

    def _console_url(self, remote) -> str:
        return ""

    def _get_rates(self) -> dict[str, float]:
        raise NotImplementedError

    def list(self) -> list[tuple[str, dict[str, str]]]:
        raise NotImplementedError

    def credit(self) -> Credit | None:
        return None

    def gpus(self, rates: dict[str, float]) -> list[GpuRow]:
        raise NotImplementedError

    def upload(self, paths: list[str], key: str) -> str:
        raise NotImplementedError(f"pasar cannot upload data to {self.name} yet")

    def billed_cost(self, handles: list[str], since: float) -> dict[str, float] | None:
        """No provider's billing report is wired up; the live estimate from `rates()` is what the
        budget and the UI use. `caps.billing` is False to match."""
        return None

    def _persist_root(self, job_id: int) -> str:
        raise NotImplementedError

    def _persist_files(self, job_id: int) -> list[PersistFile]:
        raise NotImplementedError

    def _download_file(self, path: str, out: Path) -> None:
        raise NotImplementedError

    def _delete_paths(self, job_id: int, paths: list[str]) -> None:
        raise NotImplementedError

    def _delete_persist(self, job_id: int) -> None:
        raise NotImplementedError

    # ---- the Provider protocol: running
    def launch(self, req: CloudLaunch) -> str:
        """Hand back a handle now and do the work on a thread; see the module docstring."""
        self._prune()
        handle = f"h-{req.job_id}-{req.attempt}-{secrets.token_hex(4)}"
        self._check_launch(req)
        box = self.box_type(handle, req)
        with self._lock:
            self._boxes[handle] = box
        self._spawn(box)
        return handle

    def _check_launch(self, req: CloudLaunch) -> None:
        """Refuse a launch that cannot work, synchronously, before any thread or handle exists:
        a refusal here costs nothing, and the executor sees it at once."""

    def _spawn(self, box: Box) -> None:
        box.thread = threading.Thread(target=self._watch, args=(box,),
                                      name=f"{self.name}-{box.handle}", daemon=True)
        try:
            box.thread.start()
        except BaseException:
            # Nothing is following this box and nothing ever will, so it must not be left behind
            # PENDING for a `_prune` that only drops finished attempts. The raise is a refusal
            # the executor can see synchronously, which is exactly what it is.
            with self._lock:
                self._boxes.pop(box.handle, None)
            raise

    def _watch(self, box: Box) -> None:
        """One attempt, start to finish: start (or find) it, follow it, learn how it ended.
        Everything here runs off the daemon's tick."""
        remote = None
        try:
            try:
                remote = self._start(box) if box.req is not None else self._find(box.handle)
            except Exception as e:
                # There is no exception path left to raise on: the daemon recorded this attempt
                # when launch() returned. Put the reason where a person will actually see it
                # (the job's own log) and end the attempt.
                self.log.exception("could not start %s", box.handle)
                box.write(f"pasar: {self.name} could not start this attempt: {e}\n".encode())
                # Only a fresh launch can have been refused before anything remote existed: a
                # box re-attaching after a restart is following one that may well be running.
                why = self._classify(e) if box.req is not None else None
                if why is not None:
                    with self._lock:
                        self._refused = (why, self.clock())
                box.phase(Phase.EXITED, self.clock, exit_code=1, unusable=why)
                return
            if remote is None:
                box.phase(Phase.GONE, self.clock)
                return
            if box.req is not None:
                with self._lock:
                    self._refused = None  # it launched, so whatever refused before is fixed
            box.remote = remote
            box.phase(self.started_phase, self.clock, console_url=self._console_url(remote))
            if box.cancelled:
                self._end_quietly(box.handle, remote)
            elif box.stop_requested:
                self._signal_quietly(box.handle, remote)
            self._follow(box, remote)
        except Exception as e:
            self.log.exception("following %s failed", box.handle)
            box.write(f"pasar: pasar stopped following this attempt: {e}\n".encode())
        finally:
            self._leave(box, remote)

    def _leave(self, box: Box, remote) -> None:
        """A watcher must never walk away from an attempt still in a phase nothing will move.

        The daemon would see `done=False` on every tick for ever: the job never completes, never
        fails, never retries, and keeps its place in the queue, while the machine it belongs to
        goes on billing to its own timeout with nobody reading a byte of it. So whatever went
        wrong, the box ends up in a terminal phase and the remote attempt is asked to stop.
        """
        if self._closing or box.finished():
            # Shutting down is the one case where RUNNING is the right thing to leave behind:
            # the attempt really is still running, and a restarted pasard re-attaches to it.
            return
        if remote is not None:
            self._end_quietly(box.handle, remote)
        box.write(b"pasar: nothing is following this attempt any more; it has been ended.\n")
        box.phase(Phase.EXITED, self.clock, exit_code=None)

    def _wait_if_paused(self) -> None:
        """The test hook (see __init__). `_closing` is what stops a paused watcher from waking up
        during shutdown and starting something nobody would ever follow."""
        while self._pause_before_create.is_set() and not self._closing:
            time.sleep(0.005)

    def _end_quietly(self, handle: str, remote) -> None:
        """The watcher's own path, where the only caller is a thread that is about to exit."""
        try:
            self._end(remote)
        except Exception:
            self.log.exception("could not terminate %s", handle)

    def _signal_quietly(self, handle: str, remote) -> None:
        try:
            self._signal(handle, remote)
        except Exception:
            # The executor's stop deadline is what guarantees the attempt stops billing; a
            # refused signal only costs the job its chance to save a checkpoint first.
            self.log.exception("could not ask %s to stop", handle)

    def health(self) -> str | None:
        """See `Provider.health`. Answers from memory: this is read on the daemon's tick."""
        with self._lock:
            refused = self._refused
        if refused is None or self.clock() - refused[1] >= HEALTH_RETRY:
            return None
        return refused[0]

    def _attach(self, handle: str) -> Box | None:
        """The box for a handle, starting one that re-attaches through `_find` if this process
        has never seen it, which is every attempt after a pasard restart."""
        with self._lock:
            box = self._boxes.get(handle)
            if box is not None:
                return box
            if self._closing:
                return None
            box = self.box_type(handle, None)
            self._boxes[handle] = box
        self._spawn(box)
        return box

    # ---- the Provider protocol: following an attempt
    def status(self, handle: str) -> CloudStatus:
        box = self._attach(handle)
        if box is None:
            return CloudStatus(Phase.GONE)
        with box.lock:
            snap = box.snap
            return CloudStatus(snap.phase, snap.exit_code, snap.ended_by_provider,
                               gpu_type=box.req.gpu if box.req else "",
                               console_url=snap.console_url, times=dict(snap.times),
                               unusable=snap.unusable)

    def read_output(self, handle: str, cursor: int) -> tuple[bytes, int]:
        box = self._attach(handle)
        if box is None:
            return b"", cursor
        with box.lock:
            if cursor < box.base:
                # The pump's cursor only ever moves forward, and it is persisted across restarts,
                # so this cannot happen from that side. Failing loudly beats serving the wrong
                # window, which would splice the job's log together out of order.
                raise ValueError(f"{handle} was read from {cursor}, behind {box.base}")
            # Clamped, because a cursor at or past the end is not an error: it is what a poll
            # that arrives before the next line does looks like. Moving `base` to `cursor` there
            # would put it past bytes that were never written, and every byte that did arrive
            # afterwards would then be served at an offset short of where it belongs.
            start = min(cursor - box.base, len(box.buf))
            data = bytes(box.buf[start:])
            # Everything before this has been handed over, and the pump never asks for it again;
            # a chatty 24-hour job would otherwise keep its whole log in the daemon's memory as
            # well as on disk. It trims to `cursor`, not to the end: the pump stops at the last
            # complete line and asks again from there, so that tail has to still be here.
            del box.buf[:start]
            box.base += start
        return data, cursor + len(data)

    def request_stop(self, handle: str) -> None:
        """Ask the job to save a checkpoint and go."""
        box = self._boxes.get(handle)
        if box is not None:
            box.stop_requested = True
        remote = self._remote_for(handle, box)
        if remote is not None:
            self._signal_quietly(handle, remote)

    def terminate(self, handle: str) -> None:
        """End the attempt now, and let a refusal reach the caller.

        `CloudExecutor._end` turns a raise into a `False` and re-arms its terminate retry; a
        refusal it never hears about is a rented GPU billing to its own timeout while pasar has
        already written the attempt down as ended."""
        box = self._boxes.get(handle)
        if box is not None:
            # Set first, then act: an attempt still being started has nothing to terminate yet,
            # and the watcher checks this flag the moment it has something.
            box.cancelled = True
        remote = self._remote_for(handle, box)
        if remote is not None:
            self._end(remote)

    def _remote_for(self, handle: str, box: Box | None):
        """The remote attempt to act on right now, or None if there is nothing to act on yet.

        A handle this process never launched (after a pasard restart, or once `_prune` has
        dropped the box) still has something running out there, and `_find` is how it is found.
        Without this, terminate() would report success for an attempt it never looked for, and
        that attempt would bill on."""
        if box is not None:
            if box.remote is not None:
                return box.remote
            if box.thread is not None and box.thread.is_alive():
                # Still being started. The watcher acts on the flag the caller just set the
                # moment the provider hands it something to act on.
                return None
        return self._find(handle)

    # ---- the Provider protocol: what it costs
    def rates(self) -> dict[str, float]:
        """The live price list, always from memory and never a network call, because this is
        read on the daemon's tick. Fetching starts on a thread when the provider is built; until
        that lands, or while every fetch fails, this is an empty table, which callers read as
        "can't price it right now" (and a fresh fetch is started). A table older than `RATE_TTL`
        is still served while a thread refreshes it. While fetches keep failing, a new one
        starts at most every `RATE_RETRY` seconds, not on every tick."""
        now = self.clock()
        with self._lock:
            cached, age = dict(self._rates), now - self._rates_at
            failed = self._rates_failed_at
        if (not cached or age >= RATE_TTL) and (failed is None or now - failed >= RATE_RETRY):
            self._refresh_rates_soon()
        return cached

    def _fetch_rates(self) -> dict[str, float]:
        rates = self._get_rates()
        with self._lock:
            self._rates, self._rates_at = rates, self.clock()
            self._rates_loaded = True
        return rates

    def rates_ready(self) -> bool:
        """Whether a fetch of the price list has ever succeeded, or has kept failing for long
        enough that waiting for one is no longer worth it; see `Provider.rates_ready`.

        Bounded, because a fetch may never succeed (a token without billing access, a change in
        the SDK, an outage) and an account whose prices are "still loading" for good would refuse
        every submit and hold every job it touches. So once a fetch has finished and failed, and
        `RATE_WARMUP` seconds have passed since this provider was built, the account counts as
        ready with no table: it cannot price anything, and `rates_error` says why."""
        with self._lock:
            if self._rates_loaded:
                return True
            failed = self._rates_failed_at is not None
        return failed and self.clock() - self._built_at >= RATE_WARMUP

    def rates_error(self) -> str | None:
        """Why the last fetch of the price list failed, while fetches keep failing; None once
        one succeeds. See `Provider.rates_error`."""
        with self._lock:
            return self._rates_error

    def _refresh_rates_soon(self) -> None:
        with self._lock:
            if self._closing or (self._rates_thread and self._rates_thread.is_alive()):
                return
            self._rates_thread = threading.Thread(target=self._refresh_rates,
                                                  name=f"{self.name}-rates", daemon=True)
            thread = self._rates_thread
        thread.start()

    def _refresh_rates(self) -> None:
        try:
            self._fetch_rates()
        except Exception as e:
            # The stale list stays in place: an estimate a few minutes old is much better than
            # refusing to price a job at all, which is what an empty table does. One line per
            # failed fetch, and a traceback only for the first of a run of them.
            with self._lock:
                first = self._rates_failed_at is None
                self._rates_failed_at = self.clock()
                self._rates_error = f"{type(e).__name__}: {e}"
            if first:
                self.log.exception("could not refresh %s's rates; trying again every %ds",
                                   self.target.name, RATE_RETRY)
            else:
                self.log.warning("could not refresh %s's rates, still: %s", self.target.name, e)
        else:
            with self._lock:
                self._rates_failed_at, self._rates_error = None, None

    # ---- the Provider protocol: a job's persist dir
    def persist_usage(self, job_id: int) -> tuple[int, int]:
        check_job_id(job_id)
        files = self._persist_files(job_id)
        return len(files), sum(f.size for f in files)

    def persist_manifest(self, job_id: int) -> list[PersistFile]:
        check_job_id(job_id)
        root = self._persist_root(job_id)
        return [PersistFile(str(relative_persist_path(f.path, root)), f.size, f.mtime)
                for f in self._persist_files(job_id)]

    def download_persist(self, job_id: int, dest: Path) -> tuple[int, int]:
        """See `Provider.download_persist`. What lands on disk is counted from the disk, not
        copied from the remote listing: the caller compares `persist_usage`'s counts with this
        method's before it deletes the only copy, and that comparison proves nothing if both
        numbers trace back to the same listing. A file shorter than its listing raises."""
        check_job_id(job_id)
        files = self._persist_files(job_id)
        if not files:
            return 0, 0
        root = self._persist_root(job_id)
        dest = Path(dest)
        dest.mkdir(parents=True, exist_ok=True)
        total = 0
        for entry in files:
            out = dest.joinpath(*relative_persist_path(entry.path, root).parts)
            out.parent.mkdir(parents=True, exist_ok=True)
            self._download_file(entry.path, out)
            written = out.stat().st_size
            if written != entry.size:
                raise RuntimeError(
                    f"job {job_id}'s {entry.path!r} wrote {written} byte(s) but the provider "
                    f"listed {entry.size}; refusing to hand back a count the caller would trust "
                    "before deleting the only copy")
            total += written
        return len(files), total

    def delete_persist_files(self, job_id: int, files: list[PersistFile]) -> None:
        """See `Provider.delete_persist_files`. Every path is checked to stay inside the job's
        own dir before the provider is asked to delete it."""
        check_job_id(job_id)
        root = self._persist_root(job_id)
        paths = [f"{root}/{relative_persist_path(f'{root}/{f.path}', root)}" for f in files]
        self._delete_paths(job_id, paths)

    def delete_persist(self, job_id: int) -> None:
        check_job_id(job_id)
        self._delete_persist(job_id)

    # ---- housekeeping
    def _prune(self) -> None:
        """Drop the oldest finished attempts. Their threads are gone and their buffers have been
        trimmed to whatever the pump had not read, so this is tidiness rather than a leak."""
        with self._lock:
            dead = [h for h, b in self._boxes.items()
                    if b.finished() and (b.thread is None or not b.thread.is_alive())]
            for handle in dead[:max(0, len(dead) - MAX_DEAD_BOXES)]:
                self._boxes.pop(handle, None)

    def close(self) -> None:
        """Stop following every attempt. The remote attempts are left running: a pasard that
        restarts re-attaches to them, and ending them here would burn the work.

        One deadline for all the joins rather than one each, because a watcher parked inside a
        slow start call cannot notice `_closing` at all, and waiting out each of those in turn
        is what turns a systemd stop into a SIGKILL. The budget is real time, not the injected
        clock: a shutdown has to finish even for a caller that froze the clock.
        """
        with self._lock:
            self._closing = True
            boxes, rates_thread = list(self._boxes.values()), self._rates_thread
        for box in boxes:
            # Output readers blocked on a stream that has gone quiet cannot be joined. What
            # close() can do is make sure such a reader writes nowhere, rather than growing a
            # buffer nobody will ever read from again.
            with box.lock:
                box.dropped = True
        deadline = time.monotonic() + JOIN_TIMEOUT
        for thread in [box.thread for box in boxes] + [rates_thread]:
            if thread is not None:
                thread.join(max(0.0, deadline - time.monotonic()))


def pasar_job_source() -> str:
    """The wrapper's own package, injected into every attempt so it can report its exit status
    whatever the job's lockfile happens to depend on."""
    spec = importlib.util.find_spec("pasar_job")
    if spec is None or not spec.origin:
        raise RuntimeError("pasar_job is not importable, so no cloud attempt could report its "
                           "own exit status; install it alongside pasar")
    return str(Path(spec.origin).parent)


def check_job_id(job_id: object) -> None:
    """A job_id that is not a positive int must never reach a recursive delete: stringified,
    an empty, negative or otherwise wrong value could land on or above the volume root, or on
    someone else's job. `bool` is an `int` subclass, so it is rejected by type, not just range."""
    if type(job_id) is not int or job_id <= 0:
        raise ValueError(f"not a job id: {job_id!r}")


def relative_persist_path(path: str, root: str) -> PurePosixPath:
    """`path`, made relative to `root`, refusing anything that would land outside a caller's
    `dest` once joined onto it. `PurePosixPath.relative_to` only checks that `path` starts with
    `root`'s components; it does not normalise `..`, so a listing entry like `1/../../x` would
    otherwise pass straight through and write outside the destination directory."""
    rel = PurePosixPath(path).relative_to(root)
    if rel.is_absolute() or ".." in rel.parts or not rel.parts:
        raise ValueError(f"refusing to write {path!r}: outside its job's persist directory")
    return rel
