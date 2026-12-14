<script lang="ts">
  import { onMount, untrack } from "svelte";
  import { getQueueJobDetail } from "../lib/api";
  import { JOB_COLORS } from "../lib/colors";
  import { dur, fmtGib, metric } from "../lib/format";
  import type { QueueJobDetail } from "../lib/types";
  import type { QueueRow } from "../lib/queuejobs";
  import { QueuePoll } from "../lib/queuepoll.svelte";
  import JobChip from "./JobChip.svelte";
  import JobSprite from "./JobSprite.svelte";
  import LineChart from "./LineChart.svelte";
  import StatePill from "./StatePill.svelte";

  let { job, peer, stale, now, onclose }: {
    job: QueueRow;
    peer: string | null;
    stale: boolean;
    now: number;
    onclose: () => void;
  } = $props();

  const cpu = $derived("id" in job ? job : undefined);
  const modal = $derived("id" in job ? undefined : job);
  const name = $derived(job.name || job.run || "Unlabelled job");
  const note = $derived([job.machine, job.project, job.run !== name ? job.run : null,
    cpu?.question ?? modal?.note].filter(Boolean).join(" · "));
  const queued = $derived(cpu ? cpu.state === "queued" : !!modal?.position);
  const queuedAt = $derived(cpu ? cpu.queued_at : queued ? modal?.since : null);
  const released = $derived(job.ended_at != null);
  const live = $derived(!released && !stale);

  // The App keys this drawer by selection. Keep the same poll across normal queue ticks,
  // then fetch once more on release, when the final metrics and logs may have arrived.
  const poll = $derived(new QueuePoll<QueueJobDetail>((signal) =>
    getQueueJobDetail("id" in job ? -job.id : job, peer, signal), live));
  $effect(() => {
    const request = poll;
    untrack(() => void request.refresh());
    return () => request.stop();
  });
  const detail = $derived(poll.snapshot);
  const start = $derived(detail?.started_at ?? cpu?.started_at ?? (queued ? null : modal?.since));
  const end = $derived(detail?.ended_at ?? job.ended_at);
  const status = $derived(detail?.exit_code != null ? (detail.exit_code === 0 ? "completed" : "failed")
    : modal?.state ?? (end != null ? "ended" : queued ? "queued" : "running"));
  const waiting = $derived(queued && start == null);
  const metrics = $derived(Object.entries(detail?.metrics ?? {}).filter(([, p]) => p.length)
    .sort(([a, ap], [b, bp]) => Number(/loss/i.test(b)) - Number(/loss/i.test(a)) || bp.length - ap.length));
  let query = $state("");
  let limit = $state(6);
  const filtered = $derived(metrics.filter(([label]) => label.toLowerCase().includes(query.trim().toLowerCase())));
  let heading = $state<HTMLHeadingElement>();
  let log = $state<HTMLPreElement>();
  let follow = $state(true);
  $effect(() => {
    if (detail?.logs && log && follow) log.scrollTop = log.scrollHeight;
  });
  onMount(() => heading?.focus());

  function date(ts: number) {
    return new Date(ts * 1000).toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
  }
  function time(ts: number) {
    return new Date(ts * 1000).toLocaleTimeString(undefined, { hour12: false });
  }
</script>

<svelte:window onkeydown={(e) => { if (e.key === "Escape") onclose(); }} />
<button type="button" class="scrim open" tabindex="-1" aria-label="Close" onclick={onclose}></button>
<div class="drawer open" role="dialog" aria-modal="true" aria-labelledby="queue-heading">
  <div class="dhead">
    <JobSprite {job} outcome={status === "completed" || status === "failed" ? status : undefined} />
    {#if cpu}<JobChip id={-cpu.id} />{/if}
    <h2 id="queue-heading" tabindex="-1" bind:this={heading}>{name}</h2>
    {#if status === "running" || status === "queued"}
      <StatePill state={status} />
    {:else}
      <span class="pill" class:s-failed={status === "failed"} class:s-completed={status !== "failed"}>{status}</span>
    {/if}
    <button class="x" type="button" onclick={onclose} aria-label="Close">✕</button>
  </div>
  <div class="note">{cpu ? "CPU" : `Modal · ${modal?.account}`}{#if note} · {note}{/if}</div>
  {#if stale}<p class="small dim" role="status">Showing the last known queue state.</p>{/if}

  <div class="facts">
    {#if waiting}
      {#if job.position != null}{@render fact("Queue position", `#${job.position}`)}{/if}
      {#if queuedAt != null}
        {@render fact("Queued", time(queuedAt), date(queuedAt))}
        {#if !stale}{@render fact("Waiting", dur(now - queuedAt))}{/if}
      {/if}
    {:else}
      {#if start != null}
        {@render fact("Started", time(start), date(start))}
        {#if end != null || !stale}{@render fact("Running time", dur((end ?? now) - start))}{/if}
      {/if}
      {#if end != null}{@render fact("Ended", time(end), date(end))}{/if}
    {/if}
  </div>
  {#if waiting && job.blocked}<p>{job.blocked}</p>{/if}
  <div class="kv">
    {#if queuedAt != null && !waiting}
      <span class="k">Queued</span><span>{date(queuedAt)} · {time(queuedAt)}</span>
    {/if}
    {#if cpu}
      {#if cpu.slot != null}<span class="k">CPU slot</span><span>{cpu.slot}</span>{/if}
      {#if cpu.threads != null}<span class="k">Threads</span><span>{cpu.threads}</span>{/if}
      {#if cpu.mem_request != null}<span class="k">RAM request</span><span>{fmtGib(cpu.mem_request)}</span>{/if}
      {#if cpu.cpu_pct != null}<span class="k">CPU use</span><span>{(cpu.cpu_pct / 100).toFixed(2)} cores</span>{/if}
      {#if cpu.est_runtime != null}<span class="k">{cpu.est_kind === "timeout" ? "Time limit" : "Estimate"}</span><span>{dur(cpu.est_runtime)}</span>{/if}
    {/if}
    {#if detail?.exit_code != null}<span class="k">Exit code</span><span>{detail.exit_code}</span>{/if}
  </div>
  {#if modal && start != null && detail && detail.started_at == null}
    <p class="small dim">Times reflect the Modal slot reservation.</p>
  {/if}

  {#if poll.failed}
    <p role="status">Couldn’t refresh logs and metrics. <button class="link" onclick={() => poll.refresh()}>Retry</button></p>
  {/if}
  {#if detail}
    <h3>Metrics</h3>
    {#if detail.metrics_truncated}<p class="small dim">Showing recent metrics.</p>{/if}
    {#if metrics.length}
      {#if metrics.length > 6 || query}
        <input type="search" class="search" aria-label="Search metrics" placeholder={`Search ${metrics.length} metrics`}
          bind:value={query} oninput={() => limit = 6} />
        {#if !filtered.length}<p class="dim">No matching metrics.</p>{/if}
      {/if}
      <div class="charts">
        {#each filtered.slice(0, limit) as [label, points], i (label)}
          {#if points.length === 1}
            {@render fact(label, metric(points[0][1]), `Step ${points[0][0]}`)}
          {:else}
            <LineChart {label} {points} color={JOB_COLORS[i % JOB_COLORS.length]} format={metric} steps
              note={`Steps ${points[0][0]}–${points[points.length - 1][0]}`} />
          {/if}
        {/each}
      </div>
      {#if filtered.length > limit}
        <button class="btn" type="button" onclick={() => limit += 12}>
          Show {Math.min(12, filtered.length - limit)} more
        </button>
      {/if}
      {#if limit > 6 && filtered.length > 6}
        <button class="btn" type="button" onclick={() => limit = 6}>Show fewer</button>
      {/if}
    {:else}
      <p class="dim">{waiting ? "This job hasn’t started." : "No metrics recorded."}</p>
    {/if}
    <h3>Logs{#if detail.truncated} <span class="small dim">Latest output only</span>{/if}</h3>
    {#if detail.logs}
      <pre class="log" bind:this={log} onscroll={(e) => {
        const el = e.currentTarget;
        follow = el.scrollHeight - el.scrollTop - el.clientHeight < 30;
      }}>{detail.logs}</pre>
    {:else}
      <p class="dim">{waiting ? "Waiting for the job to start." : "No saved output available."}</p>
    {/if}
  {:else if !poll.failed}
    <p role="status">Loading metrics and logs…</p>
  {/if}
</div>

{#snippet fact(label: string, value: string, sub?: string)}
  <div class="fact">
    <div class="l">{label}</div>
    <div class="v">{value}</div>
    {#if sub}<div class="s">{sub}</div>{/if}
  </div>
{/snippet}

<style>
  .drawer { overflow-wrap: anywhere; }
  .search { font: inherit; width: 100%; margin: 0 0 8px; padding: 7px 10px; border: 1px solid var(--line); border-radius: 10px; }
  .dhead .x { flex: none; }
  .log { height: auto; max-height: 55vh; overflow: auto; }
  h3 { margin: 20px 0 6px; font-size: 15px; font-weight: 900; }
  p { margin: 6px 0; }
  @media (max-width: 460px) {
    .charts { grid-template-columns: 1fr; }
  }
</style>
