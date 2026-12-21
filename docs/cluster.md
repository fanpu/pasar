# Several machines

Pasar can join a few machines on one private network into a cluster. Any machine's dashboard
then shows every machine's GPUs, CPU slots, schedule and jobs, and `pasar submit` on any machine
can place a job on any other. Each machine keeps running its own queue exactly as it does alone,
so a cluster of one is today's Pasar and losing a peer never stops local work.

This page is the design of what is built.

## The model

```
  laptop / phone browser
          │  https (tailnet)
          ▼
  ┌───────────── mini ─────────────┐        ┌──────────── spark ────────────┐
  │ pasard                         │  GET   │ pasard                        │
  │  owns: CPU slots, Modal cap    │◀──────▶│  owns: GPU pool, CPU slots    │
  │  /api/cluster = self + peers   │ /api/* │  /api/cluster = self + peers  │
  └────────────────────────────────┘        └───────────────────────────────┘
     pasar submit --on spark                          ▲
          └──── POST /api/jobs + code bundle ─────────┘
```

Here `mini` has no GPU and launches the Modal jobs, so it holds each Modal account's ten-job cap.
`spark` has the GPU.

Three rules keep this simple.

1. **A machine owns its hardware.** Only the pasard on a machine starts, stops or reserves
   anything on that machine. Its GPU memory pool, CPU slots and job database stay local. There is
   no cluster database and no leader.
2. **Reads fan out.** `/api/cluster` on any machine returns its own state plus the last state it
   read from each peer. The dashboard reads that one endpoint, so whichever machine you open shows
   the whole cluster.
3. **Writes go to the owner.** Cancelling, restarting or approving a job (approval is the
   owner's OK that cloud jobs need before they spend money) is sent to the machine that owns it.
   While that machine is unreachable these actions fail with an error and nothing is queued. Submitting to another machine sends the job there, and from then on it is that
   machine's job.

## Configuration

Each machine lists its peers in `~/.config/pasar/config.toml`.

```toml
[cluster]
name = "mini"                      # this machine's name in the cluster
peers = { spark = "https://spark.example.ts.net:8451" }
```

`name` defaults to the machine's short hostname, lowercased, and may use lowercase letters, digits
and hyphens. Each peer is an `http://` or `https://` base URL, the address its dashboard is
published at, for example its `tailscale serve` HTTPS port. A machine with no `[cluster]` table is
a cluster of one and behaves exactly as before. Peers are named in both directions, so adding a
third machine means one line in each existing config and a full list in the new one. A machine
missing from one list still runs, but only the dashboards that list it show it.

Pasar does not authenticate peers itself. The boundary is the private network. pasard listens on
loopback and is published with `tailscale serve`, which only accepts devices on the tailnet. Anyone
who can open the dashboard can already cancel and approve jobs, and a peer has the same access.

## The unified view

The dashboard keeps its layout. Each part gains a machine dimension.

| Part | One machine | Cluster |
|---|---|---|
| Header tiles | GPU pool, CPU slots, CPU use | one row per machine, its name at the left, a grey row when unreachable |
| Schedule | GPU chart, CPU lane, cloud lanes | the GPU chart for each GPU machine, then one CPU lane per machine, then cloud lanes |
| Jobs table | all jobs | all jobs, a machine tag on each row, a machine filter beside the tag filter |
| Job ids | `12`, `c3` | `spark·12`, `mini·c3` (the machine prefix shown only in a cluster) |

A peer that does not answer within a second keeps its last state on screen, greyed, with "last
seen 14:02". Its jobs are not shown as failed, because the peer may still be running them.

## Placing jobs on another machine

`pasar submit --on spark` runs the job on the `spark` machine. Its code travels the way a cloud
job's does. Pasar bundles the files of the working directory's git repository (tracked files and
untracked ones that are not ignored), as it does for `--on <cloud target>`, and sends the bundle
with the job through this machine's pasard to `POST /api/remote/jobs` on `spark`. That request
body is one JSON line describing the job, a newline, then the tar.

`spark` unpacks the bundle into `~/.local/state/pasar/remote/<ref>/`, where `<ref>` is a random
id. It refuses absolute names, `..`, links that lead out of that directory, device files, and
more than 256 MiB of file content, the same limit as a cloud bundle. The job then runs from the
same relative directory inside the unpacked copy, queued like any job submitted on `spark`. Its
submitter is recorded as `<user>@<machine it came from>`. The job runs with `spark`'s pasard
environment, not the submitter's, because paths and tools differ between machines.

`pasar submit` prints the job as `spark·12`. A GPU job sent to a machine without a GPU, one whose
pasard serves CPU jobs only, is refused with an error. `--on` naming this machine is an ordinary
local submit. `--on` already names cloud targets and groups. Machine names share that namespace,
and the config rejects a clash.

Results stay on that machine. `pasar pull spark·12` fetches the job's unpacked directory, with
everything the job wrote into it, once the job has finished. It lands in
`./pasar-pulls/spark-12/` or the directory given with `--to`, which must be empty, and is
unpacked with the same checks. Then the copy on `spark` is deleted, as a cloud pull deletes the
remote copy, unless `--keep` is given. A directory nobody pulls stays on `spark` until someone
removes it.

`pasar submit --on any` lets Pasar choose. It reads `/api/cluster` on this machine and considers
every reachable machine with a GPU, or with a CPU queue for `--cpu`. It prefers a machine that
can start the job now: for a GPU job, one with at least the `--mem` request free (the whole
pool when `--mem` is not given) and no local GPU job queued; for a CPU job, one with a free slot
and nobody waiting. Otherwise it takes the machine with the fewest jobs queued. Ties go to this
machine. It prints its choice and the reason in one line, for example
`--on any: spark, where it can start now (40.0 GiB GPU memory free)`. A machine in
[maintenance](jobs.md#shutting-a-machine-down) is chosen only when there is no other.

## CPU jobs in the cluster

`pasar cpu run` stays a foreground command on the machine where it is typed. `pasar submit
--cpu` queues a background job instead: pasard starts `pasar cpu run --name N --time T -- cmd`
in a session of its own, so the job outlives a pasard restart, and it takes that machine's CPU
slots like any other `pasar cpu run`. It shares one first-in, first-out queue with that
machine's `pasar cpu run` jobs and any other program that takes CPU slots through Pasar, and it
shows on the dashboard like them.

    pasar submit --cpu --time 20m --name report --note "weekly report" -- python build_report.py
    pasar submit --cpu --on mini --time 2h --note "param sweep" -- python sweep.py

Without `--on`, the job runs in place in the current directory on this machine. With
`--on <machine>`, its code is bundled and unpacked as for a GPU job, and the job is printed as
`mini·c3`. Its output goes to `pasar-cpu.log` in its directory, so `pasar pull mini·c3` brings
the log back with the files.

| Endpoint | What it does |
|---|---|
| `POST /api/cpu/jobs` | queue a background CPU job here, run in place: `{"argv", "cwd", "time", "name"}` |
| `POST /api/remote/jobs` | a job with its code from another machine, GPU or CPU (`"cpu": true`) |
| `POST /api/cpu/jobs/{id}/cancel` | SIGTERM the process holding a running job's slot or a queued job's place |
| `GET /api/cpu/jobs/{id}/logs?offset=` | `{"text", "offset"}` of a job pasard started; 404 for others |
| `GET /api/jobs/{id}/workdir`, `GET /api/cpu/jobs/{id}/workdir` | a finished remote job's directory, as a tar |
| `DELETE` on the same two paths | delete that directory |

Cancel signals only a process that holds a slot or waits in the queue under that job's name at
that moment, and answers 409 otherwise. For a job pasard started, it signals the job's whole
process group. Each job in `/api/cpu` carries `origin`, the machine it was sent from (null when
it was started here), and `logs`, true when its output can be read. A `pasar cpu run` typed in a
terminal writes to that terminal, so pasard has no log of it.

## Modal accounts

The ten-job cap per Modal account is enforced with lock files on one machine. Two machines
launching on the same account would each count only their own jobs. So each cloud target is
configured on one machine, and `--on <target>` on another machine looks the target up in
`/api/cluster` and sends the submission to the machine that has it. Pasar cannot see another
machine's config, so it cannot detect the same account configured twice. Configure it once.

The schedule combines all mapped Modal accounts in one lane. Hover over a bar for the
account or select it for job details from the machine that ran it. If a spend tracker is
configured, expand the job count in the account's billing row to see active jobs.

The daemon checks external Modal leases every four seconds and keeps the latest 20,000
finished leases for up to 30 days. It records the last time it saw the lease as the end
time. A job that runs entirely between samples can be missed. Pasar's own GPU jobs keep
their original attempt history. See [saved project metrics and logs](cpu.md#saved-project-metrics-and-logs)
to let the dashboard read execution times and output from a launcher.

## What is not attempted

- Moving a running job between machines. To move one, cancel it and submit it again with
  `--on`. It resumes only if the job saves and loads its own checkpoints.
- Splitting one job across machines.
- Shared storage. Code moves as a bundle and results come back with `pasar pull`.
