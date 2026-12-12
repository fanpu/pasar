<script lang="ts">
  import { money } from "../lib/cloud";
  import { JOB_COLORS } from "../lib/colors";
  import type { ProjectSpend } from "../lib/types";

  let { projects, month, metered, partial }: {
    projects: ProjectSpend[]; month: string; metered: number | null; partial: boolean;
  } = $props();

  let cumulative = $state(false);
  let selected = $state("");
  let inspected = $state<number | null>(null);
  let expanded = $state(false);
  const limit = 7;
  const sum = (values: number[]) => values.reduce((a, b) => a + b, 0);
  const usd = (n: number) => n > 0 && n < 0.005 ? "<$0.01" : money(n);
  const monthName = $derived(new Date(month + "-01T00:00Z").toLocaleString("en-US", { month: "short", timeZone: "UTC" }));

  const rows = $derived(projects.map(({ name, daily }, i) => {
    let total = 0;
    const values = daily.map(v => {
      total += v;
      return cumulative ? total : v;
    });
    return { name, values, total, color: JOB_COLORS[i % JOB_COLORS.length] };
  }));
  const all = $derived(sum(rows.map(r => r.total)));
  const active = $derived(rows.find(r => r.name === selected));
  const more = $derived(rows.slice(limit));
  const other = $derived({
    name: null, color: "#a9b6c9",
    values: projects[0].daily.map((_, i) => sum(more.map(r => r.values[i]))),
    total: sum(more.map(r => r.total)),
  });
  const visible = $derived(active ? [active] : expanded || !more.length ? rows : [...rows.slice(0, limit), other]);
  const days = $derived(projects[0].daily.map((_, i) => sum(visible.map(r => r.values[i]))));
  const day = $derived(inspected !== null && inspected < days.length ? inspected : null);
  const value = (r: typeof rows[number] | typeof other) => day === null ? r.total : r.values[day];
  const dateLabel = (i: number) => (cumulative ? "Through " : "") + monthName + " " + (i + 1);
  // Include both ends of the month even on small screens.
  const ticks = $derived(Array.from({ length: 7 }, (_, i) => Math.round(i * (days.length - 1) / 6)));
  const peak = $derived(Math.max(0.01, ...days));
  // Four equal tick intervals, rounded up to a readable dollar amount.
  const unit = $derived(10 ** Math.floor(Math.log10(peak / 4)));
  const step = $derived(Math.ceil(peak / (4 * unit)) * unit);
  const axis = (n: number) => "$" + n.toFixed(step >= 1 ? 0 : step >= 0.1 ? 1 : step >= 0.01 ? 2 : 3);
</script>

<section aria-label="Spend by project">
  <div class="heading">
    <h4>Spend by project</h4>
    <span class="sub">Metered before credits · UTC</span>
    <div class="mode">
      <button aria-pressed={!cumulative} onclick={() => cumulative = false}>Daily</button>
      <button aria-pressed={cumulative} onclick={() => cumulative = true}>Cumulative</button>
    </div>
  </div>

  <div class="body">
    <div class="plot">
      <div class="readout">
        <strong>{usd(day === null ? active?.total ?? all : days[day])}</strong>
        <span>{day === null ? "Month to date" : dateLabel(day)} · {active?.name ?? "All projects"}</span>
        {#if active}<button class="link" onclick={() => selected = ""}>Show all</button>{/if}
      </div>
      <div class="graph">
        {#each [0, 1, 2, 3, 4] as tick}
          <div class="gridline" style:bottom="{tick * 25}%"><span>{axis(step * tick)}</span></div>
        {/each}
        {#each days as cost, i}
          <button class="column" class:current={i === day}
            aria-label="{dateLabel(i)}, {usd(cost)}"
            onpointerenter={() => inspected = i} onpointerleave={() => inspected = null}
            onfocus={() => inspected = i} onblur={() => inspected = null}
            onclick={() => inspected = i}>
            <span class="bar" style:height="{100 * cost / (step * 4)}%">
              {#each visible as row (row.name)}
                {#if row.values[i] > 0}
                  <i style:background={row.color} style:height="{100 * row.values[i] / cost}%"></i>
                {/if}
              {/each}
            </span>
            {#if ticks.includes(i)}
              <span class="label">{i + 1}</span>
            {/if}
          </button>
        {/each}
      </div>
      <div class="caption">{monthName} · {cumulative ? "Running total through each day" : "Daily spend"}</div>
    </div>
    <div class="legend">
      <div class="row sub"><span>Choose a project</span><span>{day === null ? "Month to date" : dateLabel(day)}</span></div>
      {#each expanded ? rows : rows.slice(0, limit) as row (row.name)}
        <button class="row" aria-pressed={active === row} onclick={() => selected = active === row ? "" : row.name}>
          <i style:background={row.color}></i><span>{row.name}</span><b>{usd(value(row))}</b>
        </button>
      {/each}
      {#if more.length}
        <button class="row link" aria-expanded={expanded} onclick={() => expanded = !expanded}>
          {#if !expanded}<i style:background={other.color}></i>{/if}
          <span>{expanded ? "Show fewer" : `+ ${more.length} more project${more.length === 1 ? "" : "s"}`}</span>
          {#if !expanded}<b>{usd(value(other))}</b>{/if}
        </button>
      {/if}
    </div>
  </div>
  <div class="sub note">
    {#if partial}<b>Some accounts could not be read.</b>{/if}
    {#if metered !== null && metered - all >= 0.005}
      Unassigned charges (such as storage) account for {money(metered - all)} of {money(metered)} metered.
    {:else if metered !== null && all - metered >= 0.005}
      Project charges exceed the account summary by {money(all - metered)}. Reports can update at different times.
    {/if}
  </div>
</section>

<style>
  section { border-top: 1.5px solid var(--line); margin-top: 14px; padding: 14px 2px 0; }
  .heading, .readout, .row, .mode { display: flex; align-items: center; gap: 8px; }
  .heading, .readout { flex-wrap: wrap; }
  h4 { margin: 0; font-size: 15px; font-weight: 900; }
  .sub, .caption, .label, .gridline { color: #786b78; font-size: 12px; }
  button { border: none; background: none; color: inherit; padding: 0; }
  .mode { margin-left: auto; background: #f3f5fa; padding: 3px; gap: 2px; border-radius: 99px; }
  .mode button { padding: 4px 11px; border-radius: inherit; font-weight: 800; }
  .mode button[aria-pressed="true"] { background: white; color: #31699a; box-shadow: 0 1px 4px #37487826; }
  .body { display: grid; grid-template-columns: minmax(0, 1fr) minmax(270px, 31%); gap: 14px 30px; margin-top: 8px; }
  .readout { margin-bottom: 16px; overflow-wrap: anywhere; }
  strong { font-size: 21px; font-weight: 900; }
  .link { text-decoration: none; color: #386f9e; font-weight: 800; }
  .link:hover { text-decoration: underline; }
  .graph { height: 150px; display: flex; position: relative; margin: 0 4px 26px 44px; }
  .gridline { position: absolute; width: 100%; border-top: 1px solid #efe8ed; }
  .gridline span { position: absolute; right: calc(100% + 8px); transform: translateY(-50%); }
  .column { flex: 1; display: flex; align-items: end; justify-content: center; position: relative; }
  .column.current { background: #468ac610; }
  .bar { width: 70%; max-width: 46px; display: flex; flex-direction: column-reverse; overflow: hidden; border-radius: 5px 5px 0 0; }
  .label { position: absolute; top: calc(100% + 4px); }
  .caption { text-align: center; }
  .row { width: 100%; text-align: left; padding: 4px 7px; border-radius: 7px; }
  .row > :last-child { margin-left: auto; flex: none; }
  .row span { overflow-wrap: anywhere; }
  .row i { flex: none; width: 10px; height: 10px; border-radius: 3px; }
  button.row:hover, .row[aria-pressed="true"] { background: #edf4fc; }
  .note { margin-top: 8px; }
  @media (max-width: 760px) {
    .body { grid-template-columns: minmax(0, 1fr); }
    .graph { height: 126px; }
    .row { padding-block: 6px; }
  }
</style>
