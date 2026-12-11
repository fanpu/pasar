<script lang="ts">
  import { reasonLabel } from "../lib/format";
  import type { JobView } from "../lib/types";

  type Props = { job: JobView; state?: never } | { job?: never; state: "queued" | "running" };
  let { job, state }: Props = $props();

  const ICONS: Record<JobView["state"], string> = {
    running: "●", queued: "◷", stopping: "◐", completed: "✓", failed: "✕", cancelled: "–",
    awaiting: "◔",
  };

  const text = $derived.by(() => {
    if (!job) return state;
    switch (job.state) {
      case "running":
        return "running";
      case "stopping":
        if (job.stop_requested === "preempt") return "preempting";
        if (job.stop_requested === "cancel") return "cancelling";
        return "stopping";
      case "queued":
        return job.preemptions > 0 ? `queued · preempted ×${job.preemptions}` : "queued";
      case "completed":
        return "completed";
      case "failed":
        return reasonLabel(job.reason) || "failed";
      case "cancelled":
        return "cancelled";
      case "awaiting":
        return "awaiting your OK";
      default:
        return job.state;
    }
  });
  const kind = $derived((job?.state ?? state)!);
</script>

<span class="pill s-{kind}"><span class="ic" aria-hidden="true">{ICONS[kind]}</span>{text}</span>
