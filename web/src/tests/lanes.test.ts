import { describe, expect, it } from "vitest";
import { mergeModal } from "../lib/cluster";
import { cpuJobs } from "../lib/cpujobs";
import type { CpuJobRow, ModalAccount } from "../lib/types";
import { cloudLanes, cpuLane } from "../lib/lanes";
import { GIB, job, NOW } from "./fixtures";
import { cloudJobView } from "./fixtures/cloud";

const T0 = NOW - 6 * 3600;
const T1 = NOW + 3600;

it("leaves a RAM-blocked CPU job off the timeline and projects a smaller job into the free slot", () => {
  const queued: CpuJobRow = {
    id: 2, name: null, run: null, project: null, question: null, state: "queued", slot: null,
    position: 1, limit: 2, threads: 1, queued_at: NOW - 10, started_at: null, ended_at: null,
    est_runtime: 60, est_kind: "estimate", cpu_pct: null, mem_request: 4 * GIB,
  };
  const jobs = cpuJobs({
    gpu_dashboard: false, capacity: { max_jobs: 2, threads_per_job: 1 }, host: null,
    memory_bytes: 8 * GIB, memory_reserved: 6 * GIB,
    jobs: [
      { ...queued, id: 1, state: "running", position: null, slot: 0, started_at: NOW - 10, mem_request: 6 * GIB },
      { ...queued, blocked: "RAM needed 4 GiB, 2 GiB available" },
      { ...queued, id: 3, position: 2, mem_request: 2 * GIB },
    ],
  }, NOW);
  expect(jobs[1]).toMatchObject({ mem_request: 4 * GIB, cpu: { starts: null, slot: null }, projected: [] });
  expect(cpuLane(jobs, 2, NOW, T0, T1, "CPU")?.bars.map((b) => [b.id, b.kind])).toEqual([
    [-1, "run"], [-3, "plan"],
  ]);
});

describe("cloudLanes", () => {
  it("groups unmapped cloud targets into separate lanes, named and sorted", () => {
    const lanes = cloudLanes([
      cloudJobView({ id: 1, state: "completed", spans: [[NOW - 3600, NOW - 1800, "completed"]] }, { target: "modal-b", owner: "Second" }),
      cloudJobView({ id: 2, state: "completed", spans: [[NOW - 5000, NOW - 4000, "completed"]] }, { target: "modal-a", owner: "First" }),
      cloudJobView({ id: 3, state: "failed", spans: [[NOW - 900, NOW - 600, "failed"]] }, { target: "modal-a", owner: "First" }),
    ], NOW, T0, T1);
    expect(lanes.map((l) => [l.target, l.bars.map((b) => b.id)])).toEqual([
      ["modal-a", [2, 3]],
      ["modal-b", [1]],
    ]);
  });

  it("draws a running attempt solid to now and its approved window after that", () => {
    const [lane] = cloudLanes([
      cloudJobView({ id: 5, state: "running", spans: [[NOW - 1200, null, null]] }, { approved_seconds: 3600 }),
    ], NOW, T0, T1);
    expect(lane.bars).toEqual([
      { id: 5, attempt: 1, kind: "run", start: NOW - 1200, end: NOW, until: NOW + 2400, row: 0, endKind: null },
    ]);
  });

  it("stops a running attempt at now once it has run past its window, or when the window is unknown", () => {
    const lanes = cloudLanes([
      cloudJobView({ id: 5, state: "running", spans: [[NOW - 7200, null, null]] }, { approved_seconds: 3600 }),
      cloudJobView({ id: 6, state: "running", spans: [[NOW - 600, null, null]] }, { approved_seconds: null, target: "modal-b" }),
    ], NOW, T0, T1);
    expect(lanes.map((l) => [l.bars[0].end, l.bars[0].until])).toEqual([[NOW, null], [NOW, null]]);
  });

  it("draws a finished attempt from its start to its end", () => {
    const [lane] = cloudLanes([
      cloudJobView({ id: 7, state: "failed", spans: [[NOW - 3000, NOW - 1000, "failed"]] }, { approved_seconds: 3600 }),
    ], NOW, T0, T1);
    expect(lane.bars).toEqual([
      { id: 7, attempt: 1, kind: "past", start: NOW - 3000, end: NOW - 1000, until: null, row: 0, endKind: "failed" },
    ]);
  });

  it("shows a paused job's attempts as separate bars with the gap between them, on one row", () => {
    const [lane] = cloudLanes([
      cloudJobView({ id: 8, state: "running", spans: [[NOW - 5000, NOW - 4000, "paused"], [NOW - 2000, null, null]] }, { approved_seconds: 3000 }),
    ], NOW, T0, T1);
    expect(lane.rows).toBe(1);
    expect(lane.bars.map((b) => [b.attempt, b.kind, b.start, b.end])).toEqual([
      [1, "past", NOW - 5000, NOW - 4000],
      [2, "run", NOW - 2000, NOW],
    ]);
  });

  it("keeps a resumed attempt on its earlier attempt's row when that row is free", () => {
    const [lane] = cloudLanes([
      cloudJobView({ id: 1, state: "completed", spans: [[NOW - 5000, NOW - 3000, "completed"]] }),
      cloudJobView({ id: 2, state: "running", spans: [[NOW - 4500, NOW - 4000, "paused"], [NOW - 2000, null, null]] }, { approved_seconds: 3600 }),
    ], NOW, T0, T1);
    expect(lane.bars.map((b) => [b.id, b.attempt, b.row])).toEqual([[1, 1, 0], [2, 1, 1], [2, 2, 1]]);
  });

  it("puts attempts that run at once on the same account on separate rows", () => {
    const [lane] = cloudLanes([
      cloudJobView({ id: 1, state: "running", spans: [[NOW - 3000, null, null]] }, { approved_seconds: 3600 }),
      cloudJobView({ id: 2, state: "running", spans: [[NOW - 1000, null, null]] }, { approved_seconds: 3600 }),
      cloudJobView({ id: 3, state: "completed", spans: [[NOW - 5000, NOW - 4000, "completed"]] }),
    ], NOW, T0, T1);
    expect(lane.rows).toBe(2);
    expect(lane.bars.map((b) => [b.id, b.row])).toEqual([[3, 0], [1, 0], [2, 1]]);
  });

  it("draws nothing for a job that has not run yet", () => {
    expect(cloudLanes([
      cloudJobView({ id: 1, state: "awaiting", spans: [] }, { approved_seconds: 3600 }),
      cloudJobView({ id: 2, state: "queued", spans: [], projected: [[NOW, NOW + 600]] }),
    ], NOW, T0, T1)).toEqual([]);
  });

  it("has no lanes when no cloud attempt is in the window, and ignores local jobs", () => {
    const old = cloudJobView({ id: 1, state: "completed", spans: [[NOW - 9 * 3600, NOW - 8 * 3600, "completed"]] });
    const local = job({ id: 2, state: "running", spans: [[NOW - 600, null, null]] });
    expect(cloudLanes([old, local], NOW, T0, T1)).toEqual([]);
    expect(cloudLanes([old], NOW, NOW - 10 * 3600, T1)).toHaveLength(1);
  });

  it("keeps a lane for a running attempt whose approved window reaches into view", () => {
    const run = cloudJobView({ id: 1, state: "running", spans: [[NOW - 600, null, null]] }, { approved_seconds: 7200 });
    expect(cloudLanes([run], NOW, NOW + 1800, NOW + 3600)).toHaveLength(1);
    expect(cloudLanes([run], NOW, NOW + 7000, NOW + 9000)).toEqual([]);
  });
});

describe("shared Modal lane", () => {
  const lease = { name: "train", project: "demo", source: "pasar:fast", since: NOW - 100, pasar_job_id: 7 };
  const other = { name: "train", project: "demo", source: "external", since: NOW - 100 };
  const account: ModalAccount = {
    name: "primary", aliases: ["alternate"], targets: ["fast", "slow"], limit: 10,
    holders: [lease, other], waiters: [other],
  };
  const run = cloudJobView({ id: 7, name: "train", state: "running",
    spans: [[NOW - 500, NOW - 300, "paused"], [NOW - 100, null, null]] },
    { target: "fast", approved_seconds: 600 });
  const ended = cloudJobView({ id: 8, state: "completed", spans: [[NOW - 800, NOW - 600, "completed"]] },
    { target: "slow" });

  it("packs two targets and a same-name external run together, counting the Pasar lease once", () => {
    const lanes = cloudLanes([run, ended], NOW, T0, T1, { accounts: [account] });
    expect(lanes).toHaveLength(1);
    const [lane] = lanes;
    expect(lane).toMatchObject({ target: "Modal", summary: "2 running · 1 queued", rows: 2 });
    expect(lane.bars.every((b) => b.account === "primary")).toBe(true);
    expect(lane.bars.filter((b) => b.modal).map((b) => b.modal)).toEqual([other]);
    expect(lane.bars.filter((b) => !b.modal).map((b) => [b.id, b.kind, b.attempt, b.until])).toEqual([
      [8, "past", 1, null], [7, "past", 1, null], [7, "run", 2, NOW + 500],
    ]);
  });

  it("retains a queue-only holder during refresh, and keeps idle account history in its lane", () => {
    const snap = { accounts: [account] };
    expect(cloudLanes([], NOW, T0, T1, snap)[0].bars.map((b) => b.modal)).toEqual([lease, other]);
    const idle = { accounts: [{ ...account, holders: [], waiters: [] }] };
    expect(cloudLanes([ended], NOW, T0, T1, idle)[0]).toMatchObject({
      target: "Modal", bars: [{ account: "primary", kind: "past" }],
    });
    expect(cloudLanes([run], NOW, NOW + 10, T1, snap)[0].bars).toHaveLength(1);
    expect(cloudLanes([], NOW, NOW + 10, T1, snap)).toEqual([]);
  });

  it("keeps simultaneous holders with unknown start times on separate rows", () => {
    const unknown = { ...other, since: null };
    const snap = { accounts: [{ ...account, holders: [other, unknown, unknown] }] };
    expect(cloudLanes([], NOW, T0, T1, snap)[0].rows).toBe(3);
  });

  it("matches profile aliases on older peers, and keeps unknown targets separate", () => {
    const legacy = { ...account, targets: undefined, holders: [] };
    const alias = cloudJobView({ id: 9, spans: [[NOW - 500, NOW - 100, "completed"]] }, { target: "alternate" });
    const lanes = cloudLanes([alias, ended], NOW, T0, T1, { accounts: [legacy] });
    expect(lanes.map((l) => l.target)).toEqual(["slow", "Modal"]);
    expect(lanes[1].bars[0].account).toBe("primary");
  });

  it("uses a live job id after target removal and ignores other launchers' source labels", () => {
    const removed = { ...account, targets: ["slow"], holders: [lease] };
    const unrelated = { ...account, name: "unrelated", targets: [],
      holders: [{ ...other, source: "pasar:slow" }] };
    const lanes = cloudLanes([run, ended], NOW, T0, T1, { accounts: [removed, unrelated] });
    expect(lanes).toHaveLength(1);
    expect(lanes[0]).toMatchObject({ target: "Modal", summary: "2 running · 2 queued", rows: 2 });
    expect(lanes[0].bars.filter((b) => !b.modal).map((b) => b.account)).toEqual(["primary", "primary", "primary"]);
    expect(lanes[0].bars.find((b) => b.modal)?.account).toBe("unrelated");
  });

  it("reuses rows across accounts and filters history before packing the visible window", () => {
    const history = Array.from({ length: 5000 }, (_, i) => {
      const since = NOW - 2500 + Math.floor(i / 2);
      return { ...other, account: `account-${i % 11}`, since, ended_at: since + 1 };
    });
    const snap = { accounts: [], history };
    const [all] = cloudLanes([], NOW, T0, T1, snap);
    expect(all.rows).toBe(2);
    expect(all.bars).toHaveLength(history.length);
    const [slice] = cloudLanes([], NOW, NOW - 3, NOW - 2, snap);
    expect(slice.bars.map((b) => [b.kind, b.start, b.end, b.row])).toEqual([
      ["past", NOW - 3, NOW - 2, 0], ["past", NOW - 3, NOW - 2, 1],
    ]);
  });

  it("scopes repeated target names and job ids to the reporting machine", () => {
    const first = { machine: "one", snapshot: { accounts: [{ ...account, holders: [lease] }] } };
    const second = { machine: "two", snapshot: { accounts: [{ ...account, name: "secondary", holders: [lease] }] } };
    const jobs = [{ ...run, machine: "one" }, { ...run, machine: "two" }];
    const both = cloudLanes(jobs, NOW, T0, T1, mergeModal([first, second]));
    expect(both).toHaveLength(1);
    expect(both[0].bars.map((b) => [b.account, b.key])).toEqual([
      ["primary", "one:7"], ["secondary", "two:7"], ["primary", "one:7"], ["secondary", "two:7"],
    ]);
    const single = mergeModal([first, { machine: "two", snapshot: null }]);
    expect(cloudLanes(jobs, NOW, T0, T1, single).map((l) => [l.target, l.bars.length])).toEqual([
      ["fast", 2], ["Modal", 2],
    ]);
    const shared = mergeModal([first, { ...first, machine: "two" }]);
    const [lane] = cloudLanes([jobs[0]], NOW, T0, T1, shared);
    expect(lane.bars.filter((b) => b.modal).map((b) => b.modal?.machine)).toEqual(["two"]);
  });
});
