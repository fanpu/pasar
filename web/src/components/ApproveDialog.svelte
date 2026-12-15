<script lang="ts">
  import * as api from "../lib/api";
  import { gpuOn, money, runTimeHow } from "../lib/cloud";
  import { dur } from "../lib/format";
  import type { CloudTarget, JobView } from "../lib/types";
  import Modal from "./Modal.svelte";

  interface Props {
    job: JobView;
    // The target the job runs on, for its GPU's memory and live rate; `null` if no longer listed.
    target: CloudTarget | null;
    // Give a *running* job more time (`?extend=1`) rather than approve an awaiting one.
    extend?: boolean;
    // Why the job can't be acted on any more (it left the list this dialog was opened from), or
    // null while it still can.
    gone?: string | null;
    onclose: () => void;
    // Called once the server has agreed, with a line fit for a toast.
    ondone?: (message: string) => void;
    // The cluster peer that owns the job, approved through this machine.
    machine?: string | null;
  }
  let { job, target, extend = false, gone = null, onclose, ondone = () => {}, machine = null }: Props = $props();

  // Every job handed to this dialog is a cloud job; the fallback only keeps the types honest.
  const c = $derived(job.cloud!);
  const gpu = $derived(gpuOn(target, c.gpu));
  const capLeft = $derived(c.job_cap === null ? null : Math.max(0, c.job_cap - c.job_spent));

  // Raising the job's own --max-cost, when that is what binds (or the server said so). The most
  // it can go to is what the job cap leaves this attempt: an extension's own reservation is
  // already in `job_spent`, so it counts back in.
  let serverNeeds = $state<number | null>(null);
  let edited = $state<number | null>(null);
  const raiseShown = $derived(c.max_cost !== null && (c.user_capped || serverNeeds !== null));
  const raiseMax = $derived(capLeft === null ? null : capLeft + (extend ? (c.max_cost ?? 0) : 0));
  const suggested = $derived.by(() => {
    if (c.max_cost === null) return null;
    let need = serverNeeds;
    if (need === null && c.approved_seconds) {
      const secs = extend ? (c.needs_more_time === null ? null : c.approved_seconds + c.needs_more_time * 1.1) : c.full_seconds;
      if (secs !== null) need = (c.max_cost * secs) / c.approved_seconds;
    }
    if (need === null) return c.max_cost;
    need = Math.ceil(need * 100) / 100;
    return Math.max(c.max_cost, raiseMax === null ? need : Math.min(need, Math.floor(raiseMax * 100) / 100));
  });
  // A first approval approves at the submitter's own --max-cost unless the field is edited: the
  // raise is offered beside it, not made for them. Prefilled only where it is needed to go on
  // at all: an extension, or once the server has said the current figure is too little.
  const prefilled = $derived(extend || serverNeeds !== null);
  const raiseTo = $derived(edited ?? (prefilled ? suggested : c.max_cost));
  const hint = $derived(!prefilled && edited === null && suggested !== null && c.max_cost !== null
    && suggested > c.max_cost + 0.005 ? suggested : null);
  // `suggested` stops at what the job cap allows, which may buy less than the full window.
  const hintText = $derived.by(() => {
    if (hint === null) return "";
    const full = c.full_seconds !== null && c.approved_seconds && c.max_cost !== null
      ? Math.ceil((c.max_cost * c.full_seconds) / c.approved_seconds * 100) / 100 : null;
    if (full !== null && hint < full - 0.005) return `raise to ${money(hint)}, the most the job cap allows`;
    return `raise to ${money(hint)} for the full ${c.full_seconds === null ? "run time" : dur(c.full_seconds)}`;
  });
  const raise = $derived.by(() => {
    if (!raiseShown || raiseTo === null || c.max_cost === null || !(raiseTo > c.max_cost + 0.005)) return null;
    return raiseMax === null ? raiseTo : Math.min(raiseTo, raiseMax);
  });

  const title = $derived(extend ? `Give #${job.id} ${job.name} more time?` : `Approve #${job.id} ${job.name}?`);
  const label = $derived.by(() => {
    if (raise !== null) return `Raise to ${money(raise)} · ${extend ? "give more time" : "approve"}`;
    // `job_spent` already holds this attempt's reservation, so what is left under the cap is the
    // most an extension can add; without a cap there's no ceiling to show, and no extension.
    if (extend) return capLeft === null ? "Give more time" : `Give more time · up to ${money(capLeft)} more`;
    return c.max_cost === null ? "Approve" : `Approve · up to ${money(c.max_cost)}`;
  });

  // Nothing may be approved without its worst case on the button: a price that couldn't be had
  // (the rate cache's last fetch failed, say) would otherwise approve at one nobody saw, and an
  // extension with no cap to measure it against has no worst case at all.
  const unpriced = $derived(extend ? capLeft === null : c.max_cost === null);

  let busy = $state(false);
  let error = $state<string | null>(null);

  // Escape, the scrim, ✕ and Cancel all come through here: once the request is out, the dialog
  // stays until the server answers, so its outcome (or refusal) is never lost.
  function leave(): void {
    if (busy) return;
    onclose();
  }

  async function confirm(): Promise<void> {
    if (busy || unpriced || gone) return;
    busy = true;
    error = null;
    try {
      // The toast says what the daemon agreed to, from its answer, not what this dialog showed.
      // The account it showed goes with the yes: if the job has moved to another since, the
      // daemon refuses rather than spend somebody else's credit.
      const after = machine
        ? await api.approve(job.id, extend, c.target, raise ?? undefined, machine)
        : raise === null
          ? await api.approve(job.id, extend, c.target)
          : await api.approve(job.id, extend, c.target, raise);
      const ceiling = money(after.cloud?.max_cost);
      ondone(extend ? `#${job.id} got more time · up to ${ceiling}` : `#${job.id} approved · up to ${ceiling}`);
      onclose();
    } catch (e) {
      error = e instanceof Error ? e.message : String(e);
      const m = /would need \$([\d.]+).*--max-cost/.exec(error);
      if (m) {
        serverNeeds = parseFloat(m[1]);
        edited = null;
      }
    } finally {
      busy = false;
    }
  }
</script>

<Modal {title} onclose={leave}>
  <div class="kv facts-list">
    <span class="k">GPU</span>
    <span class="v">
      {c.gpu} on {c.target}
      {#if gpu}<span class="dim">({gpu.memory_gb != null ? `${gpu.memory_gb}GB · ` : ""}{money(gpu.hourly_rate)}/hour now)</span>{/if}
    </span>

    {#if extend}
      <span class="k">Approved so far</span>
      <span class="v">{c.approved_seconds === null ? "–" : dur(c.approved_seconds)} of run time, up to {money(c.max_cost)}</span>
      <span class="k">Its pace needs</span>
      <span class="v">{c.needs_more_time === null ? "no more right now" : `about ${dur(c.needs_more_time)} more`}</span>
      <span class="k">New ceiling</span>
      <span class="v">priced at today's rate when you confirm</span>
    {:else}
      <span class="k">Run time</span>
      <span class="v">
        {c.approved_seconds === null ? "–" : dur(c.approved_seconds)}
        <span class="dim">({runTimeHow(c)})</span>
      </span>
      <span class="k">Estimated cost</span>
      <span class="v">{money(c.estimated_cost)}</span>
      <span class="k">This attempt can spend</span>
      <span class="v">{c.max_cost === null ? "can't be priced right now" : `up to ${money(c.max_cost)}`}</span>
    {/if}

    <span class="k">Job cap</span>
    <span class="v">
      {#if c.job_cap === null}
        {money(c.job_spent)} spent · no cap (target not configured)
      {:else}
        {money(c.job_spent)} of {money(c.job_cap)} spent · {money(capLeft)} left
      {/if}
    </span>
  </div>

  {#if extend}
    <p class="mnote">
      The daemon adds a little over what its pace needs and prices it now. It refuses rather than
      go past the job's own --max-cost, the job cap, or the target's budgets.
    </p>
  {:else}
    <p class="mnote">Results it saves come home to pasar's pull directory when it finishes.</p>
  {/if}

  {#if raiseShown}
    <label class="raise">
      Raise this job's --max-cost to $<input type="number" step="0.01" min={c.max_cost} max={raiseMax}
        value={raiseTo} oninput={(e) => { const v = parseFloat(e.currentTarget.value); edited = Number.isFinite(v) ? v : null; }} />
      {#if hint !== null}<span class="dim">({hintText})</span>
      {:else if raiseMax !== null}<span class="dim">(the job cap allows up to {money(raiseMax)})</span>{/if}
    </label>
  {/if}

  {#if gone && !busy}<p class="err" role="status">{gone}</p>{/if}
  {#if error}<p class="err" role="alert">{error}</p>{/if}
  <div class="macts">
    <button class="btn" type="button" disabled={busy} onclick={leave}>Cancel</button>
    <button class="btn primary" type="button" disabled={busy || unpriced || gone !== null} onclick={confirm}>{label}</button>
  </div>
</Modal>

<style>
  .facts-list { grid-template-columns: 150px 1fr; margin-top: 4px; font-size: 13.5px; }
  .facts-list .v { font-weight: 800; }
  .facts-list .v .dim { font-weight: 700; }
  .mnote { font-size: 12.5px; color: var(--ink-2); font-weight: 700; margin: 10px 0 0; line-height: 1.5; }
  .err { color: var(--fail); font-weight: 800; font-size: 12.5px; margin: 10px 0 0; }
  .macts { display: flex; gap: 8px; margin-top: 16px; }
  .macts .btn { flex: 1; }
  /* The worst-case figure reads as one phrase: give it the room rather than wrap it. */
  .macts .btn.primary { flex: 2; white-space: nowrap; }
  .raise { display: block; font-size: 12.5px; font-weight: 800; margin: 10px 0 0; }
  .raise input { width: 6em; font: inherit; }
  .raise .dim { font-weight: 700; color: var(--ink-2); }
  .btn:disabled { opacity: .6; cursor: default; }
</style>
