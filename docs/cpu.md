# Local CPU queue

`pasar cpu` coordinates foreground commands that share a queue directory on the same macOS or
Linux machine. It does not need `pasard`, systemd, an NVIDIA GPU, or cloud credentials. The default
queue directory is `$XDG_STATE_HOME/pasar/cpu`, or `~/.local/state/pasar/cpu` when `XDG_STATE_HOME`
is unset. Use `--directory` on each subcommand to select a different pool. Independent directories
have independent limits, so use the same directory for commands that share a CPU budget.

```sh
pasar cpu setup
pasar cpu run --name build -- python build.py --verbose
pasar cpu status --json
```

## Web dashboard

Open `/cpu` on the Pasar dashboard to see the configured job and thread limits, occupied slots,
and the order of waiting jobs. The page observes the local queue used by `pasar cpu status`.
Jobs continue independently when you close the page or restart the web service.

For a standalone viewer on macOS or Linux, build the web assets before installing from source.
From the repository root, run:

```sh
(cd web && npm ci && npm run build)
uv tool install --force --reinstall .
pasard --cpu-only
```

Open <http://127.0.0.1:8750/cpu>. To keep the viewer running on macOS, use the absolute path
from `command -v pasard` with the argument `--cpu-only` in a per-user launchd agent with
`RunAtLoad` and `KeepAlive` enabled. Use the same user and state directory as the CPU jobs.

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
through their environment variables, preserving smaller positive integer settings. This is advisory.
A command or library can choose its own thread counts. The lease covers a command rather than
individual CPU cores, and the queue does not set CPU affinity, reserve memory, or manage processes
that were started outside the queue.

## Admission and inspection

Commands start in ticket order among eligible waiters. When the number of held slots reaches a
waiter's limit, a later waiter with a higher limit can start while capacity permits it. The pool's
`max_jobs` always caps occupancy when configured. `pasar cpu status` shows active leases and waiting
tickets with their labels. Active tickets renew while waiting. Process exit releases their locks and
later admissions remove unlocked ticket files.

Pass the executable and its arguments after `--`. Pasar replaces the launcher with the admitted
command so it keeps the foreground terminal, output streams, and exit behavior. Keep the workload
in the foreground. A process can release its slot early by closing inherited file descriptors, or
keep it longer if a descendant inherits the descriptor. Pasar does not archive output or retain job
history. Lock files can contain the last recorded label even after the lease ends, so use labels
intended for queue inspection and keep the directory accessible only to trusted users.

## Python API

`pasar.cpu.try_acquire(directory, limit, label, *, waiter_path, first_eligible, renew=None,
on_acquired=None)` checks occupied CPU slots and the caller's ticket under an allocation lock. The
queue supplies a `first_eligible(held)` callback and can provide `renew` and `on_acquired` callbacks
to update and remove its tickets. The allocator applies any configured pool ceiling and returns a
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
