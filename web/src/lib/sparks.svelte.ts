import { getSparks } from "./api";
import type { JobSpark } from "./types";

/** Keyed by job id, or in a cluster by `jobKey` (see lib/cluster.ts). */
export interface SparksOptions<K extends number | string = number> {
  fetchSparks?: (ids: K[]) => Promise<Record<K, JobSpark>>;
  minRefetchMs?: number;
  clock?: () => number;
}

/** Row sparklines for the jobs currently on screen, refreshed far more slowly than the snapshot
 * stream. A training curve barely moves between ticks, so re-sending every point on the daemon's
 * 2s tick would be waste; fetching by visible id also covers the filtered table, whose rows come
 * from the all-jobs cache rather than the stream. `$state.raw` because the map is replaced
 * wholesale on every fetch, never mutated in place. */
export class Sparks<K extends number | string = number> {
  data = $state.raw<Record<K, JobSpark>>({} as Record<K, JobSpark>);

  #fetchSparks: (ids: K[]) => Promise<Record<K, JobSpark>>;
  #minRefetchMs: number;
  #clock: () => number;
  #lastIds: string | null = null;
  #lastFetch: number | null = null;
  #fetching = false;

  constructor(opts?: SparksOptions<K>) {
    this.#fetchSparks = opts?.fetchSparks ?? (getSparks as unknown as (ids: K[]) => Promise<Record<K, JobSpark>>);
    this.#minRefetchMs = opts?.minRefetchMs ?? 10000;
    this.#clock = opts?.clock ?? (() => Date.now());
  }

  /** Fetches when the visible rows have changed (a new job scrolled in, a filter was applied) or
   * `minRefetchMs` has passed, at most one fetch in flight. Ids are sorted so that the same rows
   * in a different order — a re-sort of the table — isn't mistaken for a new set. */
  update(ids: K[]): void {
    if (ids.length === 0 || this.#fetching) return;
    const sorted = [...ids].sort((a, b) => (typeof a === "number" && typeof b === "number" ? a - b : String(a).localeCompare(String(b))));
    const key = sorted.join(",");
    const stale = this.#lastFetch === null || this.#clock() - this.#lastFetch >= this.#minRefetchMs;
    if (key === this.#lastIds && !stale) return;

    this.#fetching = true;
    this.#lastIds = key;
    this.#fetchSparks(sorted).then(
      (data) => {
        this.data = data;
        this.#lastFetch = this.#clock();
        this.#fetching = false;
      },
      () => {
        // Leave `data` alone: a stale curve beats a row that empties out whenever the daemon
        // blips. The next `update()` past `minRefetchMs` tries again.
        this.#lastFetch = this.#clock();
        this.#fetching = false;
      },
    );
  }
}
