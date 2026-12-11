<script lang="ts">
  import type { ModalAccount, ModalQueueSnapshot, SpendSnapshot } from "../lib/types";
  import { QueuePoll } from "../lib/queuepoll.svelte";
  import { getSpend } from "../lib/api";
  import { dur } from "../lib/format";
  import StatePill from "./StatePill.svelte";

  // In a cluster, `snapshot` is every machine's accounts merged (see `mergeModal`).
  let { poll, snapshot }: { poll: QueuePoll<ModalQueueSnapshot>; snapshot?: ModalQueueSnapshot | null } = $props();
  const accounts = $derived((snapshot === undefined ? poll.snapshot : snapshot)?.accounts ?? []);
  const busy = $derived(accounts.filter((a) => a.holders.length || a.waiters.length));
  const idle = $derived(accounts.filter((a) => !a.holders.length && !a.waiters.length));
  const now = $derived((poll.updated?.getTime() ?? Date.now()) / 1000);

  // The tracker's file changes every few minutes, so a slow poll is enough.
  const spendPoll = new QueuePoll<SpendSnapshot | null>(getSpend, true, 60_000);
  $effect(() => {
    spendPoll.refresh();
    return () => spendPoll.stop();
  });
  const spend = $derived(spendPoll.snapshot);
  const usd = (v: number | null) => (v === null ? "–" : `$${v.toFixed(2)}`);

  type Row = ModalAccount["holders"][number] & { state: "running" | "queued"; place: string; why?: string };

  // Each machine's queue has its own head, whose reason explains the rows behind it.
  function waiting(account: ModalAccount): Row[] {
    const heads = new Set<string | undefined>();
    return account.waiters.map((job, n) => {
      const head = !heads.has(job.machine);
      heads.add(job.machine);
      return { ...job, state: "queued" as const, place: `#${n + 1}`, why: head ? job.blocked : undefined };
    });
  }
</script>

{#snippet list(rows: Row[])}
  <ul class="jobs">
    {#each rows as job, i (i)}
      <li>
        <StatePill state={job.state} />
        {#if job.place}<span class="small faint">{job.place}</span>{/if}
        {#if job.machine}<span class="mtag">{job.machine}</span>{/if}
        <span class="jname">{job.name}</span>
        {#if job.bid !== undefined && job.bid !== 1000}<span class="small">★ {job.bid}</span>{/if}
        {#if job.why}<span class="small warn">{job.why}</span>{/if}
        <span class="small dim ctx">{[job.run !== job.name ? job.run : null, job.note, job.project, job.source].filter(Boolean).join(" · ")}</span>
        <span class="spacer"></span>
        {#if job.since !== null}
          <span class="small faint">{job.state === "running" ? "" : "waiting "}{dur(Math.max(0, now - job.since))}</span>
        {/if}
      </li>
    {/each}
  </ul>
{/snippet}

<!-- Only hosts with a Modal account configured show this card. -->
{#if accounts.length}
  <section class="sec" aria-label="Modal accounts">
    <h3>
      Modal accounts <span class="dim">one shared running cap per account, across projects and launchers</span>
      <span class="spacer"></span>
      {#if poll.failed}<span class="small warn" role="status">update failed · showing the last read</span>{/if}
    </h3>
    {#each busy as account (account.name)}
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
        {#if account.waiters.length}
          {@render list(waiting(account))}
        {/if}
        {#if account.holders.length}
          <details>
            <summary class="small dim">{account.holders.length} running</summary>
            {@render list(account.holders.map((job) => ({ ...job, state: "running" as const, place: "" })))}
          </details>
        {/if}
      </div>
    {/each}
    {#if idle.length}
      <p class="small dim idle">
        {busy.length ? "Idle" : "All idle"}, 0 / {idle[0].limit} running:
        {idle.map((a) => a.aliases.length ? `${a.name} (${a.aliases.join(", ")})` : a.name).join(" · ")}
      </p>
    {/if}
    {#if spend}
      <div class="spend">
        <div class="ahead">
          <b>Spend{spend.month ? ` · ${spend.month}` : ""}</b>
          <span class="small" class:warn={spend.status !== "fresh"}>
            {spend.status === "unknown" ? "tracker data unavailable" : `${spend.status === "stale" ? "stale · " : ""}as of ${dur(Math.max(0, now - (spend.as_of ?? now)))} ago`}
          </span>
          <span class="spacer"></span>
          {#if spend.link}<a class="small" href={spend.link} target="_blank" rel="noopener">tracker ↗</a>{/if}
        </div>
        {#if spend.accounts.length}
          <table class="small">
            <thead><tr><th>account</th><th>metered</th><th>billed after credits</th><th>credits used / allowed</th></tr></thead>
            <tbody>
              {#each spend.accounts as a (a.name)}
                <tr>
                  <td><b>{a.name}</b>{#if a.aliases.length} <span class="faint">also {a.aliases.join(", ")}</span>{/if}</td>
                  {#if a.error}
                    <td colspan="3" class="warn">could not be read</td>
                  {:else}
                    <td>{usd(a.metered)}</td>
                    <td>{usd(a.billed)}</td>
                    <td>{usd(a.credits_used)} / {usd(a.credits_spend_limit)}</td>
                  {/if}
                </tr>
              {/each}
            </tbody>
          </table>
        {/if}
      </div>
    {/if}
  </section>
{/if}

<style>
  .warn { color: #8a5a12; }
  .acct { border-top: 1.5px solid #f7eff3; padding: 10px 2px 8px; }
  .acct:first-of-type { border-top: 0; }
  .ahead { display: flex; align-items: baseline; gap: 8px; flex-wrap: wrap; }
  .cells { display: grid; gap: 3px; margin: 7px 0 4px; }
  .cells i { height: 10px; border-radius: 4px; background: #f6eef2; }
  .cells i.on { background: var(--cloud-ic); }
  .jobs { list-style: none; margin: 6px 0 0; padding: 0; }
  .jobs li { display: flex; align-items: center; gap: 8px; padding: 5px 0; flex-wrap: wrap; }
  .idle { margin: 6px 0 0; }
  .spend { border-top: 1.5px solid #f7eff3; margin-top: 8px; padding: 10px 2px 0; }
  .spend table { width: 100%; border-collapse: collapse; margin-top: 6px; }
  .spend th { text-align: left; font-weight: 800; color: var(--ink-2); padding: 2px 8px 4px 0; }
  .spend td { padding: 3px 8px 3px 0; overflow-wrap: anywhere; }
  .spend td:not(:first-child), .spend th:not(:first-child) { text-align: right; white-space: nowrap; }
  .mtag { font-size: 10px; font-weight: 900; color: var(--ink-2); border: 1.5px solid var(--line-2); border-radius: 99px; padding: 0 6px; line-height: 1.4; }
  summary { cursor: pointer; margin-top: 4px; font-weight: 800; }
  .jname { font-weight: 800; overflow-wrap: anywhere; }
  .ctx { overflow-wrap: anywhere; }
</style>
