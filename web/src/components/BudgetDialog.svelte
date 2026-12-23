<script lang="ts">
  import * as api from "../lib/api";
  import { leftOn, money } from "../lib/cloud";
  import type { CloudTarget } from "../lib/types";
  import Modal from "./Modal.svelte";

  interface Props {
    targets: CloudTarget[];
    // Whether this machine already has a budget passcode; the first budget chooses it.
    passcodeSet: boolean;
    onclose: () => void;
    ondone?: (message: string) => void;
    machine?: string | null;
  }
  let { targets, passcodeSet, onclose, ondone = () => {}, machine = null }: Props = $props();

  const DAY = 86400;
  const ENDS: [string, number | null][] = [["in 1 day", DAY], ["in 3 days", 3 * DAY], ["in 1 week", 7 * DAY],
    ["in 2 weeks", 14 * DAY], ["never", null]];

  const usable = $derived(targets.filter((t) => t.configured));
  let name = $state("");
  let amount = $state<number | null>(null);
  let picked = $state<string[]>([]);
  let ends = $state(2);
  let passcode = $state("");
  let busy = $state(false);
  let error = $state<string | null>(null);

  const accounts = $derived(usable.length === 1 ? [usable[0].name] : picked);
  const left = $derived(usable.filter((t) => accounts.includes(t.name)).reduce((sum, t) => sum + leftOn(t), 0));
  const ready = $derived(name.trim() !== "" && amount !== null && amount > 0 && accounts.length > 0 && passcode !== "");

  function leave(): void {
    if (!busy) onclose();
  }

  async function create(e: SubmitEvent): Promise<void> {
    e.preventDefault();
    if (busy || !ready || amount === null) return;
    busy = true;
    error = null;
    try {
      const made = await api.createBudget(
        { name, amount, targets: accounts, expires_in: ENDS[ends][1], passcode }, ...api.via(machine));
      ondone(`Budget ${made.name} is ready · ${money(made.amount)}`);
      onclose();
    } catch (err) {
      error = err instanceof Error ? err.message : String(err);
    } finally {
      busy = false;
    }
  }
</script>

<Modal title="New budget" onclose={leave}>
  <form onsubmit={create}>
    <p class="mnote">Jobs submitted with this budget launch without asking you, as long as the most they could cost still fits.</p>
    <label>Name <input type="text" bind:value={name} maxlength="40" autocapitalize="none" autocomplete="off" placeholder="optimizer-sweep" /></label>
    <label>Dollars <input type="number" bind:value={amount} min="0.01" step="0.01" inputmode="decimal" placeholder="50" /></label>
    <fieldset>
      <legend>Draws from</legend>
      {#each usable as t (t.name)}
        <label class="acct">
          {#if usable.length > 1}<input type="checkbox" value={t.name} bind:group={picked} />{/if}
          <span>{t.name}</span><span class="dim">{money(leftOn(t))} left</span>
        </label>
      {/each}
    </fieldset>
    <label>Ends
      <select bind:value={ends}>{#each ENDS as [text], i (text)}<option value={i}>{text}</option>{/each}</select>
    </label>
    <label>{passcodeSet ? "Passcode" : "Choose a passcode"}
      <input type="password" bind:value={passcode} autocomplete="off" />
    </label>
    {#if !passcodeSet}<p class="mnote">At least 6 characters. Every later budget on this machine asks for it, so agents can't create their own.</p>{/if}
    {#if accounts.length > 0 && amount !== null && amount > left}
      <p class="mnote warn">{accounts.length === 1 ? "That account has" : "Those accounts have"} {money(left)} left, so jobs will wait once that is gone.</p>
    {/if}
    {#if error}<p class="err" role="alert">{error}</p>{/if}
    <div class="macts">
      <button class="btn" type="button" disabled={busy} onclick={leave}>Cancel</button>
      <button class="btn primary" type="submit" disabled={busy || !ready}>{amount ? `Allow up to ${money(amount)}` : "Create"}</button>
    </div>
  </form>
</Modal>

<style>
  form { display: flex; flex-direction: column; gap: 10px; max-height: 75vh; overflow-y: auto; }
  label { display: flex; align-items: center; justify-content: space-between; gap: 12px; font-size: 13px; font-weight: 800; }
  input:not([type="checkbox"]), select { width: 58%; min-width: 0; font: inherit; font-size: 16px; font-weight: 700; color: var(--ink);
    padding: 7px 10px; border: 1.5px solid var(--line); border-radius: 10px; background: var(--card); }
  fieldset { border: 1.5px solid var(--line-2); border-radius: 12px; margin: 0; padding: 4px 12px 8px; }
  legend { font-size: 13px; font-weight: 800; padding: 0 4px; }
  .acct { justify-content: flex-start; min-height: 32px; }
  .acct span:nth-of-type(1) { overflow-wrap: anywhere; }
  .acct .dim { margin-left: auto; white-space: nowrap; }
  .mnote { font-size: 12.5px; color: var(--ink-2); font-weight: 700; margin: 0; line-height: 1.5; }
  .mnote.warn { color: var(--stop); }
  .err { color: var(--fail); font-weight: 800; font-size: 12.5px; margin: 0; }
  .macts { display: flex; gap: 8px; margin-top: 4px; }
  .macts .btn { flex: 1; }
  .macts .btn.primary { flex: 2; white-space: nowrap; }
  .btn:disabled { opacity: .6; cursor: default; }
</style>
