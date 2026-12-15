"""Run pasar attempts on Modal sandboxes.

The threading, the output buffer, the price-list cache and the persist-dir checks are shared with
every other provider (see `pasar.cloud.remote`); this module is only what Modal does its own way.
Handles are written into the sandbox's tags, which is how `_find` locates a sandbox again on a
process that has never seen it.
"""

from __future__ import annotations

import importlib
import logging
import threading
import time
from pathlib import Path, PurePosixPath

from pasar.cloud.base import CloudLaunch, Credit, GpuRow, PersistFile, Phase, aliased, gpu_rows
from pasar.cloud.bundle import EnvSpec
from pasar.cloud.container import BUNDLE, ENV, LIB, PERSIST, WORK, container_env, entry_script
from pasar.cloud.modal_profile import credentials
from pasar.cloud.remote import (  # noqa: F401 - RATE_* and HEALTH_RETRY are read from here too
    HEALTH_RETRY,
    POLL_INTERVAL,
    RATE_RETRY,
    RATE_WARMUP,
    Box,
    RemoteProvider,
    pasar_job_source,
)
from pasar.config import CloudTarget

log = logging.getLogger(__name__)

HANDLE_TAG = "pasar_handle"
TARGET_TAG = "pasar_target"  # how list() tells this target's sandboxes from another target's
EXIT_WAIT = 120         # seconds to keep asking for an exit code after the output stream ends
EXIT_POLL = 1.0         # seconds between those asks
DEFAULT_PYTHON = "3.12"  # only the interpreter uv runs under; the job's own comes from its lock
# How a refusal that is the account's, not the job's, reads in any exception's message. Matched on
# the message rather than on `ResourceExhaustedError`: Modal raises that same type for a rate limit
# or a concurrency quota, which pass on their own, and the message survives an SDK that re-wraps
# the error in a type of its own.
ACCOUNT_REFUSALS = ("spend limit", "spending limit")

# A rate key's basename -> the name Modal's own `gpu=` accepts, for the GPUs whose rate-key
# spelling does not already fold onto that name the plain way `gpu_rows` does for everything
# else (`replace("_", "-").upper()`). Modal's billing calls the A10 card `a10g` (AWS's product
# name for the same die, not Modal's own) and calls the RTX PRO 6000 `rtx6000` (no "pro", no
# generation) — both would otherwise list under a name Modal's `Sandbox.create(gpu=...)` refuses.
GPU_NAMES = {
    "a10g": "A10",
    "rtx6000": "RTX-PRO-6000",
}

# Memory in GB, keyed by the name in GPU_NAMES.values() / gpu_rows' own fallback spelling —
# i.e. the name a row is shown under, not the rate key's. Every figure here is checked against
# Modal's published GPU list (see .superpowers/sdd/2026-09-23-cloud-guidance/gpu-specs.md): T4
# 16GB GDDR6, L4 24GB GDDR6, A10 24GB GDDR6 (Modal states 96GB across 4 GPUs, i.e. 24GB each),
# L40S 48GB (Modal states this directly), A100-40GB/A100-80GB in their own names, RTX-PRO-6000
# 96GB (Modal's own blog post), H100 80GB and H200 141GB (Modal confirms both are the SXM
# variant; H200's 141GB is stated directly), B200 180GB and B300 270GB (neither stated by Modal;
# the NVIDIA HGX board datasheet figures are used, per-GPU, for the board Modal is inferred to
# rack — gpu-specs.md flags a conflict with Modal's own multi-GPU memory math for B300, which
# implies ~288GB/GPU; the NVIDIA datasheet figure is used here as the more directly sourced one).
GPU_MEMORY_GB = {
    "T4": 16, "L4": 24, "A10": 24, "L40S": 48, "A100-40GB": 40, "A100-80GB": 80,
    "RTX-PRO-6000": 96, "H100": 80, "H200": 141, "B200": 180, "B300": 270,
}


def credit_of(summary) -> Credit:
    """A Modal `WorkspaceBillingSummary` as a `Credit`: the one place its figures are read, for
    the daemon (`ModalProvider.credit`) and `pasar cloud check` alike, so the two never disagree.

    `used` is the larger of `metered_cost` and the sum of its own breakdown, and `exhausted` is
    `billed_cost > 0`: see `ModalProvider.credit` for why. Raises on a summary missing any of
    these, which a caller reports as a figure it could not read."""
    used = max(float(summary.metered_cost),
               sum(float(v) for v in summary.metered_cost_breakdown.values()))
    return Credit(used=used, limit=None, exhausted=float(summary.billed_cost) > 0,
                  cycle_start=summary.start.timestamp(), cycle_end=summary.end.timestamp())


class ModalProvider(RemoteProvider):
    name = "modal"
    gpu_names = GPU_NAMES

    def __init__(self, target: CloudTarget, state_dir: Path, sdk=None, clock=time.time,
                 sleep=time.sleep):
        super().__init__(target, state_dir, clock=clock, sleep=sleep)
        # Imported here, never at module scope: modal is an optional dependency and a pasar with
        # no cloud target configured must not need it installed.
        self.sdk = sdk if sdk is not None else importlib.import_module("modal")
        # One client per account, built from the profile the target names. Every call below
        # passes it: with several accounts live in one process, a call that leaves `client` out
        # silently uses whichever profile is active in ~/.modal.toml — that is somebody else's
        # credit, spent without their job running.
        self.client = None
        if target.profile:
            token_id, token_secret = credentials(target.profile)
            self.client = self.sdk.Client.from_credentials(token_id, token_secret)
        self._images: dict[str, object] = {}
        # Keyed on (name, create), not just name: a non-creating handle fetched for
        # persist_usage/delete_persist must never be handed back to launch(), which needs a
        # creating one and would otherwise fail against a volume that does not exist yet.
        self._volumes: dict[tuple[str, bool], object] = {}
        self._app = None
        self._start_rates()

    # ---- preparing to run
    def prepare_image(self, env: EnvSpec) -> str:
        """Describe the image for this environment and cache it under the environment's key.

        Nothing is built here: Modal builds an image the first time a sandbox uses it, and that
        build is exactly the multi-minute call this must not make on the daemon's tick.
        """
        with self._lock:
            if env.key in self._images:
                return env.key
        directory = self.state_dir / "env" / env.key
        for name, data in env.files.items():
            # The names are repository-root-relative POSIX paths, so a workspace member's
            # pyproject arrives as "packages/x/pyproject.toml" and needs its parent made first.
            path = directory / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        image = self._describe_image(directory, env)
        with self._lock:
            self._images.setdefault(env.key, image)
        return env.key

    def _describe_image(self, directory: Path, env: EnvSpec):
        """base + the lockfile + `uv sync` + pasar_job. Keyed by content by Modal itself, so the
        first job on a lockfile pays the build and every later one starts from the cache."""
        base = self.target.base_image
        image = (self.sdk.Image.from_registry(base, add_python=DEFAULT_PYTHON) if base
                 else self.sdk.Image.debian_slim(python_version=DEFAULT_PYTHON))
        image = image.apt_install("git", "tar").pip_install("uv")
        for name in sorted(env.files):
            image = image.add_local_file(directory / name, f"{ENV}/{name}", copy=True)
        image = (image.workdir(ENV)
                 .env({"UV_PROJECT_ENVIRONMENT": f"{ENV}/.venv",
                       # Hardlinks across the image's layers are not available, and uv warns and
                       # falls back per file without this.
                       "UV_LINK_MODE": "copy"})
                 # --no-install-project so a code change never invalidates this layer; --no-dev
                 # because a cloud attempt runs the job, not the project's test suite.
                 .run_commands("uv sync --frozen --no-install-project --no-dev")
                 .add_local_dir(pasar_job_source(), f"{LIB}/pasar_job", copy=True,
                                ignore=["**/__pycache__"])
                 .run_commands(f"mkdir -p {WORK} {PERSIST}"))
        return image

    def _check_launch(self, req: CloudLaunch) -> None:
        with self._lock:
            if req.image_key not in self._images:
                raise KeyError(f"no image was prepared for {req.image_key!r}")

    # ---- running
    def _start(self, box: Box):
        req = box.req
        with self._lock:
            image = self._images[req.image_key]
        # The bundle rides as a mount rather than a copied layer: the code changes with every
        # job, and copying it in would make each job rebuild the environment behind it.
        image = image.add_local_file(str(req.bundle.path), BUNDLE)
        volumes = {PERSIST: self._volume(f"pasar-{self.target.name}", create=True)}
        for path, name in req.volumes.items():
            # Never create one of these: a volume the target names but the workspace does not
            # have would mount an empty directory where a dataset was meant to be, and the job
            # would fail minutes in, having paid for every one of them.
            volumes[path] = self._volume(name, create=False)
        kwargs = {"app": self._modal_app(), "image": image, "timeout": req.timeout,
                  "workdir": "/pasar", "env": container_env(req), "volumes": volumes,
                  "tags": {**req.tags, HANDLE_TAG: box.handle}}
        if req.gpu and req.gpu_count:
            # Omitted entirely for a CPU-only attempt: passing gpu=None is fine, but passing
            # ":0" or a bare "" is not, and an attempt that asked for no accelerator must not
            # be scheduled onto one it would be billed for.
            kwargs["gpu"] = req.gpu if req.gpu_count == 1 else f"{req.gpu}:{req.gpu_count}"
        self._wait_if_paused()
        return self.sdk.Sandbox.create("bash", "-c", entry_script(req), client=self.client,
                                       **kwargs)

    def _classify(self, e: Exception) -> str | None:
        """Why this account cannot run anything, if `e` says so, or None if it could just as
        well be this one job's bad luck. Wrong one way, a group keeps handing jobs to an account
        that fails every one of them; wrong the other, a healthy account leaves the group over
        one transient error — so only a refusal that can only be the account's counts: a spend
        limit (by message; see `ACCOUNT_REFUSALS`) or credentials Modal no longer accepts."""
        text = str(e) or type(e).__name__
        if any(phrase in text.lower() for phrase in ACCOUNT_REFUSALS):
            return text
        if isinstance(e, getattr(self.sdk.exception, "AuthError", ())):
            return f"modal refused this account's credentials: {text}"
        return None

    def _modal_app(self, *, create: bool = True):
        with self._lock:
            if self._app is not None:
                return self._app
        app = self.sdk.App.lookup(f"pasar-{self.target.name}", create_if_missing=create,
                                  client=self.client)
        with self._lock:
            self._app = self._app or app
        return self._app

    def _volume(self, name: str, create: bool):
        key = (name, create)
        with self._lock:
            if key in self._volumes:
                return self._volumes[key]
        volume = self.sdk.Volume.from_name(name, create_if_missing=create, client=self.client)
        with self._lock:
            return self._volumes.setdefault(key, volume)

    def _find(self, handle: str):
        """The sandbox carrying this handle in its tags, or None if Modal has forgotten it."""
        try:
            app = self._modal_app(create=False)
        except self.sdk.exception.NotFoundError:
            return None
        for sb in self.sdk.Sandbox.list(app_id=app.app_id,
                                        tags={HANDLE_TAG: handle}, client=self.client):
            return sb
        return None

    def _console_url(self, sb) -> str:
        try:
            return sb.get_dashboard_url()
        except Exception:  # noqa: BLE001 - a link to click is never worth failing an attempt over
            return ""

    def _follow(self, box: Box, sb) -> None:
        self._stream(box, sb)
        self._settle(box, sb)

    def _stream(self, box: Box, sb) -> None:
        """Copy the sandbox's stdout and stderr into the box's buffer until both end.

        A reader per stream, because iterating one blocks until that stream produces a line, and
        a watcher parked in stdout would hold back the traceback arriving on stderr. The readers
        are daemons and are never joined: a Modal stream iterator has no interruption point, so
        the only thing that ends one is the sandbox ending. The watcher itself waits in short
        steps instead, so a close() during a run that never ends still returns promptly.
        """
        done = threading.Semaphore(0)
        for which in ("stdout", "stderr"):
            threading.Thread(target=self._drain, args=(box, sb, which, done),
                             name=f"modal-{box.handle}-{which}", daemon=True).start()
        finished = 0
        while finished < 2 and not self._closing:
            if done.acquire(timeout=POLL_INTERVAL):
                finished += 1

    def _drain(self, box: Box, sb, which: str, done: threading.Semaphore) -> None:
        """One stream into the shared buffer, whole lines only.

        The tail of a chunk that is not a complete line is held here rather than appended,
        because the other stream is appending to the same buffer: half a line of stdout landing
        between two halves of a stderr line splices them into each other. For one of the
        wrapper's \\x1e control lines that is not cosmetic — those lines carry the job's exit
        status, its events and its GPU samples, and a spliced one is simply lost.

        Holding bytes rather than text also means a multi-byte character split across two chunks
        is decoded once, whole, by the pump, instead of twice as two replacement characters.
        """
        rest = b""
        note = b""
        try:
            for chunk in sb.stdout if which == "stdout" else sb.stderr:
                rest += chunk.encode("utf-8", "replace") if isinstance(chunk, str) else chunk
                cut = rest.rfind(b"\n")
                if cut >= 0:
                    box.write(rest[:cut + 1])
                    rest = rest[cut + 1:]
                if self._closing:
                    break
        except Exception as e:  # noqa: BLE001 - a dropped stream must not cost us the exit code
            # There is no reconnecting to a Modal stream, so this is the end of that half of the
            # job's output. Say so in the job's own log: a silent truncation reads exactly like
            # a job that went quiet, and on a four-hour run that is hours of guessing.
            self.log.warning("output of %s (%s) stopped early: %s", box.handle, which, e)
            note = f"pasar: modal stopped sending this attempt's {which}: {e}\n".encode()
        finally:
            if rest:
                # A last line with no newline would otherwise never reach the job's log, since
                # the pump only ever consumes whole lines.
                box.write(rest if rest.endswith(b"\n") else rest + b"\n")
            if note:
                box.write(note)
            done.release()

    def _settle(self, box: Box, sb) -> None:
        """How it ended. The stream closing is not the same moment the sandbox is reaped, so
        this keeps asking for a while before giving up."""
        deadline = self.clock() + EXIT_WAIT
        code, failures = None, 0
        while not self._closing:
            try:
                code = sb.poll()
            except Exception:
                # Reported once and then retried quietly: a status endpoint that is unwell for a
                # moment is the ordinary case, and a traceback a second for two minutes buries
                # the one line that matters.
                failures += 1
                if failures == 1:
                    self.log.exception("could not read the exit status of %s; still asking",
                                       box.handle)
            if code is not None or self.clock() >= deadline:
                break
            self.sleep(EXIT_POLL)
        if code is None:
            if self._closing:
                return  # a shutdown, not an ending: the attempt is still running out there
            # Not knowing is not evidence. Calling this a reclaim would turn pasar's own
            # blindness into "Modal took the machine away", which pauses the job, asks a person
            # to approve another paid attempt, and does not count toward PAUSE_LIMIT — so it can
            # repeat without bound. A failure is what an unreadable status is.
            box.write(b"pasar: modal never reported an exit status for this attempt, so how it "
                      b"ended is unknown; it is recorded as a failure.\n")
            box.phase(Phase.EXITED, self.clock, exit_code=None)
            return
        # Modal reports 137 for every termination and cannot say who asked. An unexplained one is
        # a reclaim, which pauses the job rather than failing it, so it is worth getting right.
        box.phase(Phase.EXITED, self.clock, exit_code=code,
                  ended_by_provider=(code == 137 and not box.cancelled and not box.stop_requested))

    def _signal(self, handle: str, sb) -> None:
        """SIGTERM to PID 1, which the entry script made the wrapper, so the job gets to write
        its last checkpoint. Modal has no stop API for a sandbox."""
        sb.exec("bash", "-c", "kill -TERM 1")

    def _end(self, sb) -> None:
        sb.terminate()

    def list(self) -> list[tuple[str, dict[str, str]]]:
        """Every sandbox this target still has running, by pasar's handle. Only running ones: a
        sandbox that has already ended is not a stray anybody needs to go and terminate."""
        found = []
        # Reconciliation may run before the account has ever launched a job.
        try:
            app = self._modal_app(create=False)
        except self.sdk.exception.NotFoundError:
            return []
        for sb in self.sdk.Sandbox.list(app_id=app.app_id,
                                        tags={TARGET_TAG: self.target.name}, client=self.client):
            tags = sb.get_tags()
            handle = tags.get(HANDLE_TAG)
            if handle and sb.poll() is None:
                found.append((handle, tags))
        return found

    # ---- what it costs
    def _get_rates(self) -> dict[str, float]:
        raw = dict(self.sdk.Workspace.from_context(client=self.client).billing.rates())
        return aliased({k: float(v) for k, v in raw.items()}, GPU_NAMES)

    def credit(self) -> Credit | None:
        """This account's billing summary for the current cycle, as Modal's own books have it.

        A network call, and not cached here: `Daemon.cloud_credit` holds the answer and only
        ever asks for a fresh one off the tick.

        `exhausted` is `billed_cost > 0`: free credit arrives as an adjustment that zeroes the
        bill, and it stops applying the moment it is used up, so a positive bill is the one
        signal here that does not depend on anybody's arithmetic. `used` is the larger of
        `metered_cost` and the sum of its own breakdown, because on a real account the two
        disagreed and nothing yet shows which one GPU time lands in; counting too much only
        makes a group pick a different account, counting too little bills somebody. See
        `credit_of`, which `pasar cloud check` reads the same summary through."""
        try:
            return credit_of(self.sdk.Workspace.from_context(client=self.client).billing.summary())
        except Exception:
            # The ledger's own figure still gates every launch; this only adds what pasar could
            # not see. A billing API that is down is not a reason to stop running jobs.
            self.log.exception("could not read %s's billing summary", self.target.name)
            return None

    def gpus(self, rates: dict[str, float]) -> list[GpuRow]:
        """This target's GPUs as clean rows, built from `rates` (a caller's own price list, not
        fetched again here — see `Provider.gpus`). See `gpu_rows`."""
        return gpu_rows(rates, GPU_NAMES, GPU_MEMORY_GB)

    def upload(self, paths: list[str], key: str) -> str:
        raise NotImplementedError(
            "pasar cannot upload data to Modal yet; put large data on a named volume with "
            "modal's own CLI and mount it from the target's `volumes`")

    # ---- a job's persist dir: `<job_id>/…` on the target's own volume
    def _persist_root(self, job_id: int) -> str:
        return str(job_id)

    def _persist_volume(self):
        return self._volume(f"pasar-{self.target.name}", create=False)

    def _download_file(self, path: str, out: Path) -> None:
        """Streamed straight to disk, one chunk at a time: a checkpoint can be tens of GiB, and
        Modal hands `read_file` back as an iterator so this never has to hold a whole one."""
        with out.open("wb") as f:
            for chunk in self._persist_volume().read_file(path):
                f.write(chunk)

    def _delete_paths(self, job_id: int, paths: list[str]) -> None:
        """A directory is removed only once the listing below shows nothing left under it, and
        every `remove_file` here is non-recursive, the directories' included: the SDK hands
        `recursive` to Modal's server, which is what keeps a file landing between that listing
        and a directory's removal from being asked to go with it. A directory that could not be
        removed is logged and left, since an empty directory costs nothing to keep."""
        root = self._persist_root(job_id)
        volume = self._persist_volume()
        dirs = {root}
        for path in paths:
            try:
                volume.remove_file(path, recursive=False)
            except (FileNotFoundError, self.sdk.exception.NotFoundError):
                pass  # already gone: somebody else's delete got there first
            rel = PurePosixPath(path).relative_to(root)
            dirs.update(f"{root}/{parent.as_posix()}" for parent in rel.parents
                        if str(parent) != ".")
        left = {entry.path for entry in self._list_persist(job_id)}
        for d in sorted(dirs, key=lambda d: d.count("/"), reverse=True):
            if any(p.startswith(d + "/") for p in left):
                continue
            try:
                volume.remove_file(d, recursive=False)
            except (FileNotFoundError, self.sdk.exception.NotFoundError):
                pass
            except Exception:  # see the docstring: a kept empty dir is harmless
                self.log.warning("could not remove %s's empty directory %s", self.target.name, d,
                                 exc_info=True)
                continue
            left.discard(d)

    def _delete_persist(self, job_id: int) -> None:
        try:
            self._persist_volume().remove_file(str(job_id), recursive=True)
        except (FileNotFoundError, self.sdk.exception.NotFoundError):
            pass  # already gone; the caller can race a person's own manual pull or delete

    def _list_persist(self, job_id: int) -> list:
        """Every entry under a job's persist dir, recursively, or `[]` if it was never created."""
        try:
            return self._persist_volume().listdir(str(job_id), recursive=True)
        except self.sdk.exception.NotFoundError:
            return []

    def _persist_files(self, job_id: int) -> list[PersistFile]:
        """The FILE entries under a job's persist dir, directories skipped. Raises on anything
        that is neither — a symlink, fifo or socket, which real Modal's `FileEntryType` also
        allows — rather than silently dropping it: dropped here, it would still be destroyed by
        a later `delete_persist`, unnoticed, because the counts on both sides of the caller's
        check would still agree with each other."""
        files = []
        for entry in self._list_persist(job_id):
            if entry.type == self.sdk.types.FileEntryType.DIRECTORY:
                continue
            if entry.type != self.sdk.types.FileEntryType.FILE:
                raise RuntimeError(
                    f"job {job_id}'s persist dir has {entry.path!r}, an entry of a kind pasar "
                    f"does not know how to handle ({entry.type!r})")
            files.append(PersistFile(entry.path, entry.size, entry.mtime))
        return files
