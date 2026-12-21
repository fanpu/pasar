<script lang="ts">
  import { setMaintenance } from "../lib/api";
  import { dur, hm } from "../lib/format";
  import type { JobView } from "../lib/types";
  import Modal from "./Modal.svelte";

  interface Props {
    // Shown in the text; `peer` is the machine to send the change to, null for this one.
    name: string;
    peer: string | null;
    since: number | null;
    reachable?: boolean;
    jobs: JobView[];
    onchanged: () => void;
  }
  let { name, peer, since, reachable = true, jobs, onchanged }: Props = $props();

  // Cloud jobs don't run on this machine, so they neither hold up a shutdown nor are held.
  const local = $derived(jobs.filter((j) => !j.cloud));
  const running = $derived(local.filter((j) => j.state === "running" || j.state === "stopping"));
  const queued = $derived(local.filter((j) => !j.cpu && j.state === "queued").length);
  const cpuQueued = $derived(local.filter((j) => j.cpu && j.state === "queued").length);
  // CPU jobs often have no estimate, so a time is given only when every running job has one.
  const left = $derived(running.some((j) => j.cpu) ? 0 : Math.max(0, ...running.map((j) => j.remaining)));

  let asking = $state(false);
  let saving = $state(false);
  let error = $state<string | null>(null);

  function count(n: number, what: string): string {
    return `${n} ${what}${n === 1 ? "" : "s"}`;
  }

  async function change(on: boolean): Promise<void> {
    saving = true;
    error = null;
    try {
      await setMaintenance(on, peer);
      asking = false;
      onchanged();
    } catch (e) {
      error = e instanceof Error ? e.message : String(e);
    } finally {
      saving = false;
    }
  }
</script>

{#if since === null}
  {#if reachable}
    <div class="off"><button class="btn" type="button" onclick={() => { error = null; asking = true; }}>Maintenance…</button></div>
  {/if}
{:else}
  <div class="bar" class:safe={reachable && running.length === 0} role="status">
    <div class="text">
      {#if !reachable}
        <b>🔧 {name} is in maintenance and not answering</b>
        <span>Expected if it is switched off. Its queue is saved on its disk.</span>
      {:else if running.length > 0}
        <b>🔧 Maintenance: waiting for {count(running.length, "job")} to finish{left > 0 ? `, about ${dur(left)} left` : ""}</b>
        <span>Nothing new starts. {count(queued, "queued job")} held. On since {hm(since)}.</span>
      {:else}
        <b>✓ Maintenance: no Pasar jobs running, safe to shut down {name}</b>
        <span>{count(queued, "queued job")} held until you end maintenance, also after a reboot. On since {hm(since)}.</span>
      {/if}
      {#if cpuQueued > 0}<span class="warn">{count(cpuQueued, "waiting CPU job")} will be lost if it shuts down.</span>{/if}
      {#if error}<span class="err">{error}</span>{/if}
    </div>
    {#if reachable}<button class="btn" type="button" disabled={saving} onclick={() => change(false)}>End maintenance</button>{/if}
  </div>
{/if}

{#if asking}
  <Modal title={`Put ${name} in maintenance?`} onclose={() => (asking = false)}>
    <p>{running.length ? `${count(running.length, "running job")} will finish${left > 0 ? ` (about ${dur(left)})` : ""}.` : "No jobs are running."}
      Nothing new starts until you end maintenance.</p>
    <p>{count(queued, "queued job")} will be kept in order, also across a reboot.</p>
    {#if cpuQueued > 0}<p class="warn">{count(cpuQueued, "waiting CPU job")} will be held too, but lost if the machine shuts down.</p>{/if}
    {#if error}<p class="err">{error}</p>{/if}
    <div class="acts">
      <button class="btn primary" type="button" disabled={saving} onclick={() => change(true)}>Start maintenance</button>
      <button class="btn" type="button" disabled={saving} onclick={() => (asking = false)}>Cancel</button>
    </div>
  </Modal>
{/if}

<style>
  .off { display: flex; justify-content: flex-end; margin: 12px 0 -8px; }
  .off .btn { font-size: 12.5px; padding: 5px 12px; color: var(--ink-2); }
  .bar {
    display: flex; align-items: center; justify-content: space-between; gap: 12px; margin: 16px 0 0;
    border-radius: 16px; padding: 12px 14px; background: var(--stop-bg); color: #8a5a12; border: 2px solid var(--stop);
  }
  .bar.safe { background: var(--run-bg); color: #1f6e44; border-color: var(--run); }
  .text { display: flex; flex-direction: column; gap: 2px; font-weight: 700; }
  .text b { font-weight: 900; }
  .bar .btn { flex: none; }
  p { margin: 0 0 10px; font-weight: 700; }
  .warn { color: var(--stop); }
  .err { color: var(--fail); font-weight: 800; }
  @media (max-width: 760px) {
    .bar { flex-direction: column; align-items: stretch; }
    .btn { min-height: 44px; }
  }
</style>
