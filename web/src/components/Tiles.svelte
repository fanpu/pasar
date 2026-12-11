<script lang="ts">
  import { gib } from "../lib/format";
  import { jobColor } from "../lib/colors";
  import PoolBar from "./PoolBar.svelte";
  import StatTile from "./StatTile.svelte";
  import TileGrid from "./TileGrid.svelte";
  import Sparkline from "./Sparkline.svelte";
  import type { GpuSeries, JobView, StatusView } from "../lib/types";

  interface Props {
    status: StatusView;
    jobs: JobView[];
    gpu: GpuSeries | null;
  }
  let { status, jobs, gpu }: Props = $props();

  // Stopping jobs are still holding their memory until they actually exit, so they belong in the
  // pool bar too — otherwise it under-counts what's reserved right as a preemption is in flight.
  // Cloud jobs run elsewhere and hold none of this machine's pool.
  const activeJobs = $derived(jobs.filter((j) => !j.cloud && (j.state === "running" || j.state === "stopping")));

  function reserved(j: JobView): number {
    return Math.max(j.limit, j.usage ?? 0);
  }

  // status.pool can be 0 (e.g. no GPU reachable yet); guard so the bar segments never compute a
  // NaN/Infinity width.
  function pct(value: number): number {
    return status.pool > 0 ? (value / status.pool) * 100 : 0;
  }

  function latest(series: [number, number][] | undefined): number | null {
    if (!series || series.length === 0) return null;
    return series[series.length - 1][1];
  }

  const power = $derived(latest(gpu?.power_w));
  const temp = $derived(latest(gpu?.temp_c));
  const util = $derived(latest(gpu?.util_pct));
  const segments = $derived([
    ...activeJobs.map((j) => ({ label: `#${j.id} ${gib(reserved(j))} GiB`, color: jobColor(j), percent: pct(reserved(j)) })),
    ...(status.external > 0 ? [{ label: "other", color: "var(--ink-3)", percent: pct(status.external) }] : []),
  ]);
</script>

<TileGrid>
  <StatTile label="memory pool" aside={gib(status.free) + " GiB free"}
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
