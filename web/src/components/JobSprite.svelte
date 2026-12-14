<script lang="ts">
  import { spriteLabel, spriteUrl } from "../lib/jobsprite";
  import { mascot } from "../lib/mascot.svelte";
  import type { SpriteJob } from "../lib/jobsprite";
  import Sprite from "./Sprite.svelte";

  interface Props {
    job: SpriteJob;
    outcome?: "completed" | "failed";
  }
  let { job, outcome }: Props = $props();

  const url = $derived(spriteUrl(mascot.jobSprites, job, outcome));
  const label = $derived(spriteLabel(job, outcome));
</script>

{#if url}
  <span class="jobsprite" role="img" aria-label={label} title={label}>
    <!-- Load eagerly for the table, which has hidden copies of the same icons. -->
    <Sprite src={url} />
  </span>
{/if}

<style>
  /* A fixed box so a job with no sprite (the common case until someone drops files in) leaves
     the row exactly as before, and one that has a sprite never shifts the row while it loads. */
  .jobsprite { display: inline-flex; flex: none; width: 40px; height: 40px; pointer-events: none; }

  @media (max-width: 760px) {
    .jobsprite { width: 32px; height: 32px; }
  }
</style>
