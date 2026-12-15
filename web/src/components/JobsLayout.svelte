<script lang="ts">
  import type { Snippet } from "svelte";

  let { label, headers, rows, cards }: {
    label: string; headers: Snippet; rows: Snippet; cards: Snippet;
  } = $props();
</script>

<div class="job-list">
  <table aria-label={label}>
    <thead><tr>{@render headers()}</tr></thead>
    <tbody>{@render rows()}</tbody>
  </table>
  <div class="cards" role="group" aria-label={label}>{@render cards()}</div>
</div>

<style>
  table { width: 100%; border-collapse: separate; border-spacing: 0; }
  table :global(th) { text-align: left; font-size: 11.5px; text-transform: uppercase; letter-spacing: 0.5px; color: var(--ink-3); font-weight: 800; padding: 6px 10px; }
  table :global(td) { padding: 10px; border-top: 1.5px solid #f7eff3; vertical-align: middle; }
  table :global(tr.group td) { border: 0; padding: 12px 10px 4px; font-size: 11.5px; font-weight: 900; color: var(--ink-3); text-transform: uppercase; letter-spacing: 0.6px; cursor: default; }
  .job-list :global(.jid) { display: flex; align-items: center; gap: 10px; }
  .job-list :global(.jtext) { min-width: 150px; }
  .job-list :global(.jname) { font-weight: 800; overflow-wrap: anywhere; }
  /* Too narrow a window scrolls the table rather than cutting its right-hand columns off. */
  .job-list { overflow-x: auto; }
  /* `width: 0; min-width: 100%` keeps a long note from widening the column: it takes the
     width the rest of the row leaves it and ends in an ellipsis. */
  .job-list :global(.jsub) { font-size: 12px; color: var(--ink-2); font-weight: 600; width: 0; min-width: 100%; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .cards { display: none; }

  @media (max-width: 760px) {
    table { display: none; }
    .cards { display: block; }
    .cards :global(.card) { background: var(--card); border: 1.5px solid var(--line); border-radius: 20px; padding: 12px 13px; margin-top: 8px; }
    .cards :global(.card .top) { display: flex; align-items: flex-start; gap: 9px; }
    .cards :global(.card .card-body) { flex: 1; min-width: 0; }
    .cards :global(.card .card-head) { display: flex; align-items: center; gap: 9px; }
    .cards :global(.card .meta) { font-size: 12.5px; color: var(--ink-2); font-weight: 700; margin: 6px 0 0; }
    .cards :global(.grp) { font-size: 11.5px; font-weight: 900; color: var(--ink-3); text-transform: uppercase; letter-spacing: 0.6px; margin: 14px 2px 0; }
  }
</style>
