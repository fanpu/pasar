import type { CpuJobRow, ModalAccount, ModalQueueJob, ModalQueueSnapshot } from "./types";

export type ModalRow = ModalQueueJob & { account: string; position?: number; ended_at?: number; state?: string };
export type QueueRow = (CpuJobRow & { machine?: string }) | ModalRow;

// Each machine has its own queue for the account. The merged display keeps those positions.
export function modalRows(account: ModalAccount): ModalRow[] {
  const positions = new Map<string | undefined, number>();
  return [
    ...account.holders.map((job) => ({ ...job, account: account.name })),
    ...account.waiters.map((job) => {
      const position = (positions.get(job.machine) ?? 0) + 1;
      positions.set(job.machine, position);
      return { ...job, account: account.name, position };
    }),
  ];
}

// Follow a ticket into a lease and then the archive while its drawer stays open. A run id
// alone can occur on multiple machines and in many projects. Never switch a past attempt.
export function currentModal(row: ModalRow, queue: ModalQueueSnapshot | null): ModalRow | undefined {
  if (row.ended_at !== undefined) return row;
  const account = queue?.accounts.find((a) => a.name === row.account);
  const matches = (j: ModalRow) =>
    j.account === row.account && j.machine === row.machine && j.source === row.source &&
    j.project === row.project && (row.run ? row.run === j.run : row.name === j.name) &&
    (j.since === row.since || (row.position !== undefined && row.run && row.project &&
      j.since !== null && row.since !== null && j.since >= row.since));
  return (account && modalRows(account).find(matches)) ?? queue?.history?.find(matches);
}

// A launcher may release its queued ticket and use a new id when it takes a CPU slot.
// Only follow a unique project/run match in the same snapshot, never a display name.
export function currentCpu(row: CpuJobRow, jobs: CpuJobRow[]): CpuJobRow | undefined {
  const current = jobs.find((j) => j.id === row.id);
  const queued = row.queued_at, end = current?.ended_at;
  if (row.state !== "queued" || current?.state !== "ended" || current.started_at !== null ||
    !row.run || !row.project || row.project === "Pasar" || queued == null || end == null) return current;
  const candidates = jobs.filter((j) => j.project === row.project && j.run === row.run &&
    j.started_at !== null && j.started_at >= queued && j.started_at <= end);
  return candidates.length === 1 ? { ...candidates[0], queued_at: row.queued_at } : current;
}
