<script lang="ts">
  import type { Snippet } from "svelte";

  interface Props {
    label: string;
    aside?: string;
    faintAside?: boolean;
    value: string | number;
    unit?: string;
    children?: Snippet;
  }
  let { label, aside, faintAside = false, value, unit, children }: Props = $props();
</script>

<div class="tile">
  <div class="l"><span>{label}</span>{#if aside}<span class:faint={faintAside}>{aside}</span>{/if}</div>
  <div class="n">{value}{#if unit}<span> {unit}</span>{/if}</div>
  {@render children?.()}
</div>

<style>
  .tile { background: var(--card); border: 1.5px solid var(--line); border-radius: var(--r); padding: 12px 15px; box-shadow: var(--shadow); min-width: 0; }
  .l { font-size: 12px; font-weight: 800; color: var(--ink-2); display: flex; justify-content: space-between; gap: 4px; }
  .n { font-size: 26px; font-weight: 900; letter-spacing: -.3px; line-height: 1.15; }
  .n span { font-size: 14px; color: var(--ink-2); font-weight: 800; }
  @media (max-width: 760px) {
    .tile { padding: 10px 11px; }
    .n { font-size: 20px; }
    .l .faint { display: none; }
  }
</style>
