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
  │  owns: CPU slots, Modal leases │◀──────▶│  owns: GPU pool, CPU slots    │
  │  /api/cluster = self + peers   │ /api/* │  /api/cluster = self + peers  │
  └────────────────────────────────┘        └───────────────────────────────┘
          ▲ POST /api/jobs (bundle)                  ▲
          └──────── pasar submit --on spark ─────────┘
```

Three rules keep this simple.

1. **A machine owns its hardware.** Only the pasard on a machine starts, stops or reserves
   anything on that machine. Its GPU memory pool, CPU slots and job database stay local. There is
   no cluster database and no leader.
2. **Reads fan out.** `/api/cluster` on any machine returns its own state plus the last state it
   read from each peer. The dashboard reads that one endpoint, so whichever machine you open shows
   the whole cluster.
3. **Writes go to the owner.** Cancelling, approving or restarting a job is sent to the machine
   that owns it. Submitting to another machine sends the job there, and from then on it is that
   machine's job.

## Configuration

Each machine lists its peers in `~/.config/pasar/config.toml`.

```toml
[cluster]
name = "mini"                      # this machine's name in the cluster
peers = { spark = "https://spark.example.ts.net:8451" }
```

`name` defaults to the machine's short hostname, lowercased, and each peer is an `http://` or
`https://` base URL. A machine with no `[cluster]` table is a cluster of one and behaves exactly as before. Peers are
named in both directions, so adding a third machine means one line in each existing config and a
full list in the new one.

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
rejects a clash.

`pasar submit --on any` lets Pasar choose. It asks every reachable machine where the job would
start soonest, given its memory request or CPU need and each queue's projection, and submits there.
A job that needs a GPU only considers machines with one.

## CPU jobs in the cluster *(planned)*

`pasar cpu run` stays a foreground command on the machine where it is typed. To queue CPU work on
another machine, `pasar submit --cpu --on <machine>` queues a background job that pasard runs
through that machine's CPU slots, so it shares the FIFO queue with local `pasar cpu run` and
Coresearch runs.

## Modal accounts

The ten-job cap per Modal account is enforced with lock files on one machine. Two machines
launching on the same account would each count only their own jobs. So each cloud target is
configured on one machine, and other machines send cloud submissions to it with `--on <target>`,
which they resolve through the cluster.

## What is not attempted

- Moving a running job between machines. Jobs restart on the new machine from their own
  checkpoints.
- Splitting one job across machines.
- Shared storage. Code moves as a bundle and results come back with `pasar pull`.
