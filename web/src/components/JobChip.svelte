<script lang="ts">
  import { jobColor } from "../lib/colors";
  import { jobLabel } from "../lib/cpujobs";

  interface Props {
    id: number;
    tags?: string[];
    // In a cluster, the machine that owns the job; the chip then reads "spark·12".
    machine?: string;
    compact?: boolean;
  }
  let { id, tags = [], machine, compact = false }: Props = $props();

  const color = $derived(jobColor({ id, tags, machine }));
</script>

<div class="chip" class:wide={machine} class:compact title={compact ? jobLabel(id, machine) : undefined} style="background: {color}22; color: {color}; box-shadow: inset 0 0 0 2px {color}">{jobLabel(id, compact ? undefined : machine)}</div>

<style>
  .wide { width: auto; min-width: 34px; padding: 0 9px; white-space: nowrap; }
  .compact { width: auto; min-width: 34px; padding: 0 5px; }
</style>
