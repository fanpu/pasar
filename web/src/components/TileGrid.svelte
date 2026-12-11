<script lang="ts">
  import type { Snippet } from "svelte";

  let { metrics = 3, children }: { metrics?: number; children: Snippet } = $props();
</script>

<div class="tiles" style:--metrics={metrics}>
  {@render children()}
</div>

<style>
  .tiles { display: grid; grid-template-columns: 2fr repeat(var(--metrics), minmax(0, 1fr)); gap: 12px; margin: 16px 0; }
  @media (max-width: 760px) {
    .tiles { grid-template-columns: repeat(var(--metrics), minmax(0, 1fr)); gap: 8px; }
    .tiles > :global(:first-child) { grid-column: 1 / -1; }
  }
</style>
