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
  let highlighted = $state("");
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
    const color = JOB_COLORS[i % JOB_COLORS.length];
    const dashed = Math.floor(i / JOB_COLORS.length) % 2 === 1;
    return { name, values, total, color, dashed };
  }));
  const all = $derived(sum(rows.map(r => r.total)));
  const active = $derived(rows.find(r => r.name === selected));
  const more = $derived(rows.slice(limit));
  // Collapsing the legend never combines projects on the plot.
  const visible = $derived(active ? [active] : rows);
  const focus = $derived(!active && visible.find(r => r.name === highlighted));
  const days = $derived(projects[0].daily.map((_, i) => sum(visible.map(r => r.values[i]))));
  const day = $derived(inspected !== null && inspected < days.length ? inspected : null);
  const value = (r: typeof rows[number]) => day === null ? r.total : r.values[day];
  const dateLabel = (i: number) => (cumulative ? "Through " : "") + monthName + " " + (i + 1);
  // Include both ends of the month even on small screens.
  const ticks = $derived(Array.from({ length: 7 }, (_, i) => Math.round(i * (days.length - 1) / 6)));
  const peak = $derived(Math.max(0.01, ...visible.map(r => Math.max(...r.values))));
  // Four equal tick intervals, rounded up to a readable dollar amount.
  const unit = $derived(10 ** Math.floor(Math.log10(peak / 4)));
  const step = $derived(Math.ceil(peak / (4 * unit)) * unit);
  const x = (i: number) => 100 * (i + 0.5) / days.length;
  const y = (v: number) => 100 - 100 * v / (step * 4);
  const marker = $derived(day ?? days.length - 1);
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
        <svg class="lines" viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">
          {#each visible as row (row.name)}
            <polyline points={row.values.map((v, i) => `${x(i)},${y(v)}`).join(" ")}
              stroke={row.color} stroke-dasharray={row.dashed ? "5 4" : undefined}
              class:dim={focus && focus !== row} vector-effect="non-scaling-stroke" />
          {/each}
        </svg>
        {#if day !== null}
          <div class="guide" style:left="{x(day)}%"></div>
        {/if}
        {#each visible as row (row.name)}
          {#if !focus || focus === row}
            <span class="point" style:left="{x(marker)}%" style:top="{y(row.values[marker])}%"
              style:background={row.color}></span>
          {/if}
        {/each}
        {#each days as cost, i}
          <button class="column"
            aria-label="{dateLabel(i)}, {usd(cost)}"
            onpointerenter={() => inspected = i} onpointerleave={() => inspected = null}
            onfocus={() => inspected = i} onblur={() => inspected = null}
            onclick={() => inspected = i}>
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
        <button class="row" aria-pressed={active === row}
          onpointerenter={() => highlighted = row.name} onpointerleave={() => highlighted = ""}
          onfocus={() => highlighted = row.name} onblur={() => highlighted = ""}
          onclick={() => selected = active === row ? "" : row.name}>
          <i class:dashed={row.dashed} style:color={row.color}></i><span>{row.name}</span><b>{usd(value(row))}</b>
        </button>
      {/each}
      {#if more.length}
        <button class="row link" aria-expanded={expanded} onclick={() => expanded = !expanded}>
          <span>{expanded ? "Show fewer" : `+ ${more.length} more project${more.length === 1 ? "" : "s"}`}</span>
          {#if !expanded}<b>{usd(sum(more.map(value)))}</b>{/if}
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
  .graph { height: 174px; display: flex; position: relative; margin: 0 4px 26px 44px; }
  .gridline { position: absolute; width: 100%; border-top: 1px solid #efe8ed; }
  .gridline span { position: absolute; right: calc(100% + 8px); transform: translateY(-50%); }
  .column { flex: 1; display: flex; align-items: end; justify-content: center; position: relative; }
  .lines { position: absolute; inset: 0; width: 100%; height: 100%; overflow: visible; }
  polyline { fill: none; stroke-width: 2.4; stroke-linecap: round; stroke-linejoin: round; }
  .dim { opacity: 0.12; }
  .guide { position: absolute; top: 0; bottom: 0; border-left: 1px dashed #94899a; }
  .point { position: absolute; width: 8px; height: 8px; border-radius: 50%; border: 1px solid white; transform: translate(-50%, -50%); }
  .label { position: absolute; top: calc(100% + 4px); }
  .caption { text-align: center; }
  .row { width: 100%; text-align: left; padding: 4px 7px; border-radius: 7px; }
  .row > :last-child { margin-left: auto; flex: none; }
  .row span { overflow-wrap: anywhere; }
  .row i { flex: none; width: 17px; border-top: 3px solid; }
  .row i.dashed { border-top-style: dashed; }
  button.row:hover, .row[aria-pressed="true"] { background: #edf4fc; }
  .note { margin-top: 8px; }
  @media (max-width: 760px) {
    .body { grid-template-columns: minmax(0, 1fr); }
    .graph { height: 146px; }
    .row { padding-block: 6px; }
  }
</style>
