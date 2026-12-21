# Local CPU queue

`pasar cpu` coordinates foreground commands that share a queue directory on the same macOS or
Linux machine. It does not need `pasard`, systemd, an NVIDIA GPU, or cloud credentials. The default
queue directory is `$XDG_STATE_HOME/pasar/cpu`, or `~/.local/state/pasar/cpu` when `XDG_STATE_HOME`
is unset. Use `--directory` on each subcommand to select a different pool. Independent directories
have independent limits, so use the same directory for commands that share a CPU budget.

```sh
pasar cpu setup
pasar cpu run --name build --mem 2G -- python build.py --verbose
pasar cpu status --json
```

## Web dashboard

The main Pasar dashboard shows the CPU queue next to the GPU jobs: the configured job and thread
limits, running jobs and their slots, waiting jobs in admission order, and jobs that ended in the
last 24 hours. `pasard` samples the default queue directory every two seconds. It gives each job an
integer ID, measures the CPU time of the lease's process and its descendants (100% is one core),
and keeps its record in `cpu-jobs.json` in the Pasar state directory, next to the queue directory.
When several leases share one process, their CPU use is not shown. After `pasard` restarts, running
and waiting jobs keep their IDs and start times, and jobs that ended while it was stopped are shown
as ended at the restart. Jobs continue independently when you close the page or restart `pasard`.

Select a bar on the schedule or a row in Jobs to see the job's timing, CPU slot, thread count
and requested RAM. Expand the finished CPU list for earlier jobs. Pasar shows the last 64 KiB
of output for jobs launched with `pasar submit --cpu`. Foreground `pasar cpu run` commands
send their output to the caller. A released slot tells Pasar when a job ended, but gives no exit
status.

### Saved project metrics and logs

A launcher can supply saved output for CPU and external Modal jobs. Set `PASAR_PROJECTS_FILE`
on the daemon to a trusted TOML registry. Every dashboard viewer can read the selected jobs'
metrics and logs, so register only projects whose output you can share with those viewers.

```toml
[projects.example]
path = "/absolute/path/to/example"
```

Label the queue entry with the matching project name and run ID. For `R-123`, Pasar reads
`runs/R-123/` under the registered directory. For `P-123`, it reads `pilots/out/P-123/`.
Pasar reads the last 32 KiB each of `stdout.log` and `stderr.log` and up to the last 4 MiB
of `metrics.jsonl`. Each metric line uses the form `{"name":"loss","step":42,"value":0.8}`.
Search by name to find a metric. Each curve shows up to 500 points. If a Modal job has a `modal.json`
receipt, its `remote_started_at` and `remote_ended_at` values give the execution interval in
Unix seconds.

### Runtime estimates

Pass `--time` to `pasar cpu run` to show an estimated runtime on the dashboard, in the same format
as `pasar submit`, for example `--time 2h30m`. The estimate is informational and does not stop the
command.

For a standalone viewer on macOS or Linux, build the web assets before installing from source.
From the repository root, run:

```sh
(cd web && npm ci && npm run build)
uv tool install --force --reinstall .
pasard --cpu-only
```

Open <http://127.0.0.1:8750/>. To keep the viewer running on macOS, use the absolute path
from `command -v pasard` with the argument `--cpu-only` in a per-user launchd agent with
`RunAtLoad` and `KeepAlive` enabled. Use the same user and state directory as the CPU jobs.

For CPU and cloud submission on the same machine, install the Modal extra and
[configure the targets](../README.md#cloud-jobs). Use `--cpu-and-cloud` in place of
`--cpu-only` in the launch agent. Set `PASAR_UV` to the absolute path of `uv` if launchd
cannot find it. The daemon keeps the same CPU queue and does not start a local GPU executor.

## Pool capacity

`pasar cpu setup` detects the CPUs available to the process, including CPU affinity and cgroup
CPU quotas on Linux. It uses physical memory and any lower Linux cgroup memory limit. The
recommendation reserves at least one CPU and a quarter of the detected CPUs, and at least 2 GiB and
a quarter of memory. It budgets 8 GiB per job, uses one or two threads per job, and recommends at
least one job so small machines can use the queue. If the CPU count or memory cannot be detected, it
recommends one job with one thread.

Setup prints its recommendation and writes a private `capacity.json` atomically. It preserves an
existing file on subsequent runs unless you pass `--update`. You can override either suggestion at
setup, or edit `capacity.json` directly. For an active pool, write edits to a temporary file in the
same directory and rename it into place so concurrent readers see a complete file.

```sh
pasar cpu setup --directory ./cpu-queue --update --limit 2 --threads 2
```

The settings file for that example has this shape.

```json
{"max_jobs": 2, "threads_per_job": 2}
```

Both values accept integers from 1 to 64. With a configured pool, `pasar cpu run` uses these limits
by default and accepts lower per-command values through `--limit` and `--threads`. With no settings
file, both CLI defaults are one. Invalid settings stop admission. Changes apply to future leases
and leave existing commands running.

The launcher passes the thread cap to OpenMP, MKL, OpenBLAS, BLIS, Apple Accelerate and NumExpr
through their environment variables, preserving smaller positive integer settings.

## Reserving RAM

Set a pool budget with `pasar cpu setup --update --limit 8 --threads 1 --memory 18G`.
Choose a budget that leaves enough RAM for the system and other applications.
This example allows eight concurrent jobs when their combined requests fit in 18 GiB.

With a budget, every new job must estimate peak RAM for the command and its children.
Use `--mem 2G` or `--mem 512M` with either `pasar cpu run` or `pasar submit --cpu`.
The queue rejects missing, nonpositive and over-budget requests. A smaller job can
start while an earlier job waits for RAM. Releasing a slot releases its reservation.

Pasar saves the budget and existing ticket tokens in `memory.json` beside `capacity.json`.
Existing tickets can still run without estimates. While any such job runs, Pasar
counts the full budget as reserved. Upgrade all launchers before enabling the budget
because an older launcher can ignore reservations. Pools without a budget still
accept jobs without estimates.

## Sharing a Mac's GPU

Pasar has no GPU pool on macOS, so a PyTorch MPS or MLX job runs in a CPU slot. Add `--mps` to
`pasar cpu run` or `pasar submit --cpu` and Pasar runs those jobs one at a time:

```sh
pasar submit --cpu --mps --mem 2G --time 3h --note "train the U-Net" -- python train.py
```

A waiting `--mps` job shows "Mac GPU in use" on the dashboard. Jobs without `--mps` can pass it
and start. From another machine, name the Mac with `--on`; `--on any` is refused. Pasar does not
detect GPU use, so a GPU job started without `--mps` is not counted.

## What is enforced

- The number of leases is enforced by `flock` on the slot files. A command started through the
  queue does not run until it holds a lease. A command started without the queue is not counted.
- The thread cap is advisory. The launcher sets `OMP_NUM_THREADS`, `OMP_THREAD_LIMIT`,
  `MKL_NUM_THREADS`, `OPENBLAS_NUM_THREADS`, `BLIS_NUM_THREADS`, `VECLIB_MAXIMUM_THREADS`,
  `NUMEXPR_NUM_THREADS` and `NUMEXPR_MAX_THREADS`, which those libraries honour by convention. A
  command can start more threads or processes.
- Pasar checks RAM estimates at admission. It does not enforce actual memory usage,
  set CPU affinity or create a cgroup. Underestimates can cause memory pressure.

## Admission and inspection

Commands start in descending bid order, breaking ties by ticket order. When the number of held
slots reaches a waiter's limit, a later waiter with a higher limit can start if space allows. The pool's
`max_jobs` always caps occupancy when configured. `pasar cpu status` shows active leases and waiting
tickets with their labels. Active tickets renew while waiting. Process exit releases their locks and
later admissions remove unlocked ticket files.

Clients sharing a pool can set `max_project_local_parallel` to a positive integer on a JSON
ticket and put the same nonempty `root` string on each ticket and lease for that project.
Pasar skips a ticket while that many live leases have its exact root. Other projects can still
start, and the ticket keeps its bid and place in line. Released slots do not count, even if
their labels remain on disk. The dashboard shows the project count and cap when they block a job.

Pass the executable and its arguments after `--`. Pasar replaces the launcher with the admitted
command so it keeps the foreground terminal, output streams, and exit behavior. Keep the workload
in the foreground. A process can release its slot early by closing inherited file descriptors, or
keep it longer if a descendant inherits the descriptor. Pasar does not archive output. Lock files can contain the last recorded label even after the lease ends, so use labels
intended for queue inspection and keep the directory accessible only to trusted users.

## Python API

`pasar.cpu.try_acquire(directory, limit, label, *, waiter_path, first_eligible=None, renew=None,
on_acquired=None)` checks occupied CPU slots and the caller's ticket under an allocation lock. The
default selection follows the same rules as `pasar cpu run`. A custom queue can override selection
with a `first_eligible(held)` callback and provide `renew` and `on_acquired` callbacks to update
and remove its tickets. The allocator applies any configured pool ceiling and returns a
`Slot` or `None`. Pass `Slot.fd` to a worker with `subprocess.Popen(pass_fds=(slot.fd,))` and call
`Slot.release()` to close the parent's reference. The lease lasts until every inherited reference
closes. Call `pasar.cpu.read_capacity` and `pasar.cpu.thread_environment` when constructing a
custom worker's environment.

`pasar.admission.admit(directory, *, waiter_path, first_eligible, claim, renew=None,
on_acquired=None)` coordinates ticket order for another local queue with a custom resource lease.
While holding its allocation lock, it renews the caller's ticket, checks `first_eligible()`, then
invokes `claim()` for the eligible caller. A successful claim invokes `on_acquired()` if supplied.
If that callback raises, the allocator calls the lease's `release()` method. Use a separate pool
directory for each distinct set of resources.
