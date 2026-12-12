<script lang="ts">
  import ProjectSpendChart from "./ProjectSpendChart.svelte";
  import { money } from "../lib/cloud";
  import { dur } from "../lib/format";
  import type { SpendAccount, SpendSnapshot } from "../lib/types";

  let { spend, now, failed = false }: { spend: SpendSnapshot; now: number; failed?: boolean } = $props();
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

<section class="spend small" aria-label="Spend">
  <div class="head">
    <h4>Spend{spend.month ? ` · ${spend.month}` : ""}</h4>
    <span class:warn={stale || spend.status === "unknown"}>
      {#if spend.status === "unknown"}
        tracker data unavailable
      {:else}
        {stale ? "stale · " : ""}as of {dur(Math.max(0, now - (spend.as_of ?? now)))} ago
      {/if}
    </span>
    {#if spend.link}<a href={spend.link} target="_blank" rel="noopener">tracker ↗</a>{/if}
  </div>
  {#if spend.accounts.length}
    <table aria-label="Monthly spend">
      <thead>
        <tr>
          <th scope="col">Account</th>
          <th scope="col" class="credits">Credits used / allowed</th>
          <th scope="col">Remaining</th>
          <th scope="col">Metered</th>
          <th scope="col">Billed after credits</th>
        </tr>
      </thead>
      <tbody>
        {#each spend.accounts as a (a.name)}
          {@const used = a.credits_used}
          {@const limit = a.credits_spend_limit}
          {@const left = remaining(a)}
          {@const pct = used !== null && limit !== null && limit > 0 ? Math.max(0, Math.min(100, 100 * used / limit)) : null}
          <tr class:low={pct !== null && pct >= 90} class:empty={left === 0}>
            <th scope="row">
              {a.name}
              {#if a.aliases.length}<span class="aliases">also {a.aliases.join(", ")}</span>{/if}
            </th>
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
        {/each}
      </tbody>
      {#if readable.length && spend.accounts.length > 1}
        <tfoot>
          <tr>
            <th scope="row">{readable.length === spend.accounts.length ? "All accounts" : `${readable.length} of ${spend.accounts.length} accounts`}</th>
            <td class="credits"><span class="mobile">Credits used</span> {money(total(a => a.credits_used))} / {money(total(a => a.credits_spend_limit))}</td>
            <td class="left">{money(total(remaining))} <span class="mobile">left</span></td>
            <td><span class="mobile">Metered</span> {money(total(a => a.metered))}</td>
            <td><span class="mobile">Billed after credits</span> {money(total(a => a.billed))}</td>
          </tr>
        </tfoot>
      {/if}
    </table>
    {#if spend.month && spend.projects?.length}
      {#key spend.month}
        <ProjectSpendChart projects={spend.projects} month={spend.month} metered={total(a => a.metered)}
          partial={readable.length < spend.accounts.length} />
      {/key}
    {/if}
  {/if}
</section>

<style>
  .spend { border-top: 1.5px solid var(--line); margin-top: 10px; padding-top: 12px; }
  .head { display: flex; align-items: baseline; gap: 4px 10px; flex-wrap: wrap; margin: 0 2px 6px; color: #786b78; }
  h4 { margin: 0; font-size: 15px; color: var(--ink); font-weight: 900; }
  a { margin-left: auto; color: #386f9e; text-underline-offset: 3px; }
  .warn { color: #8a5a12; }
  table { width: 100%; border-spacing: 0; overflow-wrap: anywhere; }
  td, th { text-align: right; padding: 8px 10px; }
  th:first-child, .credits { text-align: left; }
  th:first-child { width: 19%; }
  .credits { width: 42%; }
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

  @media (max-width: 800px) {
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
