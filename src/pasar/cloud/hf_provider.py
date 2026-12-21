"""Run pasar attempts as Hugging Face Jobs.

The threading, the output buffer, the price-list cache and the persist-dir checks are shared with
every other provider (see `pasar.cloud.remote`); this module is only what Hugging Face does its
own way. Handles are stored as a job label, so a restarted pasard finds each attempt again with
`list_jobs(labels=...)`.

What differs from Modal, because Hugging Face Jobs offers less:

- **No image builds.** A job runs a stock image (`base_image`, by default uv's own Python
  image), and every attempt runs `uv sync` against the job's lockfile before the wrapper starts.
  That time is billed. A `base_image` with the environment already in it shortens it.
- **No file mounts from the client.** Everything an attempt needs from this machine goes through
  one private Storage Bucket per target, `<namespace>/pasar-<target>`, mounted at
  `/pasar/bucket`: the environment spec and the wrapper under `envs/`, each attempt's bundle
  under `attempts/<handle>/`, and the persist dirs under `persist/<job>/`.
- **No exec.** A graceful stop writes `attempts/<handle>/stop` to the bucket; a loop the entry
  script started sends the wrapper SIGTERM when that file appears. If it never arrives, the
  executor's stop deadline cancels the job instead.
- **No exit code.** A job ends COMPLETED, ERROR or CANCELED. The wrapper's own exit line is what
  pasar normally goes by; the stage is the fallback when that line never arrived.
- **Prices per machine.** A flavor such as `h200x4` has one price that includes its CPU and
  memory, so rates are `machine_hour_cost_<gpu>:<count>` (see `pasar.cloud.cost.hourly_rate`).
"""

from __future__ import annotations

import datetime as dt
import importlib
import io
import logging
import tarfile
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path

from pasar.cloud.base import CloudLaunch, Credit, GpuRow, PersistFile, Phase
from pasar.cloud.bundle import EnvSpec
from pasar.cloud.container import BUNDLE, ENV, LIB, PERSIST, container_env, entry_script
from pasar.cloud.cost import MACHINE_RATE
from pasar.cloud.remote import POLL_INTERVAL, Box, RemoteProvider, pasar_job_source
from pasar.config import CloudTarget

log = logging.getLogger(__name__)

HANDLE_LABEL = "pasar_handle"
TARGET_LABEL = "pasar_target"
DEFAULT_IMAGE = "ghcr.io/astral-sh/uv:python3.12-bookworm"
BUCKET_MOUNT = "/pasar/bucket"
STATUS_POLL = 5.0       # seconds between `inspect_job` calls while an attempt runs
LOG_RETRY = 5.0         # seconds before following a log stream again after it ended early
LOG_DRAIN = 60          # seconds to wait for the log stream to end once the job has
STOP_POLL = 5           # seconds between the container's checks for a stop file
# HTTP statuses that mean the account, not the job, is the problem: credentials refused, or no
# credit to pay with. Anything else (no capacity, a bad flavor, a 5xx) is the job's bad luck.
ACCOUNT_STATUSES = {401: "credentials refused", 402: "payment required"}
ACCOUNT_PHRASES = ("credit", "payment", "billing", "balance")
TERMINAL_STAGES = {"COMPLETED", "CANCELED", "ERROR", "DELETED"}
UNIT_PER_HOUR = {"second": 3600.0, "minute": 60.0, "hour": 1.0}
# Other names a GPU goes by, so the `--gpu` that works on Modal works here too: Hugging Face's
# A100 flavors are the 80 GB card, and Modal calls the A10G `A10`.
GPU_ALIASES = {"a10g": ("a10",), "a100": ("a100-80gb",)}


def gpu_key(model: str) -> str:
    """A Hub accelerator model as a rate-key name: `RTX PRO 6000` -> `rtx-pro-6000`."""
    return "-".join(model.lower().split())


def _gb(text: str | None) -> float | None:
    try:
        return float(str(text).split()[0])
    except (ValueError, IndexError):
        return None


@dataclass(frozen=True)
class Hardware:
    """What `list_jobs_hardware` says, turned into what pasar prices and launches with."""
    rates: dict[str, float]                 # machine_hour_cost_<name>:<count> -> $/hour
    flavors: dict[tuple[str, int], str]     # (name, count) -> flavor, cheapest wins
    rows: list[GpuRow]                      # one per GPU model and count, for `pasar cloud`


def hardware(items) -> Hardware:
    """Price every flavor twice: under its own name (`--gpu a10g-large`), and under its GPU
    model and count (`--gpu A10G`, `--gpu H200:4`), where the cheapest flavor of that shape wins
    — `a10g-small` over `a10g-large` — and is the one launched. CPU flavors only go by name."""
    rates: dict[str, float] = {}
    flavors: dict[tuple[str, int], str] = {}
    shown: dict[tuple[str, int], GpuRow] = {}
    for hw in items:
        per_hour = UNIT_PER_HOUR.get(str(hw.unit_label).lower())
        if per_hour is None or not hw.unit_cost_usd or hw.unit_cost_usd <= 0:
            log.warning("skipping Hugging Face flavor %s: cannot price %r per %r", hw.name,
                        hw.unit_cost_usd, hw.unit_label)
            continue
        price = float(hw.unit_cost_usd) * per_hour
        shapes = [(hw.name.lower(), 1)]
        acc = hw.accelerator
        if acc is not None and str(acc.type).lower() == "gpu":
            count = int(acc.quantity)
            model = gpu_key(acc.model)
            shapes += [(name, count) for name in (model, *GPU_ALIASES.get(model, ()))]
            row_name = acc.model.replace(" ", "-") + (f":{count}" if count > 1 else "")
            vram = _gb(acc.vram)
            row = GpuRow(row_name, price, vram / count if vram else None)
            if (model, count) not in shown or price < shown[(model, count)].hourly_rate:
                shown[(model, count)] = row
        for shape in shapes:
            key = f"{MACHINE_RATE}{shape[0]}:{shape[1]}"
            if key not in rates or price < rates[key]:
                rates[key] = price
                flavors[shape] = hw.name
    return Hardware(rates, flavors, sorted(shown.values(), key=lambda r: r.hourly_rate))


def target_volumes(sdk, volumes: dict[str, str]) -> list:
    """A target's `volumes = {"/data" = "datasets/org/name"}` as Hub mounts. The source is a Hub
    path, `hf://` optional: `datasets/…`, `buckets/…`, `spaces/…`, `models/…`, or a bare
    `org/name`, which is a model as it is everywhere else on the Hub."""
    kinds = {"datasets": "dataset", "buckets": "bucket", "spaces": "space", "models": "model"}
    out = []
    for path, source in volumes.items():
        src = source.removeprefix("hf://")
        head, _, rest = src.partition("/")
        kind = kinds.get(head)
        if kind is None:
            kind, rest = "model", src
        if rest.count("/") != 1:
            raise ValueError(f"volume {path} = {source!r}: expected e.g. datasets/org/name")
        out.append(sdk.Volume(type=kind, source=rest, mount_path=path))
    return out


class _Attempt(Box):
    """A `Box` that also tracks how much of the job's log it has taken. The Hub's log stream
    can only be followed again from the start, so a replay has to skip what is already here."""

    def __init__(self, handle: str, req: CloudLaunch | None):
        super().__init__(handle, req)
        self.terminal = False       # the Hub says the job has ended
        self.lines = 0              # log lines taken from the Hub so far, for replays to skip
        self.follower = 0           # which log follower may write; bumped to retire one

    def add_line(self, index: int, line: str, follower: int) -> bool:
        """Take the `index`th line (1-based) of the job's log, unless it was taken already.
        False once this follower has been retired, so it stops."""
        with self.lock:
            if self.dropped or follower != self.follower:
                return False
            if index > self.lines:
                self.buf += line.encode("utf-8", "replace")
                if not line.endswith("\n"):
                    self.buf += b"\n"
                self.lines = index
            return True


class HFProvider(RemoteProvider):
    name = "hf"
    box_type = _Attempt
    started_phase = Phase.STARTING

    def __init__(self, target: CloudTarget, state_dir: Path, sdk=None, clock=time.time,
                 sleep=time.sleep):
        super().__init__(target, state_dir, clock=clock, sleep=sleep)
        # Imported here, never at module scope: huggingface_hub is an optional dependency.
        if sdk is None:
            # `import huggingface_hub` alone leaves the `utils` attribute unset.
            importlib.import_module("huggingface_hub.utils")
            sdk = importlib.import_module("huggingface_hub")
        self.sdk = sdk
        token = None
        if target.profile:
            # A named token from `hf auth login`, never the active one as a fallback: a target
            # that cannot find its own account must fail, not spend someone else's credit.
            stored = self.sdk.utils.get_stored_tokens()
            if target.profile not in stored:
                raise KeyError(f"no stored Hugging Face token named {target.profile!r}; it has "
                               f"{', '.join(sorted(stored)) or 'none'} (see `hf auth list`)")
            token = stored[target.profile]
        self.api = self.sdk.HfApi(token=token)
        self._envs: dict[str, Path] = {}       # image key -> local tar of env spec + pasar_job
        self._uploaded: set[str] = set()       # image keys already in the bucket
        self._stopped: set[str] = set()        # handles with a stop file in the bucket
        self._namespace = target.namespace or None
        self._bucket_ready = False
        self._hw = Hardware({}, {}, [])
        self._start_rates()

    # ---- where things live
    def namespace(self) -> str:
        """The user or organization the Jobs and bucket belong to. A network call the first
        time when the config does not name one, so only ever made off the tick."""
        if self._namespace is None:
            self._namespace = self.api.whoami()["name"]
        return self._namespace

    def bucket(self) -> str:
        return f"{self.namespace()}/pasar-{self.target.name}"

    def _ensure_bucket(self) -> str:
        bucket = self.bucket()
        if not self._bucket_ready:
            self.api.create_bucket(bucket, private=True, exist_ok=True)
            self._bucket_ready = True
        return bucket

    # ---- preparing to run
    def prepare_image(self, env: EnvSpec) -> str:
        """Pack the environment spec and the wrapper into one tar, locally. Nothing is
        uploaded here: that is a network call, and this runs on the daemon's tick."""
        with self._lock:
            if env.key in self._envs:
                return env.key
        path = self.state_dir / "env" / f"{env.key}.tar"
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with tarfile.open(tmp, "w") as tar:
            for name in sorted(env.files):
                _add_bytes(tar, f"{ENV.strip('/')}/{name}", env.files[name])
            source = Path(pasar_job_source())
            for file in sorted(source.rglob("*")):
                if file.is_file() and "__pycache__" not in file.parts:
                    rel = file.relative_to(source).as_posix()
                    _add_bytes(tar, f"{LIB.strip('/')}/pasar_job/{rel}", file.read_bytes())
        tmp.replace(path)
        with self._lock:
            self._envs.setdefault(env.key, path)
        return env.key

    def _flavor(self, gpu: str, count: int) -> str:
        with self._lock:
            flavor = self._hw.flavors.get((gpu.lower(), count))
        if flavor is None:
            raise KeyError(f"Hugging Face Jobs has no flavor with {count} x {gpu}; "
                           "`pasar cloud` lists what --gpu accepts")
        return flavor

    def _check_launch(self, req: CloudLaunch) -> None:
        self._flavor(req.gpu, req.gpu_count)
        with self._lock:
            if req.image_key not in self._envs:
                raise KeyError(f"no image was prepared for {req.image_key!r}")

    # ---- running
    def _start(self, box: Box):
        req = box.req
        flavor = self._flavor(req.gpu, req.gpu_count)
        bucket = self._ensure_bucket()
        with self._lock:
            env_tar, uploaded = self._envs[req.image_key], req.image_key in self._uploaded
        adds = [(str(req.bundle.path), f"attempts/{box.handle}/bundle.tar")]
        if not uploaded:
            adds.append((str(env_tar), f"envs/{req.image_key}.tar"))
        self.api.batch_bucket_files(bucket, add=adds)
        with self._lock:
            self._uploaded.add(req.image_key)
        # pasar's own variables are the job's plain environment; whatever the submitter passed
        # (often an API key, through env_passthrough) goes as secrets, which the Hub encrypts
        # and does not show back on the job's page.
        full = container_env(req)
        own = set(container_env(replace(req, env={})))
        env = {k: full[k] for k in own}
        hidden = {k: v for k, v in full.items() if k not in own}
        volumes = [self.sdk.Volume(type="bucket", source=bucket, mount_path=BUCKET_MOUNT),
                   *target_volumes(self.sdk, req.volumes)]
        self._wait_if_paused()
        if box.cancelled or self._closing:
            raise RuntimeError("cancelled before the job was started")
        return self.api.run_job(
            image=self.target.base_image or DEFAULT_IMAGE,
            command=["bash", "-c", self._script(req, box.handle)],
            env=env, secrets=hidden or None, flavor=flavor, timeout=req.timeout,
            labels={**req.tags, HANDLE_LABEL: box.handle}, volumes=volumes,
            name=f"pasar-{req.job_id}-{req.attempt}", namespace=self.namespace())

    def _script(self, req: CloudLaunch, handle: str) -> str:
        """Set up what Modal's image would have held, then the shared entry script."""
        attempt = f"{BUCKET_MOUNT}/attempts/{handle}"
        setup = [
            "set -e",
            f"mkdir -p {ENV} /pasar {BUCKET_MOUNT}/persist",
            f"ln -sfn {BUCKET_MOUNT}/persist {PERSIST}",
            f"ln -sfn {attempt}/bundle.tar {BUNDLE}",
            f"tar -xf {BUCKET_MOUNT}/envs/{req.image_key}.tar -C /",
            "command -v uv >/dev/null 2>&1 || python3 -m pip install --quiet uv",
            f"(cd {ENV} && UV_LINK_MODE=copy uv sync --frozen --no-install-project --no-dev)",
        ]
        # $$ is this shell's PID, which `exec` hands to the wrapper. The loop ends with it.
        watcher = [
            "PASAR_PID=$$",
            f"(while sleep {STOP_POLL}; do kill -0 \"$PASAR_PID\" 2>/dev/null || exit 0; "
            f"if [ -e {attempt}/stop ]; then kill -TERM \"$PASAR_PID\"; exit 0; fi; done) &",
        ]
        return "\n".join(setup) + "\n" + entry_script(req, before_exec=watcher)

    def _classify(self, e: Exception) -> str | None:
        """Why this account cannot run anything, if `e` says so; see ModalProvider._classify."""
        status = _status(e)
        text = str(e) or type(e).__name__
        if status in ACCOUNT_STATUSES:
            return f"hugging face {ACCOUNT_STATUSES[status]}: {text}"
        if status == 403 and any(p in text.lower() for p in ACCOUNT_PHRASES):
            return f"hugging face refused for billing: {text}"
        return None

    def _find(self, handle: str):
        for job in self.api.list_jobs(labels={HANDLE_LABEL: handle}, namespace=self.namespace()):
            if (job.labels or {}).get(HANDLE_LABEL) == handle:
                return job
        return None

    def _console_url(self, job) -> str:
        return getattr(job, "url", "") or ""

    def _follow(self, box: _Attempt, job) -> None:
        """Poll the job's stage until it ends, following its log once it runs, then settle."""
        done = threading.Semaphore(0)
        tailing = False
        failures = 0
        while not self._closing:
            stage = str(job.status.stage)
            if stage == "RUNNING":
                box.phase(Phase.RUNNING, self.clock)
            if stage in TERMINAL_STAGES:
                break
            if stage == "RUNNING" and not tailing:
                tailing = True
                self._start_tail(box, done)
            self.sleep(STATUS_POLL)
            try:
                job = self.api.inspect_job(job_id=job.id, namespace=self.namespace())
                box.remote = job
                failures = 0
            except Exception as e:
                if _status(e) == 404:
                    box.write(b"pasar: hugging face no longer knows this job.\n")
                    box.phase(Phase.GONE, self.clock)
                    return
                failures += 1
                if failures == 1:
                    log.exception("could not read the status of %s; still asking", box.handle)
        if self._closing:
            return
        box.terminal = True
        if not tailing:
            self._start_tail(box, done)
        self._drain(box, done)
        self._settle(box, job)
        self._tidy(box)

    def _start_tail(self, box: _Attempt, done: threading.Semaphore) -> None:
        with box.lock:
            follower = box.follower
        threading.Thread(target=self._tail, args=(box, follower, done),
                         name=f"hf-{box.handle}-logs", daemon=True).start()

    def _tail(self, box: _Attempt, follower: int, done: threading.Semaphore) -> None:
        """Copy the job's log into the buffer, line by line. A stream that ends while the job
        still runs is followed again from the start, skipping the lines already taken, so the
        bytes the pump has counted never move."""
        try:
            while not self._closing:
                index = 0
                try:
                    for line in self.api.fetch_job_logs(job_id=box.remote.id, follow=True,
                                                        namespace=self.namespace()):
                        index += 1
                        if not box.add_line(index, line, follower) or self._closing:
                            return
                except Exception as e:  # noqa: BLE001 - a dropped stream is followed again
                    log.warning("log stream of %s broke: %s", box.handle, e)
                if box.terminal:
                    return
                self.sleep(LOG_RETRY)
        finally:
            done.release()

    def _drain(self, box: _Attempt, done: threading.Semaphore) -> None:
        """Wait for the log stream to end now the job has. One that never does (the Hub can
        keep an empty stream open) is retired, and a one-off read picks up whatever it had not
        delivered yet."""
        deadline = self.clock() + LOG_DRAIN
        while not done.acquire(blocking=False):
            if self.clock() >= deadline or self._closing:
                break
            self.sleep(POLL_INTERVAL)
        else:
            return
        with box.lock:
            box.follower += 1
            follower = box.follower
        try:
            for index, line in enumerate(self.api.fetch_job_logs(
                    job_id=box.remote.id, follow=False, namespace=self.namespace()), 1):
                box.add_line(index, line, follower)
        except Exception as e:  # noqa: BLE001
            box.write(f"pasar: could not read the end of this attempt's log: {e}\n".encode())

    def _settle(self, box: _Attempt, job) -> None:
        stage = str(job.status.stage)
        message = getattr(job.status, "message", None)
        if message:
            box.write(f"pasar: hugging face says the job ended {stage}: {message}\n".encode())
        if stage == "DELETED":
            box.phase(Phase.GONE, self.clock)
            return
        asked = box.cancelled or box.stop_requested
        code = {"COMPLETED": 0, "ERROR": 1, "CANCELED": 137}.get(stage)
        # A cancel nobody here asked for is treated as Modal treats an unexplained 137: the
        # provider took the machine away, so the job pauses rather than fails.
        box.phase(Phase.EXITED, self.clock, exit_code=code,
                  ended_by_provider=(stage == "CANCELED" and not asked))

    def _tidy(self, box: _Attempt) -> None:
        """Delete the attempt's bundle (and stop file) from the bucket; storage is billed."""
        paths = [f"attempts/{box.handle}/bundle.tar"]
        with self._lock:
            if box.handle in self._stopped:
                self._stopped.discard(box.handle)
                paths.append(f"attempts/{box.handle}/stop")
        try:
            self.api.batch_bucket_files(self.bucket(), delete=paths)
        except Exception:  # noqa: BLE001 - a leftover bundle costs cents, not the job
            log.warning("could not delete %s's bundle from the bucket", box.handle, exc_info=True)

    def _signal(self, handle: str, job) -> None:
        """Hugging Face Jobs has no exec, so the stop goes through the bucket: the entry
        script's watcher loop sees the file and sends the wrapper SIGTERM."""
        self.api.batch_bucket_files(self.bucket(), add=[(b"stop\n", f"attempts/{handle}/stop")])
        with self._lock:
            self._stopped.add(handle)

    def _end(self, job) -> None:
        if str(job.status.stage) not in TERMINAL_STAGES:
            self.api.cancel_job(job_id=job.id, namespace=self.namespace())

    def list(self) -> list[tuple[str, dict[str, str]]]:
        """Every job of this target still scheduling or running, by pasar's handle."""
        found = []
        for job in self.api.list_jobs(labels={TARGET_LABEL: self.target.name},
                                      namespace=self.namespace()):
            labels = dict(job.labels or {})
            if (labels.get(TARGET_LABEL) == self.target.name and labels.get(HANDLE_LABEL)
                    and str(job.status.stage) not in TERMINAL_STAGES):
                found.append((labels[HANDLE_LABEL], labels))
        return found

    # ---- what it costs
    def _get_rates(self) -> dict[str, float]:
        hw = hardware(self.api.list_jobs_hardware())
        if not hw.rates:
            raise RuntimeError("the Hub listed no flavor pasar could price")
        with self._lock:
            self._hw = hw
        return hw.rates

    def gpus(self, rates: dict[str, float]) -> list[GpuRow]:
        """One row per GPU model and count the Hub sells, priced from `rates` (so a price
        pinned in the config shows here too) and named as `--gpu` accepts it."""
        with self._lock:
            rows = list(self._hw.rows)
        out = []
        for row in rows:
            kind, _, count = row.name.partition(":")
            rate = rates.get(f"{MACHINE_RATE}{gpu_key(kind)}:{count or 1}")
            if rate is not None:
                out.append(replace(row, hourly_rate=float(rate)))
        return sorted(out, key=lambda r: r.hourly_rate)

    def credit(self) -> Credit | None:
        """The prepaid balance, read against the target's `starting_credit`: used is what has
        gone since, the limit the starting credit. Without one (or after a top-up past it), the
        balance is the limit with nothing used, and pasar's ledger is then subtracted from it a
        second time (`group.credit_budget`), which undercounts what is left — the safe
        direction. A postpaid account has no balance that bounds it: None."""
        try:
            info = self.api.get_credits(namespace=self.target.namespace or None)
        except Exception:
            log.exception("could not read %s's credits", self.target.name)
            return None
        if str(info.billing_mode) != "prepaid":
            return None
        balance = float(info.balance_usd)
        now = dt.datetime.fromtimestamp(self.clock(), dt.UTC)
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        end = (start + dt.timedelta(days=32)).replace(day=1)
        start_credit = self.target.starting_credit
        used, limit = (start_credit - balance, start_credit) if start_credit >= balance else (0.0, balance)
        return Credit(used=used, limit=limit, exhausted=balance <= 0,
                      cycle_start=start.timestamp(), cycle_end=end.timestamp())

    def upload(self, paths: list[str], key: str) -> str:
        raise NotImplementedError(
            "pasar cannot upload data to Hugging Face yet; put it in a dataset or bucket with "
            "`hf upload` and mount it from the target's `volumes`")

    # ---- a job's persist dir: `persist/<job_id>/…` in the target's bucket
    def _persist_root(self, job_id: int) -> str:
        return f"persist/{job_id}"

    def _persist_files(self, job_id: int) -> list[PersistFile]:
        root = self._persist_root(job_id) + "/"
        try:
            items = list(self.api.list_bucket_tree(self.bucket(), prefix=root, recursive=True))
        except Exception as e:
            if _status(e) == 404 or type(e).__name__ == "BucketNotFoundError":
                return []
            raise
        return [PersistFile(i.path, i.size, _mtime(i)) for i in items
                if i.type == "file" and i.path.startswith(root)]

    def stored(self) -> dict[int, int]:
        """Bytes in the target's bucket by job id, with everything that is not a persist dir
        under 0. One listing of the whole bucket: a network call, made off the tick."""
        sizes: dict[int, int] = {}
        try:
            for i in self.api.list_bucket_tree(self.bucket(), prefix="", recursive=True):
                if i.type == "file":
                    top, _, rest = i.path.partition("/")
                    job = rest.partition("/")[0]
                    key = int(job) if top == "persist" and job.isdigit() else 0
                    sizes[key] = sizes.get(key, 0) + i.size
        except Exception as e:
            if _status(e) == 404 or type(e).__name__ == "BucketNotFoundError":
                return {}
            raise
        return sizes

    def _download_file(self, path: str, out: Path) -> None:
        self.api.download_bucket_files(self.bucket(), [(path, str(out))],
                                       raise_on_missing_files=True)

    def _delete_paths(self, job_id: int, paths: list[str]) -> None:
        """A bucket has no directories to remove: a prefix with nothing under it is simply not
        listed any more. Only paths still present are sent, so one already gone is skipped."""
        present = {f.path for f in self._persist_files(job_id)}
        wanted = sorted(set(paths) & present)
        if wanted:
            self.api.batch_bucket_files(self.bucket(), delete=wanted)

    def _delete_persist(self, job_id: int) -> None:
        paths = [f.path for f in self._persist_files(job_id)]
        if paths:
            self.api.batch_bucket_files(self.bucket(), delete=paths)


def _add_bytes(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mode = 0o644
    tar.addfile(info, io.BytesIO(data))


def _status(e: Exception) -> int | None:
    return getattr(getattr(e, "response", None), "status_code", None)


def _mtime(entry) -> float:
    when = entry.mtime or entry.uploaded_at
    return when.timestamp() if when is not None else 0.0
