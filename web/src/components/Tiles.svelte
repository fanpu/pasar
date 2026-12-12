<script lang="ts">
  import { gib } from "../lib/format";
  import { jobColor } from "../lib/colors";
  import { jobLabel } from "../lib/cpujobs";
  import PoolBar from "./PoolBar.svelte";
  import StatTile from "./StatTile.svelte";
  import TileGrid from "./TileGrid.svelte";
  import Sparkline from "./Sparkline.svelte";
  import type { CpuSnapshot, GpuSeries, JobView, ModalQueueSnapshot, StatusView } from "../lib/types";

  interface Props {
    // null on a host with no GPU scheduler.
    status: StatusView | null;
    jobs: JobView[];
    gpu: GpuSeries | null;
    cpu?: CpuSnapshot | null;
    // Host CPU busy %, sampled by the dashboard while it's open.
    cpuHistory?: [number, number][];
    modal?: ModalQueueSnapshot | null;
  }
  let { status, jobs, gpu, cpu = null, cpuHistory = [], modal = null }: Props = $props();

  // Stopping jobs are still holding their memory until they actually exit, so they belong in the
  // pool bar too — otherwise it under-counts what's reserved right as a preemption is in flight.
  // Cloud and CPU jobs hold none of the GPU pool.
  const activeJobs = $derived(jobs.filter((j) => !j.cloud && !j.cpu && (j.state === "running" || j.state === "stopping")));
  const cpuRunning = $derived(jobs.filter((j) => j.cpu && j.state === "running"));
  const cpuQueued = $derived(jobs.filter((j) => j.cpu && j.state === "queued").length);

  function reserved(j: JobView): number {
    return Math.max(j.limit, j.usage ?? 0);
  }

  function pct(value: number, of: number): number {
    return of > 0 ? (value / of) * 100 : 0;
  }

  function latest(series: [number, number][] | undefined): number | null {
    if (!series || series.length === 0) return null;
    return series[series.length - 1][1];
  }

  const power = $derived(latest(gpu?.power_w));
  const temp = $derived(latest(gpu?.temp_c));
  const util = $derived(latest(gpu?.util_pct));
  const segments = $derived(status === null ? [] : [
    ...activeJobs.map((j) => ({ label: `#${jobLabel(j.id, j.machine)} ${gib(reserved(j))} GiB`, color: jobColor(j), percent: pct(reserved(j), status.pool) })),
    ...(status.external > 0 ? [{ label: "other", color: "var(--ink-3)", percent: pct(status.external, status.pool) }] : []),
  ]);

  const slots = $derived(cpu?.capacity?.max_jobs ?? 0);
  const host = $derived(cpu?.host ?? null);
  const cpuSegments = $derived(cpuRunning.map((j) => ({ label: `#${jobLabel(j.id, j.machine)} ${j.name}`, color: jobColor(j), percent: pct(1, slots) })));
  // The queue accounts for slots and, when configured, RAM. Threads are what jobs were
  // told to use. Observed use is measured independently.
  // Labels from clients that don't record threads count as unknown, not as zero.
  const threads = $derived(cpuRunning.some((j) => j.cpu?.threads)
    ? `${cpuRunning.reduce((n, j) => n + (j.cpu?.threads ?? 0), 0)} threads requested`
    : "threads not recorded");
  const observed = $derived.by(() => {
    const known = cpuRunning.filter((j) => j.cpu?.cpu_pct !== null);
    return known.length ? known.reduce((n, j) => n + j.cpu!.cpu_pct!, 0) / 100 : null;
  });
  const basis = $derived.by(() => {
    if (!host || host.cpus === null || host.memory_bytes === null) return null;
    if (cpu?.memory_bytes != null) return `host has ${host.cpus} CPUs and ${gib(host.memory_bytes)} GiB`;
    const keep = host.reserved_cpus !== null && host.reserved_memory_bytes !== null
      ? ` · keeps ${host.reserved_cpus} CPUs and ${gib(host.reserved_memory_bytes)} GiB for the OS and other work`
      : "";
    const per = host.memory_per_job_bytes !== null ? ` · ${gib(host.memory_per_job_bytes)} GiB per job` : "";
    return `${host.cpus} CPUs · ${gib(host.memory_bytes)} GiB${keep}${per}`;
  });
  const hostCpu = $derived(host?.cpu_pct ?? null);

  const modalRunning = $derived(modal?.accounts.reduce((n, a) => n + a.holders.length, 0) ?? 0);
  const modalQueued = $derived(modal?.accounts.reduce((n, a) => n + a.waiters.length, 0) ?? 0);
  // The queue can have a launcher-wide cap below the sum of account limits.
  // Show the mix of active jobs without claiming any free capacity.
  const modalTotal = $derived(modalRunning + modalQueued);
</script>

{#if status !== null}
  <TileGrid>
    <StatTile label="GPU memory pool" aside={gib(status.free) + " GiB free"}
      value={gib(status.reserved)} unit={`/ ${gib(status.pool)} GiB reserved`}>
      <PoolBar {segments} />
    </StatTile>
    <StatTile label="power" aside="GPU" faintAside value={power === null ? "–" : Math.round(power)} unit={power === null ? undefined : "W"}>
      {#if gpu && gpu.power_w.length > 0}<Sparkline points={gpu.power_w} color="#d9577f" />{/if}
    </StatTile>
    <StatTile label="temperature" aside="GPU" faintAside value={temp === null ? "–" : Math.round(temp)} unit={temp === null ? undefined : "°C"}>
      {#if gpu && gpu.temp_c.length > 0}<Sparkline points={gpu.temp_c} color="#c9761f" />{/if}
    </StatTile>
    <StatTile label="utilisation" aside="GPU" faintAside value={util === null ? "–" : Math.round(util)} unit={util === null ? undefined : "%"}>
      {#if gpu && gpu.util_pct.length > 0}<Sparkline points={gpu.util_pct} color="#3b8fd9" />{/if}
    </StatTile>
  </TileGrid>
{/if}
<!-- The CPU row appears once the CPU pool has been read (`/api/cpu`). -->
{#if cpu !== null}
<TileGrid metrics={status === null ? 2 : 1}>
  <StatTile label="CPU slots" aside={`${Math.max(0, slots - cpuRunning.length)} free${cpuQueued ? ` · ${cpuQueued} queued` : ""}`}
    value={cpuRunning.length} unit={`/ ${slots} jobs running`}>
    <PoolBar segments={cpuSegments} />
    {#if cpu.memory_bytes != null}
      <div class="small">RAM reserved {cpu.memory_reserved == null ? "–" : gib(cpu.memory_reserved)} / {gib(cpu.memory_bytes)} GiB</div>
      {#if cpuRunning.some((j) => j.mem_request === null)}
        <div class="small faint">The pool reserves its full budget until all running jobs without RAM estimates finish.</div>
      {/if}
    {/if}
    <div class="small faint">{threads} · {observed === null ? "use not measured" : `${observed.toFixed(1)} cores in use`}{basis ? ` · ${basis}` : ""}</div>
  </StatTile>
  <StatTile label="CPU use" aside="whole host" faintAside value={hostCpu === null ? "–" : Math.round(hostCpu)} unit={hostCpu === null ? undefined : "% busy"}>
    {#if cpuHistory.length > 1}<Sparkline points={cpuHistory} color="#3b8fd9" />{/if}
  </StatTile>
  {#if status === null && modal && modal.accounts.length}
    <StatTile label="Modal GPUs" aside={`${modalQueued} queued`}
      value={modalRunning} unit={"\u00a0running"}>
      <div class="mix" aria-hidden="true" class:idle={!modalTotal}>
        <i style:width={pct(modalRunning, modalTotal) + "%"}></i>
      </div>
      <div class="small dim">{modalTotal ? `${Math.round(100 * modalRunning / modalTotal)}% of active jobs running` : "No active jobs"}</div>
    </StatTile>
  {:else if status === null}
    <StatTile label="GPU" aside="none on this host" faintAside value="–" />
  {/if}
</TileGrid>
{/if}

<style>
  .mix { height: 12px; margin: 8px 0 6px; border-radius: 99px; overflow: hidden; background: #f5d4df; }
  .mix.idle { background: #f6eef2; }
  .mix i { display: block; height: 100%; background: var(--cloud-ic); }
</style>
