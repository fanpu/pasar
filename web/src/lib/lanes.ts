// CPU and cloud jobs hold no local GPU memory. They share the schedule's time axis in
// separate lanes under the memory chart (see Timeline.svelte).
import { jobKey, modalTargets, targetKey } from "./cluster";
import type { EndKind, JobView, ModalHistoryJob, ModalQueueSnapshot, ModalQueueJob } from "./types";

function keyOf(job: JobView): { key?: string } {
  return job.machine ? { key: jobKey(job) } : {};
}

/** `run`: an attempt still going, drawn solid up to now; `past`: one that has ended; `plan`: a
 * queued job's projected run, drawn dashed. */
export type LaneBarKind = "run" | "past" | "plan";

export interface LaneBar {
  id: number;
  /** `jobKey` of a job in a cluster, where ids repeat across machines; absent otherwise. */
  key?: string;
  /** 1-based attempt number within the job, as the job panel counts them. */
  attempt: number;
  kind: LaneBarKind;
  start: number;
  /** When it ended, or `now` for a running attempt. */
  end: number;
  /** For a running attempt: where its approved window runs out (`cloud.approved_seconds` from
   * its start), drawn dashed past `now`; `null` once that is behind it, or when the window is
   * not known. Always `null` for a finished attempt. */
  until: number | null;
  /** Its row within the lane. Concurrent attempts occupy separate rows. */
  row: number;
  /** How the attempt ended (`spans[i][2]`); `null` while it runs. */
  endKind: EndKind | null;
  /** The Modal account, including for native Pasar attempts in the shared lane. */
  account?: string;
  /** Only for a lease without a corresponding Pasar attempt. */
  modal?: ModalQueueJob | ModalHistoryJob;
}

export interface Lane {
  kind: "cloud" | "cpu" | "modal";
  target: string;
  summary?: string;
  rows: number;
  bars: LaneBar[];
}

/** Pack all Modal accounts together so a row can be reused as soon as a job ends.
 * Keep unmapped targets visible when the queue is unavailable or a target is no
 * longer configured. */
export function cloudLanes(jobs: JobView[], now: number, t0: number, t1: number, snap?: ModalQueueSnapshot | null): Lane[] {
  const accounts = snap?.accounts ?? [];
  const byTarget = new Map<string, string>();
  const byJob = new Map<string, string>();
  const modal: LaneBar[] = [];
  const fallback = new Map<string, LaneBar[]>();
  for (const account of accounts) {
    for (const target of modalTargets(account)) byTarget.set(target, account.name);
    // A live lease still identifies the account if a target was renamed or removed.
    for (const h of account.holders) {
      if (h.pasar_job_id !== undefined) byJob.set(jobKey({ id: h.pasar_job_id, machine: h.machine }), account.name);
    }
  }
  for (const job of jobs) {
    const c = job.cloud;
    if (!c) continue;
    const account = byJob.get(jobKey(job)) ?? byTarget.get(targetKey(c.target, job.machine));
    job.spans.forEach(([start, end, endKind], i) => {
      const live = end === null;
      const stop = live ? Math.max(start, now) : end;
      const windowEnd = live && c.approved_seconds !== null ? start + c.approved_seconds : null;
      const until = windowEnd !== null && windowEnd > stop ? windowEnd : null;
      if (Math.max(stop, until ?? stop) <= t0 || start >= t1) return;
      let bars = account !== undefined ? modal : fallback.get(c.target);
      if (!bars) {
        bars = [];
        fallback.set(c.target, bars);
      }
      bars.push({ id: job.id, ...keyOf(job), account, attempt: i + 1, kind: live ? "run" : "past", start, end: stop,
                  until, row: 0, endKind: endKind ?? null });
    });
  }
  const lanes: Lane[] = [...fallback.entries()]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([target, bars]) => {
      const { placed, rows } = pack(bars);
      return { kind: "cloud" as const, target, rows, bars: placed };
    });
  // Snapshots can arrive in either order. Until a live attempt appears, keep its lease.
  const live = new Set(modal.filter((b) => b.kind === "run").map((b) => b.key ?? String(b.id)));
  let running = 0, queued = 0;
  for (const a of accounts) {
    running += a.holders.length;
    queued += a.waiters.length;
    a.holders.forEach((h, j) => {
      if (h.pasar_job_id !== undefined && live.has(jobKey({ id: h.pasar_job_id, machine: h.machine }))) return;
      const start = h.since ?? now;
      if (now <= t0 || start >= t1) return;
      modal.push({ id: j, key: `modal:run:${a.name}:${h.machine ?? ""}:${j}`, attempt: 1, kind: "run", start,
                   end: Math.max(start, now), until: null, row: 0, endKind: null, account: a.name, modal: h });
    });
  }
  snap?.history?.forEach((h, i) => {
    if (h.ended_at <= t0 || h.since >= t1) return;
    modal.push({ id: i, key: `modal:past:${i}`, attempt: 1, kind: "past", start: h.since, end: h.ended_at,
                 until: null, row: 0, endKind: null, account: h.account, modal: h });
  });
  if (modal.length) {
    const { placed, rows } = pack(modal);
    lanes.push({ kind: "modal", target: "Modal", rows, bars: placed, summary: `${running} running · ${queued} queued` });
  }
  return lanes;
}

/** The CPU pool's lane: one row per slot, each job on the row of the slot it holds, held or
 * is projected to take. Running jobs reach dashed to their estimated end; queued jobs with a
 * projection draw dashed from start to end. Empty when nothing is in view. */
export function cpuLane(jobs: JobView[], slots: number, now: number, t0: number, t1: number, target: string): Lane | null {
  const bars: LaneBar[] = [];
  let rows = slots;
  for (const job of jobs) {
    const c = job.cpu;
    if (!c || c.slot === null) continue;
    const row = c.slot;
    const base = { id: job.id, ...keyOf(job), attempt: 1, row, endKind: null };
    const span = job.spans[0];
    if (span) {
      const [start, end] = span;
      const stop = end ?? Math.max(start, now);
      const est = end === null && job.est_runtime > 0 ? start + job.est_runtime : null;
      const until = est !== null && est > stop ? est : null;
      if (Math.max(stop, until ?? stop) <= t0 || start >= t1) continue;
      bars.push({ ...base, kind: end === null ? "run" : "past", start, end: stop, until });
    } else if (job.projected.length > 0) {
      const [start, end] = job.projected[0];
      if (end <= t0 || start >= t1) continue;
      bars.push({ ...base, kind: "plan", start, end, until: null });
    } else continue;
    rows = Math.max(rows, row + 1);
  }
  return bars.length ? { kind: "cpu", target, rows, bars } : null;
}

/** Place the freshly built bars in start order, reusing the lowest row available.
 * A resumed Pasar job keeps its earlier row when free, so a pause reads as a gap.
 * External leases are standalone bars and need no row history. */
function pack(bars: LaneBar[]): { placed: LaneBar[]; rows: number } {
  bars.sort((a, b) => a.start - b.start || a.id - b.id || a.attempt - b.attempt);
  const rowEnds: number[] = [];
  const lastRow = new Map<number | string, number>();
  for (const b of bars) {
    const prev = b.modal ? undefined : lastRow.get(b.key ?? b.id);
    let row = prev !== undefined && rowEnds[prev] <= b.start
      ? prev
      : rowEnds.findIndex((e) => e <= b.start);
    if (row === -1) row = rowEnds.push(0) - 1;
    if (!b.modal) lastRow.set(b.key ?? b.id, row);
    // Live attempts overlap even when a lease has no start time and draws as a tick at now.
    rowEnds[row] = b.kind === "run" ? Infinity : b.end;
    b.row = row;
  }
  return { placed: bars, rows: rowEnds.length };
}
