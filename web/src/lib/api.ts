import type {
  AgentBudget, ClusterSnapshot, CpuSnapshot, ModalQueueJob, QueueJobDetail, ModalQueueSnapshot, SpendSnapshot, GpuSeries, JobDetail, JobEvent, JobView, MascotManifest, MetricSummary, RestartBody, Series,
  SparkMap, SubmitBody,
} from "./types";

export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

async function detailMessage(res: Response): Promise<string> {
  try {
    const data = await res.json();
    const detail = data?.detail;
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail)) {
      const msgs = detail.map((d: { msg?: unknown }) => d?.msg).filter((m): m is string => typeof m === "string");
      if (msgs.length) return msgs.join("; ");
    }
  } catch {
    // body wasn't JSON (or was empty) — fall through to the generic message below
  }
  return `HTTP ${res.status}`;
}

async function request<T>(method: string, path: string, body?: unknown, signal?: AbortSignal): Promise<T> {
  const init: RequestInit = { method };
  if (signal) init.signal = signal;
  if (body !== undefined) {
    init.headers = { "Content-Type": "application/json" };
    init.body = JSON.stringify(body);
  }
  const res = await fetch(path, init);
  if (!res.ok) throw new ApiError(res.status, await detailMessage(res));
  return (await res.json()) as T;
}

/** `/api/<rest>` on this machine, or on a cluster peer through `/api/machines/<name>/<rest>`. */
export function at(machine: string | null | undefined, rest: string): string {
  return machine ? `/api/machines/${encodeURIComponent(machine)}/${rest}` : `/api/${rest}`;
}

/** The trailing `machine` argument for the calls below: none for this machine, so a call for
 * one of its own jobs is exactly what it was before clusters. */
export function via(machine: string | null | undefined): [] | [string] {
  return machine ? [machine] : [];
}

/** Every machine in the cluster, with only the peers' state filled in; null from a pasard without one (404). */
export async function getCluster(signal: AbortSignal): Promise<ClusterSnapshot | null> {
  try {
    return await request<ClusterSnapshot>("GET", "/api/cluster?peers_only=true", undefined, signal);
  } catch (e) {
    if (e instanceof ApiError && e.status === 404) return null;
    throw e;
  }
}

export function getJob(id: number, machine: string | null = null): Promise<JobDetail> {
  return request("GET", at(machine, `jobs/${id}`));
}
/** Jobs with an attempt somewhere in `[since, until)`, finished or not. */
export function getJobsBetween(since: number, until: number): Promise<JobView[]> {
  return request("GET", `/api/jobs?since=${since}&until=${until}`);
}
/** Every job, past or present. Used when a filter or sort is active. */
export function getAllJobs(): Promise<JobView[]> {
  return request("GET", "/api/jobs?all=true");
}
export function getEvents(id: number, machine: string | null = null): Promise<JobEvent[]> {
  return request("GET", at(machine, `jobs/${id}/events`));
}
export function getUsage(id: number, machine: string | null = null): Promise<Series> {
  return request("GET", at(machine, `jobs/${id}/usage`));
}
export function getMetrics(id: number, machine: string | null = null): Promise<MetricSummary[]> {
  return request("GET", at(machine, `jobs/${id}/metrics`));
}
/** Row sparklines for many jobs at once — one request for the whole table. */
export function getSparks(ids: number[], machine: string | null = null): Promise<SparkMap> {
  return request("GET", at(machine, `sparks?ids=${ids.join(",")}`));
}
// The queue refreshes more often than its 30-day history. Send a version only
// when the corresponding rows are still in this tab's memory.
let previousModal: ModalQueueSnapshot | undefined;
export async function getModalQueue(signal: AbortSignal): Promise<ModalQueueSnapshot> {
  const previous = previousModal;
  const version = previous?.history && previous.history_version;
  const query = version ? `?history_version=${encodeURIComponent(version)}` : "";
  const next = await request<ModalQueueSnapshot>("GET", "/api/modal-queue" + query, undefined, signal);
  if (version && next.history_version === version && !next.history) next.history = previous?.history;
  previousModal = next;
  return next;
}
export async function getQueueJobDetail(
  job: number | ModalQueueJob, machine: string | null = null, signal?: AbortSignal,
): Promise<QueueJobDetail> {
  if (typeof job === "number") return request("GET", at(machine, `cpu/jobs/${-job}/detail`), undefined, signal);
  if (!job.project || !job.run) {
    return { metrics: {}, logs: "", truncated: false, started_at: null, ended_at: null, exit_code: null };
  }
  const query = new URLSearchParams({ project: job.project, run: job.run });
  return request("GET", at(machine, "modal-queue/detail?" + query), undefined, signal);
}
export function getSpend(signal: AbortSignal): Promise<SpendSnapshot | null> {
  return request("GET", "/api/spend", undefined, signal);
}
export function getCpu(signal: AbortSignal): Promise<CpuSnapshot> {
  return request("GET", "/api/cpu", undefined, signal);
}
export function getGpu(minutes = 30, machine: string | null = null): Promise<GpuSeries> {
  return request("GET", at(machine, `gpu?minutes=${minutes}`));
}
export function getMascot(): Promise<MascotManifest> {
  return request("GET", "/api/mascot");
}
export function getLog(id: number, offset = 0, machine: string | null = null): Promise<{ text: string; offset: number }> {
  return request("GET", at(machine, `jobs/${id}/logs?offset=${offset}`));
}
export function cancelJob(id: number, machine: string | null = null): Promise<JobView> {
  return request("POST", at(machine, `jobs/${id}/cancel`));
}
/** Approves a cloud job's cost so it can start (or resume) — or, with `extend`, raises a
 * *running* job's approved ceiling to cover what `needs_more_time` says it now needs. `target`
 * is the account the person was shown: a group job can move to another before it launches, and
 * the daemon refuses (409) rather than spend a different person's credit on this yes. `maxCost`
 * raises the job's own --max-cost on the way (a person's call only; never lowers it). */
export function approve(
  id: number, extend = false, target?: string, maxCost?: number, machine: string | null = null,
): Promise<JobView> {
  const q = new URLSearchParams();
  if (extend) q.set("extend", "1");
  if (target !== undefined) q.set("target", target);
  if (maxCost !== undefined) q.set("max_cost", String(maxCost));
  const qs = q.toString();
  return request("POST", at(machine, `jobs/${id}/approve${qs ? `?${qs}` : ""}`));
}
export function reject(id: number, machine: string | null = null): Promise<JobView> {
  return request("POST", at(machine, `jobs/${id}/reject`));
}
export function createBudget(
  body: { name: string; amount: number; targets: string[]; expires_in: number | null; passcode: string },
  machine: string | null = null,
): Promise<AgentBudget> {
  return request("POST", at(machine, "budgets"), body);
}
export function stopBudget(id: number, machine: string | null = null): Promise<AgentBudget> {
  return request("POST", at(machine, `budgets/${id}/stop`));
}
export function setBid(id: number, bid: number, preempt: boolean, machine: string | null = null): Promise<JobView> {
  return request("PATCH", at(machine, `jobs/${id}`), { bid, preempt });
}
export function restartJob(id: number, body?: RestartBody, machine: string | null = null): Promise<JobView> {
  return request("POST", at(machine, `jobs/${id}/restart`), body);
}
/** Holds or releases every job that would start on a machine; running ones carry on. */
export function setMaintenance(on: boolean, machine: string | null = null): Promise<{ maintenance: number | null }> {
  return request("POST", at(machine, "maintenance"), { on });
}
export function submitJob(body: SubmitBody): Promise<JobView> {
  return request("POST", "/api/jobs", body);
}

const FOLLOW_RECONNECT_MS = 2000;

/** Tails a job's log over SSE from `offset`. The browser's `EventSource` auto-reconnects on
 * network errors to the *same* URL — i.e. the original `offset` — which would make the server
 * replay (and this duplicate-append) everything read since. So reconnection is handled here
 * instead: `EventSource`'s own retry is bypassed by closing on every error and reopening from
 * the latest offset actually seen, after a short delay. */
export function followLog(
  id: number,
  offset: number,
  onText: (text: string) => void,
  onEnd: () => void,
  machine: string | null = null,
): () => void {
  let latestOffset = offset;
  let es: EventSource | null = null;
  let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  let stopped = false;

  function connect(fromOffset: number): void {
    const source = new EventSource(at(machine, `jobs/${id}/logs?follow=1&offset=${fromOffset}`));
    es = source;
    source.onmessage = (e) => {
      const data = JSON.parse(e.data) as { text: string; offset: number };
      latestOffset = data.offset;
      onText(data.text);
    };
    source.addEventListener("end", () => {
      stopped = true;
      source.close();
      onEnd();
    });
    source.onerror = () => {
      source.close();
      if (stopped) return;
      reconnectTimer = setTimeout(() => {
        reconnectTimer = null;
        if (!stopped) connect(latestOffset);
      }, FOLLOW_RECONNECT_MS);
    };
  }

  connect(offset);

  return () => {
    stopped = true;
    if (reconnectTimer !== null) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    es?.close();
  };
}
