<script lang="ts">
  import { onMount } from "svelte";
  import Header from "./components/Header.svelte";
  import { getCpu } from "./lib/api";
  import type { Mood } from "./lib/mood";
  import type { CpuJob, CpuSnapshot } from "./lib/types";

  let snapshot = $state.raw<CpuSnapshot | null>(null);
  let updated = $state<Date | null>(null);
  let failed = $state(false);
  let refreshing = $state(false);
  let request: AbortController | null = null;
  let timer: ReturnType<typeof setTimeout>;

  async function refresh(): Promise<void> {
    if (request) return;
    clearTimeout(timer);
    const controller = new AbortController();
    request = controller;
    refreshing = true;
    const timeout = setTimeout(() => controller.abort(), 10_000);
    try {
      const next = await getCpu(controller.signal);
      if (request === controller) {
        snapshot = next;
        updated = new Date();
        failed = false;
      }
    } catch {
      if (request === controller) failed = true;
    } finally {
      clearTimeout(timeout);
      if (request === controller) {
        request = null;
        refreshing = false;
        timer = setTimeout(refresh, 5000);
      }
    }
  }

  onMount(() => {
    document.title = "CPU queue · pasar";
    void refresh();
    return () => {
      clearTimeout(timer);
      request?.abort();
      request = null;
    };
  });

  function jobName(job: CpuJob): string {
    return job.name || job.run || "Unlabelled job";
  }

  const heading = $derived.by((): Mood => {
    const first = snapshot?.waiters[0];
    const state = failed ? "hmm" : first ? "waiting" : snapshot?.holders.length ? "busy" : "idle";
    const sub = first ? `First in line · ${jobName(first)}` : "Local CPU pool";
    return { state, say: "CPU queue", sub, banner: null };
  });
</script>

{#snippet jobLabel(job: CpuJob)}
  <div class="job-label">
    <strong>{jobName(job)}</strong>
    {#if job.project || (job.name && job.run && job.run !== job.name)}
      <small>{[job.project, job.name && job.run !== job.name ? job.run : null].filter(Boolean).join(" · ")}</small>
    {/if}
  </div>
{/snippet}

<div class="wrap">
  <Header mood={heading} image={'/mascot/builtin/' + heading.state + '.png'} bounceKey={0}
    dashboard="cpu" gpuDashboard={snapshot?.gpu_dashboard ?? false} />
  <main>
    <div class="update">
      {#if updated}
        <span>Updated <time datetime={updated.toISOString()}>{updated.toLocaleTimeString()}</time></span>
      {/if}
      <button class="btn" onclick={refresh} disabled={refreshing}>{refreshing ? "Refreshing…" : "Refresh"}</button>
    </div>

    {#if failed}
      <div class="notice error" role="alert">
        <strong>{snapshot ? "CPU queue update failed" : "CPU queue unavailable"}</strong>
        <span>{snapshot ? "Showing the last update. " : ""}Retrying in 5 seconds.</span>
      </div>
    {:else if !snapshot}
      <div class="sec notice" role="status">Reading the CPU queue…</div>
    {/if}

    {#if snapshot}
      {@const capacity = snapshot.capacity}
      {@const occupied = snapshot.holders.length}
      <section aria-label="Pool overview" class="overview">
        <article class="sec stat">
          <h2>Pool occupancy</h2>
          <div class="number">
            {occupied}<small>{capacity ? `/ ${capacity.max_jobs} ${capacity.max_jobs === 1 ? "slot" : "slots"}` : (occupied === 1 ? "slot in use" : "slots in use")}</small>
          </div>
          {#if capacity}
            <div class="track" aria-hidden="true"><div style:width={Math.min(100, 100 * occupied / capacity.max_jobs) + "%"}></div></div>
            <p>{Math.max(0, capacity.max_jobs - occupied)} free</p>
          {:else}
            <p>No pool ceiling configured</p>
          {/if}
        </article>
        <article class="sec stat">
          <h2>Threads per job</h2>
          <div class="number">{capacity?.threads_per_job ?? "—"}</div>
          <p>{capacity ? "Configured thread cap" : "Set per command"}</p>
        </article>
        <article class="sec stat">
          <h2>Queue depth</h2>
          <div class="number">{snapshot.waiters.length}<small>waiting</small></div>
          <p>Eligible jobs start in ticket order</p>
        </article>
      </section>

      <div class="queues">
        <section class="sec jobs" aria-labelledby="running-title">
          <div class="section-head"><h2 id="running-title"><i class="running"></i>Running</h2><span>{occupied}</span></div>
          {#if occupied}
            <ul aria-label="Occupied slots">
              {#each snapshot.holders as job (job.slot)}
                <li>
                  <span class="marker slot">slot {job.slot}</span>
                  {@render jobLabel(job)}
                </li>
              {/each}
            </ul>
          {:else}
            <p class="empty">No jobs are using a slot.</p>
          {/if}
        </section>

        <section class="sec jobs" aria-labelledby="waiting-title">
          <div class="section-head"><h2 id="waiting-title"><i class="waiting"></i>Waiting</h2><span>{snapshot.waiters.length}</span></div>
          {#if snapshot.waiters.length}
            <ol aria-label="Jobs in ticket order">
              {#each snapshot.waiters as job (job.position)}
                <li>
                  <span class="marker position">#{job.position}</span>
                  <div class="entry">
                    {@render jobLabel(job)}
                    <small class="eligibility">{job.limit === 1 ? "Needs an empty pool" : `Eligible below ${job.limit} occupied slots`}</small>
                  </div>
                </li>
              {/each}
            </ol>
          {:else}
            <p class="empty">No jobs are waiting for a slot.</p>
          {/if}
        </section>
      </div>
    {/if}
  </main>
</div>

<style>
  h2, p { margin: 0; }
  .update { display: flex; justify-content: flex-end; align-items: center; gap: 12px; min-height: 40px; margin: 0 2px 8px; }
  .update span, .stat p, .empty, .notice span { color: var(--ink-2); font-size: 13px; font-weight: 700; }
  button:disabled { cursor: wait; opacity: .65; }
  .overview, .queues { display: grid; gap: 12px; margin-bottom: 14px; }
  .overview { grid-template-columns: 1.5fr 1fr 1fr; }
  .queues { grid-template-columns: repeat(2, minmax(0, 1fr)); align-items: start; }
  .sec { min-width: 0; margin: 0; }
  .stat { padding: 14px 17px; }
  .stat h2 { color: var(--ink-2); font-size: 13px; font-weight: 800; }
  .number { margin: 4px 0; font-size: 28px; line-height: 1.15; font-weight: 900; }
  .number small { margin-left: .25em; color: var(--ink-2); font-size: 14px; font-weight: 800; }
  .track { height: 7px; margin: 9px 0 5px; overflow: hidden; border-radius: 99px; background: var(--gray-bg); }
  .track div { height: 100%; background: var(--run); }
  .section-head { display: flex; align-items: center; gap: 8px; padding-bottom: 10px; }
  .section-head h2 { display: flex; gap: 8px; align-items: center; font-size: 17px; font-weight: 900; }
  .section-head i { width: 9px; height: 9px; border-radius: 50%; }
  .running { background: var(--run); }
  .waiting { background: var(--queue); }
  .section-head span { min-width: 22px; border-radius: 99px; background: var(--gray-bg); text-align: center; font-size: 12px; font-weight: 800; }
  ul, ol { list-style: none; padding: 0; margin: 0; }
  li { display: flex; align-items: center; gap: 10px; border-top: 1px solid var(--line); padding: 12px 0; }
  li:last-child { padding-bottom: 2px; }
  .marker { flex: none; font-size: 12px; font-weight: 800; }
  .marker { padding: 5px 9px; border-radius: 9px; }
  .slot { background: var(--run-bg); color: #237947; }
  .position { background: var(--queue-bg); color: #6650a8; }
  .job-label, .entry { flex: 1; min-width: 0; overflow-wrap: anywhere; }
  .job-label strong { display: block; font-weight: 800; }
  .job-label small, .eligibility { display: block; color: var(--ink-2); font-size: 12px; }
  .eligibility { margin-top: 2px; }
  .empty { border-top: 1px solid var(--line); padding: 14px 0 4px; }
  .notice { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 10px; padding: 15px 17px; }
  .error { background: var(--stop-bg); border: 1px solid #f0d1a5; border-radius: var(--r); margin-bottom: 14px; }
  .error span { color: #745a3c; }
  @media (max-width: 760px) {
    .overview { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
    .stat:first-child { grid-column: 1 / -1; }
    .queues { grid-template-columns: minmax(0, 1fr); }
    .number { font-size: 24px; }
  }
</style>
