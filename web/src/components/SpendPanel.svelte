<script lang="ts">
  import type { Snippet } from "svelte";
  import ProjectSpendChart from "./ProjectSpendChart.svelte";
  import ProviderIcon from "./ProviderIcon.svelte";
  import { money } from "../lib/cloud";
  import { dur } from "../lib/format";
  import type { ModalAccount, SpendAccount, SpendSnapshot } from "../lib/types";

  let { spend, now, failed = false, accounts = [], jobs, finished }: {
    spend: SpendSnapshot; now: number; failed?: boolean;
    accounts?: ModalAccount[]; jobs?: Snippet<[ModalAccount[]]>; finished?: Snippet;
  } = $props();
  let open = $state(false);
  let expanded = $state<string[]>([]);
  const withQueue = $derived(!!jobs && accounts.length > 0);

  // Billing groups aliases by workspace. Count each queue exactly once, including
  // profiles that are present only in the live queue or only in the tracker.
  const activity = $derived.by(() => {
    const names = new Map<string, string>();
    for (const a of spend.accounts) {
      for (const alias of [a.name, ...a.aliases]) names.set(alias, a.name);
    }
    const groups = new Map<string, ModalAccount[]>();
    const other: ModalAccount[] = [];
    for (const a of accounts) {
      const owner = [a.name, ...a.aliases].map((n) => names.get(n)).find(Boolean);
      if (owner) groups.set(owner, [...(groups.get(owner) ?? []), a]);
      else other.push(a);
    }
    return { groups, other };
  });

  function counts(group: ModalAccount[]) {
    return {
      running: group.reduce((sum, a) => sum + a.holders.length, 0),
      queued: group.reduce((sum, a) => sum + a.waiters.length, 0),
    };
  }
  const all = $derived(counts(accounts));
  const stale = $derived(failed || spend.status === "stale");

  function remaining(a: SpendAccount): number | null {
    if (a.credits_spend_limit === null || a.credits_used === null) return null;
    return Math.max(0, a.credits_spend_limit - a.credits_used);
  }

  // The tracker groups aliases by workspace. Credits can't move between workspaces, so sum
  // what's left in each one separately. A missing value makes only that column unknown.
  const readable = $derived(spend.accounts.filter((a) => !a.error));
  function total(value: (a: SpendAccount) => number | null): number | null {
    let sum = 0;
    for (const a of readable) {
      const amount = value(a);
      if (amount === null) return null;
      sum += amount;
    }
    return sum;
  }
</script>

{#snippet activityCell(name: string, group: ModalAccount[])}
  {@const n = counts(group)}
  <td class="activity">
    {#if n.running || n.queued}
      <button type="button" aria-expanded={expanded.includes(name)}
        aria-label={`${name} · ${n.running} running · ${n.queued} queued`}
        title={group.map((a) => `${a.name} · ${a.holders.length}/${a.limit} running`).join(", ")}
        onclick={() => expanded = expanded.includes(name) ? expanded.filter((k) => k !== name) : [...expanded, name]}>
        <span aria-hidden="true">{expanded.includes(name) ? "▾" : "▸"}</span>
        {#if n.running}{n.running} running{/if}{#if n.running && n.queued} · {/if}{#if n.queued}{n.queued} queued{/if}
      </button>
    {:else}
      <span class="idle">{group.length ? "Idle" : "–"}</span>
    {/if}
  </td>
{/snippet}

{#snippet details(name: string, group: ModalAccount[])}
  {#if expanded.includes(name) && group.some((a) => a.holders.length || a.waiters.length)}
    <tr class="detail"><td colspan="6">{@render jobs?.(group)}</td></tr>
  {/if}
{/snippet}

<section class="spend small" aria-label="Spend">
  <div class="head">
    <h4><button type="button" class="link" aria-expanded={open} onclick={() => open = !open}>
      <span aria-hidden="true">{open ? "▾" : "▸"}</span> {jobs ? "Cloud jobs and spend" : "Spend"}{spend.month ? ` · ${spend.month}` : ""}
    </button></h4>
    <span class:warn={stale || spend.status === "unknown"}>
      {#if spend.status === "unknown"}
        tracker data unavailable
      {:else}
        {stale ? "stale · " : ""}as of {dur(Math.max(0, now - (spend.as_of ?? now)))} ago
      {/if}
    </span>
    {#if spend.link}<a href={spend.link} target="_blank" rel="noopener">tracker ↗</a>{/if}
  </div>
  {#if !open}
    <div class="summary">
      {#if jobs}<span>{all.running} running · {all.queued} queued</span>{/if}
      {#if readable.length}
        <span>{money(total(remaining))} credits left · {money(total(a => a.billed))} billed</span>
      {/if}
      {#if readable.length < spend.accounts.length}<span class="warn">{readable.length} of {spend.accounts.length} accounts reporting</span>{/if}
    </div>
  {:else if spend.accounts.length}
    <table aria-label="Monthly spend">
      <thead>
        <tr>
          <th scope="col">Account</th>
          {#if withQueue}<th scope="col" class="activity">Jobs</th>{/if}
          <th scope="col" class="credits">Credits used / allowed</th>
          <th scope="col">Remaining</th>
          <th scope="col">Metered</th>
          <th scope="col">Billed after credits</th>
        </tr>
      </thead>
      <tbody>
        {#each spend.accounts as a (a.name)}
          {@const group = activity.groups.get(a.name) ?? []}
          {@const used = a.credits_used}
          {@const limit = a.credits_spend_limit}
          {@const left = remaining(a)}
          {@const pct = used !== null && limit !== null && limit > 0 ? Math.max(0, Math.min(100, 100 * used / limit)) : null}
          <tr class:low={pct !== null && pct >= 90} class:empty={left === 0}>
            <th scope="row">
              <ProviderIcon provider={a.provider} />{a.name}
              {#if a.aliases.length}<span class="aliases">also {a.aliases.join(", ")}</span>{/if}
            </th>
            {#if withQueue}{@render activityCell(a.name, group)}{/if}
            {#if a.error}
              <td class="warn" colspan="4">could not be read</td>
            {:else}
              <td class="credits">
                <div class="usage">
                  <span><span class="mobile">Credits used</span> {money(used)} / {money(limit)}</span>
                  {#if pct !== null}
                    <div class="track" role="meter" aria-label="{a.name} credits used"
                      aria-valuemin="0" aria-valuemax="100" aria-valuenow={pct}
                      aria-valuetext="{money(used)} of {money(limit)}">
                      <i style:width="{pct}%"></i>
                    </div>
                    <b>{Math.floor(pct)}%</b>
                  {/if}
                </div>
              </td>
              <td class="left">{money(left)} <span class="mobile">left</span></td>
              <td><span class="mobile">Metered</span> {money(a.metered)}</td>
              <td><span class="mobile">Billed after credits</span> {money(a.billed)}</td>
            {/if}
          </tr>
          {#if withQueue}{@render details(a.name, group)}{/if}
        {/each}
        {#if withQueue}
          {#each activity.other as account (account.name)}
            <tr>
              <th scope="row"><ProviderIcon provider="modal" />{account.name}</th>
              {@render activityCell(account.name, [account])}
              <td colspan="4" class="idle">No billing data</td>
            </tr>
            {@render details(account.name, [account])}
          {/each}
        {/if}
      </tbody>
      {#if readable.length && spend.accounts.length > 1}
        <tfoot>
          <tr>
            <th scope="row">{readable.length === spend.accounts.length ? "All accounts" : `${readable.length} of ${spend.accounts.length} accounts`}</th>
            {#if withQueue}<td class="activity">{all.running} running · {all.queued} queued</td>{/if}
            <td class="credits"><span class="mobile">Credits used</span> {money(total(a => a.credits_used))} / {money(total(a => a.credits_spend_limit))}</td>
            <td class="left">{money(total(remaining))} <span class="mobile">left</span></td>
            <td><span class="mobile">Metered</span> {money(total(a => a.metered))}</td>
            <td><span class="mobile">Billed after credits</span> {money(total(a => a.billed))}</td>
          </tr>
        </tfoot>
      {/if}
    </table>
    {@render finished?.()}
    {#if spend.month && spend.projects?.length}
      {#key spend.month}
        <ProjectSpendChart projects={spend.projects} month={spend.month} metered={total(a => a.metered)}
          partial={readable.length < spend.accounts.length} />
      {/key}
    {/if}
  {/if}
</section>

<style>
  h4 button { min-height: 40px; text-align: left; font: inherit; }
  .summary { display: flex; flex-wrap: wrap; gap: 4px 14px; font-weight: 800; }
  .activity { text-align: left; white-space: nowrap; }
  .activity button { cursor: pointer; font: inherit; color: #38689d; background: #eff5fc; border: 0; border-radius: 8px; padding: 2px 6px; font-weight: 900; }
  .activity button:hover, .activity button[aria-expanded="true"] { background: #dbeafb; }
  .idle { color: var(--ink-2); }
  .detail td { text-align: left; padding: 3px 10px 10px; background: #f8fafd; }
  .head { display: flex; align-items: baseline; gap: 4px 10px; flex-wrap: wrap; margin: 0 2px 6px; color: #786b78; }
  h4 { margin: 0; font-size: 15px; color: var(--ink); font-weight: 900; }
  a { margin-left: auto; color: #386f9e; text-underline-offset: 3px; }
  .warn { color: #8a5a12; }
  table { width: 100%; border-spacing: 0; overflow-wrap: anywhere; }
  td, th { text-align: right; padding: 8px 10px; }
  th:first-child, .credits { text-align: left; }
  th:first-child { width: 16%; }
  .credits { width: 34%; }
  thead th { color: #786b78; font-size: 12px; font-weight: 800; }
  tbody th, tbody td { border-top: 1px solid #f7eff3; }
  th[scope="row"] { font-size: 13px; font-weight: 900; }
  .aliases { display: block; color: #786b78; font-size: 12px; font-weight: 700; }
  .usage { display: flex; align-items: center; gap: 10px; }
  .usage > span { width: 10em; }
  .usage b { width: 3em; text-align: right; }
  .track { flex: 1; height: 9px; border-radius: 99px; background: #edf2f8; }
  .track i { display: block; height: 100%; border-radius: inherit; background: var(--cloud-ic); }
  .left { font-weight: 900; }
  .low .track i { background: #eca645; }
  .low .left { color: #935d0d; }
  .empty .track i { background: var(--accent); }
  .empty .left { color: #b83257; }
  tfoot tr { background: #f1f6fc; font-weight: 900; }
  tfoot th { border-radius: 12px 0 0 12px; }
  tfoot td:last-child { border-radius: 0 12px 12px 0; }
  .mobile { display: none; }

  @media (max-width: 940px) {
    .activity, .detail td { grid-column: 1 / -1; }
    .activity:has(.idle) { display: none; }
    table, tbody, tfoot { display: block; }
    thead { display: none; }
    tr { display: grid; grid-template-columns: 2fr 3fr; gap: 4px; padding: 8px 2px; }
    tbody tr { border-top: 1px solid var(--line); }
    tbody th, tbody td, th, td { padding: 0; border: 0; }
    th:first-child, .credits { width: auto; }
    .left, td.warn { grid-area: 1 / 2; }
    .credits { grid-column: 1 / -1; }
    .usage > span { width: auto; }
    .usage { display: grid; grid-template-columns: 1fr auto; gap: 4px; }
    .track { grid-column: 1 / -1; grid-row: 2; height: 7px; margin-bottom: 2px; }
    .mobile { display: inline; color: #786b78; font-weight: 700; }
    .left .mobile { color: inherit; }
    .left + td { text-align: left; }
    .left ~ td { font-size: 12px; }
    tfoot tr { padding: 8px; border-radius: 12px; }
  }
  @media (max-width: 355px) {
    .head span { order: 1; width: 100%; }
  }
</style>
