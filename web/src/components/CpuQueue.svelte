<script lang="ts">
  import type { CpuSnapshot } from "../lib/types";
  import type { QueuePoll } from "../lib/queuepoll.svelte";
  import { jobColor } from "../lib/colors";
  import { dur, gib } from "../lib/format";
  import JobsLayout from "./JobsLayout.svelte";
  import PoolBar from "./PoolBar.svelte";
  import Sparkline from "./Sparkline.svelte";
  import StatTile from "./StatTile.svelte";
  import StatePill from "./StatePill.svelte";
  import TileGrid from "./TileGrid.svelte";

  // The summary tiles sit beside the GPU tiles at the top of the page; the job list sits with the
  // other job tables lower down. Both read the same poll.
  let { poll, part }: { poll: QueuePoll<CpuSnapshot>; part: "tiles" | "jobs" } = $props();
  const SHOWN_QUEUED = 8;
  let showAll = $state(false);
  const snapshot = $derived(poll.snapshot);
  const now = $derived((poll.updated?.getTime() ?? Date.now()) / 1000);

  // Host utilisation is sampled once per poll. Keep the last ten minutes for the tile's sparkline.
  let history = $state.raw<[number, number][]>([]);
  $effect(() => {
    const pct = snapshot?.host?.cpu_pct;
    if (pct === null || pct === undefined) return;
    const t = now;
    history = [...history.filter(([at]) => at > t - 600), [t, pct]];
  });

  interface Row {
    key: string;
    chip: number;
    color: string;
    name: string;
    context: string;
    state: "running" | "queued";
    place: string;
    threads: number | null;
    time: string;
    cores: number | null;
  }

  type AnyJob = CpuSnapshot["holders"][number] | CpuSnapshot["waiters"][number];
  function ident(job: AnyJob) {
    return {
      name: job.name || job.run || "unlabelled job",
      context: [job.project, job.name && job.run && job.run !== job.name ? job.run : null].filter(Boolean).join(" · "),
    };
  }

  const list = $derived.by((): Row[] => {
    if (!snapshot) return [];
    return [
      ...snapshot.holders.map((job) => ({
        key: `s${job.slot}`, chip: job.slot, color: jobColor({ id: job.slot, tags: [] }), ...ident(job),
        state: "running" as const, place: `slot ${job.slot}`, threads: job.threads,
        time: job.started_at === null ? "–" : dur(Math.max(0, now - job.started_at)),
        cores: job.cpu_pct === null ? null : job.cpu_pct / 100,
      })),
      ...snapshot.waiters.map((job) => ({
        key: `q${job.position}`, chip: job.position, color: "#7a64c4", ...ident(job),
        state: "queued" as const,
        place: job.limit === 1 ? `#${job.position} · needs an empty pool` : `#${job.position} in line`,
        threads: job.threads,
        time: job.queued_at === null ? "–" : `waiting ${dur(Math.max(0, now - job.queued_at))}`,
        cores: null,
      })),
    ];
  });

  const running = $derived(snapshot?.holders.length ?? 0);
  const queued = $derived(snapshot?.waiters.length ?? 0);
  const capacity = $derived(snapshot?.capacity ?? null);
  const host = $derived(snapshot?.host ?? null);
  const requested = $derived(
    snapshot?.holders.reduce((sum, job) => sum + (job.threads ?? capacity?.threads_per_job ?? 0), 0) ?? 0,
  );
  const observed = $derived.by(() => {
    const known = snapshot?.holders.filter((job) => job.cpu_pct !== null) ?? [];
    return known.length ? known.reduce((sum, job) => sum + job.cpu_pct!, 0) / 100 : null;
  });
  const segments = $derived(
    capacity
      ? (snapshot?.holders ?? []).map((job) => ({
          label: job.name || job.run || `slot ${job.slot}`,
          color: jobColor({ id: job.slot, tags: [] }),
          percent: 100 / capacity.max_jobs,
        }))
      : [],
  );
  const one = (n: number) => (Math.round(n * 10) / 10).toFixed(1);
  const firstQueued = $derived(list.findIndex((row) => row.state === "queued"));
  const hidden = $derived(showAll ? 0 : Math.max(0, queued - SHOWN_QUEUED));
  const visible = $derived(hidden ? list.slice(0, list.length - hidden) : list);
</script>

{#if poll.failed && !snapshot}
  {#if part === "tiles"}<div class="sec notice" role="alert"><b>CPU queue unavailable.</b> <span class="small dim">Retrying every 5 seconds.</span></div>{/if}
{:else if snapshot && part === "tiles"}
  <TileGrid>
    <StatTile label="CPU job slots" aside={capacity ? `${Math.max(0, capacity.max_jobs - running)} free` : "no ceiling set"}
      value={running} unit={capacity ? `/ ${capacity.max_jobs} reserved` : "reserved"}>
      {#if capacity}<PoolBar {segments} />{/if}
      {#if host?.cpus && capacity}
        <div class="basis small faint">
          {host.cpus} CPUs{host.memory_bytes ? ` · ${gib(host.memory_bytes, 0)} GiB` : ""}{host.reserved_cpus !== null ? ` · keeps ${host.reserved_cpus} CPUs${host.reserved_memory_bytes ? ` and ${gib(host.reserved_memory_bytes, 0)} GiB` : ""} for the OS and other work` : ""}{host.memory_per_job_bytes ? ` · ${gib(host.memory_per_job_bytes, 0)} GiB per job` : ""}
        </div>
      {/if}
    </StatTile>
    <StatTile label="threads requested" aside="CPU" faintAside value={requested}
      unit={host?.cpus ? `/ ${host.cpus} CPUs` : undefined}>
      <div class="small faint">{capacity ? `${capacity.threads_per_job} per job · advisory` : "set per command · advisory"}</div>
    </StatTile>
    <StatTile label="observed use" aside="CPU" faintAside value={observed === null ? "–" : one(observed)} unit={observed === null ? undefined : "cores"}>
      <div class="small faint">{host?.cpu_pct == null ? "host load unavailable" : `host ${Math.round(host.cpu_pct)}% busy`}</div>
      {#if history.length > 1}<Sparkline points={history} color="#23a47a" height={22} />{/if}
    </StatTile>
    <StatTile label="waiting" aside="FIFO" faintAside value={queued} unit="queued" />
  </TileGrid>
{:else if snapshot}
  <div class="sec" id="cpu">
    <h3>
      CPU jobs <span class="dim">{running} running · {queued} queued</span>
      <span class="spacer"></span>
      {#if poll.failed}<span class="small warn" role="status">update failed · showing the last read</span>{/if}
    </h3>
    {#if list.length === 0}
      <p class="small dim empty">No CPU jobs running or waiting.</p>
    {:else}
      <JobsLayout label="CPU jobs">
        {#snippet headers()}
          <th>job</th><th>state</th><th>slot / place</th><th>threads</th><th>CPU use</th><th>time</th>
        {/snippet}
        {#snippet rows()}
          {#each visible as row, i (row.key)}
            {#if i === 0 && row.state === "running"}<tr class="group"><td colspan="6">running</td></tr>{/if}
            {#if i === firstQueued}<tr class="group"><td colspan="6">queued · first in, first out</td></tr>{/if}
            <tr>
              <td>
                <div class="jid">
                  <div class="chip" style="background: {row.color}22; color: {row.color}; box-shadow: inset 0 0 0 2px {row.color}">{row.chip}</div>
                  <div>
                    <div class="jname">{row.name}</div>
                    {#if row.context}<div class="jsub" title={row.context}>{row.context}</div>{/if}
                  </div>
                </div>
              </td>
              <td><StatePill state={row.state} /></td>
              <td class="small">{row.place}</td>
              <td class="small">{row.threads ?? "–"}</td>
              <td>
                {#if row.cores === null}
                  <span class="small faint">–</span>
                {:else}
                  <div class="meter">
                    <div class="small">{one(row.cores)} / {row.threads ?? "?"} cores</div>
                    <div class="bar"><i style="width: {Math.min(100, row.threads ? (row.cores / row.threads) * 100 : 0)}%; background: {row.color}"></i></div>
                  </div>
                {/if}
              </td>
              <td class="small">{row.time}</td>
            </tr>
          {/each}
        {/snippet}
        {#snippet cards()}
          {#each visible as row, i (row.key)}
            {#if i === 0 && row.state === "running"}<div class="grp">running</div>{/if}
            {#if i === firstQueued}<div class="grp">queued · first in, first out</div>{/if}
            <div class="card">
              <div class="top">
                <div class="chip" style="background: {row.color}22; color: {row.color}; box-shadow: inset 0 0 0 2px {row.color}">{row.chip}</div>
                <div class="card-body">
                  <div class="card-head"><b>{row.name}</b></div>
                  {#if row.context}<div class="small dim">{row.context}</div>{/if}
                  <div class="meta">
                    <StatePill state={row.state} /> {row.place} · {row.threads ?? "–"} threads{row.cores !== null ? ` · using ${one(row.cores)} cores` : ""} · {row.time}
                  </div>
                </div>
              </div>
            </div>
          {/each}
        {/snippet}
      </JobsLayout>
      {#if hidden || showAll}
        <button class="btn more" type="button" onclick={() => (showAll = !showAll)}>
          {showAll ? "show fewer" : `show ${hidden} more queued`}
        </button>
      {/if}
    {/if}
  </div>
{/if}

<style>
  .basis { margin-top: 6px; }
  .notice { display: flex; gap: 10px; align-items: center; }
  .warn { color: #8a5a12; }
  .empty { margin: 4px 0; }
  .more { margin: 10px 0 2px; font-size: 12px; padding: 5px 13px; }
</style>
