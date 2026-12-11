<script lang="ts">
  interface Segment { label: string; color: string; percent: number }
  let { segments }: { segments: Segment[] } = $props();
</script>

<div class="pool" aria-hidden="true">
  {#each segments as part}
    <i style:width={part.percent + "%"} style:background={part.color}></i>
  {/each}
</div>
<div class="poolkey">
  {#each segments as part}
    <span><i style:background={part.color}></i>{part.label}</span>
  {/each}
  <span><i style="background: #f6eef2"></i>free</span>
</div>

<style>
  .pool { display: flex; gap: 2px; height: 12px; margin-top: 8px; border-radius: 99px; overflow: hidden; background: #f6eef2; }
  .pool i { height: 100%; }
  .pool i:first-child { border-radius: 99px 0 0 99px; }
  .poolkey { display: flex; gap: 10px; margin-top: 6px; font-size: 11.5px; font-weight: 700; color: var(--ink-2); flex-wrap: wrap; }
  .poolkey i { display: inline-block; width: 8px; height: 8px; border-radius: 3px; margin-right: 4px; }
</style>
