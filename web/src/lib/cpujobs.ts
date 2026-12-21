// The dashboard builds CPU jobs from the pool's leases and tickets (`/api/cpu`).
// Output, when retained, is fetched separately when a job opens.
import { fmtGib } from "./format";
import type { CpuJobRow, CpuSnapshot, JobView } from "./types";

/** CPU job ids live in their own sequence; they're negated so they never collide with a GPU
 * job's id. `jobLabel` shows them as "c<n>". */
export function cpuJobId(row: CpuJobRow): number {
  return -row.id;
}

/** In a cluster the label names the machine too: "spark·12", "mini·c3". */
export function jobLabel(id: number, machine?: string): string {
  const label = id < 0 ? `c${-id}` : String(id);
  return machine ? `${machine}·${label}` : label;
}

export function isCpuJob(job: Pick<JobView, "id">): boolean {
  return job.id < 0;
}

export function cpuRamRequest(job: JobView): string {
  if (!job.cpu?.memory_budgeted) return "";
  return job.mem_request === null ? "no RAM request" : `${fmtGib(job.mem_request)} requested`;
}

/** Projected starts for queued jobs, first in first out: each takes the slot that frees up
 * first. A running or queued job with no estimate holds its slot for an unknown time, so once
 * every slot is in that state, later jobs get no projection. A ticket whose own limit is at or
 * below the running count now is skipped; limits are not rechecked as later slots free up. */
function project(snap: CpuSnapshot, now: number): Map<number, { slot: number; start: number; end: number | null }> {
  const slots = snap.capacity?.max_jobs ?? 0;
  const free = Array.from({ length: slots }, () => now);
  for (const r of snap.jobs) {
    if (r.state !== "running" || r.slot === null || r.slot >= slots) continue;
    free[r.slot] = r.est_runtime === null ? Infinity : Math.max(now, (r.started_at ?? now) + r.est_runtime);
  }
  const held = snap.jobs.filter((r) => r.state === "running").length;
  const availableRam = snap.memory_bytes != null && snap.memory_reserved != null
    ? snap.memory_bytes - snap.memory_reserved : null;
  const out = new Map<number, { slot: number; start: number; end: number | null }>();
  const queued = snap.jobs.filter((r) => r.state === "queued").sort((a, b) => (a.position ?? 0) - (b.position ?? 0));
  for (const r of queued) {
    // The server may report a project cap first. A free slot alone cannot predict
    // when enough RAM will be released, even if the job has another blocker.
    if (snap.maintenance != null) continue; // nothing starts, so there is no time to project
    if (snap.memory_bytes != null && r.blocked?.startsWith("RAM")) continue;
    if (r.blocked === "Mac GPU in use") continue;
    const request = r.mem_request ?? snap.memory_bytes;
    if (availableRam != null && request != null && request > availableRam) continue;
    if (r.limit !== null && r.limit <= held) continue;
    let slot = 0;
    for (let i = 1; i < free.length; i++) if (free[i] < free[slot]) slot = i;
    if (free.length === 0 || free[slot] === Infinity) break;
    const start = free[slot];
    const end = r.est_runtime === null ? null : start + r.est_runtime;
    out.set(r.id, { slot, start, end });
    free[slot] = end ?? Infinity;
  }
  return out;
}

export function cpuJobs(snap: CpuSnapshot | null, now: number): JobView[] {
  if (!snap) return [];
  const plan = project(snap, now);
  return snap.jobs.map((r): JobView => {
    const p = plan.get(r.id);
    const est = r.est_runtime ?? 0;
    const start = r.started_at;
    const end = r.state === "ended" ? (r.ended_at ?? now) : null;
    const runTime = start === null ? 0 : (end ?? now) - start;
    const queuedAt = r.queued_at ?? start ?? now;
    return {
      id: cpuJobId(r), name: r.name || r.run || "unlabelled job",
      // Only the lease's release is seen, not how the command exited.
      state: r.state === "ended" ? "completed" : r.state,
      reason: null, summary: "", stop_requested: null, bid: r.bid ?? 1000, command: "", cwd: "",
      note: [r.name && r.run !== r.name ? r.run : null, r.question].filter(Boolean).join(" · "), tags: [], submitter: r.project ?? "",
      git_commit: null, mode: "shared", mem_request: r.mem_request ?? null, limit: 0, usage: null, over_limit: false,
      peak: 0, est_runtime: est, run_time: runTime, remaining: Math.max(0, est - runTime),
      expected_runtime: est, eta_source: "estimate", preemptible: false, preempt: false, grace: 0,
      retries: 0, retries_used: 0, submit_time: queuedAt, queue_time: queuedAt, start_time: start,
      end_time: end, attempts: start === null ? 0 : 1, preemptions: 0,
      lost: { preemption: 0, failure: 0, known: true }, progress: null, last_checkpoint: null,
      projected: p && p.end !== null ? [[p.start, p.end]] : [],
      spans: start === null ? [] : [[start, end, null]],
      cloud: null,
      cpu: {
        slot: r.slot ?? p?.slot ?? null, position: r.position, threads: r.threads, cpu_pct: r.cpu_pct,
        memory_budgeted: snap.memory_bytes != null,
        est_kind: r.est_runtime === null ? null : r.est_kind, starts: p?.start ?? null,
        blocked: r.blocked ?? null,
      },
    };
  });
}
