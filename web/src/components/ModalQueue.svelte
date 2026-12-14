<script lang="ts">
  import type { ModalAccount, ModalQueueSnapshot, SpendSnapshot } from "../lib/types";
  import { modalRows, type ModalRow } from "../lib/queuejobs";
  import { QueuePoll } from "../lib/queuepoll.svelte";
  import { getSpend } from "../lib/api";
  import { ago, dur } from "../lib/format";
  import JobSprite from "./JobSprite.svelte";
  import SpendPanel from "./SpendPanel.svelte";
  import StatePill from "./StatePill.svelte";

  // In a cluster, `snapshot` is every machine's accounts merged (see `mergeModal`).
  let { poll, snapshot, onopen }: {
    poll: QueuePoll<ModalQueueSnapshot>;
    snapshot?: ModalQueueSnapshot | null;
    onopen: (row: ModalRow) => void;
  } = $props();
  const queue = $derived(snapshot === undefined ? poll.snapshot : snapshot);
  const accounts = $derived(queue?.accounts ?? []);
  const history = $derived([...(queue?.history ?? [])].sort((a, b) => b.ended_at - a.ended_at));
  let limit = $state(20);
  let showHistory = $state(false);
  const now = $derived((poll.updated?.getTime() ?? Date.now()) / 1000);

  // The tracker's file changes every few minutes, so a slow poll is enough.
  const spendPoll = new QueuePoll<SpendSnapshot | null>(getSpend, true, 60_000);
  $effect(() => {
    spendPoll.refresh();
    return () => spendPoll.stop();
  });
  const spend = $derived(spendPoll.snapshot);
</script>

{#snippet identity(job: ModalRow)}
  <span class="jname"><JobSprite {job} />{job.name || job.run || "Unlabelled job"}</span>
  <span class="small dim ctx">{[job.run !== job.name ? job.run : null, job.project, job.machine].filter(Boolean).join(" · ")}</span>
{/snippet}

{#snippet list(rows: ModalRow[])}
  <ul class="jobs">
    {#each rows as job}
      <li title={[job.account, job.note, job.source].filter(Boolean).join(" · ")}>
        <button type="button" class="open" onclick={() => onopen(job)}>
          <StatePill state={job.position ? "queued" : "running"} />
          {#if job.position}<span class="small dim">{job.account} #{job.position}</span>{/if}
          {@render identity(job)}
          {#if job.bid !== undefined && job.bid !== 1000}<span class="small">★ {job.bid}</span>{/if}
          {#if job.position === 1 && job.blocked}<span class="small warn">{job.blocked}</span>{/if}
          <span class="spacer"></span>
          {#if job.since !== null}<span class="small dim">{dur(now - job.since)}</span>{/if}
        </button>
      </li>
    {/each}
  </ul>
{/snippet}

{#snippet jobs(group: ModalAccount[])}
  {@render list(group.flatMap(modalRows))}
{/snippet}

{#snippet finished()}
  {#if history.length}
    <details bind:open={showHistory}>
      <summary class="small dim">Finished ({history.length}) · last 30 days</summary>
      {#if showHistory}
        <ul class="jobs">
          {#each history.slice(0, limit) as job}
            <li title={job.account + " · " + new Date(job.ended_at * 1000).toLocaleString()}>
              <button type="button" class="open" onclick={() => onopen(job)}>
                {@render identity(job)}
                <span class="spacer"></span>
                <span class="small dim">{job.state ?? "ended"} · {dur(job.ended_at - job.since)} · {ago(job.ended_at, now)}</span>
              </button>
            </li>
          {/each}
        </ul>
        {#if history.length > limit}
          <button class="more" type="button" onclick={() => limit += 20}>Show more</button>
        {/if}
      {/if}
    </details>
  {/if}
{/snippet}

{#if accounts.length || history.length || spend?.accounts.length}
  <section class="sec" aria-label="Modal jobs">
    {#if poll.failed}<span class="small warn" role="status">Queue update failed · showing the last read</span>{/if}
    {#if spend?.accounts.length}
      <SpendPanel {spend} {now} failed={spendPoll.failed} {accounts} {jobs} {finished} />
    {:else}
      <h3>Modal jobs</h3>
      {#if spend?.status === "unknown"}<span class="small warn">Tracker data unavailable</span>{/if}
      {@render jobs(accounts)}
      {@render finished()}
    {/if}
  </section>
{/if}

<style>
  .warn { color: #8a5a12; }
  .more { border: 0; background: none; color: var(--accent-ink); padding: 6px; font-weight: 800; }
  .jobs { list-style: none; margin: 6px 0 0; padding: 0; max-height: 340px; overflow: auto; }
  .open { width: 100%; background: none; border: 0; text-align: left; color: inherit; display: flex;
    align-items: center; gap: 8px; padding: 6px; flex-wrap: wrap; border-radius: 8px; }
  .open:hover, .open:focus-visible { background: #fff6f9; }
  .open:focus-visible { outline: 2px solid var(--accent); outline-offset: -2px; }
  button { cursor: pointer; }
  summary { cursor: pointer; margin-top: 4px; font-weight: 800; }
  .jname { display: inline-flex; align-items: center; gap: 8px; font-weight: 800; overflow-wrap: anywhere; }
  .ctx { overflow-wrap: anywhere; }
</style>
