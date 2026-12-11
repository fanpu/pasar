<script lang="ts">
  import type { ModalAccount, ModalQueueSnapshot } from "../lib/types";
  import type { QueuePoll } from "../lib/queuepoll.svelte";
  import { dur } from "../lib/format";
  import StatePill from "./StatePill.svelte";

  let { poll }: { poll: QueuePoll<ModalQueueSnapshot> } = $props();
  const accounts = $derived(poll.snapshot?.accounts ?? []);
  const now = $derived((poll.updated?.getTime() ?? Date.now()) / 1000);

  function jobs(account: ModalAccount) {
    return [
      ...account.holders.map((job) => ({ ...job, state: "running" as const, place: "" })),
      ...account.waiters.map((job, i) => ({ ...job, state: "queued" as const, place: `#${i + 1}` })),
    ];
  }
</script>

{#if poll.failed && !poll.snapshot}
  <div class="sec notice" role="alert"><b>Modal admission unavailable.</b> <span class="small dim">Retrying every 5 seconds.</span></div>
{:else if poll.snapshot}
  <section class="sec" aria-label="Modal accounts">
    <h3>
      Modal accounts <span class="dim">one shared running cap per account, across projects and launchers</span>
      <span class="spacer"></span>
      {#if poll.failed}<span class="small warn" role="status">update failed · showing the last read</span>{/if}
    </h3>
    {#each accounts as account (account.name)}
      <div class="acct">
        <div class="ahead">
          <b>{account.name}</b>
          {#if account.aliases.length}<span class="small faint">also {account.aliases.join(", ")}</span>{/if}
          <span class="spacer"></span>
          <span class="small"><b>{account.holders.length}</b> / {account.limit} running · {account.waiters.length} waiting</span>
        </div>
        <div class="cells" aria-hidden="true" style:grid-template-columns="repeat({account.limit}, 1fr)">
          {#each Array(account.limit) as _, i}
            <i class:on={i < account.holders.length}></i>
          {/each}
        </div>
        {#if account.holders.length || account.waiters.length}
          <ul class="jobs">
            {#each jobs(account) as job, i (i)}
              <li>
                <StatePill state={job.state} />
                {#if job.place}<span class="small faint">{job.place}</span>{/if}
                <span class="jname">{job.name}</span>
                <span class="small dim ctx">{[job.project, job.source].filter(Boolean).join(" · ")}</span>
                <span class="spacer"></span>
                {#if job.since !== null}
                  <span class="small faint">{job.state === "running" ? "" : "waiting "}{dur(Math.max(0, now - job.since))}</span>
                {/if}
              </li>
            {/each}
          </ul>
        {/if}
      </div>
    {:else}
      <p class="small dim">No Modal account is configured on this host.</p>
    {/each}
  </section>
{/if}

<style>
  .notice { display: flex; gap: 10px; align-items: center; }
  .warn { color: #8a5a12; }
  .acct { border-top: 1.5px solid #f7eff3; padding: 10px 2px 8px; }
  .acct:first-of-type { border-top: 0; }
  .ahead { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; }
  .cells { display: grid; gap: 3px; margin: 7px 0 4px; }
  .cells i { height: 10px; border-radius: 4px; background: #f6eef2; }
  .cells i.on { background: var(--cloud-ic); }
  .jobs { list-style: none; margin: 6px 0 0; padding: 0; }
  .jobs li { display: flex; align-items: center; gap: 8px; padding: 5px 0; flex-wrap: wrap; }
  .jname { font-weight: 800; overflow-wrap: anywhere; }
  .ctx { overflow-wrap: anywhere; }
</style>
