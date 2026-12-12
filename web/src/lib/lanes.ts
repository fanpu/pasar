// The lanes under the schedule chart, on its own time axis: one per cloud account with an attempt
// in view, and one for the CPU pool with a row per slot. Neither holds GPU memory, so they stay
// off the memory chart (see Timeline.svelte) and are drawn here instead.
import { jobKey, modalTargets, targetKey } from "./cluster";
import { JOB_COLORS } from "./colors";
import type { EndKind, JobView, ModalQueueSnapshot, ModalQueueJob } from "./types";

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
  /** Its row within the lane: an account may run several attempts at once. */
  row: number;
  /** How the attempt ended (`spans[i][2]`); `null` while it runs. */
  endKind: EndKind | null;
  /** Only for a slot holder without a corresponding live Pasar attempt. */
  modal?: ModalQueueJob;
}

export interface Lane {
  kind: "cloud" | "cpu" | "modal";
  target: string;
  /** Modal lanes only: the account's colour (as on the Modal tile) and its queue in words. */
  color?: string;
  summary?: string;
  rows: number;
  bars: LaneBar[];
}

/** A Modal slot may also appear in Pasar's job history. Group both feeds before assigning
 * rows so overlapping attempts share a single account lane. Keep unmapped targets visible
 * when the queue is unavailable or a target is no longer configured. */
export function cloudLanes(jobs: JobView[], now: number, t0: number, t1: number, snap?: ModalQueueSnapshot | null): Lane[] {
  const accounts = snap?.accounts ?? [];
  const byTarget = new Map<string, LaneBar[]>();
  const byJob = new Map<string, LaneBar[]>();
  const byAccount: LaneBar[][] = accounts.map(() => []);
  const fallback = new Map<string, LaneBar[]>();
  accounts.forEach((account, i) => {
    for (const target of modalTargets(account)) byTarget.set(target, byAccount[i]);
    // A live lease still identifies the account if a target was renamed or removed.
    for (const h of account.holders) {
      if (h.pasar_job_id !== undefined) byJob.set(jobKey({ id: h.pasar_job_id, machine: h.machine }), byAccount[i]);
    }
  });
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
      let bars = account ?? fallback.get(c.target);
      if (!bars) {
        bars = [];
        fallback.set(c.target, bars);
      }
      bars.push({ id: job.id, ...keyOf(job), attempt: i + 1, kind: live ? "run" : "past", start, end: stop,
                       until, row: 0, endKind: endKind ?? null });
    });
  }
  const lanes: Lane[] = [...fallback.entries()]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([target, bars]) => {
      const { placed, rows } = pack(bars);
      return { kind: "cloud" as const, target, rows, bars: placed };
    });
  accounts.forEach((a, i) => {
    const bars = byAccount[i];
    // Snapshots can arrive in either order. Until a live attempt appears, keep its lease.
    const live = new Set(bars.filter((b) => b.kind === "run").map((b) => b.key ?? String(b.id)));
    a.holders.forEach((h, j) => {
      if (h.pasar_job_id !== undefined && live.has(jobKey({ id: h.pasar_job_id, machine: h.machine }))) return;
      const start = h.since ?? now;
      if (now <= t0 || start >= t1) return;
      bars.push({ id: j, key: `modal:${a.name}:${h.machine ?? ""}:${j}`, attempt: 1, kind: "run", start, end: Math.max(start, now),
                  until: null, row: 0, endKind: null, modal: h });
    });
    if (!bars.length) return;
    const { placed, rows } = pack(bars);
    lanes.push({ kind: "modal", target: `Modal · ${a.name}`, rows, bars: placed, color: JOB_COLORS[i % JOB_COLORS.length],
                 summary: `${a.holders.length}/${a.limit} running${a.waiters.length ? ` · ${a.waiters.length} queued` : ""}` });
  });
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

/** Puts each bar on the lowest row where it overlaps nothing already there (a running attempt
 * reaches to the end of its dashed window), earliest start first, so the layout does not depend
 * on the order jobs arrive in. A job's later attempt keeps its earlier one's row when that is
 * free, so a pause reads as a gap in one line. */
function pack(bars: LaneBar[]): { placed: LaneBar[]; rows: number } {
  const ordered = [...bars].sort((a, b) => a.start - b.start || a.id - b.id || a.attempt - b.attempt);
  const rowEnds: number[] = [];
  const lastRow = new Map<number | string, number>();
  const placed = ordered.map((b) => {
    const prev = lastRow.get(b.key ?? b.id);
    let row = prev !== undefined && rowEnds[prev] <= b.start
      ? prev
      : rowEnds.findIndex((e) => e <= b.start);
    if (row === -1) row = rowEnds.push(0) - 1;
    lastRow.set(b.key ?? b.id, row);
    // Live attempts overlap even when a lease has no start time and draws as a tick at now.
    rowEnds[row] = b.kind === "run" ? Infinity : b.end;
    return { ...b, row };
  });
  return { placed, rows: rowEnds.length };
}
