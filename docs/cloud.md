# Cloud jobs

This extends [design.md](design.md) so that a job can run on rented cloud GPUs instead of the
local GPU when someone explicitly asks for burst compute. Everything provider-specific sits
behind a small interface so that other GPU clouds (Modal, RunPod, Lambda, a SkyPilot bridge, …)
can be added later without touching the daemon, scheduler, protocol or UI.

**Status.** Implemented and tested: the guardrails, the provider-neutral core (bundle, environment
spec, output pump, cost ledger, budget gate, run-time limits, approval and extension, a lifetime
cost cap per job), the CLI and API described below, a Modal provider (`ModalProvider`, installed
with the optional `pasar[modal]` extra, one Modal account per target), a persist dir per job that
outlives its attempts, and getting results back: `pasar pull`, an automatic pull when a job
finishes, and a retention sweep of whatever nobody pulled (see
[Getting results back](#getting-results-back-and-when-they-are-deleted)). The tests run against a
fake, in-process provider and a fake Modal SDK (see [Testing](#testing)), never the network. The web
UI's Cloud card is built — a person approves a waiting job there with **Approve…** and gives a
running one more time with **Give more time…** — but much of the [Web UI](#web-ui) described
below (the cloud timeline among it) is still a proposal, and so are `--data` upload, `--resume-from`, pace
calibration, billing reconciliation with a provider's own numbers, and a periodic sweep for stray
sandboxes (strays are only looked for when pasard starts). Each of those is called out again where
it comes up below.

## Goals

- **Burst compute on request.** `pasar submit --on modal --gpu H100 …` runs a job in the cloud, with the
  same job record, logs, events, progress, checkpoints, cancel and `pasar wait` as a local job.
- **Never spend money by accident.** Cloud jobs only exist when a person asks for them: no automatic
  placement, no spillover, nothing enabled until it is configured with a budget.
- **The same command on both backends.** `.venv/bin/python train.py` works unchanged in the cloud.
- **Provider-neutral core.** A new provider is one module implementing a narrow interface. Packaging
  the job, streaming its output, events, GPU telemetry, the cost ledger, and the UI are shared.
- **Cloud-native stats**: cost (live estimate, then billed), startup breakdown, the exact GPUs you
  got, and per-GPU telemetry.

## Non-goals (for now)

- Automatic placement or spillover ("run in the cloud if the local wait is long").
- Moving a job between local and cloud, or between providers. A job's placement is fixed at submit.
- Restarting or retrying cloud jobs (see [No restarts](#no-restarts)). Running again is a new submit.
- Multi-node jobs. One job is one container, which may have several GPUs (`--gpu H100:8`).
- Arbitrary images or non-uv projects. The first version needs a uv project with a `uv.lock`
  (see [Environment](#environment)).
- The local memory model: pools, slices, the watchdog, cgroup and NVML accounting don't apply in the
  cloud, where a job gets its own GPUs.

## Guardrails

Cloud GPUs cost money, so the guardrails come before anything else. The risk they address is an
agent (or a person) starting paid runs nobody meant to pay for: one too many, a sweep ten times
bigger than intended, or the same failing run over and over. The rule behind all of them: **no paid
attempt starts without a person approving that attempt, at its estimated cost, or approving in
advance a budget that covers it** (see [Agent budgets](#agent-budgets)).

pasar can't be a hard security boundary: agents run as the same user and can reach everything pasar
can. So the true ceiling lives at the provider (item 1), and pasar makes spending by accident hard.

1. **A spending limit at the provider.** Setup requires a workspace spending limit at the provider
   (on Modal, in the dashboard's billing settings), set to the most you're willing to lose. It's the
   one limit nothing on this machine can raise. Modal's SDK doesn't expose it, so pasar can't check
   it: the setup docs make it a step. Showing month-to-date spend from the provider's own billing
   summary in `pasar cloud` is part of billing reconciliation, which is not built: today it shows
   pasar's own ledger of estimates.
2. **Off by default.** A cloud target exists only if `config.toml` defines it, and it can't be
   enabled without a `budget`.
3. **Human approval of every attempt.** A cloud job is submitted into **awaiting approval** and does
   nothing (no image build, no GPU) until a person approves it in the web UI, which shows the GPU,
   estimated runtime, estimated cost and the total for everything selected. A sweep can be approved
   in one go. Approval is per attempt: a job the provider interrupted comes back to awaiting approval,
   never straight back to the queue. There is no `pasar approve` command; the guide tells agents that
   approving is for the user alone and that they must never call the approve endpoint. Unapproved
   jobs are cancelled after `approval_ttl` (default 24 h).
4. **Explicit per job.** Only `--on <target>` (or `"target"` in the API) sends a job to the cloud.
   Nothing else (bid change, preemption) changes a job's placement, and cloud jobs can't be
   restarted or retried: every new paid run is a new, explicit submit.
5. **Budget gate.** Even an approved job starts only if the spend so far plus the committed cost of
   running jobs plus this job's estimated cost (`--time` × rate) fits within both `budget.daily` and
   `budget.monthly`. Otherwise it waits as `blocked: budget`. Approval can't override the budget.
6. **Every attempt has an approved maximum, and reaching it pauses the job instead of killing it.**
   An approval covers `--time × timeout_factor` (default 1.5) of run time, capped at `max_runtime`,
   shown as the "at most" cost. At that limit the job checkpoints and pauses (see
   [Run-time limits](#run-time-limits)), even with pasard down.
7. **Concurrency cap.** At most `max_running` cloud jobs per target. Modal jobs also share one cap
   of 10 running jobs per Modal account, across every target, project and launcher on the host.
   Profiles with the same token are one account. A job over the account cap waits in a FIFO
   queue, and the dashboard shows running and queued jobs for each account.
8. **Documentation.** The README, `pasar guide` and `/llms.txt` say plainly: cloud jobs cost money,
   and agents must only use `--on` when the user explicitly asked for cloud compute for that work.
   `pasar submit` prints the estimated cost.
9. **No secret leakage.** The submitter's environment is **not** shipped to the cloud (unlike local
   jobs). Only variables listed in the target's `env_passthrough` or given with `--env KEY` are sent.

## Concepts

| Term | Meaning |
|---|---|
| **Target** | Where a job runs: `local` (the default) or the name of a configured cloud target, e.g. `modal`. Fixed at submit. |
| **Provider** | The code that talks to one cloud API (`modal`, later `runpod`, …). Several targets can use one provider, e.g. two Modal workspaces. |
| **GPU spec** | `--gpu H100`, `--gpu A100-80GB:4`. pasar parses `<type>[:<count>]`, and each provider maps types to its own names. Required for cloud jobs; there is no memory pool to size, so `--mem` is not allowed. |
| **Bundle** | A snapshot of the job's code, taken at submit: every file `git ls-files --cached --others --exclude-standard` lists, plus the uv environment spec. Only a requeue after the provider reclaims the GPU reuses it (see [No restarts](#no-restarts)). |
| **Environment spec** | `pyproject.toml`, `uv.lock`, `.python-version`, plus every uv workspace member's `pyproject.toml` and the files a `pyproject.toml` references that uv reads while resolving (its readme and licence files). Its hash is the image cache key. |
| **Persist dir** | Per-job storage on a provider volume that survives every attempt of the job (`$PASAR_PERSIST_DIR`, `pasar_job.persist_dir()`), for checkpoints and outputs. Once the job finishes it is pulled to local disk and deleted at the provider — see [Getting results back](#getting-results-back-and-when-they-are-deleted). |
| **Wrapper** | `python -m pasar_job.run`, the entry point inside the container. It runs the command and talks to pasard through stdout. |
| **Group** | A name shared by several targets' `group =` setting, meaning their accounts are interchangeable. `--on <group>` (instead of a target) resolves to one member account at submit; `--on <account>` still names one directly. See [Running from several accounts](#running-from-several-accounts). |

## Architecture

```
                         pasard
   ┌──────────────────────────────────────────────────────────────┐
   │ scheduler loop                                               │
   │   ├─ local lane: decide() over the memory pool (unchanged)   │
   │   └─ cloud lane per target: bid order, budget, concurrency   │
   │                                                              │
   │ executors: {"local": SystemdExecutor,                        │
   │             "modal": CloudExecutor(ModalProvider), …}        │
   │                                                              │
   │ CloudExecutor (shared, provider-neutral)                     │
   │   bundle builder · image cache · output pump · cost ledger   │
   └───────────────┬──────────────────────────────────────────────┘
                   │ Provider interface (one module per cloud)
                   ▼
        Modal sandbox / RunPod pod / Lambda VM / …
           └─ python -m pasar_job.run  ──stdout──▶ output pump ──▶ jobs/<id>/output.log
                                                              ├──▶ jobs/<id>/events.jsonl
                                                              └──▶ gpu samples (db)
```

The key idea: **a cloud attempt looks exactly like a local one to the rest of pasard.** The output
pump writes `output.log` and `events.jsonl` on local disk, so log following, the events reader,
progress and ETA, lost time, the log-tail diagnosis and the SSE streams all keep working unchanged.
The daemon only learns to pick an executor per job and to skip the local-only steps (memory
measurement, watchdog) for cloud jobs.

### Two layers

**`CloudExecutor`** implements the existing `Executor` protocol (`launch`, `status`, `stop`, `kill`,
`cleanup`, `list_units`) on top of any provider. It owns everything that is the same across clouds:

- building the bundle and the environment spec, and checking the size limit;
- the image cache (environment hash → provider image reference);
- the output pump: one background reader per running attempt that demultiplexes the wrapper's stdout
  into the log, events and telemetry;
- start-up phase tracking and timings;
- the cost ledger: a live estimate from rates, then billed cost when the provider reports it;
- graceful stop: send the wrapper a stop request, wait `grace`, then terminate.

**`Provider`** is the only per-cloud code, kept as narrow as possible:

```python
class Provider(Protocol):
    name: str
    caps: Capabilities          # which optional methods work

    def gpu_types(self) -> list[GpuOffer]
        """Types it can rent, allowed counts, and $/GPU-hour."""
    def prepare_image(self, env: EnvSpec) -> str
        """Build or look up an image for this environment; return a provider image ref."""
    def launch(self, req: CloudLaunch) -> str
        """Start the wrapper in a container with the bundle, volumes, env, GPUs, timeout and
        tags {pasar_job, pasar_attempt}; return the provider's handle."""
    def status(self, handle: str) -> CloudStatus
        """phase (pending | starting | running | exited | gone), exit code, whether the
        provider itself ended it (spot reclaim, host failure), and phase timestamps."""
    def read_output(self, handle: str, cursor: str | None) -> tuple[bytes, str | None]
        """New stdout+stderr bytes since cursor."""
    def request_stop(self, handle: str) -> None
        """Ask the wrapper to stop gracefully (exec, stdin, or a signal)."""
    def terminate(self, handle: str) -> None
    def list(self) -> list[tuple[str, dict[str, str]]]
        """Live handles and their tags, for reconciling after a pasard restart."""
    def persist_usage(self, job_id: int) -> tuple[int, int]
        """(files, bytes) in the job's persist dir, without downloading anything."""
    def download_persist(self, job_id: int, dest: Path) -> tuple[int, int]
    def delete_persist(self, job_id: int) -> None
    def billed_cost(self, handles: list[str], since: float) -> dict[str, float] | None
        """Optional (caps.billing): actual cost per handle, possibly hours late."""
```

`Capabilities` lets the shared layer degrade cleanly. With no billing API, the estimate stays the
only cost. With no way to re-read output after a restart, the pump would fall back to a copy the
wrapper tees to the persist volume (proposed, not built). With no graceful stop, a stop is a
terminate after the grace period, and preemption loses more work.

### How other clouds would fit

| Provider | Launch | Output | Graceful stop | Billing | Notes |
|---|---|---|---|---|---|
| Modal | `Sandbox.create` with an image from `Image.uv_sync` | sandbox stdout stream | `Sandbox.exec` sends SIGTERM to the wrapper | workspace billing report, per tag | the reference provider |
| Hugging Face Jobs (built) | `run_job` on a stock uv image, after copying the bundle and environment to a private Storage Bucket | `fetch_job_logs`, followed again from the start if it breaks | a stop file in the bucket, which a loop in the entry script turns into SIGTERM | none; estimate only | `uv sync` runs inside every attempt and is billed |
| Container clouds (RunPod, …) | create a pod from a base CUDA image with the wrapper as its command | log API | API stop with grace, or exec | varies | the environment is built in the container at start, cached on a network volume |
| VM clouds (Lambda, …) | start an instance, then run the wrapper over SSH | the SSH session | SSH `kill -TERM` | usually none; estimate only | a VM has minutes of boot overhead, so a later version could reuse it across jobs |
| SkyPilot bridge | `sky launch` | `sky logs` | `sky cancel` | none | one provider that reaches many clouds, at the cost of a heavy dependency |

These are shapes to check the interface against, not commitments. The interface is shaped around the
lowest common denominator: something that runs one command with some GPUs, an image or base image,
environment variables and a volume, and returns its output. Everything richer is a capability.

### Adding a provider

Modal and Hugging Face share one base class, `RemoteProvider` in `src/pasar/cloud/remote.py`. It
already does the parts every provider needs. It hands back a handle at once and starts the remote
attempt on a thread, keeps each attempt's output in memory for the pump, re-attaches after a
pasard restart, and ends an attempt that nothing is following. It also caches the price list,
tracks accounts that refused a launch, and checks every persist path before a download or
delete.

A new provider is a subclass plus one line in `_FACTORIES` in `src/pasar/cloud/providers.py`. The
subclass sets `name` and implements the calls its SDK makes differently. These start an attempt,
find one by handle, follow its output until it ends, ask it to stop, terminate it, and fetch the
price list. It also lists, downloads and deletes persist files. The module docstring of
`remote.py` lists each method and what it must do. `modal_provider.py` and `hf_provider.py` are
two worked examples, one with exec and streamed output and one without.

## Environment

The bundle and environment spec are provider-neutral. How an image gets built from them is up to the
provider.

- **At submit**, for a cloud job pasar:
  1. finds the git repository containing `--cwd`;
  2. requires `pyproject.toml` and `uv.lock` in the uv project that contains `--cwd` (the nearest
     directory with a `uv.lock`, from `--cwd` up to the repository root), and checks
     that the lock resolves for the target platform by running
     `uv sync --frozen --dry-run --python-platform x86_64-manylinux_2_28 --no-install-project`.
     That runs offline against the lock in about a second, honours the project's own package
     indexes (a plain `uv export` does not, which makes a custom torch index look unsatisfiable),
     and fails before anything is paid for;
  3. writes `jobs/<id>/bundle.tar`: the files git lists (tracked, plus untracked-but-not-ignored)
     inside that uv project, and nothing else in the repository, with a size limit (`bundle_max`, default 256 MiB) and a clear error naming the largest files if
     it's exceeded. The git commit and diff are recorded as for local jobs.

  Submit fails fast on any of these, so a mistake costs nothing.
- **Image**: base image (configurable, default a CUDA runtime image with uv) + the environment spec
  copied in + `uv sync --frozen --no-install-project`. pasar runs uv itself rather than using a
  provider's own helper: Modal's `Image.uv_sync()` refuses uv workspaces (pasar's own repo is one),
  and running plain uv keeps every provider on the same path. Providers cache image layers by
  content, so the first job for a lockfile pays the build (minutes, mostly torch) and later jobs
  start fast. pasar records the image ref per environment hash and shows "building image" as its
  own start-up phase.
- **In the container**, the bundle is unpacked at `/pasar/work`, which is the uv project's
  directory, the working directory is the same path relative to that directory as locally, and the project's
  `.venv` is a symlink to the image's environment. So `.venv/bin/python train.py` and
  `uv run train.py` both just work. The project itself is not installed into the environment
  (`--no-install-project`, so a code change doesn't invalidate the image), so `/pasar/work` goes
  on `PYTHONPATH`, as an editable install would put it there.
- **Frozen at submit.** A cloud job runs the code as it was when it was submitted, even if it waits
  in the queue while you edit. Local jobs, by contrast, run whatever the working tree holds when
  each attempt starts.

Packages that compile from source (flash-attn and the like) can build in the image step with `gpu=`
set. Cases that need more than uv (system packages) get an optional `[tool.pasar.cloud]` table in
`pyproject.toml` later (`apt = [...]`). Until then pasar rejects them rather than guessing.

## Data, checkpoints and outputs

- **`$PASAR_PERSIST_DIR`** is a per-job directory on a provider volume (Modal: a Volume
  `pasar-<target>` mounted at `/pasar/persist`, so `/pasar/persist/<job id>`), one per job rather
  than per attempt, so checkpoint-and-resume works exactly as it does locally: the attempt after a
  pause or a reclaim runs with `PASAR_RESUMING=1` and finds what the last one wrote.
  `pasar_job.persist_dir()` returns it in the cloud, and the job's own directory when running
  locally, so one script serves both. (`pasar_job.job_dir()` is still local-only: a cloud attempt
  is not given `PASAR_JOB_DIR`.)
- **Small local data** (proposed, not implemented): `--data <path>` (repeatable) is accepted by
  `pasar submit` and would upload a file or directory from the local machine, since data is
  usually gitignored and so not in the bundle. It is refused server-side for now (every submit
  with `--data` fails outright); the intended design lands it on a shared volume at
  `$PASAR_DATA_DIR/<name>`, keyed by content hash so a sweep of 20 jobs over the same dataset
  uploads it once, with a cap (`data_max`, default 4 GiB).
- **Large datasets**: targets can mount named volumes read-mostly
  (`volumes = {"/data" = "datasets"}`). The Modal provider never creates one of these: a volume
  the target names that the workspace does not have fails the launch rather than mounting an
  empty directory. Filling them is out of pasar's scope; use the provider's CLI.

### Getting results back, and when they are deleted

A provider bills for what sits on its volumes, whether or not anything is running, and pasar's
budgets count compute only. So what a finished job leaves on the volume is brought home and
deleted there, and nothing stays at the provider for good:

| Job state | What its persist dir holds | Pulled or swept? |
|---|---|---|
| queued, running | the live checkpoint | **Never** |
| awaiting (paused, reclaimed, price rose) | the checkpoint its next attempt resumes from | **Never** |
| completed, failed, cancelled | its results | Pulled automatically; whatever is left is swept `cloud_retention_days` after it finished |

- **Automatic pull.** Two minutes after a cloud job finishes, however it ends, pasard pulls
  *all* of its persist dir, whatever its size, into `<pull_dir>/<job id>/` (`pull_dir` defaults
  to `<data_dir>/pulls`, i.e. `~/.local/share/pasar/pulls`). The wait is for the volume: a
  sandbox's mounts commit in the background, so its last checkpoint can land after it ended.
  Pulls run one at a time on a worker thread, never on the scheduling loop. A pull lists the
  job's files first, downloads into a staging directory (`.pasar-pull-<id>-*`) next to the
  destination, checks that every listed file is on disk at its listed size and nothing else is,
  and renames it into place. Only then does it touch the remote copy: it lists the job's files
  again, and if they still match what it verified, it deletes exactly those files, one by one,
  never the directory as a whole, so a file it never fetched is never deleted. If they changed
  while it was pulling, it deletes nothing, records the pull as landed with the remote copy kept,
  and a `pull_changed` machine event says so: pull the job again elsewhere with `--to` for the
  rest. A download that fails or does not match deletes nothing.
- **Guards.** Filling the disk pasard runs on would take the local scheduler down with it, so an
  automatic pull that would leave less than `pull_min_free` (default 20 GiB) free on the
  destination filesystem pulls nothing, and so does one of a job that left more than `pull_max`
  (default 0, no limit). Either records a `pull_skipped` machine event saying when the sweep will
  delete the remote copy, and leaves it for a manual pull somewhere bigger.
- **Retries.** A pull that failed, or found nothing (a volume listed straight after a sandbox
  exits can lag behind it), is tried again by housekeeping (hourly), at most three automatic
  tries per job and only within `cloud_retention_days` of the job finishing. Three failures leave
  a `pull_gave_up` machine event, which again names the sweep deadline; three looks that found
  nothing raise no alarm.
- **Manual pull.** `pasar pull <id> [--to DIR] [--keep]` (or `POST /api/jobs/{id}/pull`) does the
  same verified pull on a person's say-so, straight away. `pull_min_free` and `pull_max` do not
  apply, since the person chose it and `--to` can point somewhere bigger; its only room check
  refuses files that plainly cannot fit. `--keep` leaves the remote copy in place, for the sweep to
  delete later.
- **The retention sweep deletes the only copy.** `cloud_retention_days` (default 3) after a job
  finished — counted from when it became `completed`, `failed` or `cancelled`, not from its last
  attempt — whatever is left of its persist dir at the provider is deleted, pulled or not, and a
  `swept` machine event records what went. Only once something has tried to pull it: a job no
  automatic pull ever tried (its provider was down the whole time, say) is pulled first, even
  past the window, and swept only after that. For a job pulled with `--keep` that is a spare copy;
  for one whose automatic pull was skipped or gave up, and that nobody pulled by hand, it is the
  only copy, and the job's results are gone. Pull it before then.
- **Pulled data is yours.** Nothing under `pull_dir` is ever deleted or counted by pasar:
  housekeeping's `log_retention_days` and `log_retention_size` apply to its own `jobs/<id>/`
  records only, so a 50 GiB checkpoint does not push other jobs' logs out. The same goes for a
  `.pasar-pull-*` staging directory a failed pull left behind: a pull that failed after
  downloading keeps what it downloaded, which after the sweep may be the only copy, so pasar never
  cleans those up. Delete them yourself once the job has been pulled.
- **Seeing it.** A finished cloud job's view carries `cloud.persist`: what the last pull that
  landed anything fetched and where it went, what the provider still holds as a pull last
  measured it, when the sweep deletes that (`sweeps_at`), and what the sweep already deleted.
  `pasar show <id>` prints the same. `pasar cloud` shows, per target, how much finished jobs are
  known to still hold there; it is a floor from pasard's records, not the volume's live size, since
  running and paused jobs' checkpoints are not counted. None of this asks the provider.

### Writing jobs for the cloud

The checkpointing guidance for cloud jobs lives in [jobs.md](jobs.md#6-cloud-jobs-checkpoint-more-not-less)
and the agent guide now, alongside the same guidance for local jobs, since that is where job
authors look. In short: checkpoint every 10-15 minutes of wall-clock run time rather than every
30, save the first one early, and report every checkpoint and resume.

The badge described here is a UI feature and not yet built: a running cloud job that has reported
`progress` but no `checkpoint` for 20 minutes is meant to get a warning line in its log and a
**not checkpointing** badge in the approval tray, without changing its approved limit, so the
problem gets noticed before the limit does.

## What Modal does (measured)

Checked against Modal 1.5.5 with short sandboxes on 2026-09-22 and 2026-09-23 (CPU first, then a
T4), since the design leans on these:

| Question | Answer |
|---|---|
| Longest job | Sandbox `timeout` must be between 10 s and 24 h. `max_runtime` therefore can't exceed 24 h, and a job that needs longer must pause and resume (which it does anyway). |
| Can output be re-read after pasard restarts? | Yes. A fresh reader replays stdout from the start, so the pump can resume by counting bytes. `ModalProvider` uses exactly that: each attempt has a buffer fed by a watcher thread that follows the sandbox's streams, and after a restart a new watcher finds the sandbox again by its tags and replays into a fresh buffer, from which the pump's saved byte cursor skips what it already has. The persist-dir tee stays a proposed backstop for providers that can't. |
| Graceful stop | `Sandbox.exec("bash", "-c", "kill -TERM 1")` reaches the wrapper: a trap ran, the grace sleep completed, and the sandbox exited 143. |
| Finding jobs after a restart | `Sandbox.list(tags={"pasar_job": …})` returns live sandboxes with their tags. |
| Telling a provider kill from our own | Not from the exit code: a terminated sandbox reports 137 either way, and `terminate(wait=True)` returns it. pasar relies on its own record of whether it asked, so an unexplained 137 is a reclaim (`cloud_preempted`). |
| Rates | `Workspace.from_context().billing.rates()` gives per-hour prices (`gpu_hour_cost_t4` 0.59, `gpu_hour_cost_l40s` 1.95, plus `cpu_hour_cost_sandbox` 0.1419 and `mem_gib_hour_cost_sandbox` 0.024), so cost estimates come from live prices rather than a config table, and must include the CPU and memory parts, not just the GPU. |
| Billed cost | `workspace.billing.report(start=…, resolution="h", tag_names=["*"])` per object, and `billing.summary()` gives month-to-date cost, which is what the monthly budget meter should use. (The module-level `modal.billing.workspace_billing_report` is deprecated.) |
| Spending limit | Not in the SDK: `settings.valid_settings()` lists only `default-environment` and `image-builder-version`. So pasar can't read or verify a workspace spending limit; setup docs must tell you to set one in the Modal dashboard. |
| Environment build | A container-side `uv sync --frozen --no-install-project` over a copied lockfile works and is cached across runs (a rebuild with warm layers took ~6 s). `Image.uv_sync()` raises "uv workspaces are not supported". |
| GPUs | Work once the workspace has a payment method. A T4 sandbox came up with driver 580.95.05 and 15360 MiB. |
| Start-up | With a warm image: `Sandbox.create` returned in 5.2 s, first output at 8.4 s. A cold image build is the slow case and shows as its own phase. |
| Telemetry | `nvidia-smi --query-gpu=index,utilization.gpu,memory.used,memory.total,power.draw,temperature.gpu` works inside the sandbox, so the wrapper can sample it and emit control lines. No provider API needed. |
| Graceful stop under GPU | Same as CPU: SIGTERM, the trap wrote a checkpoint to the volume, exit 143, all within 1.5 s. |
| Persist volume | A checkpoint written in the container was readable from the local machine right after (`Volume.listdir` / `read_file`), which is what `pasar pull` needs. `copy_files` covers `--resume-from` and `batch_upload` covers `--data`. (`Volume.reload()` only works inside a container; the local client doesn't need it.) |
| Billed cost lag | A finished sandbox had not appeared in `billing.report(resolution="h")` ~20 s later, so billed numbers arrive late. The live estimate from rates is what the UI shows until they land; reconciliation runs on a timer. |

## The wrapper protocol

The wrapper (`python -m pasar_job.run -- <command>`, in the dependency-free `pasar-job` package that
the bundle's environment already has, or injected if not) is the only thing that runs in the cloud
besides the job. It:

- relays the command's stdout and stderr through to its own stdout, one whole line at a time, so
  a relayed job line and a control line can never interleave into something the daemon can't
  parse;
- sets `PASAR_EVENTS` to a plain file it tails (a background thread polls it, plus a final
  synchronous drain right after the job exits), so `pasar_job.progress()` and
  `echo … >> $PASAR_EVENTS` work unchanged, and re-emits each line as a control line;
- samples `nvidia-smi --query-gpu=index,utilization.gpu,memory.used,memory.total,power.draw,temperature.gpu`
  every 5 s and emits a control line;
- on a stop request, or on running past `--limit`, sends SIGTERM to the job's process group, then
  SIGKILL after `--grace` (`PASAR_GRACE_SECONDS`), and reports which of the two it was. `--limit`
  is the *backstop*, not the approved run time: the daemon is what stops an attempt at the time
  someone approved (see [Run-time limits](#run-time-limits)) and passes the wrapper the target's
  flat `max_runtime` instead, for a container that hangs so badly the daemon's own stop request
  never lands. Either way the wrapper reports the same reason, `time_limit`;
- ends with a control line holding the exact exit code or signal, which is more precise than what
  most providers report.

Teeing output to a persist volume, so it survives a pasard restart even on providers that can't
replay stdout, is proposed but not built: today the daemon's own on-disk copy is the only record,
and a provider that can't replay output after a restart has nothing to fall back on.

Control lines are single stdout lines prefixed with a per-attempt random token pasard generated
(`\x1epasar:<token> {"t":"event",…}`), so job output can't forge them by accident. Everything else
is job output and goes to `output.log`.

This puts all telemetry, events and exit status on one channel that every provider has, stdout.
Providers don't need an exec API or a way back into pasard, and pasard stays unexposed with no auth.

## Scheduling

Cloud jobs never enter `decide()`, which schedules the local memory pool. Each cloud target has its
own lane, evaluated every tick:

1. Order the target's queued jobs by bid, then queue time, the same as locally.
2. Launch in order while `running < max_running` and the budget check passes for the job at the head
   of the line.
3. A job that doesn't fit the budget blocks the ones behind it (no backfill), so a cheap job can't
   keep taking budget from a larger, higher-bid one. The blocked reason says why (`budget`,
   `concurrency`, `storage`).

Bids still order each lane. `--preempt` isn't supported for cloud jobs: the lane has no shared
resource to take back, and stopping someone's paid-for run to start another one wastes money.

Clouds preempt too (spot reclaims, host failures). When a provider reports that it ended an attempt,
the attempt ends `paused` (reason `cloud_preempted`) and the job goes back to **awaiting
approval**, showing how far it got and the estimated cost to finish. If approved, it launches a new
attempt from the same bundle snapshot, with `PASAR_RESUMING=1` and the same persist dir, so it
resumes *from its last checkpoint* if it wrote one there (see
[Data, checkpoints and outputs](#data-checkpoints-and-outputs)). This is the only way a cloud job
gets a second attempt, and it needs a person's approval and the budget gate like the first.

### Agent budgets

A person can create a budget on the Cloud card: a name, an amount, the targets it may draw from, and
an end date. A job submitted with `--budget NAME` is then approved by the daemon instead of by a tap,
at every attempt, as long as the budget covers it (`pasar.budgets`, `Daemon._run_budgets`).

- **It adds a ceiling and removes none.** The job cap, the target's budgets, `max_running`, the
  storage limit and the price-rise guard apply as before.
- **An attempt is approved only if its worst case fits:** its ceiling plus its grace period, on top of
  what the budget's jobs have spent and what its running and queued ones may still bill. Spend is
  pasar's own figure (approved rate × run time), as everywhere else in the ledger.
- **What doesn't fit waits** in `awaiting`, for room or for a person. A person's approval still counts
  against the budget, and can take it past its amount.
- **A job never leaves the budget's targets,** even when its group would move it to another account.
- **Stopping or expiry** sends approved jobs that have not launched back to `awaiting`. Running ones
  carry on to the time already approved.
- **Creating one takes a passcode,** chosen with the first budget on that machine and stored as a salted
  scrypt hash. Like the approval rule, it is a guardrail: an agent running as the same user could edit
  the database.

Budgets belong to one pasard. In a cluster, each machine has its own, for its own targets.

### Run-time limits

`--time` is usually a guess made on the local GPU, and cloud GPUs can be several times faster or
slower. Killing a job for overrunning a wrong guess would throw away paid work just before it
finishes, so the limit pauses instead, and pasar warns early, using the job's real pace:

1. **Early warning.** A running cloud job's own pace is judged only once it has reported enough
   `progress`: both 5 minutes since its first report *and* at least 3 reports (`MIN_OBSERVATION`,
   `MIN_REPORTS` in `pasar.cloud.pace`) — one report, however long ago, is a data point, not a
   pace, and three is the smallest count that shows a cadence rather than a single event. Once
   both hold, pasar projects the job's total run time the same way the schedule does; if that is
   over the approved run time, `needs_more_time` (seconds of projected overrun) is non-`None` on
   the job's `cloud` view, and the web UI's Cloud card flags the job as needing more time, with a
   **Give more time…** button. That is how a person raises the ceiling: it calls
   `POST /api/jobs/{id}/approve?extend=1`, which re-reads the attempt's current pace and ceiling
   each time, so a job extended once and still falling behind can be extended again. The job keeps
   running either way; nothing here stops it early.

   The two thresholds trade a job whose window is only a few multiples of its reporting interval:
   a job approved for, say, three times how often it reports progress may not clear both
   thresholds before it hits the hard pause below, so it pauses without ever being flagged first.
   Reporting `progress` well inside that ratio (a job that reports every minute clears both
   thresholds in under 5 minutes) is what keeps the warning ahead of the pause in practice.
2. **Pause at the limit.** If no extension came in time, the daemon asks the attempt to stop at
   the run time its approval bought, and the job saves a checkpoint within its grace period; the
   wrapper's own `--limit` (see [the wrapper protocol](#the-wrapper-protocol)) is a backstop for
   the same stop, only for a daemon that isn't there to ask. Either way the attempt ends `paused`
   (reason `time_limit`), and the job goes back to **awaiting approval**, showing its progress and
   the estimated cost to finish. Approving starts a new attempt from the same bundle snapshot,
   which resumes *from the checkpoint* in its persist dir, like a reclaimed job, so that the only
   work lost is the restart time (a job that never checkpointed starts over). Five such pauses
   over the job's whole life — counted across all its attempts, not only ones in a row — and it
   fails instead (`pause_limit`) rather than pausing forever on hardware billed by the second; a
   provider reclaim doesn't count toward that five, since it isn't the job's fault.
3. **Calibration.** Proposed, not implemented: pasar would record each finished cloud job's
   measured pace against its `--time`, by first tag and GPU type (and local jobs' by tag), and at
   submit and in the approval tray show a calibrated estimate next to the given one
   ("`lr-sweep` jobs ran 2.8× faster than their `--time` on H100"), using it for the approval's
   cost once there are at least three comparable jobs.

A job that never reports `checkpoint` loses its attempt at the limit. The approval tray flagging
cloud jobs whose tag has no checkpoint events on record is part of the same not-yet-built UI.

### No restarts

Cloud jobs can't be restarted, and `--retries` is rejected for them. A restart would start paying
for another run with whatever code is in the working tree now, often without anyone looking closely
at the cost again, which is too easy to do by accident. To run again, submit a new job: the working
tree is snapshotted fresh, the estimated cost is shown again, and the budget is checked again.

- `pasar restart` and `POST /api/jobs/{id}/restart` return an error for cloud jobs, which gives the
  equivalent `pasar submit` command.
- The UI hides **restart** and **restart…** on cloud jobs and shows **copy submit command** instead
  (proposed, not built: the web UI still shows restart on a finished cloud job, and it gets the
  same error).
- Continuing an earlier job's checkpoint into a new submit, with `--resume-from <id>`, is proposed
  but not implemented.

## Job lifecycle and records

Cloud jobs add one state, **awaiting**, before `queued`:

```
submit ──▶ awaiting ──(approved in the UI)──▶ queued ──▶ running ──▶ completed / failed
              │  ▲                                          │
              │  └── provider reclaimed the GPU, or paused ──┘
              │      at its approved run time
              └──(rejected, cancelled, or approval_ttl passed)──▶ cancelled
```

Local jobs never enter it. A running cloud attempt has a **phase**, shown in the UI and in
`pasar ls`: `packaging → building image → waiting for GPU → starting → running`. Each phase's
timestamp is stored, which gives the startup breakdown.

Additions:

- `JobSpec`: `target: str = "local"`, `gpu: str | None`, `env_keys: list[str]`.
- `attempts`: `unit` holds the provider handle for cloud attempts. A new `cloud` JSON column holds the
  phase timestamps, GPU type and count actually assigned, region, image ref, console URL, estimated
  cost and billed cost.
- New table `gpu_samples(job, attempt, ts, gpu, util, mem_used, mem_total, power, temp)`, downsampled
  after the attempt ends. `metric_summaries` gets the same summaries (avg and max power, energy, max
  temperature) as locally, computed from these instead of Prometheus.
- New table `cloud_spend(target, day, estimated, billed)` for the budget gate and the dashboard.
- New table `approvals(job, attempt, time, estimated_cost, max_cost)`: who approved which attempt at
  what price, for the record.
- New tables for results: `pulls` (every pull's outcome: what landed where, what the provider held
  when it was measured, whether the remote copy was deleted, any error), `cloud_finished` (when
  each cloud job finished, which the retention sweep counts from) and `cloud_swept` (what the
  sweep deleted, and when).

New end/job reasons: `time_limit` (paused at the approved run time or the wrapper's own backstop;
the attempt's end kind is `paused`, which counts toward lost time like a preemption), `pause_limit`
(failed after its 5th `time_limit` pause, counted over its whole life, with nothing finished — a
provider reclaim doesn't count toward the five), `cloud_preempted` (the provider reclaimed the
sandbox), `out_of_credit` (the provider ended an attempt on an account its own billing says is
out of free credit: `failed` rather than paused, since approving it again would only be refused),
`price_rose` (the price moved above what was approved between approval and launch; back to
**awaiting**, not a launch), `moved` (a group job that has never run was moved to another account
of its group before its first launch; back to **awaiting**, and an approval it had not used is
dropped: see [Running from several accounts](#running-from-several-accounts)), `target_gone` (the job's target is no longer configured, or its
provider could not be set up. When the target is gone from the config, a running job is `failed`,
since its sandbox may still be billing at the provider, and a waiting one is `cancelled`. When only
its provider failed, a running job is left running, unwatched, and picked up again by a restart
with the provider back; a waiting one is left where it is — awaiting or queued, unable to be
approved or launched — unless it is a group job that has never run and another account of its group can take it,
in which case it is `moved`), `rejected` and `approval_expired` (never approved, or approved too late). A failure while
packaging, pricing or launching an attempt — a build failure, no capacity, a bad bundle — is
`launch_error`, the same reason a local job's launch failure gets; there is no separate
`image_build_error`, `no_capacity` or `cloud_error`. The one exception is `account_unusable`: the
account refused to start the attempt before any sandbox existed, for a reason that is the
account's rather than the job's (a workspace past its spend limit, credentials no longer accepted;
a rate limit or a quota is not one). pasar takes that account out of group choices for an hour. A
group job that has never run is then moved to a sibling account instead of failing, and goes back
to **awaiting**, still `account_unusable`, with its approval dropped — it was a yes to spending the
refusing account's owner's credit, not the sibling's — and each account gets one try. The job ends `account_unusable` only when it is pinned to the
account (named to it, or it has run there) or every account it could go to has refused or can't
take it. A job blocked on budget or the concurrency cap
while still queued is not an end reason at all: it stays `queued` with the lane's `blocked` value
(`budget`, `concurrency` or `storage`) shown alongside it, not written to the job. The existing `gpu_oom`,
`signal` and `exit` reasons come from the log scan and the wrapper's exit line as usual.
`kernel_oom` and `gpu_xid` don't apply.

New machine-event kinds, alongside the existing `pressure`/`pressure_end`/`oom_kill`: `price_rise`
(the launch-time price moved past what was approved; the job's own `price_rose` reason says the same
thing from the job's side), `max_cost` (a pause was triggered by `--max-cost` rather than the
approved run time, named separately from `time_limit` while it's known, since both pause the same
way), `extended` (a person raised a running attempt's ceiling, and at what rate),
`max_cost_raised` (a person raised a job's own `--max-cost` in the approve dialog, from and to
what), `cloud_moved` (a group job that has never run moved to another account, and why),
`target_gone` (a
target was removed from config, or its provider could not be set up, for both its running and
waiting jobs), and `orphan_unit` (a live handle this pasard can no longer follow after a restart —
the executor never adopted it back — which is terminated on the spot rather than left to bill
unwatched). For results: `pulled`, `pull_skipped` (an automatic pull the free-space guard or
`pull_max` stopped), `pull_changed` (a pull landed, but the job's files changed while it ran, so the
remote copy was kept), `pull_failed`, `pull_gave_up` (three automatic tries failed) and `swept` (the
retention sweep deleted what nobody pulled); the skipped and gave-up events say when the sweep will
delete the remote copy.

Reconciling after a pasard restart: `list_units()` returns every live handle tagged with a pasar
job. Handles no job owns are reported as `stray_unit`, and stray cloud units are **terminated**
after a warning, since unlike local ones they cost money. This only runs when pasard starts; a
periodic stray sweep is not built.

## CLI and API

```
pasar submit --on modal --gpu H100[:N] --time 2h --note TEXT [--env KEY]… [--max-cost 20] -- <command>
pasar pull <id> [--to DIR] [--keep]  # fetch a finished job's results, then delete them remotely
pasar cloud                          # targets, budgets, spend, known storage, GPUs, awaiting
```

`pasar cloud`'s RATES column lists only the rates that are not GPUs or model endpoints — the
sandbox's CPU and memory, which every GPU's $/hour is added to, and storage; each target's GPUs
get a table of their own. `pasar cloud --json` carries the whole price list.

`--data PATH` is accepted by `pasar submit` too, but refused server-side for now (see
[Data, checkpoints and outputs](#data-checkpoints-and-outputs)). `--resume-from <id>` is
proposed, not implemented.

`pasar submit --on …` returns right away with the job awaiting approval and prints the estimated
and maximum cost. `pasar wait` keeps waiting through `awaiting`.

`--json` works everywhere, as before. `POST /api/jobs` accepts `target`, `gpu`, `env_keys` and
`max_cost`. `POST /api/jobs/{id}/approve` (plain, or `?extend=1` to raise a *running* attempt's
ceiling instead of admitting a new one to the queue) and `POST /api/jobs/{id}/reject` exist for
the web UI only; they are left out of the CLI and the agent guide says never to call them.
`POST /api/jobs/{id}/pull` takes `to` (an absolute path) and `keep`. `GET /api/cloud` returns the
targets, spend, rates and `known_stored_bytes`/`known_stored_jobs` per target. Job views include a
`cloud` object for cloud jobs, with `needs_more_time` (seconds a running attempt's own pace
projects past its approval, or `null`) and `persist` (what a finished job left behind; `null`
until it finishes) among its fields.

## Web UI

- **Cloud timeline**: its own chart under the local one, shown only when a target is configured. One
  row per cloud job, time on the horizontal axis, colours by first tag as elsewhere. Each bar is split
  by phase: a pale segment for building and waiting for a GPU, a solid one for running.
- **Approval tray**: when any job is awaiting approval, a banner at the top of the dashboard
  ("3 cloud jobs waiting for you · est. $14, at most $21"). It opens a list with checkboxes showing
  each job's submitter, note, command, GPU, time, estimated and maximum cost, and the job's git diff
  summary, with **approve selected** and **reject selected**. The selection total and the
  remaining budget are shown next to the button. The same tray lists running jobs that
  **need more time** and paused jobs waiting to resume, each with its progress and cost to finish,
  and shows calibrated estimates next to the given ones.
- **Tiles**: running cloud jobs, spend today and this month against the budget (small meters),
  current burn rate in $/h.
- **Cloud job detail** (specialised; the local memory and pool panels are hidden):
  - **Cost**: estimated so far and final projection (from rate × ETA), then billed when known, and
    `--max-cost` if set.
  - **Startup**: the phase breakdown as a small stacked bar (build, wait for GPU, start, until the
    job's first `resumed` or `progress` event).
  - **Hardware**: GPU type × count, region, image and environment hash, a link to the provider console.
  - **Per-GPU charts**: utilisation, memory, power and temperature per GPU. These are exact, because the
    job owns its GPUs, unlike the GPU-wide local charts.
  - **Files**: the persist dir listing, with the `pasar pull` command to copy.
  - Logs, events, metrics, progress, attempts and lost time as for local jobs.
- The mascot gets no new states. Cloud jobs reuse `start`, `done`, `failed`, `preempted`.

## Configuration

```toml
# Top level: where finished cloud jobs' results go, and how long a provider keeps them.
# pull_dir = "/big/disk/pasar-pulls"   # absolute; default <data_dir>/pulls, one directory per job
pull_min_free = "20GiB"      # an automatic pull that would leave less free than this pulls nothing
pull_max = 0                 # largest automatic pull; 0 (the default) means no limit
cloud_retention_days = 3     # then whatever a finished job left at the provider is deleted there

[clouds.modal]
provider = "modal"
# profile = "your-profile"   # a profile in ~/.modal.toml; unset, the SDK's own credentials
budget = { daily = 50.0, monthly = 300.0 }   # USD; budget.daily or budget.monthly is required
max_job_cost = 10.0          # the most one job may spend over every attempt it ever gets
approval_ttl = "24h"
max_running = 4
timeout_factor = 1.5
max_runtime = "24h"          # Modal's own ceiling; can't be raised
env_passthrough = ["WANDB_API_KEY", "HF_TOKEN"]
volumes = { "/data" = "datasets" }
bundle_max = "256MiB"
data_max = "4GiB"
# base_image = "nvidia/cuda:12.8.1-runtime-ubuntu24.04"
# rates = { gpu_hour_cost_h100 = 3.95 }   # pin a price, keyed like `pasar cloud --json`'s rates
# probe_past_budget = false  # true: let one approved job past the budget to ask the provider
```

A cloud target with no `budget.daily` or `budget.monthly` is a config error, and pasard does not
start with it. `profile` names one Modal account per target, so several people's accounts can run
from one pasard, each job on its own target's credit: every call for that target carries that
profile's tokens, and never whichever profile is active. A `profile` that `~/.modal.toml` does not
have is never quietly swapped for another: the target gets no provider (pasard logs why, and
`pasar cloud` shows it as `(no provider)`), so it takes no jobs. Check before deploying that
`~/.modal.toml` has exactly one profile marked `active = true`: the SDK checks the whole file
whenever it builds a client, even one for a named `profile`, and refuses if more than one is
active, or if there are several profiles and none is — which leaves every Modal target with no
provider. A target left without a provider keeps its waiting jobs (paused, awaiting approval, or
queued) where they are until it has one again; only a running job is failed, since nothing can
follow its attempt. A job that finished meanwhile is pulled once the provider is back, however
long that took: the retention sweep never deletes a job no automatic pull has tried.

### Hugging Face Jobs

```toml
[clouds.hf]
provider = "hf"
profile = "your-token"        # a token name from `hf auth list`; unset, the default token
# namespace = "your-org"      # whose Jobs, bucket and credit; unset, the token's own user
budget = { daily = 20.0 }
# starting_credit = 150.0     # prepaid credit you started with; the spend panel shows spent of this
# base_image = "ghcr.io/astral-sh/uv:python3.12-bookworm"   # the default
# volumes = { "/data" = "datasets/org/name" }   # a Hub dataset, model, space or bucket
# storage_limit = "93GiB"     # hold new jobs rather than let the target's bucket pass this
# storage_per_job = "36GiB"   # assumed for a job nothing is known about; required with storage_limit
```

With `storage_limit` set, an approved job launches only if what it is expected to write fits beside
what the bucket already holds. That figure is the submitter's `--storage`; else 1.25 × the most that
finished jobs with the same command (ignoring its arguments) and tags left there, scaled up for a
longer `--time`; else `storage_per_job`. A running job counts in full, since it is still writing, or
at 1.25 × what it has written once it passes the estimate. A finished job counts at its real size
until its results have been pulled and deleted. A job that doesn't fit waits as `blocked: storage`.
pasard reads the bucket at most once a minute, and holds new jobs while it cannot. It does not stop
a running job that writes more than expected, and it does not see storage used outside the target's
bucket. Sizes are binary: Hugging Face's 100 GB of
free private storage is 93 GiB.

Install the SDK with `uv pip install 'pasar[hf]'` and log in with
`hf auth login`. Every other key works as it does for Modal. The provider behaves differently
from Modal in five ways.

- **`--gpu` names a GPU model and count or a flavor.** `--gpu A10G` and `--gpu H200:4` launch the
  cheapest flavor with that GPU and count. `--gpu a10g-large` or `--gpu cpu-basic` asks for a
  flavor by name. `pasar cloud` lists what the Hub sells. `A10` and `A100-80GB` also work, so a
  command written for Modal runs here.
- **Prices are per machine.** A flavor's price includes its CPU and memory. Rates are keyed
  `machine_hour_cost_<gpu>:<count>`, and that is the whole hourly cost.
- **Nothing is built ahead of time.** Every attempt runs `uv sync` against the job's lockfile
  before the job starts, and that time is billed. A `base_image` with the environment already
  installed shortens it. The Hub's own timeout for the job counts that setup too, and pasar sets
  it only `grace` + 60 s past the run time it allows the job. So a job that uses all of its run
  time after a setup longer than that is ended by the Hub with no exit line, and looks reclaimed.
- **The persist dir is a mounted bucket, not a disk.** hf-mount's README says that, by default,
  a file is uploaded when it is closed (a crash before then loses it), an existing file can only
  be overwritten whole, and deleting a file then creating it under the same name fails with
  `EPERM`. It does not say whether `rename` works, so the usual "save to a temporary file, then
  `os.replace` it over `latest.pt`" pattern has not been checked there.
- **Files go through one private bucket per target**, `<namespace>/pasar-<target>`. It holds each
  attempt's bundle (deleted when the attempt ends), the environment, and every job's persist dir
  under `persist/<job>/`.
- **A graceful stop is a file.** The Hub cannot run a command inside a job, so pasar writes
  `attempts/<handle>/stop` to the bucket and the job's entry script sends the wrapper SIGTERM
  within 5 seconds. The Hub reports no exit code either. pasar reads the wrapper's own exit line,
  and falls back to the job's final stage (COMPLETED, ERROR or CANCELED).

`credit` reads a prepaid balance as the account's limit. A postpaid account reports none.
`pasar cloud check` checks Modal targets only.

### Running from several accounts

Several people's Modal accounts — or several workspaces of one person's — can run from one
pasard. Give each account its own `[clouds.*]` target and the same `group`, so `--on <group>`
can pick between them instead of a person or an agent naming an account by hand:

```toml
[clouds.modal-alice]
provider = "modal"        # every member of a group must share one provider, explicit or inherited
group = "modal"
profile = "alice"          # alice's own profile in ~/.modal.toml; never falls back to whichever
                            # profile happens to be active there
owner = "alice"             # whose credit this is, shown on the job and in the approval; defaults
                            # to `profile`, then to the target's own name
budget = { monthly = 30.0 }

[clouds.modal-bob]
provider = "modal"
group = "modal"
profile = "bob"
owner = "bob"
budget = { monthly = 30.0 }
```

`provider` on a grouped target defaults to the group's own name, so a group named after the
provider its members share (as above) can leave `provider =` off every member. If that inherited
name turns out not to be a provider pasar has, each affected target is logged and left with no
provider — not pasard refusing to start — the same as any other misconfigured target (see
above); the fix is to set `provider =` explicitly on every member. A group also can't share its
name with a plain cloud target, and its members can't disagree on `provider`: both are config
errors pasard refuses to start with, because a group's whole point is that its members are
interchangeable.

**For automatic rotation using credits**, set `credits_only = true` on each member of
the group and set each monthly budget to that workspace's credit allowance or less.
Submit with `--on modal --gpu L4` to let Pasar pick the next eligible account. It skips
unavailable providers and balances that are missing, stale or insufficient. Pasar checks
each account at its own rate against the job's `--max-cost` and remaining credit. If an
account refuses a launch before any work runs, Pasar can move the job to another eligible
account. A move requires fresh approval. Each successful
submission advances the rotation. A daemon restart resets the starting position.

Pasar reserves the attempt ceiling for pending approvals, queued jobs and running jobs.
It checks credit again before launch and before extending a job. The provider's usage
figure includes charges from other launchers and can lag their activity. Set a spending
limit at the provider as well. The scheduler's per-account limits do not enforce a shared
project budget across accounts.

**By default, `--on <group>` picks the fullest account that still fits at submit.** Of the group's members that can afford the job's price ceiling this month, pasar
resolves to whichever has the *least* headroom left — the fullest account that still has room,
not the emptiest one. This is packing, not spreading, and deliberately so: each account has its
own image cache and its own Modal volumes, so a job that landed on a fresh account would pay for
a fresh image build out of credit meant for compute, and could never resume a checkpoint left on
another account's volume. Concentrating work on as few accounts as possible keeps both cheap.
Once resolved this way, the job's target is a concrete account like any other — the budget gate,
approval and ledger never know a group was involved. `--on <account>` skips all of this and pins
that account from the start, the same as it always has for a single-target config.

If none of the group's accounts has the monthly headroom for a new job, the submit is refused
(not queued) naming every member, whose credit it is, and what's left of each one's budget, so a
person can see at a glance whose account is short before approving anything else onto it;
an explicit `--on <account>` can queue for a budget reset only when `credits_only` is off.

**A job is pinned to whichever account it lands on, for the rest of its life, once it has run.**
Nothing moves a job that has run (had an attempt its account did not refuse) to a different
account; a job whose every attempt was refused never ran, and is moved (see `account_unusable`).
This is the sharpest edge in the whole design: a paused job's checkpoint lives on that one
account's Modal volume, so it can never resume anywhere else. If that account runs out of
credit mid-life, an attempt the provider ends there fails the job (`out_of_credit`) rather than
pausing it, and a resubmit starts over — a group buys a good first pick, not a safety net after
the first attempt runs. Naming `--on <account>` directly instead of a group makes this pin
explicit from the outset, since there was never another account the job could have gone to.

**Until its first launch, a group job can still move.** Every tick, pasar checks each queued or
awaiting job submitted with `--on <group>` that has never run, and moves it to the account the
group choice would pick now if the one it is on can no longer pay for it: its headroom falls
short of the job's price ceiling, its provider failed to start, its provider says it is out of
credit, or it is refusing every launch (both below). "Can pay" counts the jobs already waiting
on each account, not just what has been spent: several quick submits to a group all land on the
fullest account, and this is what spreads them once it cannot pay for them all. Approved jobs
claim an account's money before unapproved ones, so a job nobody has approved never pushes out
one somebody has. A job that fits nowhere else stays where it is, and the budget gate holds it
there. A moved job's reason is `moved` and its summary names both accounts; the move is also a
`cloud_moved` machine event. An approval it had not used yet is dropped and it goes back to
**awaiting**, since that approval was for the first account's credit, not the new one's. For the
same reason the web UI's approve dialog sends the account it showed: if the job moved between
showing and clicking, the approval is refused (`moved to <account> since this was shown; look
again`) rather than spent on somebody else's credit.

**The group choice also reads the provider's own books.** pasar's ledger only knows what pasar
spent and committed; it can't see an image build, a sandbox started outside pasar, or a
collaborator's own work on the same account. For Modal targets, pasard also reads the account's
billing summary for the current cycle (Modal's cycle is the UTC calendar month), off the tick,
every 10 minutes and again at once after a reclaim, and the account's headroom is its monthly budget less the
*larger* of the two figures, since over-counting is the safe direction here. An account Modal
says is past its free allowance has no headroom at all, and a submit refused for want of an
account says so next to it (`out of credit, its provider says`). A billing summary that can't be
read counts as unknown, never as zero, and the ledger alone decides. This feeds the group choice
(at submit, when a waiting job is moved, and when a refused job is re-resolved) and the
`out_of_credit` decision above. The launch-time budget gate still checks pasar's own ledger only.

**An account that refuses every launch is taken out of the rotation.** An account can look
completely healthy in its budget and still refuse to launch anything, e.g. a Modal workspace
spending limit set to zero or credentials Modal no longer accepts — a failure only a real launch
attempt reveals. Once one refusal does, the account has no headroom for the group choice and is
never chosen, by a submit or by a move, until a launch on it succeeds again or an hour has passed.
A group job refused this way that has never run is re-resolved to a sibling account instead of
failing (see `account_unusable` above), since nothing was spent and no checkpoint exists yet. It
waits for a person to approve it again there, because the approval it had was for the refusing
account's owner's credit; the move is written to the machine events as `cloud_moved`, naming both
accounts and their owners, and the job's summary names the new account and its owner. A job pinned to the account (named to it with `--on
<account>`, or one that has run there) still launches there, and fails `account_unusable` if it
is refused.

Every account's tokens stay in `~/.modal.toml`; nothing in `config.toml` or committed to a repo
is ever a credential, only a `profile` name that points at one. Because spending somebody else's
credit is easy to do by accident when several accounts are one `--on` away, whose account a job
landed on is always visible: on the job itself (its `target`), and in `pasar cloud` and the
approval, which show each target's `owner` — by design, not as an afterthought.

`rates` pins prices over the provider's live list, keyed the way the provider reports them
(`pasar cloud --json` shows the keys): `gpu_hour_cost_<gpu>` in $/GPU-hour, and the sandbox's
`cpu_hour_cost_sandbox` and `mem_gib_hour_cost_sandbox`, which every estimate adds to the GPU's.
A GPU's pinned rate is used under every name it goes by, so `gpu_hour_cost_a100_80gb` also prices
`--gpu A100-80GB`, and Modal's `gpu_hour_cost_a10g` prices `--gpu A10`. A key the provider does
not use is never read. For a provider that reports no rates at all, pin the sandbox's two as well
as each GPU's: a job that cannot be fully priced is never approved.

`probe_past_budget` (default `false`) decides what happens when pasar's own budget arithmetic says
the next approved job does not fit `budget.daily` or `budget.monthly`. Off, the job waits in the
queue, blocked on `budget`. On, and only while nothing else runs on the target, that one job
launches anyway and the provider's answer decides: an account with credit left runs it, one
without refuses the launch in seconds, having spent nothing. pasar's arithmetic is over estimates
and can disagree with the provider both ways. Turn it on only for a target whose account has a
spending limit of its own at the provider; without one, the budget is the only thing between a
job and a bill.

`max_job_cost` (default $10) caps what one job spends over its whole life — every attempt,
re-approval and extension — and is raised here, by whoever owns this file, not per job. A job that
reaches it pauses (`job_cap`) and waits for the cap to be raised and the job approved again, but
only for `approval_ttl`, like any job awaiting approval: its summary names the time it is
cancelled. Submitting it again is no way round the cap: a new job starts over, since persist dirs
are per job and nothing carries a checkpoint from one job to another; the old job's checkpoint is
pulled home once it has ended.

`pull_dir` is where automatic pulls land, and where a manual `pasar pull` without `--to` does.
A pull that fails after downloading leaves its `.pasar-pull-<id>-*` staging directory next to its
destination (in `pull_dir`, or beside a `--to`): that is your data, possibly the only copy once the
sweep has run, and pasar never cleans it up. Delete it yourself once the job has been pulled.

The Modal SDK is an optional extra (`pasar[modal]`), imported only when a target uses it, so a
local-only install stays as it is.

A cloud submit shells out to uv to check the job's lockfile, and looks for it beyond PATH (uv's
usual install locations, then beside the running Python) since a systemd user service's PATH
commonly excludes `~/.local/bin`. If pasard still can't find it, set `PASAR_UV` to uv's full path,
or add it to pasard's PATH with a systemd drop-in (`Environment=PATH=...`).

## Testing

- **A fake provider** (in-process, running the wrapper as a subprocess) exercises all the shared
  machinery: bundle, image cache, output pump and control lines, graceful stop, phase timings, budget
  gate, hard timeout, provider preemption, reconcile and stray termination. The daemon and lane tests
  use it the way the local scheduler uses the fake executor.
- **Provider contract tests** — proposed, not written yet, since there is no second provider to
  run them against: one parametrised suite every provider must pass, run against the fake in CI
  and against a real provider only when opted in (`PASAR_TEST_MODAL=1`), with a tiny CPU-only job
  so it costs cents.
- The wrapper and bundle builder are unit tested on their own (control-line escaping, the polled
  `$PASAR_EVENTS` file, `.gitignore` handling, size limit, lockfile platform check).

## Implementation order

The original plan, kept for the record; see [Status](#cloud-jobs) at the top for what has
actually shipped — in short: all of 1, 2 and 3 (`ModalProvider` included); the `--max-cost` half
of 5, with no billing reconciliation; none of 4, the UI.

1. Provider-neutral pieces with the fake provider: `JobSpec.target`, executor per target, the cloud
   lane and budget, the bundle builder, the wrapper and output pump.
2. `ModalProvider`, guardrails, and the docs (README, guide, and the cloud checkpointing guidance in
   jobs.md).
3. CLI (`--on`, `--gpu`, `pull`, `cloud`) and API fields.
4. UI: the cloud timeline, tiles, and the cloud job detail view.
5. Billing reconciliation and `--max-cost`.

## Open questions

- Per-submitter budgets?
- Notify on new approvals (phone push, email) so burst jobs don't sit waiting for someone to open
  the dashboard? This ties in with the planned Alertmanager notifications.
- Could approval get a real barrier (for example, the UI session holds a secret the CLI and
  agents never see)? It would only help if agents can't read the secret's file, which is hard when
  they run as the same user. The provider spending limit is the actual boundary.
- Is keeping VMs warm across jobs (for VM clouds) worth the complexity? Deferred until such a
  provider exists.
