# Several machines

Pasar can join a few machines on one private network into a cluster. Any machine's dashboard
then shows every machine's GPUs, CPU slots, schedule and jobs, and `pasar submit` on any machine
can place a job on any other. Each machine keeps running its own queue exactly as it does alone,
so a cluster of one is today's Pasar and losing a peer never stops local work.

This page is the design. The sections marked *planned* are not built yet.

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

## Placing jobs on another machine *(planned)*

`pasar submit --on spark` runs the job on the `spark` machine. Its code travels the way a cloud
job's does. Pasar bundles the git-tracked files of the working directory, as it does for
`--on <cloud target>`, and uploads the bundle with the request. The target
unpacks it into its own work directory and queues the job there like any local job. Results stay
on that machine until `pasar pull spark·12` copies the job's output directory back.

`--on` already names cloud targets and groups. Machine names share that namespace, and the config
rejects a clash. The bundle has the same size limit as a cloud bundle (256 MiB by default).

`pasar submit --on any` lets Pasar choose. It asks every reachable machine when the job would start
there. That is the start time the machine's dashboard already projects for queued jobs, from
their time estimates and the free memory or CPU slots. Pasar submits to the earliest, and on a
tie to the machine it is running on. A job that needs a GPU only considers machines with one.

## CPU jobs in the cluster *(planned)*

`pasar cpu run` stays a foreground command on the machine where it is typed. To queue CPU work on
another machine, `pasar submit --cpu --on <machine>` queues a background job that pasard runs
through that machine's CPU slots, so it shares one first-in, first-out queue with that
machine's `pasar cpu run` jobs and any other program that takes CPU slots through Pasar.

## Modal accounts

The ten-job cap per Modal account is enforced with lock files on one machine. Two machines
launching on the same account would each count only their own jobs. So each cloud target is
configured on one machine, and `--on <target>` on another machine looks the target up in
`/api/cluster` and sends the submission to the machine that has it. Pasar cannot see another
machine's config, so it cannot detect the same account configured twice. Configure it once.

## What is not attempted

- Moving a running job between machines. To move one, cancel it and submit it again with
  `--on`. It resumes only if the job saves and loads its own checkpoints.
- Splitting one job across machines.
- Shared storage. Code moves as a bundle and results come back with `pasar pull`.
