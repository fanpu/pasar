"""The scheduler daemon: owns the job store and turns decisions into launches and stops."""

import base64
import json
import logging
import os
import shutil
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from pasar import cpu, gitinfo, modal_accounts
from pasar.budgets import AgentBudgets, Passcode, grace_cost, normal_name
from pasar.cloud.base import AccountUnusable, Credit, GpuRow, parse_gpu, price_list
from pasar.cloud.bundle import Bundle, BundleError, EnvSpec, build_bundle, check_platform
from pasar.cloud.cost import Ledger, estimate, hourly_rate
from pasar.cloud.executor import CloudExecutor, parse_unit
from pasar.cloud.group import choose, credit_budget, headroom, shortfall
from pasar.cloud.lane import CloudDecision, CloudQueued, decide_cloud
from pasar.cloud.pace import needs_more_time as _needs_more_time
from pasar.config import CloudTarget, Config
from pasar.db import Store
from pasar.diagnose import diagnose
from pasar.eta import remaining_time
from pasar.events import read_new, restart_cost, wasted_work
from pasar.executor.base import CloudLaunchInfo, Executor, LaunchError, LaunchRequest, UnitState
from pasar.memory import pool_size, reservation
from pasar.models import (
    TERMINAL,
    Attempt,
    EndKind,
    Job,
    JobSpec,
    State,
    command_shape,
    default_name,
)
from pasar.projection import MIN_REMAINING
from pasar.scheduler import Decision, Queued, Running, decide, order_queue
from pasar.units import fmt_duration, fmt_gib
from pasar.watchdog import MachineSample, Watchdog

log = logging.getLogger(__name__)

UNSET = object()
LOG_TAIL_LINES = 50
ACTIVE = (State.RUNNING, State.STOPPING)
LOCAL = "local"
_BASE_ENV_KEYS = ("PATH", "HOME", "USER", "LANG", "SHELL")
PAUSE_LIMIT = 5  # times a cloud job may run out of its approved time before it must be resubmitted
PRICE_TOLERANCE = 1e-6  # dollars of float noise, which is not a price rise
JOB_CAP_FLOOR = 0.01  # dollars: less than a cent left under a job's lifetime cap is nothing left
CLOUD_RATE_TTL = 10  # seconds a target's price list is reused before the provider is asked again
# Seconds a provider's own credit figure is reused before it is read again. It moves by the
# minute at most, and a read is a billing API call: not worth one per tick.
CLOUD_CREDIT_TTL = 600
CLOUD_STORED_TTL = 60  # seconds between readings of what a target's bucket holds
STORAGE_MARGIN = 1.25  # room kept over what similar jobs wrote, or over a job past its estimate
EXTENSION_MARGIN = 1.1  # buffer added to a projected overrun so one extension does not get
                        # immediately re-flagged by ordinary noise in the next progress report
USAGE_HISTORY = 1800  # samples per job (an hour at the default 2s tick), current attempt only
RECENT = 86400  # matches api.RECENT: usage_history for jobs finished longer ago than this is dropped
# Automatic pulls of one job before pasard stops trying and leaves it to a person. Each failed
# try may leave a full-size staging copy behind, so this is also what bounds those.
AUTO_PULL_TRIES = 3
# Seconds after a cloud job finished before its automatic pull may start. Its mounts commit in
# the background, so the last checkpoint an attempt wrote can reach the volume after the sandbox
# has already ended; listing the volume at once would pull everything but that. A manual pull
# does not wait: whoever asks for one has chosen when, and deleting by manifest keeps whatever
# lands late either way (see `Daemon.pull`).
PULL_SETTLE = 120
# An attempt's `reason` when its account refused to start it before any sandbox existed (see
# `AccountUnusable`): it never ran, so it spent nothing and left no checkpoint behind.
ACCOUNT_UNUSABLE = "account_unusable"


class NotFound(Exception):
    pass


class Conflict(Exception):
    pass


class PullSkipped(Conflict):
    """A pull that measured what it would fetch and chose not to: not enough room on the
    destination filesystem, or more than `pull_max`. Nothing was downloaded or deleted."""


def _write_private(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chmod(path, 0o600)


def _tail(path: Path, lines: int) -> str:
    if not path.exists():
        return ""
    with path.open("rb") as f:
        f.seek(max(0, path.stat().st_size - 64 * 1024))
        text = f.read().decode("utf-8", errors="replace")
    return "\n".join(text.splitlines()[-lines:])


def _separator(n: int, now: float, prev: Attempt | None) -> str:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
    why = f" · after {prev.end_kind}" if prev and prev.end_kind else ""
    return f"──── attempt {n} · {stamp}{why} ────\n"


def _disk_manifest(dest: Path) -> dict[str, int]:
    """Each file actually sitting under `dest` right now, by its `/`-separated path relative to
    `dest`, with its size. What `pull` verifies a download against is this, walked fresh, and
    not the provider's own return value — see `Daemon.pull` — and file by file rather than as
    totals, since the manifest it is checked against is exactly what the pull then deletes."""
    return {p.relative_to(dest).as_posix(): p.stat().st_size
            for p in dest.rglob("*") if p.is_file()}


def _free_space(dest: Path) -> int:
    """Free bytes on the filesystem `dest` would be written to. `dest` itself usually does not
    exist yet (a pull creates it), so this asks about its nearest ancestor that does."""
    p = Path(dest).absolute()
    while not p.exists():
        p = p.parent
    return shutil.disk_usage(p).free


def _in_thread(work) -> None:
    """Run `work` on its own daemon thread: the default background seam. A daemon thread dies
    with pasard rather than holding up its exit, which leaves a pull cut short exactly as one
    that failed — nothing deleted at the provider — for housekeep's retry to pick up. Only
    ever one at a time, for pulls and sweeps alike: see `_enqueue`."""
    threading.Thread(target=work, name="pasar-pull", daemon=True).start()


class Daemon:
    def __init__(self, cfg: Config, store: Store, executor: Executor | None, probe, data_dir: Path,
                 clock=time.time, metrics=None, providers: dict | None = None,
                 platform_check=check_platform, background=_in_thread):
        # A cloud host can run the scheduler without a local GPU or a systemd session.
        if (executor is None) != (probe is None):
            raise ValueError("a local GPU executor and its probe must be configured together")
        if LOCAL in cfg.clouds:
            raise ValueError("cloud target 'local' is reserved for the local GPU")
        self.cfg = cfg
        self.store = store
        self.executor = executor
        self.probe = probe
        self.data_dir = Path(data_dir)
        self.clock = clock
        self.metrics = metrics
        self.watchdog = Watchdog(cfg)
        self.sample = MachineSample(0, 0, 0.0)
        self.pool = 0
        self.gpu: dict[int, int] = {}
        self.external = 0
        self.usage: dict[int, int] = {}
        self.usage_history: dict[int, deque[tuple[float, int]]] = {}
        self.units: dict[int, UnitState] = {}
        self.cloud_units: dict[int, UnitState] = {}
        self.oom_killed: set[int] = set()
        self.decision = Decision()
        self.cloud_decisions: dict[str, CloudDecision] = {}
        self.ledger = Ledger(store, clock)
        self.budgets = AgentBudgets(store, clock)
        self.passcode = Passcode(store, clock)
        self._rates: dict[str, tuple[float, dict]] = {}
        # Each target's own credit figure from its provider, as (read at, Credit or None for
        # unknown), and the targets being read right now, under `_credit_lock`: a read is a
        # network call and runs on `credit_background`, never on the tick. A seam of its own
        # rather than `background`, which tests replace to hold pulls back.
        self._credit: dict[str, tuple[float, Credit | None]] = {}
        self._credit_reading: set[str] = set()
        # What each storage-limited target's bucket holds, as (read started at, the jobs active
        # then, bytes by job id or None for unknown), and the targets being read, under
        # `_credit_lock` and off the tick like the credit figures.
        self._stored: dict[str, tuple[float, set[int], dict[int, int] | None]] = {}
        self._stored_reading: set[str] = set()
        # Completed cloud jobs as (kind, estimated seconds), which never change, for
        # `storage_need`: it runs for every waiting job each time the dashboard refreshes.
        self._finished_kinds: dict[int, tuple[tuple, int]] = {}
        self._last_account: dict[str, str] = {}
        self._credit_lock = threading.Lock()
        self.credit_background = background
        # Injectable because it shells out to uv: tests hand in a stub rather than pay for a
        # real resolve on every cloud submit.
        self.platform_check = platform_check
        self._platform_checked: set[str] = set()
        # (job id, which deadline) pairs already warned about as unpriceable: the deadlines are
        # recomputed on every poll, and one warning per job says all there is to say.
        self._unpriced_warned: set[tuple[int, str]] = set()
        self.executors: dict[str, Executor] = {} if executor is None else {LOCAL: executor}
        for name, target in cfg.clouds.items():
            provider = (providers or {}).get(name)
            if provider is None:
                log.warning("cloud target %s has no provider: jobs cannot be submitted to it", name)
                continue
            self.executors[name] = CloudExecutor(provider, target, store, clock, self.job_dir)
        self.version = 0
        # A job being pulled right now, guarded by this lock: a pull deletes the only copy of a
        # job's data once it has verified the local one, and a second pull racing the first would
        # see the same "still there" persist dir and could delete out from under a download that
        # has not finished yet, or double-delete an already-gone one. Held only for the duration
        # of one `pull()` call, never across a tick.
        self._pulling: set[int] = set()
        self._pull_lock = threading.Lock()
        # Automatic pulls and retention sweeps waiting or running, under the same lock:
        # `_pull_order` is the queue the one worker drains (each entry a job and what to do with
        # it), `_pull_queued` every job in it or being worked on by it (what keeps housekeep from
        # queueing a job twice), `_pull_worker` whether that worker is up. `_sweeping` is a job
        # whose persist dir the sweep is deleting right now, which a manual pull must not start
        # on, as `_pulling` is one a sweep must not.
        self._pull_order: deque[tuple[int, Callable[[int], None]]] = deque()
        self._pull_queued: set[int] = set()
        self._pull_worker = False
        self._sweeping: set[int] = set()
        # Where slow work goes so it never runs on the tick: a multi-GiB fetch inline in
        # `_finish` would stall the loop that serves the web UI. Injectable so tests run it on
        # their own thread, deterministically. So is the free-space probe, so a test can pretend
        # a disk is full without filling one.
        self.background = background
        self.disk_free = _free_space
        # Automatic pulls waiting out `PULL_SETTLE`: job -> when it is due, under `_pull_lock`.
        # Each tick hands the due ones to the worker (`_release_settled`); memory only, since
        # the housekeep a restarted pasard runs first defers them again from the database.
        # An attribute rather than the bare constant so a test can make every pull due at once.
        self._pull_due: dict[int, float] = {}
        self.pull_settle = PULL_SETTLE
        # Waiting jobs of a configured target whose provider failed to start, already told
        # about: `_drop_unreachable` leaves them where they are and says so once each.
        self._stranded: set[int] = set()
        # The per-account Modal cap, shared with every other launcher on this host: each target's
        # account directory (None where there is no cap to take), the lease each live Modal job
        # holds, and the ticket each approved job waiting on its account holds.
        self._modal_dirs: dict[str, Path | None] = {}
        self._modal_leases: dict[int, modal_accounts.Slot] = {}
        self._modal_tickets: dict[int, object] = {}

    # ---- helpers
    def job_dir(self, job_id: int) -> Path:
        return self.data_dir / "jobs" / str(job_id)

    def _executor(self, job: Job) -> Executor:
        ex = self.executors.get(job.spec.target)
        if ex is None:
            raise Conflict(f"job {job.id} runs on {job.spec.target}, which is not configured")
        return ex

    def _cloud_executors(self) -> list[tuple[str, CloudExecutor]]:
        return [(n, e) for n, e in self.executors.items() if isinstance(e, CloudExecutor)]

    @staticmethod
    def _is_cloud(job: Job) -> bool:
        return job.spec.target != LOCAL

    def job(self, job_id: int) -> Job:
        job = self.store.get_job(job_id)
        if job is None:
            raise NotFound(f"no job {job_id}")
        return job

    def limit(self, job: Job) -> int:
        """What a job holds while running. Whole-GPU jobs take whatever isn't used outside
        pasar (not the raw pool) so a foreign GPU process doesn't block them forever."""
        if job.spec.mem_request is None:
            return max(0, self.pool - self.external)
        return reservation(job.spec.mem_request, self.pool, self.cfg)

    def _retry_state(self, job: Job) -> tuple[State, int]:
        """Retry if attempts remain, otherwise the job's terminal state."""
        if job.retries_used < job.spec.retries:
            return State.QUEUED, job.retries_used + 1
        return State.FAILED, job.retries_used

    def changed(self) -> None:
        self.version += 1

    def _validate_spec(self, spec: JobSpec) -> None:
        """Field-level checks shared by submit and restart. Needs self.pool sampled first for
        the memory-request check."""
        if spec.target == LOCAL and self.executor is None:
            raise ValueError("this host has no local GPU scheduler; use --on with a configured "
                             "GPU machine or cloud target")
        if not spec.command.strip():
            raise ValueError("command is empty")
        if spec.est_runtime <= 0:
            raise ValueError("estimated runtime must be positive")
        if spec.bid < 0 or spec.grace < 0 or spec.retries < 0:
            raise ValueError("bid, grace and retries must not be negative")
        if spec.mem_request is not None:
            if spec.mem_request <= 0:
                raise ValueError("memory request must be positive")
            if reservation(spec.mem_request, self.pool, self.cfg) > self.pool:
                raise ValueError(f"requests more than the whole pool ({fmt_gib(self.pool)}); "
                                 "omit the memory request to take the whole GPU")

    # ---- cloud helpers
    def cloud_rates(self, target: CloudTarget) -> dict:
        """Live prices, with anything the operator pinned in the config on top, each GPU under
        every spelling of its name (`price_list`): a pinned rate is the effective one under
        whichever name `--gpu` or `pasar cloud` uses for that GPU. Public: the API and CLI read
        it too (`GET /api/cloud`), not just pricing done here.

        Memoised per target for `CLOUD_RATE_TTL` seconds, because almost everything about a cloud
        job is priced on demand rather than stored: a job view prices a capped job twice and every
        tick prices each running capped job again, so `pasar ls` over twenty of them was forty
        provider round-trips inside one two-second tick. A provider's price list moves on the
        order of days, so a few seconds of staleness costs nothing, and holding one answer for a
        few ticks also stops a momentary blip in a rate from moving a running attempt's
        enforcement deadline for exactly one tick and back.

        A failure is cached too, so a provider that is down is asked once every few seconds
        rather than once per job per tick — but only from a provider that has produced its first
        price list (`Provider.rates_ready`). Before that, an empty table is only "not loaded
        yet", and holding it for the TTL would have this pasard read "can't price it" for ten
        seconds after the table had landed; a provider answers `rates()` from memory, so asking
        again on every call until then costs nothing."""
        now = self.clock()
        cached = self._rates.get(target.name)
        if cached is not None and now - cached[0] < CLOUD_RATE_TTL:
            rates = dict(cached[1])
        else:
            ex = self.executors.get(target.name)
            rates = {}
            # Asked before the rates, not after: a table that lands in between is then one call
            # late, never an empty one held as if it were the provider's answer.
            loading = self._rates_loading(target.name)
            if ex is not None:
                try:
                    rates = dict(ex.provider.rates())
                except Exception:
                    log.exception("%s could not report its rates", target.name)
            if not loading:
                self._rates[target.name] = (now, dict(rates))
        ex = self.executors.get(target.name)
        names = getattr(ex.provider, "gpu_names", {}) if isinstance(ex, CloudExecutor) else {}
        return price_list(rates, target.rates, names)

    def _rates_loading(self, name: str) -> bool:
        """True while account `name`'s provider has not produced its first price list yet
        (`Provider.rates_ready`): what it cannot price then says nothing about the account. False
        for a name with no provider here, which is `_unreachable`'s question, not this one."""
        ex = self.executors.get(name)
        if not isinstance(ex, CloudExecutor):
            return False
        try:
            return not ex.provider.rates_ready()
        except Exception:
            log.exception("%s could not say whether its rates have loaded", name)
            return False

    def _rates_failure(self, name: str) -> str | None:
        """Why account `name`'s price list has failed to load, while it keeps failing
        (`Provider.rates_error`); None when it has not, or cannot say."""
        ex = self.executors.get(name)
        if not isinstance(ex, CloudExecutor):
            return None
        try:
            return getattr(ex.provider, "rates_error", lambda: None)()
        except Exception:
            log.exception("%s could not say why its rates failed to load", name)
            return None

    def _no_table(self, name: str) -> str:
        """What to add to "no price" when that is because `name`'s price list failed to load."""
        err = self._rates_failure(name)
        return f" (its price list failed to load: {err})" if err else ""

    def _still_loading(self, names: list[str]) -> str:
        """Why a submit that needs prices `names` have not loaded yet is refused: still loading,
        or failing to load so far, with the last error, which no amount of trying again in a
        few seconds fixes."""
        failed = {n: err for n in names if (err := self._rates_failure(n))}
        pending = [n for n in names if n not in failed]
        parts = []
        if failed:
            errors = "; ".join(f"{n}: {err}" for n, err in failed.items())
            parts.append(f"prices for {', '.join(failed)} have failed to load ({errors}); pasard "
                         "keeps retrying, but see its log for what is wrong")
        if pending:
            parts.append(f"prices for {', '.join(pending)} are still loading on this pasard (it "
                         "fetches them when it starts); try again in a few seconds")
        return "; ".join(parts)

    def cloud_credit(self, target: CloudTarget) -> Credit | None:
        """What `target`'s provider says the account has used this billing cycle, or None when
        it cannot say — a provider without `caps.credit`, a read not made yet or that failed, or
        a figure for a cycle that has since ended. Only targets without credits_only
        can fall back to the ledger alone.

        Never a network call. Answered from memory; a figure older than `CLOUD_CREDIT_TTL` (or
        from a cycle that has ended) starts a fresh read on `credit_background` and is served,
        or not, in the meantime. A failed read is cached like any other, as unknown, so a
        billing API that is down is asked once per TTL rather than once per tick."""
        if self._credit_provider(target.name) is None:
            return None
        now = self.clock()
        with self._credit_lock:
            cached = self._credit.get(target.name)
        # A figure read before its cycle ended is re-read at once; one read after it (a clock
        # that disagrees with the provider's) waits out the TTL like any other, rather than
        # costing a billing call every tick.
        if cached is None or now - cached[0] >= CLOUD_CREDIT_TTL or (
                cached[1] is not None and cached[0] < cached[1].cycle_end <= now):
            self._read_credit(target.name)
        cached = self.cached_credit(target)
        return cached[1] if cached else None

    def cached_credit(self, target: CloudTarget) -> tuple[float, Credit] | None:
        """The figure `cloud_credit` would serve for `target`, with the time it was read, or
        None when it would serve none. Memory only, and never starts a read: for views, which
        show what pasard already knows and must not be what sets off a billing call. The tick
        keeps the figure fresh (`CLOUD_CREDIT_TTL`)."""
        if self._credit_provider(target.name) is None:
            return None
        with self._credit_lock:
            cached = self._credit.get(target.name)
        now = self.clock()
        if cached is None or cached[1] is None or now >= cached[1].cycle_end:
            return None
        if target.credits_only and (not 0 <= now - cached[0] < CLOUD_CREDIT_TTL
                                    or not cached[1].cycle_start <= now < cached[1].cycle_end):
            return None
        return cached[0], cached[1]

    def _credit_issue(self, target: CloudTarget, credit: Credit | None) -> str | None:
        if credit is None:
            with self._credit_lock:
                if target.name in self._credit_reading:
                    return "credit balance is still loading, try again in a few seconds"
            return "no current credit balance available from the provider"
        if credit.exhausted:
            return "provider reports no remaining credit"
        return self._health(target.name)

    def _require_credit(self, target: CloudTarget, needed: float, *, exclude: int = 0,
                        replacing: bool = False) -> None:
        """Hold the requested amount alongside prior jobs, including pending approvals.
        For an extension, needed already includes all running jobs at the new commitment."""
        if not target.credits_only:
            return
        credit = self.cloud_credit(target)
        if issue := self._credit_issue(target, credit):
            raise Conflict(f"{target.name}: {issue}")
        waiting = self._waiting_claims(exclude).get(target.name, 0.0)
        committed = 0.0 if replacing else self.ledger.committed(target.name)
        left = max(0.0, credit_budget(self.ledger, target, credit) - committed - waiting)
        if not 0 < needed <= left:
            raise Conflict(f"{target.name} needs ${needed:.2f}, only ${left:.2f} in credit "
                           "remains after other reservations")

    def _storage(self, target: CloudTarget) -> tuple[float, dict[int, int]]:
        """(bytes free for new jobs, bytes stored by job id) on a storage-limited target. Each
        running job is counted at all it is expected to write (`storage_need`). A
        bucket not read recently has nothing free: jobs wait rather than risk filling it.

        Never a network call: a stale figure starts a fresh read on `credit_background`."""
        now, name = self.clock(), target.name
        with self._credit_lock:
            cached = self._stored.get(name)
        if cached is None or now - cached[0] >= CLOUD_STORED_TTL:
            self._read_stored(name)
            with self._credit_lock:
                cached = self._stored.get(name)
        if cached is None or cached[2] is None or now - cached[0] >= 2 * CLOUD_STORED_TTL:
            return float("-inf"), {}
        _, then, sizes = cached
        # A job that has ended since the reading may have written more after it.
        writing = then | self._active_on(name)
        held = {j: self._storage_reserved(self.job(j), target, sizes.get(j, 0)) for j in writing}
        return target.storage_limit - sum({**sizes, **held}.values()), sizes

    def storage_need(self, job: Job, target: CloudTarget) -> tuple[int, str]:
        """(bytes `job` is expected to leave at `target`, where that figure is from): what its
        submitter said (`submitted`), else the most that finished runs of the same command and tags
        left there, longer runs in proportion and with a margin (`similar`), else the target's
        `storage_per_job` (`default`)."""
        if job.spec.storage is not None:
            return job.spec.storage, "submitted"
        with self._credit_lock:
            cached = self._stored.get(target.name)
        now_there = (cached[2] if cached else None) or {}
        measured = self.store.measured_remote()
        kind = self._kind(job)
        most = 0.0
        for past_id in measured.keys() | now_there.keys():
            past = self._finished_kinds.get(past_id)
            if past is None:
                past_job = self.store.get_job(past_id)
                if past_job is None or past_job.state != State.COMPLETED:
                    continue
                past = self._finished_kinds[past_id] = (self._kind(past_job),
                                                        max(1, past_job.spec.est_runtime))
            if past[0] == kind:
                left = max(measured.get(past_id, 0), now_there.get(past_id, 0))
                most = max(most, left * max(1.0, job.spec.est_runtime / past[1]))
        if not most:
            return target.storage_per_job, "default"
        return min(int(most * STORAGE_MARGIN), target.storage_limit), "similar"

    @staticmethod
    def _kind(job: Job) -> tuple:
        return job.spec.target, frozenset(job.spec.tags), command_shape(job.spec.command)

    def _storage_reserved(self, job: Job, target: CloudTarget, stored: int) -> int:
        """`storage_need`, or more for a job that has already written past it."""
        need, _ = self.storage_need(job, target)
        return need if stored <= need else min(int(stored * STORAGE_MARGIN),
                                               max(stored, target.storage_limit))

    def _active_on(self, name: str) -> set[int]:
        return {j.id for j in self.store.list_jobs(ACTIVE) if j.spec.target == name}

    def _read_stored(self, name: str) -> None:
        """Start one fresh reading of `name`'s bucket off the tick, unless one is under way."""
        provider = self.executors[name].provider
        with self._credit_lock:
            if name in self._stored_reading:
                return
            self._stored_reading.add(name)
        started, active = self.clock(), self._active_on(name)

        def read() -> None:
            try:
                sizes = provider.stored()
            except Exception:
                log.exception("%s could not report what it stores", name)
                sizes = None
            with self._credit_lock:
                self._stored[name] = (started, active, sizes)
                self._stored_reading.discard(name)

        try:
            self.credit_background(read)
        except Exception:
            with self._credit_lock:
                self._stored_reading.discard(name)
            raise

    def _credit_named(self, name: str) -> Credit | None:
        target = self.cfg.clouds.get(name)
        return None if target is None else self.cloud_credit(target)

    def _credit_provider(self, name: str):
        ex = self.executors.get(name)
        if isinstance(ex, CloudExecutor) and getattr(ex.provider.caps, "credit", False):
            return ex.provider
        return None

    def _read_credit(self, name: str) -> None:
        """Start one fresh read of `name`'s credit off the tick, unless one is under way."""
        provider = self._credit_provider(name)
        if provider is None:
            return
        with self._credit_lock:
            if name in self._credit_reading:
                return
            self._credit_reading.add(name)

        def read() -> None:
            try:
                credit = provider.credit()
            except Exception:
                log.exception("%s could not report its credit", name)
                credit = None
            with self._credit_lock:
                self._credit[name] = (self.clock(), credit)
                self._credit_reading.discard(name)

        try:
            self.credit_background(read)
        except Exception:
            with self._credit_lock:
                self._credit_reading.discard(name)
            log.exception("could not start reading %s's credit", name)

    def _hourly(self, target: CloudTarget, gpu: str) -> float:
        """Dollars per hour for one attempt of `gpu` on `target`, at today's rates."""
        kind, count = parse_gpu(gpu)
        return hourly_rate(self.cloud_rates(target), kind, count)

    def cloud_gpus(self, target: CloudTarget) -> list[GpuRow]:
        """This target's GPUs as clean rows — name as `--gpu` accepts it, live $/hour, memory in
        GB — one per real GPU, cheapest first. Public for the same reason `cloud_rates` is: the
        API and CLI read it too (`GET /api/cloud`, `pasar cloud`), and so does `_over_job_cap`.

        Built from `cloud_rates(target)`, the same cached, already-merged (config overrides
        included) price list a caller of `cloud_gpus` has usually just priced something against
        — never a fresh `provider.rates()` call of this method's own. `Provider.gpus()` is pure
        for exactly this reason: a `pasar cloud`/`GET /api/cloud` request that calls both
        `cloud_rates` and `cloud_gpus` for the same target must cost at most the one provider
        round-trip `cloud_rates` already makes, not two."""
        ex = self.executors.get(target.name)
        if ex is None:
            return []
        try:
            return ex.provider.gpus(self.cloud_rates(target))
        except Exception:
            log.exception("%s could not list its GPUs", target.name)
            return []

    def _cost(self, target: CloudTarget, gpu: str, seconds: float) -> float:
        return estimate(self._hourly(target, gpu), seconds)

    def _pricing_attempt(self, job: Job) -> int:
        """The attempt a price for `job` is about: the one running now, if there is one, and
        otherwise the next one an approval would buy."""
        att = self.store.current_attempt(job.id)
        if att is None:
            return 1
        return att.n if att.end_time is None else att.n + 1

    def _job_left(self, job: Job, target: CloudTarget, attempt: int | None = None) -> float:
        """Dollars `job` may still spend under its target's `max_job_cost`, from the point of view
        of `attempt` (by default the running or next one): the cap less what every *other*
        attempt has spent or still holds (`Ledger.job_spent`), never below zero. An attempt's own
        reservation is left out because it is the thing being sized, not a prior claim on it."""
        n = self._pricing_attempt(job) if attempt is None else attempt
        return max(0.0, target.max_job_cost - self.ledger.job_spent(job.id, excluding=n))

    def _attempt_cap(self, job: Job, target: CloudTarget, attempt: int | None = None) -> float:
        """The dollars one attempt may spend: what is left of the job's lifetime cap, or the
        submitter's `--max-cost` when that is lower. `--max-cost` alone bounds one attempt, so a
        job paused five times could spend it five times over; the lifetime cap is what closes
        that, and it goes through the same money-to-time machinery `--max-cost` always did
        (`_ceiling`, `_approved_seconds`, `_attempt_seconds`, `_extend`) rather than a second
        path beside it, so that it pauses a job exactly the way running out of `--max-cost`
        does."""
        left = self._job_left(job, target, attempt)
        return left if job.spec.max_cost is None else min(job.spec.max_cost, left)

    def _cap_binds(self, job: Job, target: CloudTarget, attempt: int | None = None) -> str:
        """Which dollar cap is the lower one for this attempt: `max_cost` or `job_cap`."""
        left = self._job_left(job, target, attempt)
        if job.spec.max_cost is not None and job.spec.max_cost <= left:
            return "max_cost"
        return "job_cap"

    def _at_job_cap(self, job: Job) -> bool:
        """True if `job`'s next attempt would have nothing left under its lifetime cap."""
        target = self.cfg.clouds.get(job.spec.target)
        return target is not None and self._job_left(job, target) < JOB_CAP_FLOOR

    def _cap_reached(self, job: Job, target: CloudTarget,
                     waiting_since: float | None = None) -> str:
        """Why a job with nothing left under its lifetime cap cannot run again, who can change
        that, and until when. It waits rather than fails: raising the cap and approving it again
        lets it carry on from its checkpoint. But only for `approval_ttl`, like any job waiting
        for approval (`_expire_awaiting`), so the message names the moment it is cancelled —
        from `waiting_since`, for a caller about to start that wait, else from the wait already
        under way. A resubmit is no way round the cap either: persist dirs are per job, so a new
        job starts over, and this one's checkpoint comes home by pull once it has ended."""
        since = job.queue_time if waiting_since is None else waiting_since
        expires = time.strftime("%Y-%m-%d %H:%M", time.localtime(since + target.approval_ttl))
        return (f"has spent ${self.ledger.job_spent(job.id):.2f} of the "
                f"${target.max_job_cost:.2f} one job may spend on {target.name} (max_job_cost), "
                "so it waits here until that limit is raised, which is done by the user in "
                "pasard's config, not by an agent. Approve it again once it has been raised, "
                f"before {expires}: unapproved by then, it is cancelled (approval_ttl, "
                f"{fmt_duration(target.approval_ttl)}). Submitting it again instead starts over "
                "from scratch — a new job cannot resume from this one's checkpoint, which is "
                f"pulled home once this job has ended (automatically, or `pasar pull {job.id}`)")

    def _over_job_cap(self, spec: JobSpec, target: CloudTarget, rate: float, est: float) -> str:
        """The refusal for a submit whose estimate alone is past the job cap: the figures, the
        GPUs on the same target whose estimate for the same run would fit (from the live rates,
        priciest first, since that is usually the nearest to what was asked for), and who may
        raise the limit. A shorter `--time` is deliberately not offered: the estimate is meant to
        be honest, and the cap covers every later attempt anyway.

        Walks `cloud_gpus`, not the raw rate keys: the rate map aliases one GPU under several
        spellings (dashes and underscores, and a couple that don't match at all — see
        `modal_provider.GPU_NAMES`), and suggesting the same physical GPU twice under two names
        would waste the one line a person or agent actually reads. `cloud_gpus` is what names
        each GPU the way the provider's own launch call and `pasar cloud` do, so the name
        suggested here is one that both prices and actually runs."""
        cap = target.max_job_cost
        kind, count = parse_gpu(spec.gpu)
        rates = self.cloud_rates(target)
        fits = []
        for row in self.cloud_gpus(target):
            if row.name.lower() == kind.lower():
                continue
            try:
                cost = estimate(hourly_rate(rates, row.name, count), spec.est_runtime)
            except KeyError:
                continue
            if cost <= cap + PRICE_TOLERANCE:
                fits.append((cost, row.name + (f":{count}" if count > 1 else "")))
        fits.sort(reverse=True)
        msg = (f"estimated cost ${est:.2f} ({fmt_duration(spec.est_runtime)} of {spec.gpu} at "
               f"${rate:.2f}/hour) is above the ${cap:.2f} one job may spend on {target.name} "
               "over its whole life (max_job_cost). ")
        if fits:
            msg += (f"GPUs on {target.name} whose estimate fits: "
                    + ", ".join(f"{gpu} (${cost:.2f})" for cost, gpu in fits) + ". ")
        else:
            msg += f"No GPU on {target.name} fits that run under it. "
        return msg + ("The limit is raised by the user, in pasard's config, not by an agent; "
                      "ask them rather than working around it")

    def cloud_window(self, job: Job) -> tuple[int, int] | None:
        """(approved, full) seconds of run time for `job`'s next cloud attempt: what one approval
        actually buys once its dollar caps (`--max-cost` and what is left of the job's lifetime
        cap) are taken into account, and what it would buy without them.
        `None` for a job whose target isn't configured. Public because a dollar cap is enforced as
        a shorter run (`_approved_seconds`), and somebody who capped dollars deserves to see the
        time it costs them rather than discover it when the job pauses."""
        target = self.cfg.clouds.get(job.spec.target)
        if target is None:
            return None
        return self._approved_seconds(job, target), self._window(job.spec, target)

    def cloud_estimate(self, job: Job) -> tuple[float, float] | None:
        """(estimated, max) dollars for `job`'s next cloud attempt at today's rates, or `None`
        if it cannot be priced right now (an unconfigured target, or a rate the provider or
        config is missing). Public so views can show a price before a job has ever been
        approved, and keep showing one after — `approve()` prices the same way at the moment it
        writes the approvals row, this just does it again, live, on demand."""
        target = self.cfg.clouds.get(job.spec.target)
        if target is None or not job.spec.gpu:
            return None
        try:
            est = self._cost(target, job.spec.gpu, job.spec.est_runtime)
            top = self._ceiling(target, job)
        except (KeyError, ValueError):
            return None
        return est, top

    def _ceiling(self, target: CloudTarget, job: Job) -> float:
        """The most one attempt can bill: the price of the run time the target would allow it
        (`_window`), or its dollar cap (`_attempt_cap`: the submitter's own `--max-cost`, or what
        is left of the job's lifetime cap), whichever is lower. This is a real ceiling and not
        just a number to show, because `_approved_seconds` stops the attempt at the moment the
        cap's dollars run out — the ceiling and the deadline are the same fact, priced two
        ways."""
        top = self._cost(target, job.spec.gpu, self._window(job.spec, target))
        return min(top, self._attempt_cap(job, target))

    @staticmethod
    def _window(spec: JobSpec, target: CloudTarget) -> int:
        """The run time the target itself allows one attempt: the estimate with room to be wrong,
        but never more than the target allows. The dollar caps narrow it further, in
        `_approved_seconds`; this is the unnarrowed figure, and the one a price rise is priced
        against, so that a cap never hides a rise."""
        return max(1, min(int(spec.est_runtime * target.timeout_factor), target.max_runtime))

    def _approved_seconds(self, job: Job, target: CloudTarget) -> int:
        """The run time one approval would buy at today's price: the target's window, cut short at
        the point where the attempt would have spent its dollar cap (`_attempt_cap`: its
        `--max-cost`, or what is left of the job's lifetime cap). What views quote for a job that
        has not started yet (`cloud_window`); once an attempt is running, `_attempt_seconds` is
        the figure `_pause_overdue` enforces, because by then there is an approvals row saying what
        was actually agreed to.

        A dollar cap has to become a time bound to mean anything. Stopping the attempt is the only
        power the daemon has over a running sandbox, so `cap / hourly rate` is the cap: past
        that instant the job is spending money nobody approved. A job stopped here pauses and comes
        back for approval like any other pause, which is the right answer to "you hit your cap".

        Priced from live rates each time it is asked rather than frozen at approval — as is the
        cap half of `_attempt_seconds`, for the same reason: a rate that rose shortens what the cap
        buys, which is what "never spend more than $X" means. A job that cannot be priced right now
        keeps the full window rather than being stopped on a missing rate — nothing launches
        without a price (`_launch_cloud`), and a wrong stop costs the job its progress."""
        window = self._window(job.spec, target)
        cap = self._attempt_cap(job, target)
        try:
            rate = self._hourly(target, job.spec.gpu)
        except (KeyError, ValueError):
            self._warn_unpriced(job.id, "window",
                                "job %s cannot be priced; holding it to the full approved window")
            return window
        self._unpriced_warned.discard((job.id, "window"))
        return max(1, min(window, int(cap / rate * 3600)))

    def _warn_unpriced(self, job_id: int, which: str, message: str) -> None:
        """Log `message` once for a job until it can be priced again."""
        if (job_id, which) not in self._unpriced_warned:
            self._unpriced_warned.add((job_id, which))
            log.warning(message, job_id)

    def _attempt_seconds(self, job: Job, att: Attempt, target: CloudTarget) -> float:
        """The run time this *running* attempt may still have, and so the deadline `_pause_overdue`
        stops it at: the lesser of two different promises.

        The **window** is frozen. It is this attempt's own approvals row (`max_cost / hourly_rate`,
        converted back to time), not `_approved_seconds` recomputed against today's rate, because
        it is the run time a person looked at and agreed to — it should not shrink or stretch as
        the market moves under them, and `extend` raises it by writing a new figure into that same
        row (`_extend`), which is exactly what this reads back.

        The **cap** is live. The attempt's dollar cap (`_attempt_cap`: `--max-cost`, or what the
        job's other attempts have left of its lifetime cap) is a promise about dollars, not about
        time: if the rate rises mid-run, the same cap buys fewer seconds, and enforcing the seconds
        it bought at yesterday's price would let the job bill straight past the figure its
        submitter set. So the cap is re-derived from today's rate on every tick and the attempt is
        held to whichever of the two is shorter. A rate that *falls* cannot buy back time beyond
        the frozen window, which is the asymmetry the two promises imply.

        Falls back to the full window for a job that cannot be priced right now (and to
        `_approved_seconds(job, target)` for a row missing a price, which `approve` no longer
        writes but older rows may still hold): a wrong stop costs the job its progress."""
        row = next((r for r in self.store.approvals(job.id) if r["attempt"] == att.n), None)
        if row is None or row["max_cost"] is None or not row["hourly_rate"]:
            return self._approved_seconds(job, target)
        window = row["max_cost"] / row["hourly_rate"] * 3600
        cap = self._attempt_cap(job, target, att.n)
        try:
            rate = self._hourly(target, job.spec.gpu)
        except (KeyError, ValueError):
            self._warn_unpriced(job.id, "approval", "job %s cannot be priced; holding it to the "
                                "run time its approval bought")
            return window
        self._unpriced_warned.discard((job.id, "approval"))
        return max(1.0, min(window, cap / rate * 3600))

    def needs_more_time(self, job: Job) -> float | None:
        """Extra seconds `job`'s own pace (see `pasar.cloud.pace.needs_more_time`) projects past
        its running attempt's approved ceiling, or `None` when there's nothing to flag — not a
        running cloud job, not enough of this attempt observed yet, or a projection that still
        fits. Public: `views.py` reads it for the job view and `pasar ls`/`show`, and `_extend`
        reads the same figure to size an extension, so the two can never disagree about whether
        (or by how much) a job is overrunning."""
        if not self._is_cloud(job) or job.state != State.RUNNING:
            return None
        target = self.cfg.clouds.get(job.spec.target)
        if target is None:
            return None
        att = self.store.current_attempt(job.id)
        if att is None:
            return None
        approved = self._attempt_seconds(job, att, target)
        return _needs_more_time(self.store, job, self.store.attempts(job.id), self.clock(),
                                approved)

    def _extend(self, job_id: int) -> Job:
        """Raise a running attempt's approved ceiling to cover the overrun its own pace projects,
        through the very same approvals row a first approval writes (`add_approval` replaces the
        row for `(job_id, attempt)`) — so `_over_the_approval`'s price-rise guard (keyed on
        `hourly_rate`) and `_pause_overdue`'s enforcement (keyed on `max_cost`, via
        `_attempt_seconds`) both keep reading one number per attempt, never two that could
        disagree.

        Repeatable: each call re-reads the attempt's *current* ceiling and today's pace, so a job
        extended once and still falling further behind can be extended again — nothing here caps
        how many times, only how far past `--max-cost` any single call may reach.

        Bounded by three ceilings, and refused rather than quietly trimmed when any of them binds,
        so nobody is told a job was extended when it was not:

        - the target's own `max_runtime`, which is the limit the sandbox itself is launched with
          (`_launch_cloud`): time past it cannot be run at any price, and a projection that asks
          for it is a job reporting nonsense, not a job that needs a bigger ceiling. Writing that
          figure into the approvals row would also hand `Ledger.committed()` an imaginary
          commitment and shut every other job on the target out of its budget.
        - the submitter's own `--max-cost`, and what is left of the job's lifetime cap
          (below).

        Refused past the submitter's own `--max-cost`: that figure is the hard financial limit
        they set at submit time, and an extension is a person granting more *time* on the strength
        of the job's own pace, not silently spending past a dollar figure nobody has revisited. A
        job whose cap is already what is binding its ceiling has nothing left to extend into — the
        message says so plainly and points at resubmitting with a higher cap instead of leaving
        the person to discover it when the extension appears to do nothing. The job's lifetime
        cap (`max_job_cost`) is refused the same way, with a message that says only the user may
        raise it.

        Refused past the target's own daily and monthly budgets (`_afford_extension`), which a
        first approval also has to clear on its way through the lane: a bigger commitment made
        here is money taken from every other job on the target, so it goes through the same gate.

        The ledger is told the same new ceiling (`ledger.record`, the same call `_launch_cloud`
        makes): a longer approved run is a bigger commitment, and the budget gate that reads
        `committed()` has to see it grow, or a job could be extended past what its target's daily
        or monthly budget would otherwise allow.

        The price is stated, not assumed. An extension commits at *today's* rate, which may not be
        the rate the first approval was made at — and unlike a launch, there is no price-rise guard
        to bounce it back, because the person is standing right here. So the job's summary and a
        `extended` machine event both name the rate being committed to, and say when it is above
        the one this attempt was approved at: agreeing to more hours is also agreeing to what an
        hour now costs."""
        job = self.job(job_id)
        if not self._is_cloud(job) or job.state != State.RUNNING:
            raise Conflict(f"job {job_id} is {job.state}, not a running cloud job, so there is "
                           "no running attempt to extend")
        target = self.cfg.clouds.get(job.spec.target)
        if target is None:
            raise Conflict(f"job {job_id} runs on {job.spec.target}, which is not configured")
        att = self.store.current_attempt(job_id)
        if att is None:
            raise Conflict(f"job {job_id} has no running attempt to extend")
        now = self.clock()
        was_rate = next((r["hourly_rate"] for r in self.store.approvals(job_id)
                         if r["attempt"] == att.n), None)
        approved = self._attempt_seconds(job, att, target)
        overrun = _needs_more_time(self.store, job, self.store.attempts(job_id), now, approved)
        if overrun is None:
            raise Conflict(f"job {job_id} is not projected to run past its approved time; "
                           "nothing to extend")
        try:
            rate = self._hourly(target, job.spec.gpu)
        except (KeyError, ValueError) as e:
            raise Conflict(f"job {job_id} cannot be priced right now, so it cannot be "
                           f"extended: {e}") from None
        new_seconds = approved + overrun * EXTENSION_MARGIN
        if new_seconds > target.max_runtime:
            raise Conflict(
                f"job {job_id}'s own pace needs {fmt_duration(new_seconds)} of run time, past the "
                f"{fmt_duration(target.max_runtime)} {target.name} allows any one attempt, so it "
                "cannot be extended that far — a projection that large usually means the job is "
                "barely moving or is misreporting its progress; submit it again with a longer "
                "--time estimate (and a checkpoint to resume from) rather than extending this "
                "attempt")
        new_cost = estimate(rate, new_seconds)
        if new_cost > self._attempt_cap(job, target, att.n) + PRICE_TOLERANCE:
            if self._cap_binds(job, target, att.n) == "max_cost":
                raise Conflict(
                    f"job {job_id} would need ${new_cost:.2f} to cover its current pace, above "
                    f"the ${job.spec.max_cost:.2f} --max-cost it was submitted with; that cap is "
                    "what is binding, so it cannot be extended past it — a person can raise it in the "
                    "web UI's dialog for this job (up to what max_job_cost leaves), or submit it "
                    "again with a higher --max-cost if it should be allowed to run longer")
            raise Conflict(
                f"job {job_id} would need ${new_cost:.2f} to cover its current pace, but only "
                f"${self._job_left(job, target, att.n):.2f} of the ${target.max_job_cost:.2f} "
                f"one job may spend on {target.name} (max_job_cost) is left for this attempt, so "
                "it cannot be extended that far; it will pause at its approved time. That limit "
                "is raised by the user, in pasard's config, not by an agent")
        self._afford_extension(target, job_id, att.n, new_cost)
        self.store.add_approval(job_id, att.n, now, new_cost, new_cost, rate)
        self.ledger.record(target.name, job_id, att.n, new_cost)
        note = (f"extended to {fmt_duration(new_seconds)} of run time, up to ${new_cost:.2f} at "
                f"${rate:.2f}/hour")
        if was_rate is not None and rate > was_rate + PRICE_TOLERANCE:
            note += f", above the ${was_rate:.2f}/hour it was approved at"
        self.store.add_machine_event(now, "extended", f"job {job_id} {note}")
        self.store.update_job(job_id, summary=note)
        self.changed()
        return self.job(job_id)

    def _afford_extension(self, target: CloudTarget, job_id: int, n: int, cost: float) -> None:
        """Refuse an extension the target's budgets cannot pay for.

        A first approval passes the same two budgets on its way through the lane
        (`decide_cloud`); without this, the second and much larger commitment would be the one
        that walked past them, quietly taking the room every other job on the target is held to.
        Approval can't override the budget, and neither can an extension.

        `committed(replacing=…)` prices this attempt at the new ceiling *instead of* the one it
        already promised, because an extension replaces that commitment rather than adding to it
        — adding the two would refuse extensions the budget could comfortably afford."""
        after = self.ledger.committed(target.name, replacing=(job_id, n, cost))
        self._require_credit(target, after, exclude=job_id, replacing=True)
        day = self.ledger.settled_day(target.name)
        month = self.ledger.settled_month(target.name)
        for total, spent, budget, period in ((day + after, day, target.daily_budget, "daily"),
                                             (month + after, month, target.monthly_budget,
                                              "monthly")):
            if total > budget + PRICE_TOLERANCE:
                raise Conflict(
                    f"extending job {job_id} to ${cost:.2f} would commit ${total:.2f} against "
                    f"{target.name}'s ${budget:.2f} {period} budget (${spent:.2f} already "
                    f"settled, ${after:.2f} committed by jobs still running), so it cannot be "
                    "extended that far — raise the budget, or let it pause at its approved time "
                    "and approve it again once there is room")

    def _check_platform(self, bundle: Bundle) -> None:
        """Refuse a submit whose lockfile cannot resolve for the cloud's architecture, before a
        GPU is rented for a job that could only ever have failed to build.

        Remembered per environment, because this shells out to uv and submit has to stay quick:
        the key is the hash of `pyproject.toml`, `uv.lock` and `.python-version`, so a sweep of
        twenty jobs over one lockfile pays for one resolve, and editing any of the three is a
        different key and gets checked again."""
        if bundle.env.key in self._platform_checked:
            return
        self.platform_check(bundle.root)
        self._platform_checked.add(bundle.env.key)

    def _write_bundle(self, d: Path, bundle: Bundle) -> None:
        (d / "bundle.json").write_text(json.dumps({
            "root": bundle.root, "rel_cwd": bundle.rel_cwd, "size": bundle.size,
            "key": bundle.env.key,
            "files": {n: base64.b64encode(b).decode() for n, b in bundle.env.files.items()},
        }))

    def _read_bundle(self, d: Path) -> Bundle:
        """The snapshot taken at submit, which every attempt of this job reuses: a cloud job runs
        the code as it was submitted, however long it waited for approval."""
        meta = json.loads((d / "bundle.json").read_text())
        files = {n: base64.b64decode(v) for n, v in meta["files"].items()}
        return Bundle(d / "bundle.tar", meta["root"], meta["rel_cwd"],
                      EnvSpec(files, meta["key"]), meta["size"])

    # ---- commands
    def submit(self, spec: JobSpec, budget: str | None = None) -> Job:
        if not Path(spec.cwd).is_dir():
            raise ValueError(f"working directory does not exist: {spec.cwd}")
        if budget is not None:
            return self._submit_from_budget(spec, budget)
        if spec.target != LOCAL:
            return self._submit_cloud(spec)
        if spec.storage is not None:
            raise ValueError("--storage is for cloud jobs")
        if not self.pool:
            self._sample_machine()
        self._validate_spec(spec)
        now = self.clock()
        commit, diff = gitinfo.capture(spec.cwd)
        stored = replace(spec, name=spec.name or default_name(spec.command), env=None)
        job_id = self.store.insert_job(stored, spec.bid, now, commit)
        d = self.job_dir(job_id)
        d.mkdir(parents=True, exist_ok=True)
        (d / "spec.json").write_text(stored.to_json())
        _write_private(d / "env.json", json.dumps(spec.env or {}))
        if diff:
            (d / "git.diff").write_text(diff)
        self.changed()
        return self.job(job_id)

    def _submit_from_budget(self, spec: JobSpec, name: str) -> Job:
        """Submit a cloud job against an agent budget, on one of the accounts that budget may
        draw from. It launches without a tap if the budget covers it, and otherwise waits for
        room in the budget or for a person, like any other cloud job."""
        budget = self.budgets.named(name)
        if budget is None:
            known = ", ".join(b["name"] for b in self.store.budgets() if self.budgets.active(b))
            raise ValueError(f"no budget named {name!r} (active: {known or 'none'}); a person "
                             "creates one on the web UI's Cloud card")
        if not self.budgets.active(budget):
            raise Conflict(f"budget {budget['name']} {self._ended(budget)}")
        accounts = budget["targets"]
        if spec.target == LOCAL:
            if len(accounts) > 1:
                raise ValueError(f"budget {budget['name']} covers several accounts; pick one with "
                                 f"--on: {', '.join(accounts)}")
            spec = replace(spec, target=accounts[0])
        in_group = {t.name for t in self.cfg.groups().get(spec.target, [])}
        if spec.target not in accounts and not in_group.intersection(accounts):
            raise ValueError(f"budget {budget['name']} does not cover {spec.target}; it covers "
                             f"{', '.join(accounts)}")
        job = self._submit_cloud(spec, accounts)
        self.store.add_budget_job(job.id, budget["id"])
        self._pay_from_budget(job, budget)
        return self.job(job.id)

    def _submit_cloud(self, spec: JobSpec, accounts: list[str] | None = None) -> Job:
        """A cloud job is checked, priced and packaged before it exists, so a mistake costs
        nothing, and lands awaiting a person's approval rather than in the queue. `accounts`
        limits which members of a group may be picked."""
        members = self.cfg.groups().get(spec.target)
        if members is not None:
            if accounts is not None:
                members = [t for t in members if t.name in accounts]
            spec = self._resolve_group(spec, members)
        else:
            spec = replace(spec, group="")  # only a resolved group may say it came from one
        target = self.cfg.clouds.get(spec.target)
        if target is None:
            known = ", ".join(sorted(self.cfg.clouds)) or "none configured"
            groups = ", ".join(sorted(self.cfg.groups()))
            raise ValueError(f"unknown cloud target {spec.target!r} (known targets: {known}"
                             + (f"; groups: {groups})" if groups else ")"))
        if spec.target not in self.executors:
            # Configured but unusable: saying "unknown" here would send someone to fix a config
            # file that is already right.
            raise ValueError(f"cloud target {spec.target!r} has no provider on this pasard, so "
                             "nothing can be submitted to it")
        if not spec.gpu:
            raise ValueError("a cloud job needs a gpu, e.g. --gpu H100 or --gpu H100:4")
        parse_gpu(spec.gpu)
        if spec.mem_request is not None:
            raise ValueError("--mem sizes a slice of the local GPU; a cloud job rents whole "
                             "GPUs, so use --gpu instead")
        if spec.retries:
            raise ValueError("--retries is not allowed for cloud jobs: every paid run is a "
                             "new submit, priced and approved again")
        if spec.preempt:
            raise ValueError("--preempt is for the local GPU; cloud jobs never stop one another")
        if spec.data:
            raise ValueError("--data is not wired up yet: a cloud job's input data has to "
                             "arrive with the provider work (e.g. a volume mount in the target's "
                             "config), not through pasar submit; leave it out for now")
        self._validate_spec(spec)
        try:
            rate = self._hourly(target, spec.gpu)
        except KeyError as e:
            if self._rates_loading(target.name):
                raise Conflict(self._still_loading([target.name])) from None
            raise ValueError(f"{spec.target} has no price for --gpu {spec.gpu}: {e}"
                             + self._no_table(target.name)) from None
        est = estimate(rate, spec.est_runtime)
        # The estimate, not the padded ceiling: a job expected to fit under the lifetime cap is
        # let in and held to it by a shorter window, the way `--max-cost` holds one attempt.
        if est > target.max_job_cost + PRICE_TOLERANCE:
            raise ValueError(self._over_job_cap(spec, target, rate, est))
        if spec.max_cost is not None and est > spec.max_cost + PRICE_TOLERANCE:
            raise ValueError(
                f"estimated cost ${est:.2f} already exceeds --max-cost ${spec.max_cost:.2f}; "
                "raise --max-cost or lower --time so the estimate fits under it")
        if target.storage_limit and (spec.storage or 0) > target.storage_limit:
            raise ValueError(f"--storage {fmt_gib(spec.storage)} is more than the "
                             f"{fmt_gib(target.storage_limit)} {target.name} may hold in all")
        if target.credits_only:
            self._require_credit(target, self._submit_ceiling(target, spec))
        now = self.clock()
        commit, diff = gitinfo.capture(spec.cwd)
        tmp = Path(tempfile.mkdtemp(dir=self.data_dir, prefix="bundle-"))
        try:
            try:
                bundle = build_bundle(spec.cwd, tmp / "bundle.tar", target.bundle_max)
                self._check_platform(bundle)
            except BundleError as e:
                # A job that cannot be packaged is the submitter's mistake and nothing exists
                # yet; as a ValueError it reaches them as a 4xx instead of a server error.
                raise ValueError(str(e)) from None
            stored = replace(spec, name=spec.name or default_name(spec.command), env=None)
            job_id = self.store.insert_job(stored, spec.bid, now, commit)
            # Before anything else can fail: insert_job writes `queued`, and a cloud job sitting
            # in `queued` is one the lane may pay for without anybody having approved it.
            self.store.update_job(job_id, state=State.AWAITING)
            d = self.job_dir(job_id)
            d.mkdir(parents=True, exist_ok=True)
            (tmp / "bundle.tar").replace(d / "bundle.tar")
            self._write_bundle(d, bundle)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        (d / "spec.json").write_text(stored.to_json())
        _write_private(d / "env.json", json.dumps(spec.env or {}))
        if diff:
            (d / "git.diff").write_text(diff)
        if target.credits_only and spec.group:
            self._last_account[spec.group] = target.name
        self.changed()
        return self.job(job_id)

    @staticmethod
    def _price_issue(target: CloudTarget, spec: JobSpec, est: float) -> str | None:
        if est > target.max_job_cost + PRICE_TOLERANCE:
            return "max_job_cost"
        if (target.credits_only and spec.max_cost is not None
                and est > spec.max_cost + PRICE_TOLERANCE):
            return "--max-cost"
        return None

    def _resolve_group(self, spec: JobSpec, members: list[CloudTarget]) -> JobSpec:
        """Turn `--on <group>` into one concrete account, here at submit where nothing has been
        spent. Everything downstream — the lane, the budget gate, the approval, the ledger — only
        ever sees the concrete target, which is why none of it needs to know groups exist, and
        every check `_submit_cloud` makes of a named target is still made of the one chosen.

        A member is a candidate only if it has a provider here and the run's estimate fits under
        its `max_job_cost`. When nothing is left to choose between for a reason that isn't money
        this month, the spec goes on as if it named the first member that could at least price
        it, so the refusal is the one that account gives (a missing or unpriced GPU, or the job
        cap with the GPUs that would fit). Only a candidate short of monthly headroom is refused
        here, because queueing for credit that resets in three weeks is a job nobody remembers
        submitting; naming an account instead of the group still queues for it.

        A member whose prices have not loaded yet (`_rates_loading`) cannot be judged, so when
        no other member takes the job it is refused as "still loading, try again" rather than
        with a price or budget reason that only the missing table made true. When another member
        does take it, it goes there; `_rebalance` moves it later if that one cannot pay."""
        group = spec.target
        reachable = [t for t in members if t.name in self.executors]
        if not reachable:
            lines = [f"  {why}: {fix}" for why, fix in map(self._unreachable,
                                                         (t.name for t in members))]
            raise ValueError(f"cloud group {group!r} has no provider on this pasard for any of "
                             "its accounts, so nothing can be submitted to it:\n"
                             + "\n".join(lines))
        priced = self._estimates(spec, reachable)
        loading = [t.name for t in reachable if self._rates_loading(t.name)]
        fits = [t for t in reachable
                if t.name in priced and not self._price_issue(t, spec, priced[t.name])]
        if not fits:
            if loading:
                raise Conflict(self._still_loading(loading))
            stand_in = next((t for t in reachable if t.name in priced), reachable[0])
            return replace(spec, target=stand_in.name, group=group)
        if all(t.credits_only for t in members):
            # Rotate in configured order, including when a member has gone offline. Move the
            # cursor only after the bundle was successfully submitted.
            last = self._last_account.get(group)
            start = next((i + 1 for i, t in enumerate(members) if t.name == last), 0)
            ordered = [t for t in members[start:] + members[:start] if t in fits]
            claimed = self._waiting_claims(exclude=0)
            costs = {t.name: self._submit_ceiling(t, spec) for t in ordered}
            chosen = choose(ordered, self.ledger, lambda t: costs[t.name], self._running_on,
                            credit=self._credit_named, claimed=claimed, health=self._health)
            if chosen is not None:
                return replace(spec, target=chosen.name, group=group)
            lines = [self._still_loading(loading)] if loading else []
            for t in ordered:
                credit = self.cloud_credit(t)
                reason = self._credit_issue(t, credit)
                if reason is None:
                    left = headroom(self.ledger, t, credit, claimed.get(t.name, 0.0))
                    reason = (f"${left:.2f} credit left after reservations, "
                              f"needs ${costs[t.name]:.2f}")
                lines.append(f"{t.name}: {reason}")
            raise Conflict(f"no account in {group} has enough verified credit. " + "; ".join(lines))

        # The largest ceiling of any candidate, so the one chosen can afford the run at whichever
        # candidate's prices: a price difference can only make the choice more conservative.
        need = max(self._submit_ceiling(t, spec) for t in fits)
        chosen = choose(fits, self.ledger, need, self._running_on, credit=self._credit_named,
                        health=self._health)
        if chosen is None:
            if loading:
                raise Conflict(self._still_loading(loading))
            raise Conflict(self._no_account(group, members, fits, need))
        return replace(spec, target=chosen.name, group=group)

    def _estimates(self, spec: JobSpec, targets: list[CloudTarget]) -> dict[str, float]:
        """The run's estimate on each of `targets` that can price its GPU, by name."""
        priced: dict[str, float] = {}
        if spec.gpu:
            for t in targets:
                try:
                    priced[t.name] = estimate(self._hourly(t, spec.gpu), spec.est_runtime)
                except (KeyError, ValueError):
                    continue
        return priced

    def _health(self, name: str) -> str | None:
        """`Provider.health()` for the target called `name`: None when it can launch, and also
        for one with no provider here, which is not this question — `_resolve_group` leaves
        those out by name. Read from memory, so it is safe on the tick."""
        ex = self.executors.get(name)
        if ex is None:
            return None
        try:
            return ex.provider.health()
        except Exception:
            log.exception("%s could not say whether it can launch", name)
            return None

    def _submit_ceiling(self, target: CloudTarget, spec: JobSpec) -> float:
        """`_ceiling` for a job that does not exist yet, and so has spent nothing of its lifetime
        cap: the price of the target's window, or the dollar cap, whichever is lower."""
        cap = target.max_job_cost if spec.max_cost is None else min(spec.max_cost,
                                                                      target.max_job_cost)
        return min(self._cost(target, spec.gpu, self._window(spec, target)), cap)

    def _running_on(self, name: str) -> int:
        """How many attempts are live on the target called `name`, as the cloud lane counts
        them against its `max_running`."""
        return sum(1 for j in self.store.list_jobs(ACTIVE) if j.spec.target == name)

    def _no_account(self, group: str, members: list[CloudTarget], fits: list[CloudTarget],
                    need: float) -> str:
        """The refusal for a group none of whose accounts will take a job: every account, whose it
        is, what it has left or why it refuses every launch, and how to queue for one regardless.
        The first line names the cause, since money and a refusing account are fixed by
        different people doing different things."""
        candidates = {t.name for t in fits}
        rows = shortfall(members, self.ledger, credit=self._credit_named,
                         health=self._health)
        lines = []
        for r in rows:
            if r.unusable is not None:
                # Its balance is beside the point: it refuses every launch, and topping it up
                # may not be what fixes that.
                lines.append(f"  {r.name}  ({r.owner or 'no owner set'})  refusing to launch "
                             f"anything: {r.unusable}")
                continue
            line = (f"  {r.name}  ({r.owner or 'no owner set'})  ${r.left:.2f} left of "
                    f"${r.budget:.2f} this month")
            if r.name not in candidates:
                line += ("  (no provider on this pasard)" if r.name not in self.executors
                         else "  (the run is over its max_job_cost)")
            elif (credit := self._credit_named(r.name)) is not None and credit.exhausted:
                line += "  (out of credit, its provider says)"
            lines.append(line)
        refusing = sum(1 for r in rows if r.unusable is not None)
        if refusing == len(rows):
            head = f"every {group} account is refusing to launch anything:\n"
        elif refusing:
            head = (f"no {group} account can take this job (it needs up to ${need:.2f}); some are "
                    "refusing to launch anything and the rest cannot run it:\n")
        else:
            head = f"no {group} account can afford this job (it needs up to ${need:.2f}):\n"
        return (head
                + "\n".join(lines)
                + "\nsubmit to one by name with --on <account> to queue for it anyway")

    def approve(self, job_id: int, extend: bool = False, target: str | None = None,
                max_cost: float | None = None) -> Job:
        """Let one attempt run, at today's price. Approval is per attempt: a paused or reclaimed
        job comes back here rather than straight to the queue. The row records the price only —
        the estimate and the ceiling the launch is held to — because pasard has no
        authentication and there is nobody to name as the approver.

        `extend=True` is a different action on the same verb: it raises the *running* attempt's
        ceiling instead of approving a new one. See `_extend`.

        `max_cost` is a person, in the web UI's dialog, raising the job's own `--max-cost` on
        the way through (`_raise_max_cost`). It only ever raises it, never past what the job's
        lifetime cap (`max_job_cost`) leaves, and it sticks only if the approval or extension it
        rides on goes through; every other check is exactly as without it.

        `target` is the account the person approving was shown, when the caller knows it (the
        approve dialog sends it). A group job that has not launched can move between showing
        and clicking (`_rebalance`), and a yes given for one person's credit must not spend
        another's, so a mismatch is refused and the job left as it is."""
        if target is not None:
            now_on = self.job(job_id).spec.target
            if now_on != target:
                on = self.cfg.clouds.get(now_on)
                who = f" ({on.owner})" if on is not None and on.owner else ""
                raise Conflict(f"job {job_id} moved to {now_on}{who} since this was shown; "
                               "look again")
        if max_cost is None:
            return self._extend(job_id) if extend else self._approve(job_id)
        job = self.job(job_id)
        old = self._raise_max_cost(job, max_cost, extend)
        self.store.update_job(job_id, spec=replace(job.spec, max_cost=max_cost))
        try:
            result = self._extend(job_id) if extend else self._approve(job_id)
        except BaseException:
            self.store.update_job(job_id, spec=job.spec)
            raise
        if max_cost > old + PRICE_TOLERANCE:
            text = (f"--max-cost raised from ${old:.2f} to ${max_cost:.2f} by a person in the "
                    "web UI")
            now = self.clock()
            att = self.store.current_attempt(job_id)
            n = att.n if extend and att is not None else self._pricing_attempt(result)
            self.store.add_event(job_id, n, now, "max_cost_raised", None,
                                 {"from": old, "to": max_cost, "text": text})
            self.store.add_machine_event(now, "max_cost_raised", f"job {job_id} {text}")
        return self.job(job_id)

    def _raise_max_cost(self, job: Job, max_cost: float, extend: bool) -> float:
        """Check a person's raise of `job`'s `--max-cost` to `max_cost`, returning the old figure.
        Refused if the job has no `--max-cost` (nothing to raise: its lifetime cap is what binds,
        and that is the user's, in pasard's config), if it would lower it, or if it would let one
        attempt spend past what the job's lifetime cap leaves (`_job_left`)."""
        if not self._is_cloud(job):
            raise Conflict(f"job {job.id} is not a cloud job, so it has no --max-cost")
        old = job.spec.max_cost
        if old is None:
            raise Conflict(f"job {job.id} was submitted without --max-cost, so there is none to "
                           "raise; what bounds it is max_job_cost, set in pasard's config")
        if not max_cost >= old - PRICE_TOLERANCE:
            raise Conflict(f"--max-cost ${max_cost:.2f} is below job {job.id}'s current "
                           f"${old:.2f}; it can only be raised here, never lowered")
        target = self.cfg.clouds.get(job.spec.target)
        if target is None:
            raise Conflict(f"job {job.id} runs on {job.spec.target}, which is not configured")
        att = self.store.current_attempt(job.id)
        n = att.n if extend and att is not None else None
        left = self._job_left(job, target, n)
        if max_cost > left + PRICE_TOLERANCE:
            raise Conflict(
                f"--max-cost ${max_cost:.2f} is more than the ${left:.2f} left for job {job.id} "
                f"under the ${target.max_job_cost:.2f} one job may spend on {target.name} "
                "(max_job_cost); that limit is raised by the user, in pasard's config, not here")
        return old

    def _approve(self, job_id: int) -> Job:
        job = self.job(job_id)
        if job.state != State.AWAITING:
            raise Conflict(f"job {job_id} is {job.state}, not awaiting approval")
        target = self.cfg.clouds.get(job.spec.target)
        if target is None:
            raise Conflict(f"job {job_id} runs on {job.spec.target}, which is not configured")
        if job.spec.target not in self.executors:
            # Approving would only move it to the queue, where nothing launches it and nothing
            # expires it: the job would wait there for good.
            raise Conflict(f"cloud target {job.spec.target!r} has no provider on this pasard, "
                           "so approving this job would leave it queued for good")
        if self._at_job_cap(job):
            # Refused rather than approved for a sliver of run time: the job stays awaiting, which
            # is what lets a raised cap carry it on from its checkpoint.
            raise Conflict(f"job {job_id} {self._cap_reached(job, target)}")
        now = self.clock()
        try:
            rate = self._hourly(target, job.spec.gpu)
            est = estimate(rate, job.spec.est_runtime)
            top = self._ceiling(target, job)
        except (KeyError, ValueError) as e:
            # An approval is a person agreeing to a price, so an approval with no price in it is
            # not one: the row's NULL hourly_rate also switches off `_over_the_approval`'s
            # price-rise guard, and the job would launch at whatever the market happened to ask.
            # Refused rather than written, the same way a provider-less target is.
            raise Conflict(f"job {job_id} could not be priced right now, so approving it would "
                           f"agree to a price nobody has seen: {e}. Try again once "
                           f"{job.spec.target} reports its rates") from None
        self._require_credit(target, top, exclude=job_id)
        self.store.add_approval(job_id, len(self.store.attempts(job_id)) + 1, now, est, top, rate)
        self.store.set_budget_approved(job_id, None)
        self.store.update_job(job_id, state=State.QUEUED, queue_time=now, reason=None, summary="")
        self.changed()
        return self.job(job_id)

    # ---- agent budgets
    def create_budget(self, name: str, amount: float, targets: list[str],
                      expires_in: float | None, passcode: str) -> dict:
        name = normal_name(name)
        if not name:
            raise ValueError("a budget needs a name")
        if not targets:
            raise ValueError("choose at least one account for the budget to draw from")
        for target in targets:
            if target not in self.cfg.clouds:
                raise ValueError(f"unknown cloud target {target!r}")
        existing = self.budgets.named(name)
        if existing is not None and self.budgets.active(existing):
            raise Conflict(f"there is already an active budget named {name}")
        if (refusal := self.passcode.refusal(passcode)) is not None:
            raise Conflict(refusal)
        now = self.clock()
        self.store.add_budget(name, amount, targets, now,
                              None if expires_in is None else now + expires_in)
        self.store.add_machine_event(now, "budget_created", f"budget {name} created: "
                                     f"${amount:.2f} on {', '.join(targets)}")
        self.changed()
        return self.budgets.named(name)

    def stop_budget(self, budget_id: int) -> dict:
        """Launch nothing more from a budget. Its running jobs carry on to the time already
        approved; its approved jobs that have not launched go back to waiting for a person."""
        budget = next((b for b in self.store.budgets() if b["id"] == budget_id), None)
        if budget is None:
            raise NotFound(f"no budget {budget_id}")
        now = self.clock()
        if self.budgets.active(budget):
            self.store.stop_budget(budget_id, now)
            self.store.add_machine_event(now, "budget_stopped", f"budget {budget['name']} stopped")
            self._withdraw_ended_budgets(now)
            self.changed()
        return next(b for b in self.store.budgets() if b["id"] == budget_id)

    @staticmethod
    def _ended(budget: dict) -> str:
        return "was stopped" if budget["stopped"] is not None else "has expired"

    def budget_refusal(self, job: Job, budget: dict) -> str | None:
        """Why `budget` will not pay for the next attempt of an awaiting job, or None if it will."""
        name = budget["name"]
        if not self.budgets.active(budget):
            return f"budget {name} {self._ended(budget)}"
        target = self.cfg.clouds.get(job.spec.target)
        if target is None or target.name not in budget["targets"]:
            return f"budget {name} does not cover {job.spec.target}"
        last = self.store.current_attempt(job.id)
        if last is not None and last.reason == ACCOUNT_UNUSABLE:
            refused_by = parse_unit(last.unit)
            if refused_by is not None and refused_by[0] == target.name:
                return f"{target.name} refused to start it"
        if self._at_job_cap(job):
            return "it has reached its job cap"
        try:
            need = (self._ceiling(target, job)
                    + grace_cost(job, self._hourly(target, job.spec.gpu)))
        except (KeyError, ValueError):
            return "it can't be priced right now"
        left = self.budgets.left(budget)
        if need > left + PRICE_TOLERANCE:
            return f"it could cost ${need:.2f} and budget {name} has ${left:.2f} left"
        return None

    def _pay_from_budget(self, job: Job, budget: dict) -> None:
        if self.budget_refusal(job, budget) is not None:
            return
        try:
            self._approve(job.id)
        except Conflict as e:
            log.info("budget %s could not approve job %s: %s", budget["name"], job.id, e)
            return
        n = len(self.store.attempts(job.id)) + 1
        self.store.set_budget_approved(job.id, n)
        top = next(a["max_cost"] for a in self.store.approvals(job.id) if a["attempt"] == n)
        self.store.add_machine_event(self.clock(), "budget_approved", f"job {job.id} approved "
                                     f"from budget {budget['name']}, up to ${top:.2f}")

    def _run_budgets(self, now: float) -> None:
        self._withdraw_ended_budgets(now)
        members = self.store.budget_jobs()
        if not members:
            return
        by_id = {b["id"]: b for b in self.store.budgets()}
        waiting = [j for j in self.store.list_jobs([State.AWAITING]) if j.id in members]
        for job in sorted(waiting, key=lambda j: (-j.bid, j.id)):
            try:
                self._pay_from_budget(job, by_id[members[job.id]["budget_id"]])
            except Exception:
                log.exception("could not pay for job %s from its budget", job.id)

    def _withdraw_ended_budgets(self, now: float) -> None:
        """Take back what a stopped or expired budget approved and has not launched."""
        members = self.store.budget_jobs()
        by_id = {b["id"]: b for b in self.store.budgets()}
        for job in self.store.list_jobs([State.QUEUED]):
            row = members.get(job.id)
            n = len(self.store.attempts(job.id)) + 1
            if row is None or row["approved_attempt"] != n:
                continue
            budget = by_id[row["budget_id"]]
            if self.budgets.active(budget):
                continue
            self.store.drop_approval(job.id, n)
            self.store.set_budget_approved(job.id, None)
            self.store.update_job(job.id, state=State.AWAITING, queue_time=now,
                                  reason="budget_ended", summary=f"budget {budget['name']} "
                                  f"{self._ended(budget)} before this launched")

    def _within_budget(self, job: Job, members: list[CloudTarget]) -> list[CloudTarget]:
        """The accounts of its group a job may move to: only those its budget covers."""
        budget = self.budgets.of_job(job.id)
        return members if budget is None else [t for t in members if t.name in budget["targets"]]

    def reject(self, job_id: int) -> Job:
        job = self.job(job_id)
        if job.state != State.AWAITING:
            raise Conflict(f"job {job_id} is {job.state}, not awaiting approval")
        self.store.update_job(job_id, state=State.CANCELLED, reason="rejected",
                              summary="rejected instead of approved")
        self._cloud_ended(job, State.CANCELLED)
        self.changed()
        return self.job(job_id)

    def cancel(self, job_id: int) -> Job:
        job = self.job(job_id)
        if job.state in TERMINAL:
            raise Conflict(f"job {job_id} is already {job.state}")
        if not self._is_cloud(job) and self.executor is None:
            raise Conflict("this host has no local GPU scheduler to cancel the job")
        if job.state in (State.QUEUED, State.AWAITING):
            self.store.update_job(job_id, state=State.CANCELLED, reason="cancelled",
                                  summary="cancelled before it started")
            # A paused job's checkpoint is still at the provider: cancelled, it is results now.
            self._cloud_ended(job, State.CANCELLED)
        elif (self._is_cloud(job) and job.spec.target in self.cfg.clouds
              and job.spec.target not in self.executors):
            self._cancel_unreachable(job)
        else:
            self.store.update_job(job_id, state=State.STOPPING, stop_requested="cancel")
            if job.state == State.RUNNING:
                self._executor(job).stop(self.store.current_attempt(job_id).unit)
        self.changed()
        return self.job(job_id)

    def _cancel_unreachable(self, job: Job) -> None:
        """Cancel a job `_drop_unreachable` left running for want of its provider. Nothing here
        can stop its sandbox, so the attempt is closed as cancelled now and its spend settled at
        the approved rate for the time it has run; the summary says to end it at the provider."""
        now = self.clock()
        why, fix = self._unreachable(job.spec.target)
        summary = (f"cancelled while {why}, so its attempt could not be stopped from here; it "
                   f"may still be running and billing at the provider — end it there")
        att = self.store.current_attempt(job.id)
        if att is not None and att.end_time is None:
            self.store.update_attempt(job.id, att.n, end_time=now, end_kind=EndKind.CANCELLED,
                                      reason="cancelled", summary=summary)
            self._settle_spend(job, att, now)
        self.store.update_job(job.id, state=State.CANCELLED, reason="cancelled",
                              summary=summary, stop_requested=None)
        self._stranded.discard(job.id)
        self._cloud_ended(job, State.CANCELLED)

    def set_bid(self, job_id: int, bid: int | None = None, preempt: bool | None = None) -> Job:
        """Change a job's bid and/or whether it may preempt lower-bid jobs."""
        if bid is not None and bid < 0:
            raise ValueError("bid must not be negative")
        job = self.job(job_id)
        if job.state in TERMINAL:
            raise Conflict(f"job {job_id} is already {job.state}")
        if not self._is_cloud(job) and self.executor is None:
            raise Conflict("this host has no local GPU scheduler to change the job's bid")
        values: dict = {}
        if bid is not None:
            values["bid"] = bid
        if preempt is not None:
            values["spec"] = replace(job.spec, preempt=preempt)
        if values:
            self.store.update_job(job_id, **values)
        self.changed()
        return self.job(job_id)

    def restart(self, job_id: int, *, mem_request=UNSET, est_runtime: int | None = None,
                bid: int | None = None, retries: int | None = None,
                preempt: bool | None = None) -> Job:
        job = self.job(job_id)
        if self._is_cloud(job):
            # A restart would pay for another run with whatever is in the working tree now, and
            # without anyone looking at the price again.
            raise Conflict(
                f"job {job_id} ran on {job.spec.target} and cloud jobs are never restarted; "
                f"submit it again: pasar submit --on {job.spec.target} --gpu {job.spec.gpu} "
                f"--time {job.spec.est_runtime} -- {job.spec.command}")
        if job.state not in TERMINAL:
            raise Conflict(f"job {job_id} is {job.state}; only finished jobs can be restarted")
        if not self.job_dir(job_id).is_dir():
            raise Conflict(f"job {job_id}'s files are gone (housekeeping removed them); "
                           "resubmit it instead")
        new_bid = job.bid if bid is None else bid
        if new_bid < 0:
            raise ValueError("bid must not be negative")
        spec = job.spec
        if mem_request is not UNSET:
            spec = replace(spec, mem_request=mem_request)
        if est_runtime is not None:
            spec = replace(spec, est_runtime=est_runtime)
        if retries is not None:
            spec = replace(spec, retries=retries)
        if preempt is not None:
            spec = replace(spec, preempt=preempt)
        if not self.pool:
            self._sample_machine()
        self._validate_spec(spec)
        self.store.update_job(
            job_id, spec=spec, state=State.QUEUED, bid=new_bid,
            queue_time=self.clock(), retries_used=0, reason=None, summary="", stop_requested=None,
        )
        self.changed()
        return self.job(job_id)

    def _pull_root(self) -> Path:
        """Where a pull lands when nobody names a `--to`. `cfg.pull_dir` is what production
        uses (resolved by `load_config` to `<data_dir>/pulls`); the fallback to `self.data_dir`
        (the constructor argument, not `cfg.data_dir`) is what a `Daemon` built directly from an
        unresolved `Config()` gets instead — which is how every test builds one, and which must
        not write into the test process's own working directory."""
        return Path(self.cfg.pull_dir) if self.cfg.pull_dir else self.data_dir / "pulls"

    def pull(self, job_id: int, dest: Path | None = None, keep: bool = False,
             auto: bool = False) -> dict:
        """Fetch a finished cloud job's persist dir to local disk, verify it landed whole, and
        delete the remote copy — the only copy of whatever the job left behind, until this runs.

        Runs to completion on the caller's thread rather than touching the event loop itself:
        `api.py` is the one that has to keep a multi-GiB fetch off it (`asyncio.to_thread`), and
        a later automatic post-finish pull calls this exact method, so it stays self-contained
        here — no CLI or HTTP concerns.

        Refused (a `Conflict`, each saying why) for: a job whose checkpoint is still live (not
        `TERMINAL`, including `AWAITING` — the very case `TERMINAL` excludes, because that
        checkpoint is what the next attempt resumes from); a local job, which never had anything
        on a provider; a cloud target whose provider this pasard cannot reach (config or
        provider gone, like `approve`'s own refusal); a second pull of the same job while one is
        already in flight; and a `dest` that already exists with something in it (or exists as a
        plain file), which pulling into would both corrupt and make the verification below
        meaningless.

        The job's manifest (`persist_manifest`: each file, its size and mtime) is listed
        *before* downloading, and is what the download is checked against, file by file — not
        the download's own return value, which a provider that quietly wrote less could lie
        about, but a private staging directory (never `dest` itself — see `_pull`) walked fresh
        on disk after the fact. A mismatch, or the download itself raising, deletes nothing: not
        the remote copy, not the staged local one — the error names where the staged copy is, so
        nothing is lost even when a pull cannot finish.

        The remote delete is of that manifest and nothing else, file by file
        (`delete_persist_files`), and only if a fresh listing taken after the verified copy is
        in place still matches it exactly. A mount commits in the background, so a job's last
        checkpoint can reach the volume while its pull is downloading; a recursive delete of
        the job's dir would destroy it unfetched. A listing that moved deletes nothing: the pull
        is recorded as landed with its remote copy kept, and a `pull_changed` event (and the
        returned `note`) says to pull the rest elsewhere.

        Once past the refusals that say the job cannot be pulled at all, every outcome is
        recorded as a `pulls` row — landed, found nothing, skipped, failed — so the job can
        say where its results went, or why they are still at the provider. Whether one landed
        is also what housekeep's retry sweep goes by (see `_retry_pulls`).

        `auto` is the automatic post-finish pull (see `auto_pull`), which nobody is watching:
        it pulls nothing if that would leave less than `pull_min_free` on the destination
        filesystem, or if the job left more than a non-zero `pull_max`. A pull a person asked
        for skips both — they chose it, and `--to` can point somewhere bigger — and is refused
        only when the files plainly cannot fit, which would fill the disk and then fail anyway.
        """
        job = self.job(job_id)
        if job.state not in TERMINAL:
            raise Conflict(f"job {job_id} is {job.state}, not finished: its checkpoint is still "
                           "live and a future attempt may resume from it, so it cannot be pulled "
                           "yet — wait for it to finish, or cancel it first")
        if not self._is_cloud(job):
            raise Conflict(f"job {job_id} ran on the local GPU; there is nothing on a provider "
                           "to pull")
        ex = self.executors.get(job.spec.target)
        if not isinstance(ex, CloudExecutor):
            raise Conflict(f"job {job_id} ran on {job.spec.target}, which has no provider on "
                           "this pasard, so its persist dir cannot be reached")
        dest = Path(dest) if dest is not None else self._pull_root() / str(job_id)
        with self._pull_lock:
            if job_id in self._pulling:
                raise Conflict(f"job {job_id} is already being pulled")
            if job_id in self._sweeping:
                raise Conflict(f"job {job_id}'s results are being swept from {job.spec.target}: "
                               f"nobody pulled them within cloud_retention_days "
                               f"({self.cfg.cloud_retention_days}), so they are being deleted")
            self._pulling.add(job_id)
        landed: dict = {}
        try:
            result = self._pull(job_id, job, ex.provider, dest, keep, auto, landed)
        except Exception as e:
            self._record_pull(job_id, dest, landed, str(e) or type(e).__name__, auto)
            raise
        finally:
            with self._pull_lock:
                self._pulling.discard(job_id)
        self._record_pull(job_id, dest, landed, None, auto)
        return result

    def _record_pull(self, job_id: int, dest: Path, landed: dict, error: str | None,
                     auto: bool) -> None:
        self.store.add_pull(job_id, self.clock(), landed.get("dest", str(dest)),
                            landed.get("files"), landed.get("bytes"),
                            landed.get("deleted", False), error, auto=auto,
                            remote_files=landed.get("remote_files"),
                            remote_bytes=landed.get("remote_bytes"))

    def sweeps_at(self, job_id: int) -> float | None:
        """When the retention sweep may delete whatever a finished cloud job left at its
        provider: `cloud_retention_days` after it finished. `None` for a job not stamped as
        finished, whose persist dir is still live and never swept."""
        ended = self.store.cloud_finished_at(job_id)
        return None if ended is None else ended + self._retention()

    def _sweep_deadline(self, job_id: int) -> str:
        """`sweeps_at` said for a message about results a pull left at the provider, so that
        "it is left there" cannot read as if it stays there for good."""
        at = self.sweeps_at(job_id)
        days = f"cloud_retention_days ({self.cfg.cloud_retention_days}) after the job finished"
        if at is None:
            return days
        return f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(at))}, {days}"

    def _check_room(self, job: Job, dest: Path, files: int, size: int, auto: bool) -> None:
        """Refuse, before a byte is fetched, a pull that should not happen. See `pull`."""
        job_id = job.id
        where = (f"it is left at {job.spec.target} until the retention sweep deletes it there "
                 f"after {self._sweep_deadline(job_id)}; pull it by hand before then with "
                 f"`pasar pull {job_id} --to <dir>`")
        if auto and self.cfg.pull_max and size > self.cfg.pull_max:
            raise PullSkipped(
                f"job {job_id} left {files} file(s), {fmt_gib(size)} ({size} bytes), more than "
                f"pull_max ({fmt_gib(self.cfg.pull_max)}) allows one automatic pull; {where}")
        margin = self.cfg.pull_min_free if auto else 0
        free = self.disk_free(dest)
        if free - size < margin:
            if auto:
                raise PullSkipped(
                    f"job {job_id} left {fmt_gib(size)} ({size} bytes), and pulling it to "
                    f"{dest} would leave {fmt_gib(max(free - size, 0))} free there, under "
                    f"pull_min_free ({fmt_gib(margin)}); {where}")
            raise PullSkipped(
                f"job {job_id} left {fmt_gib(size)} ({size} bytes), but only {fmt_gib(free)} "
                f"({free} bytes) is free where {dest} would go; nothing was fetched or "
                "deleted — pick a --to with more room")

    def _pull(self, job_id: int, job: Job, provider, dest: Path, keep: bool, auto: bool,
              landed: dict) -> dict:
        """The pull itself; `landed` is filled in as facts become true (what reached `dest`,
        verified; whether the remote copy was then deleted) so `pull` can record exactly how
        far it got, whichever way this returns."""
        if dest.exists():
            if not dest.is_dir():
                raise Conflict(f"{dest} exists and is not a directory; pulling into it is "
                               "refused — pick another --to")
            if any(dest.iterdir()):
                raise Conflict(f"{dest} already exists and is not empty; pulling into it would "
                               "merge with whatever is already there and make verification "
                               "meaningless — pick another --to, or clear it out first")
        manifest = provider.persist_manifest(job_id)
        files, size = len(manifest), sum(f.size for f in manifest)
        landed.update(remote_files=files, remote_bytes=size)
        if files == 0 and size == 0:
            # Not an error: a job that never wrote a checkpoint is common, and there is nothing
            # to delete at the provider either.
            landed.update(files=0, bytes=0, dest=None)
            return {"job_id": job_id, "files": 0, "bytes": 0, "dest": None, "deleted": False}
        self._check_room(job, dest, files, size, auto)
        # Downloaded into a private staging directory, never straight into `dest`: the
        # non-empty check above is check-then-act, so two pulls of *different* jobs racing the
        # same `--to` can both pass it before either has written a byte. Downloading straight
        # into `dest` would let each verify and then delete against a directory that both of
        # them wrote into — if their files happened to share names and sizes, both verifications
        # would pass and both remote copies would be deleted, with only one job's data actually
        # surviving underneath. A staging directory made fresh by `mkdtemp`, named uniquely, can
        # never collide with another pull's, so each pull only ever verifies a directory it alone
        # wrote to; claiming `dest` itself is left entirely to the atomic `os.rename` below, which
        # is also this function's only real defence against the same race — the up-front check is
        # just the fast, friendly path for the ordinary case.
        dest.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(dir=dest.parent, prefix=f".pasar-pull-{job_id}-"))
        try:
            provider.download_persist(job_id, staging)
        except Exception as e:
            raise Conflict(
                f"job {job_id}'s download failed before it could be verified ({e}); nothing was "
                f"deleted at the provider, and whatever it wrote is kept at {staging} — check it "
                "by hand, or just try the pull again") from e
        found = _disk_manifest(staging)
        found_files, found_bytes = len(found), sum(found.values())
        if found != {f.path: f.size for f in manifest}:
            raise Conflict(
                f"job {job_id}'s pull does not match what {job.spec.target} reported: expected "
                f"{files} file(s)/{size} bytes, found {found_files}/{found_bytes} on disk; "
                f"nothing was deleted, at the provider or locally — the download is kept at "
                f"{staging}, check it by hand before trying again")
        try:
            # Atomic, and on Linux refuses outright if `dest` exists and is not empty: exactly
            # the race the up-front check above cannot close on its own. A lost race here is a
            # clean refusal rather than a silent merge or overwrite of whatever won it.
            os.rename(staging, dest)
        except OSError as e:
            raise Conflict(
                f"job {job_id}'s pull was verified, but {dest} was claimed by another pull "
                f"before this one could move into it ({e}); nothing was deleted at the "
                f"provider — the verified download is kept at {staging}: move it into place "
                "by hand, or pull again with a different --to") from None
        landed.update(files=files, bytes=size, dest=str(dest))
        deleted = False
        note = None
        if not keep:
            try:
                changed = set(provider.persist_manifest(job_id)) != set(manifest)
                if not changed:
                    provider.delete_persist_files(job_id, manifest)
            except Exception as e:
                raise Conflict(
                    f"job {job_id}'s pull landed at {dest} and was verified, but the remote copy "
                    f"could not be deleted ({e}); it is still at {job.spec.target}, and the "
                    "local copy is complete") from e
            if changed:
                note = (f"job {job_id}'s files changed while it was being pulled, so the remote "
                        f"copy was left in place at {job.spec.target}: {dest} has what was "
                        "verified, which is not everything there now — pull it again elsewhere "
                        f"with `pasar pull {job_id} --to <dir>` before the retention sweep "
                        f"deletes it after {self._sweep_deadline(job_id)}")
                self.store.add_machine_event(self.clock(), "pull_changed", note)
            else:
                deleted = True
                landed["deleted"] = True
        now = self.clock()
        self.store.add_machine_event(
            now, "pulled",
            f"job {job_id}: pulled {files} file(s), {size} bytes to {dest}"
            + (" and deleted the remote copy" if deleted else "; kept the remote copy"))
        self.changed()
        result = {"job_id": job_id, "files": files, "bytes": size, "dest": str(dest),
                  "deleted": deleted}
        if note:
            result["note"] = note
        return result

    def _cloud_ended(self, job: Job, state: State) -> None:
        """Every path that moves a cloud job into a terminal state calls this: `_finish`, and
        the ones that end a job without an attempt ending with it — cancelled or rejected while
        waiting, an approval that expired, a target that went away, a launch that failed. It
        stamps when the job finished, which its results are aged by (the retry window here,
        how long the provider keeps them later), and queues its automatic pull. Stamped here
        rather than read off the last attempt: a job paused for days and then cancelled
        finished when it was cancelled, not when it paused."""
        if state not in TERMINAL or not self._is_cloud(job):
            return
        self.store.mark_cloud_finished(job.id, self.clock())
        self._schedule_pull(job)

    def _schedule_pull(self, job: Job) -> None:
        """Queue a finished cloud job's automatic pull, unless it is already queued or being
        pulled, and start the worker if it is not running. One worker, so one pull at a time:
        each pull's room check has to see what the pull before it landed — side by side, a batch
        of jobs finishing together would each find the same free space and all go ahead — and a
        provider is asked for one job's files at a time. Only for a target this pasard has a
        provider for: without one there is nothing to reach, and `pull` would only refuse.
        Deferred rather than queued until `PULL_SETTLE` has passed since the job finished: the
        tick then queues it (`_release_settled`), so nothing ever waits it out on the tick."""
        if not isinstance(self.executors.get(job.spec.target), CloudExecutor):
            return
        due = self._settles_at(job.id)
        if due is not None and self.clock() < due:
            with self._pull_lock:
                self._pull_due[job.id] = due
            return
        self._enqueue(job.id, self.auto_pull)

    def _settles_at(self, job_id: int) -> float | None:
        """When a finished job's automatic pull may start: `pull_settle` after it finished (see
        `PULL_SETTLE`). `None` for a job not stamped as finished."""
        ended = self.store.cloud_finished_at(job_id)
        return None if ended is None else ended + self.pull_settle

    def _release_settled(self, now: float) -> None:
        """Hand every deferred automatic pull that is now due to the worker. On the tick, and
        cheap there: a look through a small dict, no provider and no disk."""
        with self._pull_lock:
            due = [j for j, at in self._pull_due.items() if at <= now]
            for job_id in due:
                del self._pull_due[job_id]
        for job_id in due:
            job = self.store.get_job(job_id)
            if job is not None:
                self._schedule_pull(job)

    def _enqueue(self, job_id: int, work: Callable[[int], None]) -> None:
        """Queue `work(job_id)` for the one worker, unless that job is already queued, being
        pulled or being swept, and start the worker if it is not running. Pulls and retention
        sweeps share it, so the two can never run side by side on the same job: a sweep that
        deleted a persist dir out from under a pull still downloading it would destroy the
        work outright."""
        with self._pull_lock:
            if job_id in self._pulling or job_id in self._sweeping or job_id in self._pull_queued:
                return
            self._pull_queued.add(job_id)
            self._pull_order.append((job_id, work))
            if self._pull_worker:
                return
            self._pull_worker = True
        try:
            self.background(self._drain_pulls)
        except Exception:
            # A worker that could not even be started: nothing will run what is queued, so
            # nothing is, and the next housekeep will queue it again.
            with self._pull_lock:
                self._pull_worker = False
                self._pull_queued.difference_update(j for j, _ in self._pull_order)
                self._pull_order.clear()
            log.exception("could not start the automatic pull worker")

    def _drain_pulls(self) -> None:
        """The worker: run queued pulls and sweeps one after another until the queue is empty,
        then stop. Deciding to stop happens under the lock, so a job queued at that moment
        either is seen here or finds no worker and starts one."""
        while True:
            with self._pull_lock:
                if not self._pull_order:
                    self._pull_worker = False
                    return
                job_id, work = self._pull_order.popleft()
            try:
                work(job_id)
            except Exception:
                log.exception("job %s's queued pull or sweep failed", job_id)

    def auto_pull(self, job_id: int) -> None:
        """The automatic pull of a finished cloud job into `<pull_dir>/<job_id>`, as the
        worker runs it: `pull` with the unattended guards on, and every way it can end caught
        here. Nobody is waiting on the answer, so an exception has nowhere useful to go — it
        becomes a machine event instead, next to the `pulls` row `pull` already wrote. A skipped
        or failed pull never touches the job itself: a completed job stays completed with its
        remote copy intact, and the next housekeep tries again, up to `AUTO_PULL_TRIES`."""
        tries = self.store.count_pulls(job_id, auto=True)
        try:
            if tries >= AUTO_PULL_TRIES:
                return
            due = self._settles_at(job_id)
            if due is not None and self.clock() < due:
                # Queued before the volume settled (nothing does that today, but a pull made
                # too early is exactly the one that misses the last checkpoint): not a try.
                with self._pull_lock:
                    self._pull_due[job_id] = due
                return
            self.pull(job_id, auto=True)
        except PullSkipped as e:
            self.store.add_machine_event(self.clock(), "pull_skipped",
                                         f"job {job_id} was not pulled automatically: {e}")
        except Exception as e:
            if not isinstance(e, Conflict):
                log.exception("job %s's automatic pull failed", job_id)
            self.store.add_machine_event(self.clock(), "pull_failed",
                                         f"job {job_id}'s automatic pull did not finish: {e}")
        finally:
            with self._pull_lock:
                self._pull_queued.discard(job_id)
            self.changed()
        if tries < AUTO_PULL_TRIES <= self.store.count_pulls(job_id, auto=True):
            self._give_up_pulling(job_id)

    def _give_up_pulling(self, job_id: int) -> None:
        """Said once, by the try that used up the last of `AUTO_PULL_TRIES`, if that try failed:
        nothing will fetch this job's results now unless a person does. A job whose tries all
        found nothing simply left nothing, which is common and needs nobody."""
        last = self.store.last_pull(job_id)
        if self.store.last_pull(job_id, landed=True) is not None or not last["error"]:
            return
        target = self.job(job_id).spec.target
        staged = sorted(str(p) for p in self._pull_root().glob(f".pasar-pull-{job_id}-*"))
        self.store.add_machine_event(
            self.clock(), "pull_gave_up",
            f"job {job_id}'s automatic pull failed {AUTO_PULL_TRIES} times and will not be tried "
            f"again; its results are still at {target} until the retention sweep deletes them "
            f"there after {self._sweep_deadline(job_id)} — pull them by hand before then with "
            f"`pasar pull {job_id} --to <dir>`"
            + (f". Partial downloads left from those tries, safe to delete once it is pulled: "
               f"{', '.join(staged)}" if staged else ""))

    def _pull_tried(self, job_id: int) -> bool:
        """Whether anything has had a go at bringing this job's results home: an automatic pull
        tried at least once, or any pull landed a verified copy (a manual `--keep` one, say).
        The sweep deletes only such a job — never one whose only copy nobody ever reached for."""
        return (self.store.count_pulls(job_id, auto=True) > 0
                or self.store.last_pull(job_id, landed=True) is not None)

    def _retention(self) -> float:
        """`cloud_retention_days` in seconds: how long after a cloud job finished its automatic
        pull is retried, and after which whatever it left at the provider is swept."""
        return self.cfg.cloud_retention_days * 86400

    def sweep(self, job_id: int) -> None:
        """Delete what a finished cloud job left on its provider's volume once it has been there
        `cloud_retention_days`, which a provider goes on billing for by the day. Most jobs have
        been pulled by then, and the pull deleted the remote copy itself; this is for the rest —
        a pull that kept failing, a disk too full to take it, a `--keep`. Run by the worker,
        never on the tick: housekeep only decides and queues (see `_sweep_unpulled`).

        This deletes the only copy of whatever the job left, so everything housekeep decided is
        checked again here — time passes in the queue — and any doubt deletes nothing: a job
        that is not `TERMINAL` (above all `AWAITING`, whose checkpoint is what its next attempt
        resumes from, however long it waits), not a cloud job, not yet stamped as finished or
        not yet old enough, already swept, being pulled right now, or on a target this pasard
        has no provider for. Only ever the job's persist dir at the provider: nothing local,
        and nothing under `pull_dir`, is touched.

        A persist dir that is already empty is recorded as swept without a delete; one that is
        not is deleted, then recorded with what it held, next to a machine event saying so. A
        provider error records nothing, so the next housekeep tries again."""
        try:
            self._sweep(job_id)
        except Exception:
            log.exception("job %s's persist dir could not be swept; it is left at its provider "
                          "for the next housekeep to try again", job_id)
        finally:
            with self._pull_lock:
                self._pull_queued.discard(job_id)

    def _sweep(self, job_id: int) -> None:
        job = self.store.get_job(job_id)
        if job is None or job.state not in TERMINAL or not self._is_cloud(job):
            return
        if self.store.cloud_swept(job_id) is not None:
            return
        ended = self.store.cloud_finished_at(job_id)
        if ended is None or self.clock() - ended < self._retention():
            return
        if not self._pull_tried(job_id):
            log.info("job %s is past cloud_retention_days but no automatic pull has tried it "
                     "yet; it is not swept until one has", job_id)
            return
        target = job.spec.target
        ex = self.executors.get(target)
        if not isinstance(ex, CloudExecutor):
            log.warning("job %s's results at %s are past cloud_retention_days, but %s has no "
                        "provider on this pasard, so they cannot be swept yet", job_id, target,
                        target)
            return
        with self._pull_lock:
            if job_id in self._pulling or job_id in self._sweeping:
                log.info("job %s is being pulled; its sweep is left to a later housekeep", job_id)
                return
            self._sweeping.add(job_id)
        try:
            files, size = ex.provider.persist_usage(job_id)
            empty = files == 0 and size == 0
            if not empty:
                ex.provider.delete_persist(job_id)
            self.store.mark_cloud_swept(job_id, self.clock(), files, size)
        finally:
            with self._pull_lock:
                self._sweeping.discard(job_id)
        if not empty:
            self.store.add_machine_event(
                self.clock(), "swept",
                f"job {job_id}: nobody pulled its results within cloud_retention_days "
                f"({self.cfg.cloud_retention_days}), so deleted {files} file(s), "
                f"{fmt_gib(size)} ({size} bytes), from {target}")
        self.changed()

    # ---- the loop
    def tick(self) -> None:
        now = self.clock()
        self._sample_machine()
        self._expire_awaiting(now)
        for name, _ in self._cloud_executors():
            # Only starts a read, off the tick, for a figure that has gone stale: a group submit,
            # a rebalance or a reclaim then finds the provider's figure already here.
            self.cloud_credit(self.cfg.clouds[name])
        # Before the unreachable are settled: a group job that never ran, on an account whose
        # provider failed, is moved to one that works rather than left stranded.
        self._rebalance(now)
        self._reconsider_refused(now)
        self._drop_unreachable(now)
        self._release_settled(now)
        for _, ex in self._cloud_executors():
            # Before the statuses are read: an attempt that ended between two ticks left its own
            # account of why on stdout, and that beats whatever the provider says.
            ex.poll_output()
            # And unconditionally, because a sandbox asked to stop and still running is billing:
            # reading its status may be the very thing that is failing.
            ex.enforce_stops()
        self._poll()
        if self.executor is not None:
            self._measure(now)
            self._enforce(now)
        self._pause_overdue(now)
        if self.executor is not None:
            self._schedule(now)
        self._run_budgets(now)
        self._schedule_cloud(now)
        self.changed()

    def _drop_unreachable(self, now: float) -> None:
        """Settle jobs on a target this pasard cannot reach — one removed from the config, or one
        whose provider could not be set up. A running job of a target removed from the config
        is failed rather than quietly closed: its sandbox may well still be alive, nothing here
        can end it, and somebody has to go and look. Its ledger row keeps the cap it reserved,
        because nothing here can say when that sandbox stopped.

        A running job whose target is still configured is left running and said so once: its
        sandbox is most likely still working, and a restart with the provider back picks it up
        again (`reconcile`). Failing it here lost every running job of a target to a redeploy
        that briefly lacked its provider's package, and its sandbox along with it.

        A waiting job of a target removed from the config is cancelled: nothing would ever
        approve or expire it. One whose target is still configured, and only its provider
        failed — a bad profile, most often — is left where it is and said so once: a fixed
        config and a restart carry it on, where a cancel would have ended a paused job with
        nothing able to reach its checkpoint."""
        for job in self.store.list_jobs(ACTIVE):
            # A store can contain local jobs from an earlier GPU-enabled session.
            # Leave those alone until their own executor can resume tracking them.
            if not self._is_cloud(job) or job.spec.target in self.executors:
                continue
            att = self.store.current_attempt(job.id)
            why, fix = self._unreachable(job.spec.target)
            if job.spec.target in self.cfg.clouds:
                if job.id not in self._stranded:
                    self._stranded.add(job.id)
                    self.store.add_machine_event(
                        now, "target_gone",
                        f"job {job.id} runs on {job.spec.target} and {why}; it is left "
                        f"{job.state}, unwatched and possibly still billing, until its provider "
                        f"is back and picks it up again — {fix}")
                continue
            summary = (f"{why}, so this attempt cannot be followed; it may still be running and "
                       f"billing at the provider — end it there, and {fix}")
            if att is not None and att.end_time is None:
                self.store.update_attempt(job.id, att.n, end_time=now, end_kind=EndKind.FAILED,
                                          reason="target_gone", summary=summary)
            self.store.add_machine_event(
                now, "target_gone",
                f"job {job.id} runs on {job.spec.target} and {why}: "
                f"{att.unit if att else 'its attempt'} may still be running and billing — "
                f"end it at the provider, or {fix}")
            self.store.update_job(job.id, state=State.FAILED, reason="target_gone",
                                  summary=summary, stop_requested=None)
            self._cloud_ended(job, State.FAILED)
            self.cloud_units.pop(job.id, None)
            self.usage.pop(job.id, None)
        for job in self.store.list_jobs([State.AWAITING, State.QUEUED]):
            target = job.spec.target
            if target == LOCAL or target in self.executors:
                continue
            why, fix = self._unreachable(target)
            if target in self.cfg.clouds:
                # Still configured; only its provider failed to start. A group job that never
                # ran has already been moved to a member that works, if one could pay for it
                # (`_rebalance`, earlier in the tick), so what is left here is pinned to this
                # account or fits nowhere else. Left exactly as it is: `approve` refuses without
                # a provider and the lane only launches on targets that have one, so the job
                # cannot launch, or spend, until the provider is back.
                # Cancelling it would end a paused job whose checkpoint its next attempt resumes
                # from, with nothing able to pull it home. Said once per job, not every tick.
                if job.id not in self._stranded:
                    self._stranded.add(job.id)
                    self.store.add_machine_event(
                        now, "target_gone",
                        f"job {job.id} is waiting for {target} and {why}; it is left {job.state} "
                        f"and cannot be approved or launched until its provider is back — {fix}")
                continue
            if self.store.attempts(job.id):
                left = (f"its earlier attempts were billed, and whatever they wrote is still on "
                        f"{target}'s volume, out of reach until you {fix}, when it is pulled home")
            else:
                left = "nothing was spent"
            self.store.add_machine_event(
                now, "target_gone", f"job {job.id} is waiting for {target} and {why}; "
                f"it was cancelled rather than left waiting forever; {left}")
            self.store.update_job(
                job.id, state=State.CANCELLED, reason="target_gone",
                summary=f"{why}; {left} — submit it again to a target that works, or {fix}")
            self._cloud_ended(job, State.CANCELLED)

    def _unreachable(self, target: str) -> tuple[str, str]:
        """Why a target cannot be reached, and what would fix it. The two cases want different
        things done about them — one is a config file to put back, the other a provider that
        failed to start — and `_submit_cloud` and `approve` already take care to tell them
        apart, so the message somebody reads after their job was settled should too. A provider
        fails to start far more often over its credentials than over a missing package, and
        `build_providers` logs which it was, so that is where the fix points."""
        if target in self.cfg.clouds:
            fix = (f"fix what pasard's log says stopped {target}'s provider when it started "
                   "(a missing package, or for Modal a bad ~/.modal.toml: it needs exactly one "
                   "active profile, and the target's `profile` in it) and restart pasard")
            return f"{target} is configured but its provider could not be set up", fix
        return (f"{target} is no longer configured on this pasard",
                f"put {target} back in the config and restart pasard")

    def _expire_awaiting(self, now: float) -> None:
        """An approval nobody gave is a job nobody wants; queue_time is when it started waiting."""
        for job in self.store.list_jobs([State.AWAITING]):
            target = self.cfg.clouds.get(job.spec.target)
            if target is None or now - job.queue_time < target.approval_ttl:
                continue
            self.store.update_job(
                job.id, state=State.CANCELLED, reason="approval_expired",
                summary=f"nobody approved it within {fmt_duration(target.approval_ttl)}")
            self._cloud_ended(job, State.CANCELLED)

    def _rebalance(self, now: float) -> None:
        """Move a group job that has not launched yet off an account that can no longer pay for
        it, to the one `choose` would pick now. Runs every tick, so it reads records and cached
        rates only.

        Only group jobs that have never run or spent anything can move. A refusal before
        launch costs nothing and creates no checkpoint. Once a job runs, it is pinned to
        its account, because its checkpoint is on that account's volume, and a job that silently
        restarted somewhere else would pay twice for the same work.

        Count waiting jobs as well as settled and running costs. Waiting jobs claim an
        account's money approved ones first, then
        those still awaiting — a job nobody has approved never pushes out one somebody has, even
        when it is the one that cannot move — and within each, jobs that cannot move before jobs
        that can, each by submit order. So the job that moves is the least committed one that
        can, and a job moved to where it fits is still there on the next tick.

        A job that fits nowhere stays where it is: the budget gate blocks it there with a reason,
        and credit resets.

        An account whose provider has not loaded its first price list (`_rates_loading`) is
        neither a reason to move nor a place to move to: not being able to price a job there
        only means the table has not landed yet, and moving would drop an approval somebody gave
        for nothing. On a pasard just started, one account's table often lands before another's.
        """
        groups = self.cfg.groups()
        waiting = [j for j in self.store.list_jobs([State.QUEUED, State.AWAITING])
                   if self._is_cloud(j)]
        movable = {j.id: self._untried_accounts(j, groups) for j in waiting}
        waiting.sort(key=lambda j: (j.state != State.QUEUED, bool(movable[j.id]), j.id))
        claimed: dict[str, float] = {}

        def claim(name: str, dollars: float) -> None:
            claimed[name] = claimed.get(name, 0.0) + dollars

        def place(job: Job) -> None:
            if not movable[job.id]:
                target = self.cfg.clouds.get(job.spec.target)
                if target is not None:
                    claim(target.name, self._need(target, job))
                return
            # Where it is first, and only that account priced: the lane prices it there anyway,
            # so a job that fits costs nothing extra to check.
            here = self.cfg.clouds.get(job.spec.target)
            if here is not None and not self._movable_to(job, [here]):
                if self._rates_loading(here.name) and not self._prices(here.name, job):
                    claim(here.name, self._need(here, job))
                    return  # it may well fit here once its prices have loaded
                here = None
            if here is not None:
                need = self._need(here, job)
                if headroom(self.ledger, here, self._credit_named(here.name),
                            claimed.get(here.name, 0.0), self._health(here.name)) >= need:
                    claim(here.name, need)
                    return
            candidates = [t for t in self._movable_to(job, movable[job.id])
                          if not self._rates_loading(t.name)]
            if not candidates:
                return  # nothing can price it right now; the lane says so if it matters
            costs = self._candidate_costs(job, candidates)
            chosen = choose(candidates, self.ledger, lambda t: costs[t.name], self._running_on,
                            credit=self._credit_named, claimed=claimed, health=self._health)
            if chosen is None or chosen.name == job.spec.target:
                claim(job.spec.target, costs.get(job.spec.target, 0.0))
                return
            self._move(job, chosen, costs.get(job.spec.target, 0.0), here,
                       claimed.get(job.spec.target, 0.0), now)
            claim(chosen.name, costs[chosen.name])

        # One job at a time, each on its own: this runs before the tick enforces anything, so
        # a job whose records make it raise is logged and skipped, never left to stop the rest.
        for job in waiting:
            try:
                place(job)
            except Exception:
                log.exception("could not rebalance job %s", job.id)

    def _untried_accounts(self, job: Job, groups: dict[str, list[CloudTarget]]) -> list[CloudTarget]:
        """A job can move again after a zero-cost refusal, but never back to a refused account."""
        members = self._within_budget(job, groups.get(job.spec.group) or [])
        if not members:
            return []
        try:
            attempts = self.store.attempts(job.id)
            spend = self.store.cloud_spend_of_job(job.id)
            if not attempts:
                return [] if spend else members
            if (not members[0].credits_only or any(a.reason != ACCOUNT_UNUSABLE for a in attempts)
                    or any(row["billed"] != 0 for row in spend)):
                return []
            tried = {unit[0] for unit in map(parse_unit, (a.unit for a in attempts)) if unit}
            if job.spec.target in tried:
                return []  # _reconsider_refused handles the original refusal.
            return [t for t in members if t.name not in tried]
        except Exception:
            log.exception("could not tell whether job %s may move", job.id)
            return []

    def _candidate_costs(self, job: Job, candidates: list[CloudTarget]) -> dict[str, float]:
        """Use each account's own ceiling for credit rotation, as at submission."""
        costs = {t.name: self._need(t, job) for t in candidates}
        if candidates and not candidates[0].credits_only:
            return dict.fromkeys(costs, max(costs.values()))
        return costs

    def _need(self, target: CloudTarget, job: Job) -> float:
        """`_ceiling`, or nothing for a job that cannot be priced on `target` right now."""
        try:
            return self._ceiling(target, job)
        except (KeyError, ValueError):
            return 0.0

    def _movable_to(self, job: Job, members: list[CloudTarget]) -> list[CloudTarget]:
        """The members of `job`'s group it could run on, by the rules `_resolve_group` chose by
        at submit: a provider here, a price for its GPU, and an estimate under the account's
        `max_job_cost` and, for credit rotation, the attempt cap."""
        out = []
        for t in members:
            if t.name not in self.executors:
                continue
            try:
                est = estimate(self._hourly(t, job.spec.gpu), job.spec.est_runtime)
            except (KeyError, ValueError):
                continue
            if not self._price_issue(t, job.spec, est):
                out.append(t)
        return out

    def _prices(self, name: str, job: Job) -> bool:
        """Whether account `name` can price `job`'s GPU right now, from cached rates."""
        target = self.cfg.clouds.get(name)
        if target is None:
            return False
        try:
            self._hourly(target, job.spec.gpu)
        except (KeyError, ValueError):
            return False
        return True

    def _move(self, job: Job, chosen: CloudTarget, need: float, here: CloudTarget | None,
              claimed_here: float, now: float) -> None:
        """Point `job` at `chosen`, and say so where a person can see it: in the machine events,
        and as the job's reason (`moved`) and summary, which replace any it had. An approval it
        had not used yet is dropped and an approved job goes back to awaiting: the approvals row
        records a price but no account, and the approve dialog names whose credit pays, so a yes
        given for one person's credit must not spend another's."""
        was = job.spec.target
        who = f" ({chosen.owner})" if chosen.owner else ""
        if here is None:
            if was not in self.executors:
                why = self._unreachable(was)[0]
            elif not self._prices(was, job):
                why = f"{was} can't price {job.spec.gpu} right now{self._no_table(was)}"
            else:
                target = self.cfg.clouds[was]
                est = self._cost(target, job.spec.gpu, job.spec.est_runtime)
                issue = self._price_issue(target, job.spec, est)
                why = (f"the estimate on {was} is over --max-cost" if issue == "--max-cost"
                       else f"this run is over {was}'s max_job_cost")
        elif (bad := self._health(was)) is not None:
            why = f"{was} is refusing to launch anything: {bad}"
        elif (credit := self._credit_named(was)) is not None and credit.exhausted:
            why = f"{was} is out of credit, its provider says"
        else:
            left = headroom(self.ledger, here, credit, claimed_here)
            why = (f"{was} has ${left:.2f} left this month"
                   + (" after the jobs waiting ahead of it there" if claimed_here else "")
                   + f", and this job needs up to ${need:.2f}")
        text = f"job {job.id} moved from {was} to {chosen.name}{who} before launching: {why}"
        summary = f"moved from {was} to {chosen.name}{who} before launching, because {why}"
        values: dict = {"spec": replace(job.spec, target=chosen.name), "reason": "moved"}
        # Any reason it had (a bounce for a price rise, say) described the account it has left.
        n = len(self.store.attempts(job.id)) + 1
        if any(r["attempt"] == n for r in self.store.approvals(job.id)):
            self.store.drop_approval(job.id, n)
            whose = chosen.owner or chosen.name
            summary += (f". It was approved to spend {was}'s credit, not {whose}'s, so approve "
                        "it again for it to run")
            text += "; its approval was for the other account, so it waits to be approved again"
        if job.state == State.QUEUED:
            values.update(state=State.AWAITING, queue_time=now)
        values["summary"] = summary
        self.store.update_job(job.id, **values)
        self.store.add_machine_event(now, "cloud_moved", text)
        self.changed()

    def _pause_overdue(self, now: float) -> None:
        """Stop a cloud attempt that has used the run time its approval bought. The wrapper
        enforces a limit of its own, but that one is the sandbox's backstop: pausing from here
        keeps the decision (and the deadline it is measured against) with the daemon.

        This is the only thing that stops a running attempt, so it is also where the dollar caps
        are enforced: `_attempt_seconds` holds the attempt to the shorter of the window its own
        approvals row bought (including any extension `_extend` has granted since) and what its
        dollar cap (`--max-cost`, or what is left of the job's lifetime cap) buys at today's rate.
        A job stopped for any of these reasons pauses and returns for approval.

        Driven from the store, not from this tick's statuses: a status read that threw is not a
        reason to let an attempt bill past the time somebody approved."""
        for job in self.store.list_jobs([State.RUNNING]):
            target = self.cfg.clouds.get(job.spec.target)
            if (not self._is_cloud(job) or job.stop_requested or target is None
                    or job.spec.target not in self.executors):
                # No provider, nothing to stop it with: once it is back, the first tick pauses
                # an attempt that ran past its approval meanwhile.
                continue
            att = self.store.current_attempt(job.id)
            if att is None:
                continue
            approved = self._attempt_seconds(job, att, target)
            if now - att.start_time < approved:
                continue
            try:
                self._executor(job).stop(att.unit)
            except Exception:
                # Nothing was asked to stop, so leave the job running and ask again next tick
                # rather than record a stop that never happened.
                log.exception("job %s could not be paused at its approved run time", job.id)
                continue
            if approved < self._window(job.spec, target) - 1:
                # The pause itself reads the same either way ("paused at its approved run time"),
                # so say which of the deadlines was the short one while it is still known. A
                # second of slack, because an uncapped approval's window comes back from dollars
                # to seconds with float noise on it.
                if self._cap_binds(job, target, att.n) == "max_cost":
                    self.store.add_machine_event(
                        now, "max_cost", f"job {job.id} has run for the "
                        f"${job.spec.max_cost:.2f} its --max-cost allows; pausing it for approval")
                else:
                    self.store.add_machine_event(
                        now, "job_cap", f"job {job.id} has run for the "
                        f"${self._job_left(job, target, att.n):.2f} left of the "
                        f"${target.max_job_cost:.2f} one job may spend on {target.name} "
                        "(max_job_cost); pausing it")
            self.store.update_job(job.id, state=State.STOPPING, stop_requested="pause")

    def _sample_machine(self) -> None:
        if self.probe is None:
            return
        total, available = self.probe.meminfo()
        self.sample = MachineSample(total, available, self.probe.psi_some_avg10())
        self.pool = pool_size(total, self.cfg)
        self.gpu = self.probe.gpu_process_memory()

    def _poll(self) -> None:
        # Two books, because a cloud attempt has no cgroup and no claim on the local pool:
        # `units` is what _measure, the watchdog and the pool accounting work from.
        self.units = {}
        self.cloud_units = {}
        for job in self.store.list_jobs(ACTIVE):
            if not self._is_cloud(job) and self.executor is None:
                continue
            if self._is_cloud(job) and job.spec.target not in self.executors:
                continue  # left running by `_drop_unreachable` until its provider is back
            try:
                att = self.store.current_attempt(job.id)
                self._read_events(job, att)
                st = self._executor(job).status(att.unit)
                if st is None:
                    self._finish(job.id, None, lost=not job.stop_requested)
                elif st.exited:
                    self._finish(job.id, st)
                elif self._is_cloud(job):
                    self.cloud_units[job.id] = st
                else:
                    self.units[job.id] = st
            except Exception:
                log.exception("poll failed for job %s", job.id)

    def _read_events(self, job: Job, att: Attempt) -> None:
        events, offset = read_new(self.job_dir(job.id) / "events.jsonl", job.events_offset, job.id)
        if offset == job.events_offset:
            return
        now = self.clock()
        for e in events:
            self.store.add_event(job.id, att.n, now, e.kind, e.step, e.payload)
            if e.kind == "resumed" and att.n > 1 and att.restart_cost is None:
                att.restart_cost = restart_cost(att.start_time, now)
                self.store.update_attempt(job.id, att.n, restart_cost=att.restart_cost)
        self.store.update_job(job.id, events_offset=offset)

    def _finish(self, job_id: int, st: UnitState | None, lost: bool = False) -> None:
        now = self.clock()
        job = self.job(job_id)
        att = self.store.current_attempt(job_id)
        tail = _tail(self.job_dir(job_id) / "output.log", LOG_TAIL_LINES)
        if job.stop_requested == "cancel":
            # A user cancel wins even over a same-window watchdog OOM kill: the user asked for
            # the job to stop, so it should end CANCELLED, not get a free requeue as a "failed"
            # attempt. Ordering below this point: oom, then preempt.
            kind, reason, summary = EndKind.CANCELLED, "cancelled", "cancelled while running"
        elif job_id in self.oom_killed:
            # Takes priority even if a preempt was also requested this tick: the job is
            # already dead from the watchdog's kill, and reporting anything else would let it
            # requeue without consuming a retry, looping on the same OOM forever.
            kind, reason = EndKind.FAILED, "oom"
            summary = (f"exceeded its {fmt_gib(self.limit(job))} limit "
                       f"(peak {fmt_gib(att.peak_mem)}) during memory pressure")
        elif job.stop_requested == "preempt":
            kind, reason, summary = EndKind.PREEMPTED, "preempted", "preempted by a higher bid"
        elif lost:
            kind, reason = EndKind.FAILED, "lost"
            summary = "the job's process disappeared (did pasard or the machine restart?)"
        elif self._is_cloud(job) and st is not None and st.result == ACCOUNT_UNUSABLE:
            # Above the pause: it never ran, so there is no run time to have paused at.
            kind, reason = EndKind.FAILED, ACCOUNT_UNUSABLE
            summary = f"{job.spec.target} refused to start it: {st.refusal}"
        elif (self._is_cloud(job) and st is not None and st.result == "success"
              and st.exit_code == 0 and not st.signal):
            # An attempt whose wrapper reported a clean exit has finished, even if a pause was
            # asked for in the same window: recording that as paused would send a job that
            # already succeeded back for approval and pay to run it a second time. A cancel is
            # still above this: the user asked for the job to stop.
            #
            # Cloud only, explicitly. `result` is two vocabularies in one field — the wrapper's
            # account for a cloud attempt, systemd's `Result` for a local one — and this branch
            # is reasoning about the wrapper's. Today a local job reaching it would fall through
            # to the same answer below, but only because "success" happens to mean the same in
            # both; nothing but this guard keeps that true.
            kind, reason, summary = EndKind.COMPLETED, None, ""
        elif job.stop_requested == "pause" or st.result == "time_limit":
            kind, reason = EndKind.PAUSED, "time_limit"
            summary = "paused at its approved run time; approve it again to carry on"
        elif st.result == "reclaimed":
            # With a $0 spending limit, an account running out of credit mid-attempt ends it
            # exactly as a reclaim does. Pausing that would ask a person to approve an attempt
            # the provider will only refuse, so an account its provider says is out of credit
            # fails the job instead, saying why.
            credit = self._credit_named(job.spec.target)
            if credit is not None and credit.exhausted:
                kind, reason = EndKind.FAILED, "out_of_credit"
                summary = self._out_of_credit(job, credit)
            else:
                kind, reason = EndKind.PAUSED, "cloud_preempted"
                summary = "the provider took the machine back; approve it again to carry on"
                # The cached figure may be minutes old, and this is what running out looks
                # like: read the books now, so the next reclaim or group submit knows.
                self._read_credit(job.spec.target)
        elif st.exit_code == 0 and st.signal is None:
            kind, reason, summary = EndKind.COMPLETED, None, ""
        else:
            # A cloud attempt never touched the local GPU, so this machine's Xid errors say
            # nothing about why it failed.
            xids = 0 if self._is_cloud(job) else self.probe.xid_errors(att.start_time, now)
            d = diagnose(exit_code=st.exit_code, signal=st.signal, result=st.result, log_tail=tail,
                         xid_errors=xids)
            kind, reason, summary = EndKind.FAILED, d.reason, d.summary
        wasted = None
        if kind in (EndKind.PREEMPTED, EndKind.PAUSED, EndKind.FAILED):
            ckpt = self.store.last_event(job_id, "checkpoint", attempt=att.n)
            wasted = wasted_work(now, att.start_time, ckpt["ts"] if ckpt else None,
                                 self.store.has_events(job_id))
        self.store.update_attempt(
            job_id, att.n, end_time=now, end_kind=kind,
            exit_code=st.exit_code if st else None, signal=st.signal if st else None,
            reason=reason, summary=summary, log_tail=tail, wasted_work=wasted,
        )
        if self._is_cloud(job):
            self._settle_spend(job, att, now, refused=reason == ACCOUNT_UNUSABLE)
        if st is not None:
            # Never after a status() of None: for a cloud attempt that is already terminal, and
            # the executor has ended and forgotten the sandbox itself.
            self._executor(job).cleanup(att.unit)
        self.oom_killed.discard(job_id)
        self.usage.pop(job_id, None)
        self.cloud_units.pop(job_id, None)
        moved = None  # the job's spec on another account, if a refusal moves it there
        if kind == EndKind.COMPLETED:
            state, retries_used = State.COMPLETED, job.retries_used
        elif kind == EndKind.CANCELLED:
            state, retries_used = State.CANCELLED, job.retries_used
        elif kind == EndKind.PREEMPTED:
            state, retries_used = State.QUEUED, job.retries_used
        elif kind == EndKind.PAUSED:
            state, retries_used = State.AWAITING, job.retries_used
            # Only the job's own pauses: a provider reclaim is not its fault, which is why it
            # costs no retry either, and a well-behaved job on a spot-style provider must not
            # spend its budget of pauses on the provider's behalf.
            paused = sum(1 for a in self.store.attempts(job_id)
                         if a.end_kind == EndKind.PAUSED and a.reason == "time_limit")
            if paused >= PAUSE_LIMIT:
                # A pause costs no retry, so nothing else bounds this: a job that never
                # checkpoints would pause, resume from the start and pause again forever, on
                # hardware billed by the second.
                state, reason = State.FAILED, "pause_limit"
                summary = (f"ran out of its approved time {paused} times without finishing; "
                           "submit it again with a longer --time, or make sure it checkpoints "
                           "and resumes")
            elif self._at_job_cap(job):
                # Waiting, not failed, but "approve it again" would be wrong: approval is refused
                # until the cap is raised, and whoever reads this should know that up front.
                reason = "job_cap"
                summary = self._cap_reached(job, self.cfg.clouds[job.spec.target], now)
        elif reason == ACCOUNT_UNUSABLE:
            retries_used = job.retries_used
            state, summary, moved = self._after_refusal(job, summary, now)
        else:
            state, retries_used = self._retry_state(job)
        extra = {}
        if moved is not None:
            extra["spec"] = moved
        if state == State.AWAITING:
            # It starts waiting for a person now, and approval_ttl is measured from here.
            extra["queue_time"] = now
        self.store.update_job(job_id, state=state, reason=reason, summary=summary,
                              stop_requested=None, retries_used=retries_used, **extra)
        # Its pull is queued, never run here: this is the tick. `TERMINAL` excludes AWAITING,
        # whose checkpoint is what the next attempt resumes from.
        self._cloud_ended(job, state)
        if self.metrics is not None and not self._is_cloud(job):
            # The metrics recorder summarises this machine's GPU over the attempt's window,
            # which has nothing to do with a job that ran somewhere else.
            self.metrics.record(job_id, att.n, att.start_time, now)

    def _out_of_credit(self, job: Job, credit: Credit) -> str:
        """Why a job whose attempt the provider ended on an account out of credit has failed:
        whose account, that it was not the job's fault, and where it can run instead."""
        target = self.cfg.clouds[job.spec.target]
        whose = f" ({target.owner}'s account)" if target.owner else ""
        resets = time.strftime("%Y-%m-%d", time.gmtime(credit.cycle_end))
        where = (f"`--on {job.spec.group}` picks an account in the group that has some"
                 if job.spec.group else "on another account")
        return (f"{target.name}{whose} is out of credit: its provider says this cycle's free "
                f"allowance is used up (${credit.used:.2f} spent) and ended the attempt — not "
                "because of anything the job did. Approving it again would only be refused, so "
                f"it has failed rather than waited for approval. Submit it again with credit "
                f"left ({where}), or on {target.name} once its next cycle starts on {resets} "
                "UTC. A new job starts over from scratch; this one's checkpoint is pulled home "
                f"now it has ended (automatically, or `pasar pull {job.id}`)")

    def _settle_spend(self, job: Job, att, now: float, refused: bool = False) -> None:
        """Write what a cloud attempt really cost, now that its run time is known.

        Until here the ledger holds the ceiling from launch — the most the attempt could bill —
        because before it runs that is the only figure there is. Leaving it there charges the
        month for time nobody used: a job approved for fifteen minutes that finishes in ninety
        seconds would spend a tenth of a small allowance on its own. The rate somebody approved,
        times the seconds actually run, is not the provider's invoice, but it is within rounding
        of it and it exists now, which the invoice does not — Modal's own figures arrive hours
        later. A provider that can report real billing later writes over this same column.

        An attempt its account `refused` never had a sandbox, so it cost nothing, however long
        the refusal took to be read: it settles at $0.
        """
        if refused:
            self.ledger.settle(job.spec.target, job.id, att.n, 0.0)
            return
        rate = next((a["hourly_rate"] for a in self.store.approvals(job.id)
                     if a["attempt"] == att.n), None)
        if not rate or att.start_time is None:
            # Nothing ever priced this attempt, so there is nothing truer than its estimate.
            return
        self.ledger.settle(job.spec.target, job.id, att.n, estimate(rate, now - att.start_time))

    def _measure(self, now: float) -> None:
        self.usage = {}
        claimed: set[int] = set()
        for job_id, st in self.units.items():
            cg = st.control_group
            pids = self.probe.cgroup_pids(cg) if cg else []
            claimed.update(pids)
            used = (self.probe.cgroup_memory(cg) if cg else 0) + sum(self.gpu.get(p, 0) for p in pids)
            self.usage[job_id] = used
            att = self.store.current_attempt(job_id)
            if used > att.peak_mem:
                self.store.update_attempt(job_id, att.n, peak_mem=used)
            self.usage_history.setdefault(job_id, deque(maxlen=USAGE_HISTORY)).append((now, used))
        self.external = sum(v for pid, v in self.gpu.items() if pid not in claimed)

    def _enforce(self, now: float) -> None:
        limits = {j.id: self.limit(j) for j in self.store.list_jobs([State.RUNNING])
                  if j.id in self.usage}
        before = self.watchdog.pressure_since
        victim = self.watchdog.check(now, self.sample, self.usage, limits)
        after = self.watchdog.pressure_since
        if before is None and after is not None:
            self.store.add_machine_event(now, "pressure", "memory pressure started")
        elif before is not None and after is None:
            self.store.add_machine_event(
                now, "pressure_end", f"memory pressure ended after {fmt_duration(now - before)}")
        if victim is not None:
            self.executor.kill(self.store.current_attempt(victim).unit)
            self.oom_killed.add(victim)
            self.store.add_machine_event(
                now, "oom_kill", f"killed #{victim}: using {fmt_gib(self.usage[victim])}, "
                                 f"limit {fmt_gib(limits[victim])}")

    def _remaining(self, job: Job, now: float) -> float:
        left, _ = remaining_time(self.store, job, self.store.attempts(job.id), now)
        return max(MIN_REMAINING, left)

    def snapshot(self) -> tuple[list[Queued], list[Running]]:
        """The scheduler's view of the world: queued needs and expected run times, running
        charges and projected ends. Local jobs only: a cloud job holds none of this pool, and
        counting it here would charge the local GPU for a machine somewhere else."""
        if self.executor is None:
            return [], []
        now = self.clock()
        queued = [Queued(j.id, j.bid, j.queue_time, self.limit(j), j.spec.preemptible,
                         j.spec.preempt, self._remaining(j, now))
                  for j in self.store.list_jobs([State.QUEUED]) if not self._is_cloud(j)]
        running = []
        for j in self.store.list_jobs(ACTIVE):
            if self._is_cloud(j):
                continue
            att = self.store.current_attempt(j.id)
            charge = max(self.limit(j), self.usage.get(j.id, 0))
            # A job the watchdog already killed this tick is as good as gone: treat it like a
            # stopping job (not a preemption candidate, its charge counts as "incoming" free
            # space) rather than let the scheduler pick an already-dead job as a victim.
            stopping = j.state == State.STOPPING or j.id in self.oom_killed
            end = now if stopping else now + self._remaining(j, now)
            running.append(Running(j.id, j.bid, att.start_time, charge, j.spec.preemptible,
                                   stopping=stopping, end=end, preempt=j.spec.preempt))
        return queued, running

    def maintenance(self) -> float | None:
        """When maintenance was turned on, or None: running jobs finish and no local job starts.
        Cloud jobs are not held, since they don't run on this machine."""
        return cpu.maintenance_since(cpu.default_directory())

    def free(self, running: list[Running]) -> int:
        return self.pool - self.external - sum(r.charge for r in running)

    def _schedule(self, now: float) -> None:
        queued, running = self.snapshot()
        if self.maintenance() is not None:
            self.decision = Decision(blocked=[q.job_id for q in order_queue(queued)])
            return
        self.decision = decide(queued, running, self.free(running), now)
        for job_id in self.decision.preempt:
            self.store.update_job(job_id, state=State.STOPPING, stop_requested="preempt")
            self.executor.stop(self.store.current_attempt(job_id).unit)
        for job_id in self.decision.launch:
            self._launch(self.job(job_id), now)

    def _schedule_cloud(self, now: float) -> None:
        """One lane per target: bid order, the concurrency cap, then the budget."""
        self.cloud_decisions = {}
        short = self._hold_modal_leases()
        waiting: set[int] = set()
        for name, ex in self._cloud_executors():
            target = self.cfg.clouds.get(name)
            if target is None:
                continue
            queued = []
            for job in self.store.list_jobs([State.QUEUED]):
                if job.spec.target != name:
                    continue
                try:
                    # The same ceiling the launch records against the budget: the most this
                    # attempt can bill, its dollar caps included.
                    price = self._ceiling(target, job)
                except (KeyError, ValueError):
                    log.warning("job %s has no price on %s; leaving it queued", job.id, name)
                    continue
                queued.append(CloudQueued(job.id, job.bid, job.queue_time, price))
            running = self._running_on(name)
            storage_left = None
            if target.storage_limit and queued:
                storage_left, stored = self._storage(target)
                there = {q.job_id: stored.get(q.job_id, 0) for q in queued}
                queued = [replace(q, storage=self._storage_reserved(self.job(q.job_id), target,
                                                                    there[q.job_id])
                                  - there[q.job_id]) for q in queued]
            # settled_* and committed, never spent_*: the first pair excludes open attempts,
            # which committed() is already pricing, so each attempt is counted exactly once.
            if target.credits_only:
                # The lane deducts running commitments and each eligible queued reservation
                # in bid order. A missing balance must block even a sub-cent launch.
                credit = self.cloud_credit(target)
                remaining = credit_budget(self.ledger, target, credit)
                if remaining <= 0 or self._health(name) is not None:
                    decision = CloudDecision(blocked={q.job_id: "budget" for q in queued})
                else:
                    lane = replace(target, monthly_budget=remaining, probe_past_budget=False)
                    decision = decide_cloud(queued, running, lane, spent_day=0, spent_month=0,
                                            committed=self.ledger.committed(name),
                                            storage_left=storage_left)
            else:
                decision = decide_cloud(queued, running, target,
                                        spent_day=self.ledger.settled_day(name),
                                        spent_month=self.ledger.settled_month(name),
                                        committed=self.ledger.committed(name),
                                        storage_left=storage_left)
            self._gate_modal(decision, target, short, waiting, now)
            self.cloud_decisions[name] = decision
            if decision.probe is not None:
                # Worth a line somebody can find later: this attempt ran against the target's own
                # arithmetic, and whether it starts or is refused is the only real answer about
                # how much credit is left.
                self.store.add_machine_event(
                    now, "budget_probe",
                    f"job {decision.probe} launched on {name} past its "
                    f"${target.monthly_budget:.2f} budget: pasar's estimate says there is nothing "
                    "left, so the provider is being asked directly")
            for job_id in decision.launch:
                self._launch_cloud(self.job(job_id), target, ex, now)
                if job_id in self._modal_leases and self.job(job_id).state not in ACTIVE:
                    self._modal_leases.pop(job_id).release()
        for job_id in set(self._modal_tickets) - waiting:
            self._modal_tickets.pop(job_id).release()

    def _modal_dir(self, target: CloudTarget) -> Path | None:
        if target.provider != "modal":
            return None
        if target.name not in self._modal_dirs:
            try:
                self._modal_dirs[target.name] = modal_accounts.directory(target.profile or None)
            except KeyError as e:
                log.warning("%s has no shared Modal account cap: %s", target.name, e)
                self._modal_dirs[target.name] = None
        return self._modal_dirs[target.name]

    @staticmethod
    def _modal_label(job: Job, target: CloudTarget, since: float) -> dict:
        return {"client": "pasar", "name": job.spec.name or f"job {job.id}",
                "project": Path(job.spec.cwd).name, "source": f"pasar:{target.name}",
                "since": since, "job": job.id, "bid": job.spec.bid}

    def _hold_modal_leases(self) -> set[Path]:
        """Release the account leases of Modal jobs that have ended and take them again for live
        ones this process holds none for — after a restart, all of them. Returns the accounts
        that could not cover every live job, where nothing new may start."""
        active = {j.id: j for j in self.store.list_jobs(ACTIVE)}
        for job_id in set(self._modal_leases) - set(active):
            self._modal_leases.pop(job_id).release()
        short: set[Path] = set()
        for job in active.values():
            target = self.cfg.clouds.get(job.spec.target)
            d = self._modal_dir(target) if target is not None else None
            if job.id in self._modal_leases or d is None or d in short:
                continue
            att = self.store.current_attempt(job.id)
            since = att.start_time if att is not None else self.clock()
            # Ahead of any waiter: this job is already running on the account.
            lease = modal_accounts.try_acquire(d, self._modal_label(job, target, since),
                                               waiter_path=None, first_eligible=lambda: None)
            if lease is None:
                log.warning("%s's Modal account is over its cap of %d with job %s running",
                            target.name, modal_accounts.LIMIT, job.id)
                short.add(d)
            else:
                self._modal_leases[job.id] = lease
        return short

    def _gate_modal(self, decision: CloudDecision, target: CloudTarget, short: set[Path],
                    waiting: set[int], now: float) -> None:
        """Take an account lease for each launch the lane decided on; a job that cannot get one
        stays queued, holding its place in the account's queue."""
        d = self._modal_dir(target)
        if d is None:
            return
        for job_id in list(decision.launch):
            ticket = self._modal_tickets.get(job_id)
            lease = None
            if d not in short:
                job = self.job(job_id)

                def acquired(job_id=job_id) -> None:
                    self._modal_tickets.pop(job_id).release()

                lease = modal_accounts.try_acquire(
                    d, self._modal_label(job, target, now),
                    waiter_path=ticket.path if ticket else None,
                    first_eligible=lambda: modal_accounts.first_eligible(d),
                    renew=ticket.renew if ticket else None,
                    on_acquired=acquired if ticket else None)
            if lease is not None:
                self._modal_leases[job_id] = lease
                continue
            # Everything behind a job that cannot start waits too, so the queue keeps its order.
            short.add(d)
            if ticket is None:
                ticket = self._modal_tickets[job_id] = modal_accounts.ticket(
                    d, self._modal_label(self.job(job_id), target, now))
            else:
                ticket.renew()
            waiting.add(job_id)
            decision.launch.remove(job_id)
            decision.blocked[job_id] = "concurrency"
            if decision.probe == job_id:
                decision.probe = None

    def _fail_launch(self, job: Job, n: int, unit: str, now: float, message: str) -> None:
        self.store.insert_attempt(Attempt(job.id, n, unit, now, end_time=now,
                                          end_kind=EndKind.FAILED, reason="launch_error",
                                          summary=message))
        state, retries_used = self._retry_state(job)
        self.store.update_job(job.id, state=state, reason="launch_error", summary=message,
                              retries_used=retries_used)
        self._cloud_ended(job, state)

    def _refused_at_launch(self, job: Job, n: int, unit: str, now: float, why: str) -> None:
        """`_fail_launch` for a launch its account refused outright (`AccountUnusable`), which
        may yet move the job to a sibling account rather than fail it: see `_after_refusal`."""
        summary = f"{job.spec.target} refused to start it: {why}"
        self.store.insert_attempt(Attempt(job.id, n, unit, now, end_time=now,
                                          end_kind=EndKind.FAILED, reason=ACCOUNT_UNUSABLE,
                                          summary=summary))
        state, summary, moved = self._after_refusal(job, summary, now)
        extra: dict = {"spec": moved} if moved is not None else {}
        if state == State.AWAITING:
            extra["queue_time"] = now
        self.store.update_job(job.id, state=state, reason=ACCOUNT_UNUSABLE, summary=summary,
                              **extra)
        self._cloud_ended(job, state)

    def _after_refusal(self, job: Job, summary: str,
                       now: float) -> tuple[State, str, JobSpec | None]:
        """What becomes of a job whose account has just refused to start it (its attempt is
        already recorded as refused): `(state, summary, moved)`, `moved` being its spec on a
        sibling account, or None if it stays put.

        It moves only if it came from a group and no attempt of it has ever run — every one was
        refused before a sandbox existed — because only then has it spent nothing and left no
        checkpoint behind: a job that has run is pinned to the account whose volume holds its
        checkpoint, and moving it would start it over on somebody else's credit. Each account is
        tried once, so a group none of whose accounts will launch fails the job promptly, naming
        every refusal, instead of passing it round for ever.

        A move always sends it back to a person (`awaiting`, still `account_unusable`), with no
        approval carried over: the one it had was a yes to spending the refusing account's
        owner's credit, and the approve dialog names whose credit pays, so it must not spend
        somebody else's. The move is written to the machine events like any other (`_move`).

        A sibling whose prices have not loaded yet (`_rates_loading`) cannot be judged either
        way, so when no other sibling takes the job and one is still loading, it is neither
        moved nor failed: it stays `awaiting` on the account that refused it, saying so, and
        `_reconsider_refused` asks again on every tick until that sibling's table lands (or its
        provider stops waiting for one, `Provider.rates_ready`). A person may still approve it
        there in the meantime, to try the refusing account again; the summary says both."""
        attempts = self.store.attempts(job.id)
        earlier = [a for a in attempts if a.reason != ACCOUNT_UNUSABLE]
        if earlier:
            return State.FAILED, f"{summary}. {self._pinned(earlier)}", None
        if not job.spec.group:
            return State.FAILED, summary, None
        tried = {unit[0] for unit in map(parse_unit, (a.unit for a in attempts)) if unit}
        siblings = self._within_budget(job, self.cfg.groups().get(job.spec.group, []))
        left = [t for t in siblings if t.name not in tried]
        chosen, skipped, loading = self._sibling(job, left)
        if chosen is None and loading:
            which = " or ".join(loading)
            their = "its" if len(loading) == 1 else "their"
            pending = "prices and balances" if left[0].credits_only else "prices"
            failed = "; ".join(f"{n}: {err}" for n in loading if (err := self._rates_failure(n)))
            return State.AWAITING, (
                f"{summary}; approve it to retry on {job.spec.target}, or wait for it to move to "
                f"{which} once {their} {pending} have loaded"
                + (f" (they have failed to load so far: {failed})" if failed else "")), None
        if chosen is None:
            everywhere = "; ".join(a.summary for a in attempts)
            if skipped:
                everywhere += (f"; no other {job.spec.group} account could take it: "
                               + "; ".join(skipped))
            else:
                everywhere += f"; no other {job.spec.group} account is left to try"
            return State.FAILED, everywhere, None
        was = self.cfg.clouds.get(job.spec.target)
        was_who = f" ({was.owner})" if was is not None and was.owner else ""
        who = f" ({chosen.owner})" if chosen.owner else ""
        self.store.add_machine_event(
            now, "cloud_moved",
            f"job {job.id} moved from {job.spec.target}{was_who} to {chosen.name}{who} before "
            f"it ever ran, because {summary}; it waits to be approved again for "
            f"{chosen.owner or chosen.name}'s credit")
        self.changed()
        summary = (f"{summary}; moved to {chosen.name}{who}, so approve it again for it to "
                   f"spend {chosen.owner or chosen.name}'s credit")
        return State.AWAITING, summary, replace(job.spec, target=chosen.name)

    @staticmethod
    def _pinned(earlier: list[Attempt]) -> str:
        """Why a refused job stays where it is, from what its earlier attempts really did."""
        ran = [a for a in earlier if a.reason != "launch_error"]
        if ran:
            where = sorted({u[0] for u in map(parse_unit, (a.unit for a in ran)) if u})
            return (f"It has already run on {', '.join(where)}, whose volume holds anything it "
                    "saved, so it is not moved to another account")
        reasons = ", ".join(sorted({a.reason or "no reason" for a in earlier}))
        return (f"An earlier attempt of it failed for another reason ({reasons}), and a job is "
                "only moved to another account when its account refused every attempt it had")

    def _sibling(self, job: Job, members: list[CloudTarget]
                 ) -> tuple[CloudTarget | None, list[str], list[str]]:
        """The account `_resolve_group` would pick for `job` among `members`, why each of the
        others could not take it (`"name: why"`), which is what a job that ends up with none
        tells whoever reads its summary, and the names of those skipped only for now, because
        their prices or required balances are still loading. Held to the same rules as a submit,
        except that the job exists by now, so each account is asked for its real ceiling for it
        (`_ceiling`), and the money jobs already waiting on each account will need is counted,
        as `_rebalance` counts it (`_waiting_claims`)."""
        skipped: dict[str, str] = {}
        loading: list[str] = []
        claimed = self._waiting_claims(exclude=job.id)
        priced = self._estimates(job.spec, members)
        fits = []
        for t in members:
            why = self._health(t.name)
            if t.name not in self.executors:
                skipped[t.name] = "no provider on this pasard"
            elif why is not None:
                skipped[t.name] = f"refusing to launch anything: {why}"
            elif self._rates_loading(t.name):
                skipped[t.name] = "its prices are still loading"
                loading.append(t.name)
            elif t.name not in priced:
                skipped[t.name] = f"has no price for {job.spec.gpu}{self._no_table(t.name)}"
            elif issue := self._price_issue(t, job.spec, priced[t.name]):
                skipped[t.name] = f"the run is over its {issue}"
            elif t.credits_only and self._credit_named(t.name) is None:
                # A refresh may finish between reading the cache and taking the lock.
                # In either case the next tick can retry without spending anything.
                with self._credit_lock:
                    reading = t.name in self._credit_reading
                if reading or self.cached_credit(t) is not None:
                    loading.append(t.name)
                skipped[t.name] = "no current credit balance"
            else:
                fits.append(t)
        chosen = None
        if fits:
            costs = self._candidate_costs(job, fits)
            chosen = choose(fits, self.ledger, lambda t: costs[t.name], self._running_on,
                            credit=self._credit_named, claimed=claimed, health=self._health)
        if chosen is None:
            for t in fits:
                credit = self._credit_named(t.name)
                if credit is not None and credit.exhausted:
                    skipped[t.name] = "out of credit, its provider says"
                    continue
                waiting = claimed.get(t.name, 0.0)
                left = headroom(self.ledger, t, credit, waiting)
                skipped[t.name] = (f"only ${left:.2f} left of ${t.monthly_budget:.2f} this month"
                                   + (" after the jobs waiting on it" if waiting else ""))
        return (chosen, [f"{t.name}: {skipped[t.name]}" for t in members if t.name in skipped],
                loading)

    def _reconsider_refused(self, now: float) -> None:
        """Settle each refused group job `_after_refusal` left waiting for a sibling's prices to
        load: once they have, it is moved or failed exactly as it would have been at the
        refusal. Such a job is known from its records alone — awaiting, `account_unusable`,
        and still on the account its last attempt was refused by (one already moved is on
        another, waiting for its approval there) — so a restart loses nothing. Runs every
        tick, from memory and cached rates only, and before the tick enforces anything: a job
        whose records make this raise is logged and skipped, never allowed to stop the rest."""
        for job in self.store.list_jobs([State.AWAITING]):
            if job.reason != ACCOUNT_UNUSABLE or not job.spec.group or not self._is_cloud(job):
                continue
            try:
                self._reconsider(job, now)
            except Exception:
                log.exception("could not reconsider refused job %s", job.id)

    def _reconsider(self, job: Job, now: float) -> None:
        attempts = self.store.attempts(job.id)
        if not attempts or attempts[-1].reason != ACCOUNT_UNUSABLE:
            return
        refused_by = parse_unit(attempts[-1].unit)
        if refused_by is None or refused_by[0] != job.spec.target:
            return
        state, summary, moved = self._after_refusal(job, attempts[-1].summary, now)
        if state == State.AWAITING and moved is None:
            if summary != job.summary:  # still loading, or now failing to load
                self.store.update_job(job.id, summary=summary)
            return
        extra: dict = {"spec": moved} if moved is not None else {}
        if state == State.AWAITING:
            extra["queue_time"] = now
        self.store.update_job(job.id, state=state, summary=summary, **extra)
        self._cloud_ended(job, state)
        self.changed()

    def _waiting_claims(self, exclude: int) -> dict[str, float]:
        """Dollars the cloud jobs waiting on each account (queued or awaiting, other than job
        `exclude`) will need: the money `_rebalance` counts as already spoken for, which neither
        the ledger nor the provider's books can see yet."""
        claimed: dict[str, float] = {}
        for j in self.store.list_jobs([State.QUEUED, State.AWAITING]):
            target = self.cfg.clouds.get(j.spec.target)
            if j.id == exclude or target is None or not self._is_cloud(j):
                continue
            claimed[target.name] = claimed.get(target.name, 0.0) + self._need(target, j)
        return claimed

    def _launch(self, job: Job, now: float) -> None:
        prior = self.store.attempts(job.id)
        n = len(prior) + 1
        unit = f"pasar-job-{job.id}-{n}"
        d = self.job_dir(job.id)
        # The cgroup cap only keeps a job from taking the machine down, so every job gets the
        # full pool, as a whole-GPU job would. A shared job may run past its reservation while
        # the machine has room: the watchdog alone stops it, and only under sustained pressure.
        # The cap must also be stable: unlike limit(), it is not pool - external, or it would
        # shrink/grow as foreign processes come and go and could even go to zero.
        mem_max = reservation(None, self.pool, self.cfg)
        try:
            base = {k: os.environ[k] for k in _BASE_ENV_KEYS if k in os.environ}
            # Drop any PASAR_* keys the submitter's own environment happened to carry (e.g. a
            # stale PASAR_MEM_LIMIT_BYTES) before overlaying the fresh ones we set below.
            stored = {k: v for k, v in json.loads((d / "env.json").read_text()).items()
                     if not k.startswith("PASAR_")}
            env = {**base, **stored}
            env.update(
                PASAR_JOB_ID=str(job.id), PASAR_ATTEMPT=str(n),
                PASAR_RESUMING="1" if n > 1 else "0", PASAR_EVENTS=str(d / "events.jsonl"),
                PASAR_JOB_DIR=str(d), PASAR_GRACE_SECONDS=str(job.spec.grace),
            )
            if job.spec.mem_request is not None:
                env["PASAR_MEM_LIMIT_BYTES"] = str(self.limit(job))
            _write_private(d / "launch.json",
                           json.dumps({"command": job.spec.command, "cwd": job.spec.cwd, "env": env}))
            with (d / "output.log").open("a") as f:
                f.write(_separator(n, now, prior[-1] if prior else None))
        except (OSError, ValueError) as e:
            self._fail_launch(job, n, unit, now, str(e))
            return
        if not Path(job.spec.cwd).is_dir():
            self._fail_launch(job, n, unit, now,
                              f"working directory no longer exists: {job.spec.cwd}")
            return
        try:
            self.executor.launch(LaunchRequest(unit, str(d), str(d / "output.log"), mem_max,
                                               job.spec.grace))
        except LaunchError as e:
            self._fail_launch(job, n, unit, now, str(e))
            return
        self.store.insert_attempt(Attempt(job.id, n, unit, now))
        self.usage_history[job.id] = deque(maxlen=USAGE_HISTORY)
        self.store.update_job(job.id, state=State.RUNNING, reason=None, summary="")

    def _cloud_env(self, d: Path, job: Job, target: CloudTarget, n: int) -> dict[str, str]:
        """What the container gets. The submitter's environment is not shipped: only the
        variables the target allows through and the ones the job asked for by name."""
        allowed = set(target.env_passthrough) | set(job.spec.env_keys)
        stored = json.loads((d / "env.json").read_text())
        env = {k: v for k, v in stored.items() if k in allowed and not k.startswith("PASAR_")}
        for k in target.env_passthrough:
            if k not in env and k in os.environ:
                env[k] = os.environ[k]
        # A cloud attempt's persist dir is shared by every attempt of the job, so a second one
        # really may have a checkpoint waiting: this is the flag that tells the job to look. Not
        # after attempts its account only refused, though: those never ran, and a job moved to
        # another account by one has nothing there at all.
        ran = any(a.reason != ACCOUNT_UNUSABLE for a in self.store.attempts(job.id))
        env.update(PASAR_JOB_ID=str(job.id), PASAR_ATTEMPT=str(n),
                   PASAR_RESUMING="1" if ran else "0",
                   PASAR_GRACE_SECONDS=str(job.spec.grace))
        return env

    def _over_the_approval(self, job: Job, n: int, target: CloudTarget, rate: float,
                           now: float) -> bool:
        """Whether the price moved since somebody approved this attempt. The launch prices from
        live rates, and a rate that moved between the two is a price nobody agreed to: send the
        job back for approval rather than spend it.

        The comparison is made on the hourly rate, which is the same thing as comparing the two
        ceilings *before* `--max-cost` is applied — and it has to be, or a cap would hide a rise
        from the very job that set it. A capped job's ceiling is the submitter's own number; it
        does not move when the market does, so comparing ceilings would compare the cap with
        itself and launch happily at any price. The cap and this guard are separate mechanisms:
        the cap bounds how long the attempt runs, this bounds what an hour may cost before a
        person looks again. The dollar figures in the message price the full approved window at
        the two rates, so they are like for like."""
        approved = next((r["hourly_rate"] for r in self.store.approvals(job.id)
                         if r["attempt"] == n), None)
        if approved is None or rate <= approved + PRICE_TOLERANCE:
            return False
        window = self._window(job.spec, target)
        was, costs = estimate(approved, window), estimate(rate, window)
        self.store.add_machine_event(
            now, "price_rise", f"job {job.id} was approved at up to ${was:.2f} for this run "
            f"but now costs ${costs:.2f}; it is waiting for approval again")
        summary = (f"the price rose to ${costs:.2f}, above the ${was:.2f} approved for this "
                   "run; approve it again to run at the new price")
        self.store.update_job(job.id, state=State.AWAITING, queue_time=now,
                              reason="price_rose", summary=summary)
        return True

    def _launch_cloud(self, job: Job, target: CloudTarget, ex: CloudExecutor, now: float) -> None:
        if self._at_job_cap(job):
            # Approval refuses a job with nothing left under its cap, so this is a cap lowered in
            # the config after the approval: launching would buy a sandbox a second of run time.
            self.store.update_job(job.id, state=State.AWAITING, queue_time=now, reason="job_cap",
                                  summary=self._cap_reached(job, target, now))
            return
        prior = self.store.attempts(job.id)
        n = len(prior) + 1
        d = self.job_dir(job.id)
        pending = f"cloud:{target.name}:pending"
        try:
            bundle = self._read_bundle(d)
            env = self._cloud_env(d, job, target, n)
            # Two numbers, two jobs: the live rate is what the price-rise guard compares against
            # what was approved, and `price` is the most this attempt can bill — the capped
            # ceiling, which is also what the ledger is told, because `_approved_seconds` stops
            # the attempt at the point that ceiling is reached.
            rate = self._hourly(target, job.spec.gpu)
            price = self._ceiling(target, job)
        except (OSError, ValueError, KeyError) as e:
            self._fail_launch(job, n, pending, now, str(e))
            return
        if self._over_the_approval(job, n, target, rate, now):
            return
        if target.credits_only:
            # A lease acquisition or another launch can take us past the balance TTL.
            left = headroom(self.ledger, target, self.cloud_credit(target),
                            health=self._health(target.name))
            if not 0 < price <= left:
                self.cloud_decisions[target.name].blocked[job.id] = "budget"
                return
        try:
            _write_private(d / "launch.json", json.dumps(
                {"command": job.spec.command, "cwd": job.spec.cwd, "env": env}))
            with (d / "output.log").open("a") as f:
                f.write(_separator(n, now, prior[-1] if prior else None))
        except (OSError, ValueError) as e:
            self._fail_launch(job, n, pending, now, str(e))
            return
        try:
            # The limit handed to the wrapper is the target's ceiling, not the approved run
            # time: the daemon stops the attempt at the time that was approved (_pause_overdue,
            # which is also where --max-cost's shorter deadline is applied), and the wrapper's
            # own pause is only the backstop for a daemon that isn't there.
            ex.launch(LaunchRequest(pending, str(d), str(d / "output.log"), None, job.spec.grace,
                                    cloud=CloudLaunchInfo(job_id=job.id, attempt=n, bundle=bundle,
                                                          gpu=job.spec.gpu, env=env,
                                                          limit=target.max_runtime)))
        except LaunchError as e:
            if isinstance(e.__cause__, AccountUnusable):
                self._refused_at_launch(job, n, pending, now, str(e.__cause__))
            else:
                self._fail_launch(job, n, pending, now, str(e))
            return
        unit = ex.unit_of(job.id, n)
        try:
            if unit is None:
                raise LaunchError("the attempt started but the executor lost track of it")
            self.store.insert_attempt(Attempt(job.id, n, unit, now))
            # Only once the attempt exists to hang it on: a spend row with no open attempt beside
            # it reads as settled the moment it is written, and would take this day's budget at
            # the full ceiling for a job that never ran.
            self.ledger.record(target.name, job.id, n, price)
        except Exception as e:
            # Something is running and nothing would own it: end it rather than leave a sandbox
            # billing for a job that has no record of it.
            log.exception("could not record job %s's cloud attempt %s", job.id, n)
            if unit is not None:
                ex.cleanup(unit)
            self.store.update_job(job.id, state=State.FAILED, reason="launch_error",
                                  summary=f"the attempt could not be recorded: {e}")
            self._cloud_ended(job, State.FAILED)
            return
        self.store.update_job(job.id, state=State.RUNNING, reason=None, summary="")

    # ---- startup and upkeep
    def reconcile(self) -> None:
        """At startup, pick every running cloud attempt back up and note units no job owns.
        Vanished units are settled by the next tick."""
        now = self.clock()
        live: dict[str, set[str]] = {}
        for job in self.store.list_jobs(ACTIVE):
            att = self.store.current_attempt(job.id)
            if att is None:
                continue
            live.setdefault(job.spec.target, set()).add(att.unit)
            ex = self.executors.get(job.spec.target)
            # Only the current attempt's unit: without this the executor knows nothing about it
            # and the next poll would report every cloud attempt as vanished.
            if isinstance(ex, CloudExecutor) and not ex.adopt(job.id, att.unit):
                # Nothing can follow this attempt any more: the next poll reads it as vanished
                # and settles the job as lost. The sandbox would go on billing until its own
                # timeout, and this is the last moment its unit is in hand, so end it here.
                log.warning("job %s's cloud attempt %s could not be picked back up",
                            job.id, att.unit)
                ended = ex.terminate_stray(att.unit)
                self.store.add_machine_event(
                    now, "orphan_unit", f"job {job.id}'s attempt {att.unit} could not be picked "
                    "back up; " + ("ended it" if ended else "it could not be ended"))
        for name, ex in self.executors.items():
            try:
                units = ex.list_units()
            except Exception:
                # This runs once, before the loop starts, and a cloud executor's list reaches
                # out to the provider: an outage there must not take pasard down with it, local
                # jobs and all. The sweep is a tidy-up, so skipping this target costs a stray
                # nobody noticed until the next restart; the attempts this pasard does own were
                # picked back up above.
                log.exception("%s could not be swept for stray units", name)
                continue
            owned = live.get(name, set())
            for unit in units:
                if unit in owned:
                    continue
                if isinstance(ex, CloudExecutor):
                    ended = ex.terminate_stray(unit)
                    self.store.add_machine_event(
                        now, "stray_unit", f"{unit} is running but no job owns it; "
                        + ("ended it" if ended else "it could not be ended"))
                else:
                    self.store.add_machine_event(now, "stray_unit",
                                                 f"{unit} is running but no job owns it")

    def housekeep(self) -> None:
        """Delete files of old finished jobs by age, then by total size. Database rows stay.

        Only ever `jobs/<id>/`, which is pasar's own record of a job. What a pull fetched lives
        under `pull_dir` instead, and is neither deleted nor counted towards
        `log_retention_size` here: it is the user's data, and a 50 GiB checkpoint counted
        against a 20 GiB log budget would delete other jobs' logs to make room for it."""
        now = self.clock()
        finished = []
        terminal = self.store.list_jobs(TERMINAL)
        for job in terminal:
            att = self.store.current_attempt(job.id)
            finished.append(((att.end_time if att and att.end_time else job.queue_time), job.id))
        finished.sort()
        self._retry_pulls(now, terminal)
        self._sweep_unpulled(now, terminal)
        for ended, job_id in finished:
            if now - ended >= RECENT:
                self.usage_history.pop(job_id, None)
        cutoff = now - self.cfg.log_retention_days * 86400
        keep = []
        for ended, job_id in finished:
            if ended < cutoff:
                shutil.rmtree(self.job_dir(job_id), ignore_errors=True)
            else:
                keep.append(job_id)
        sizes = {j: sum(f.stat().st_size for f in self.job_dir(j).rglob("*") if f.is_file())
                 for j in keep if self.job_dir(j).exists()}
        total = sum(sizes.values())
        for job_id in keep:
            if total <= self.cfg.log_retention_size:
                break
            total -= sizes.get(job_id, 0)
            shutil.rmtree(self.job_dir(job_id), ignore_errors=True)

    def _retry_pulls(self, now: float, terminal: list[Job]) -> None:
        """Queue the automatic pull again for a finished cloud job whose results never landed:
        a download that failed, a disk that was full, a pasard restarted before or during the
        pull, a volume that listed empty too soon. Going by a landed `pulls` row, not by the
        last outcome, is what stops this looping: a job pulled once is never asked about again,
        even though its remote dir now reads as empty. Bounded twice over: `AUTO_PULL_TRIES`
        automatic tries per job, and only within `cloud_retention_days` of the job finishing —
        the same window the sweep waits out before deleting what is left (`_sweep_unpulled`).

        Also the backstop for `_cloud_ended`: a finished cloud job with no stamp (one that
        finished before stamps existed, or down a path that missed one) is stamped now, which
        gives it a fresh window and so its pull. Queued, not run: this is called from the tick.

        A job no automatic pull has ever tried is queued even past the window: its provider may
        have been unreachable all through it (a bad profile at startup, say), and `_sweep`
        refuses a job nobody has tried to pull, so without this it would sit at the provider,
        billed, for good."""
        stamped = self.store.cloud_finished()
        for job in terminal:
            if not self._is_cloud(job):
                continue
            ended = stamped.get(job.id)
            if ended is None:
                self.store.mark_cloud_finished(job.id, now)
                ended = now
            if self.store.last_pull(job.id, landed=True) is not None:
                continue
            tries = self.store.count_pulls(job.id, auto=True)
            # The first try is owed whatever the window says: a job that finished while its
            # provider was down may come back past it, and the sweep will not touch it untried.
            if tries == 0 or (now - ended <= self._retention() and tries < AUTO_PULL_TRIES):
                self._schedule_pull(job)

    def _sweep_unpulled(self, now: float, terminal: list[Job]) -> None:
        """Queue a sweep (see `sweep`) for each finished cloud job whose results have been at
        the provider for `cloud_retention_days`, going by when it finished (`cloud_finished`,
        which `_retry_pulls` has just stamped for any job missing one — a fresh stamp, so a
        full window before any sweep) and not by its last attempt. Only `terminal` jobs, never
        one already swept, and — through `_enqueue` — never one queued or being pulled. A job
        whose target has no provider on this pasard is logged and left for a later housekeep,
        should its provider come back. Queued, not run: this is called from the tick."""
        stamped = self.store.cloud_finished()
        swept = self.store.swept_jobs()
        window = self._retention()
        for job in terminal:
            if job.state not in TERMINAL or not self._is_cloud(job) or job.id in swept:
                continue
            ended = stamped.get(job.id)
            if ended is None or now - ended < window or not self._pull_tried(job.id):
                continue
            if not isinstance(self.executors.get(job.spec.target), CloudExecutor):
                log.warning("job %s's results at %s are past cloud_retention_days, but %s has "
                            "no provider on this pasard, so they cannot be swept yet", job.id,
                            job.spec.target, job.spec.target)
                continue
            self._enqueue(job.id, self.sweep)
