<script lang="ts">
  // All frames in a sheet share one image URL, even across different job states.
  let { src, size, class: className }: { src: string; size?: number; class?: string } = $props();
  const grid = $derived(/#grid=(\d+),(\d+),(\d+)$/.exec(src));
  const dimension = $derived(size ? size + "px" : "100%");
</script>

{#if grid}
  {@const cols = Number(grid[1])}
  {@const rows = Number(grid[2])}
  {@const index = Number(grid[3])}
  <span class="frame" aria-hidden="true" style:width={dimension} style:height={dimension}>
    <img class={className} src={src.slice(0, grid.index)} alt="" decoding="async"
      style:width={cols * 100 + "%"} style:height={rows * 100 + "%"}
      style:left={-(index % cols) * 100 + "%"} style:top={-Math.floor(index / cols) * 100 + "%"} />
  </span>
{:else}
  <img class={className} {src} alt="" decoding="async" style:width={dimension} style:height={dimension} />
{/if}

<style>
  img, .frame { display: block; flex: none; }
  img { object-fit: contain; }
  .frame { position: relative; overflow: hidden; mix-blend-mode: multiply; }
  .frame img { position: absolute; max-width: none; object-fit: fill; }
</style>
