// A cluster of Pasar machines (docs/cluster.md). Job ids are per machine, so in a cluster each
// job carries its machine's name and is keyed by both. With one machine none of this applies and
// jobs keep their bare ids.
import type { JobView, ModalAccount, ModalQueueSnapshot } from "./types";

type Owned = Pick<JobView, "id" | "machine" | "peer">;

/** Unique across the cluster: `spark:12`, or `12` outside a cluster. */
export function jobKey(job: Pick<JobView, "id" | "machine">): string {
  return job.machine ? `${job.machine}:${job.id}` : String(job.id);
}

/** The peer a job's reads and writes go to, or null for this machine's own jobs. */
export function peerOf(job: Owned): string | null {
  return job.peer && job.machine ? job.machine : null;
}

/** Marks `jobs` as `machine`'s. An unreachable peer's jobs keep their last state, marked stale. */
export function onMachine(jobs: JobView[], machine: string, peer: boolean, stale: boolean): JobView[] {
  return jobs.map((j) => ({ ...j, machine, peer, stale }));
}

export function targetKey(target: string, machine?: string): string {
  return machine ? `${machine}:${target}` : target;
}

/** Older servers supplied only profile names and the target in the lease's source. */
export function modalTargets(account: ModalAccount): string[] {
  if (account.targets) return account.targets;
  const targets = [account.name, ...account.aliases];
  for (const h of account.holders) {
    if (h.source?.startsWith("pasar:")) targets.push(h.source.slice(6));
  }
  return targets;
}

/** One Modal accounts list from every machine that reports one. Accounts with the same name share
 * one cap, so their holders and waiters are combined. Keep job ids and targets scoped to the reporting
 * machine even when only one of the machines has a Modal queue. */
export function mergeModal(reports: { machine: string; snapshot: ModalQueueSnapshot | null }[]): ModalQueueSnapshot | null {
  const withAccounts = reports.filter((r) => r.snapshot && r.snapshot.accounts.length > 0);
  if (withAccounts.length === 0) return reports.some((r) => r.snapshot) ? { accounts: [] } : null;
  const byName = new Map<string, ModalAccount>();
  for (const { machine, snapshot } of withAccounts) {
    for (const a of snapshot!.accounts) {
      const tag = <T extends object>(rows: T[]) => rows.map((r) => ({ ...r, machine }));
      const targets = modalTargets(a).map((t) => targetKey(t, machine));
      const seen = byName.get(a.name);
      if (!seen) {
        byName.set(a.name, { ...a, targets, holders: tag(a.holders), waiters: tag(a.waiters) });
      } else {
        seen.targets = [...(seen.targets ?? []), ...targets];
        seen.holders = [...seen.holders, ...tag(a.holders)];
        seen.waiters = [...seen.waiters, ...tag(a.waiters)];
        seen.aliases = [...new Set([...seen.aliases, ...a.aliases])];
      }
    }
  }
  return { accounts: [...byName.values()] };
}
