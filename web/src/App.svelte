<script lang="ts">
  import { onMount, tick, untrack } from "svelte";
  import { Live } from "./lib/live.svelte";
  import { jobPath, router } from "./lib/router.svelte";
  import { mood, latestTemp, type MascotState } from "./lib/mood";
  import { mascot } from "./lib/mascot.svelte";
  import { transitions, type Transition } from "./lib/transitions";
  import { AllJobs } from "./lib/alljobs.svelte";
  import { Sparks } from "./lib/sparks.svelte";
  import {
    effectiveSort, filterToSearch, isActive, knownValues, matches, matchesModal, parseFilter, sortJobs, stateCounts,
    type Filter,
  } from "./lib/jobfilter";
  import Header from "./components/Header.svelte";
  import Banner from "./components/Banner.svelte";
  import Maintenance from "./components/Maintenance.svelte";
  import Tiles from "./components/Tiles.svelte";
  import CloudCard from "./components/CloudCard.svelte";
  import Timeline from "./components/Timeline.svelte";
  import JobTable from "./components/JobTable.svelte";
  import Toast from "./components/Toast.svelte";
  import JobPanel from "./components/JobPanel.svelte";
  import QueueJobPanel from "./components/QueueJobPanel.svelte";
  import { currentCpu, currentModal, type ModalRow, type QueueRow } from "./lib/queuejobs";
  import JobForm from "./components/JobForm.svelte";
  import Peek from "./components/Peek.svelte";
  import ModalQueue from "./components/ModalQueue.svelte";
  import { getCluster, getCpu, getGpu, getModalQueue, getSparks, via } from "./lib/api";
  import { jobKey, mergeModal, onMachine } from "./lib/cluster";
  import { cpuJobs, isCpuJob } from "./lib/cpujobs";
  import { hm } from "./lib/format";
  import { QueuePoll } from "./lib/queuepoll.svelte";
  import type {
    ClusterSnapshot, CpuSnapshot, GpuSeries, JobDetail, JobSpark, JobView, ModalQueueSnapshot, Snapshot, StatusView,
  } from "./lib/types";

  const live = new Live();
  const cpu = new QueuePoll<CpuSnapshot>(getCpu);
  const modal = new QueuePoll<ModalQueueSnapshot>(getModalQueue);

  // Other machines in a cluster (docs/cluster.md). This machine's own state still comes from its
  // stream and polls above; peers come from `/api/cluster`. A pasard without a cluster (404) or
  // with no peers is a cluster of one, and the page is exactly the single-machine one.
  const clusterPoll = new QueuePoll<ClusterSnapshot | null>(getCluster, true, 2000);
  $effect(() => {
    if (clusterPoll.updated !== null && (clusterPoll.snapshot?.machines.length ?? 0) < 2) clusterPoll.stop();
  });
  const cluster = $derived(clusterPoll.snapshot !== null && clusterPoll.snapshot.machines.length > 1 ? clusterPoll.snapshot : null);
  const selfName = $derived(cluster?.self ?? null);
  function own(jobs: JobView[]): JobView[] {
    return selfName ? onMachine(jobs, selfName, false, false) : jobs;
  }
  // Peers' GPU power, temperature and use, read through this machine like their jobs.
  const peerGpu = new QueuePoll<Record<string, GpuSeries>>(async () => {
    const names = (cluster?.machines ?? []).filter((m) => !m.self && m.reachable && m.snapshot && m.snapshot.status.local_gpu !== false).map((m) => m.name);
    const got = await Promise.allSettled(names.map((n) => getGpu(30, n)));
    return Object.fromEntries(names.flatMap((n, i) => {
      const g = got[i];
      return g.status === "fulfilled" ? [[n, g.value]] : [];
    }));
  }, true, 15000);
  let peerGpuStarted = false;
  $effect(() => {
    if (cluster && !peerGpuStarted) {
      peerGpuStarted = true;
      void peerGpu.refresh();
    }
  });
  let peerCpuHistory = $state.raw<Record<string, [number, number][]>>({});
  $effect(() => {
    const c = cluster;
    if (!c) return;
    const t = Date.now() / 1000;
    untrack(() => {
      const next = { ...peerCpuHistory };
      for (const m of c.machines) {
        const pct = m.cpu?.host?.cpu_pct;
        if (m.self || !m.reachable || pct === null || pct === undefined) continue;
        next[m.name] = [...(next[m.name] ?? []).filter(([at]) => at > t - 600), [t, pct]];
      }
      peerCpuHistory = next;
    });
  });
  // A cloud scheduler has a native job stream even if the machine has no local GPU.
  const scheduler = $derived(cpu.snapshot?.gpu_dashboard ?? true);
  function gpuStatus(status?: StatusView | null): StatusView | null {
    return status?.local_gpu === false ? null : status ?? null;
  }
  const localGpu = $derived(gpuStatus(live.snapshot?.status));
  $effect(() => {
    if (!scheduler) live.stop();
  });
  // CPU jobs are ordinary jobs on the dashboard: they go through the same tiles, schedule and
  // table. Pasar learns of them from the CPU pool, so they're polled rather than streamed.
  const now = $derived(live.snapshot?.status.now ?? (cpu.snapshot, clusterPoll.snapshot, Date.now() / 1000));
  const cpuList = $derived(cpuJobs(cpu.snapshot, now));
  // Released leases have no exit status. List them separately from confirmed successes.
  const cpuActive = $derived(cpuList.filter((j) => j.state !== "completed"));
  let cpuHistory = $state.raw<[number, number][]>([]);
  $effect(() => {
    const pct = cpu.snapshot?.host?.cpu_pct;
    if (pct === null || pct === undefined) return;
    const t = Date.now() / 1000;
    untrack(() => { cpuHistory = [...cpuHistory.filter(([at]) => at > t - 600), [t, pct]]; });
  });
  interface MachineView {
    name: string; self: boolean; reachable: boolean; lastSeen: number | null; ready: boolean;
    status: StatusView | null; gpu: GpuSeries | null; cpu: CpuSnapshot | null; cpuHistory: [number, number][];
    jobs: JobView[]; cpuJobs: JobView[]; cloud: Snapshot["cloud"]; modal: ModalQueueSnapshot | null;
  }
  // Every machine in the cluster, self first; empty outside one. An unreachable peer keeps its
  // last state, and its jobs are marked stale rather than failed.
  const machines = $derived.by((): MachineView[] => {
    if (!cluster) return [];
    return cluster.machines.map((m): MachineView => {
      if (m.self) {
        return {
          name: m.name, self: true, reachable: true, lastSeen: null, ready: live.snapshot !== null || !scheduler,
          status: live.snapshot?.status ?? null, gpu: live.gpu, cpu: cpu.snapshot, cpuHistory,
          jobs: own(live.snapshot?.jobs ?? []), cpuJobs: own(cpuList), cloud: live.snapshot?.cloud ?? null, modal: modal.snapshot,
        };
      }
      const stale = !m.reachable;
      return {
        name: m.name, self: false, reachable: m.reachable, lastSeen: m.last_seen, ready: true,
        status: m.snapshot?.status ?? null, gpu: peerGpu.snapshot?.[m.name] ?? null, cpu: m.cpu,
        cpuHistory: peerCpuHistory[m.name] ?? [],
        jobs: onMachine(m.snapshot?.jobs ?? [], m.name, true, stale),
        cpuJobs: onMachine(cpuJobs(m.cpu, now), m.name, true, stale),
        cloud: m.snapshot?.cloud ?? null, modal: m.modal,
      };
    });
  });
  const peerJobs = $derived(machines.filter((m) => !m.self).flatMap((m) => [...m.jobs, ...m.cpuJobs]));
  const peerActive = $derived(peerJobs.filter((j) => !(j.cpu && j.state === "completed")));
  // What the header and title count: an unreachable peer's last state is not known to be current.
  const peerCounted = $derived(peerActive.filter((j) => !j.stale));
  const modalMerged = $derived(cluster ? mergeModal(machines.map((m) => ({ machine: m.name, snapshot: m.modal }))) : undefined);

  const allJobs = new AllJobs();
  // Keyed by `jobKey`; in a cluster each machine's sparklines are read from that machine.
  const sparks = new Sparks<string>({ fetchSparks: sparksFor });
  async function sparksFor(keys: string[]): Promise<Record<string, JobSpark>> {
    const byMachine = new Map<string, number[]>();
    for (const k of keys) {
      const i = k.lastIndexOf(":");
      const machine = i < 0 ? "" : k.slice(0, i);
      byMachine.set(machine, [...(byMachine.get(machine) ?? []), Number(k.slice(i + 1))]);
    }
    const out: Record<string, JobSpark> = {};
    await Promise.all([...byMachine].map(async ([machine, ids]) => {
      const got = await getSparks(ids.sort((a, b) => a - b), ...via(machine !== selfName ? machine : null));
      for (const [id, spark] of Object.entries(got)) out[machine ? `${machine}:${id}` : id] = spark;
    }));
    return out;
  }

  // The filter lives in the URL (see router.svelte.ts) so back/forward and bookmarks work, and it
  // survives opening a job. While it's active, the full job history (past and present) is kept
  // fresh in `allJobs`; the table and schedule chart both read from it via `source`.
  const filter = $derived(parseFilter(router.search));
  const filterActive = $derived(isActive(filter));
  // `untrack` around the call: `allJobs.update` reads and (via #overlay) writes `allJobs.jobs`,
  // so without this the effect would depend on its own write and re-trigger itself every tick —
  // it should only re-run when the filter's active-ness or the live snapshot itself changes.
  $effect(() => {
    const liveJobs = live.snapshot?.jobs ?? [];
    const active = filterActive && scheduler;
    untrack(() => allJobs.update(active, liveJobs));
  });
  // While a filter is active, `source` is the (kept-fresh) all-jobs cache: the table, counts and
  // total need the full history, not just the live snapshot's ~24h window. Once cleared, there's
  // no reason to keep reading the cache — it stops being refreshed the instant `filterActive`
  // goes false (see `allJobs.update` above), so it would otherwise go stale (e.g. a job finishing
  // wouldn't update the "running" chip's count).
  const source = $derived([
    ...own(filterActive ? (allJobs.jobs ?? live.snapshot?.jobs ?? []) : (live.snapshot?.jobs ?? [])),
    ...own(cpuActive),
    ...peerActive,
  ]);
  const finishedCpu = $derived([...own(cpuList), ...peerJobs].filter((j) =>
    j.cpu && j.end_time !== null && j.start_time !== null && (!filterActive || matches(j, filter)),
  ).sort((a, b) => b.end_time! - a.end_time!));
  const filterCounts = $derived(stateCounts(source, filter));
  // The "+ tag"/"+ submitter" dropdowns list every value ever seen, so they read from the live
  // snapshot *and* the cache (when it's been loaded) regardless of whether the filter is active
  // right now — unlike `source`, they shouldn't go blank (or lose history) just because the
  // filter was cleared.
  const knownSource = $derived.by(() => {
    const liveJobs = live.snapshot?.jobs ?? [];
    const cache = allJobs.jobs;
    if (cache === null) return [...liveJobs, ...peerJobs];
    const liveIds = new Set(liveJobs.map((j) => j.id));
    return [...liveJobs, ...cache.filter((j) => !liveIds.has(j.id)), ...peerJobs];
  });
  const filterKnown = $derived(knownValues(knownSource));
  // The user's own custom peek image, if they've dropped one in — never a built-in.
  const peekImage = $derived((mascot.manifest.peek as string[] | undefined)?.[0] ?? null);
  const tableJobs = $derived(
    filterActive ? sortJobs(source.filter((j) => matches(j, filter)), effectiveSort(filter)) : source,
  );
  // Row sparklines follow whatever's actually on screen, so filtering to a sweep fetches that
  // sweep's curves. `untrack` for the same reason as `allJobs.update` above: the call writes the
  // store's own state, and the effect must only re-run when the visible rows change.
  $effect(() => {
    const keys = tableJobs.filter((j) => !isCpuJob(j) && !j.stale).map(jobKey);
    untrack(() => sparks.update(keys));
  });

  function setFilter(f: Filter, replace = false): void {
    router.setSearch(filterToSearch(f), replace);
  }
  // Filters by the tag and navigates back to "/" (closing the panel) in a single history push —
  // two separate router calls (setFilter then router.go) would each push their own entry, so one
  // click would need two Backs to undo.
  function addTagFilter(tag: string): void {
    const next = filter.tags.includes(tag) ? filter : { ...filter, tags: [...filter.tags, tag] };
    router.go(`/${filterToSearch(next)}`);
  }

  let showSubmit = $state(false);
  let restartWith = $state<JobDetail | null>(null);
  // The peer that owns the job being restarted, or null for this machine's.
  let restartPeer = $state<string | null>(null);

  function afterFormDone(newJob: JobView): void {
    router.go(`/jobs/${newJob.id}`);
  }

  let recent = $state<Transition | null>(null);
  let bounceKey = $state(0);

  interface ToastItem {
    message: string;
    image: string;
  }
  let toastQueue = $state<ToastItem[]>([]);
  let toast = $state<ToastItem | null>(null);
  let toastTimer: ReturnType<typeof setTimeout> | null = null;

  function advanceToast(): void {
    if (toast !== null || toastQueue.length === 0) return;
    const [next, ...rest] = toastQueue;
    toast = next;
    toastQueue = rest;
    toastTimer = setTimeout(() => {
      toast = null;
      advanceToast();
    }, 2800);
  }

  function enqueueToast(message: string, imageState: MascotState): void {
    const item: ToastItem = { message, image: mascot.pick(imageState) };
    const grown = [...toastQueue, item];
    toastQueue = grown.length > 5 ? grown.slice(grown.length - 5) : grown;
    advanceToast();
  }

  function toastFor(t: Transition): { message: string; image: MascotState } | null {
    switch (t.kind) {
      case "started":
        return { message: `#${t.job.id} ${t.job.name} started!`, image: "start" };
      case "completed":
        return { message: `#${t.job.id} finished!`, image: "done" };
      case "failed":
        return { message: `#${t.job.id} crashed`, image: "failed" };
      case "oom":
        return { message: `#${t.job.id} ran out of memory`, image: "oom" };
      case "lost":
        return { message: `#${t.job.id} went missing`, image: "confused" };
      case "preempted":
        return { message: `#${t.job.id} was preempted`, image: "preempted" };
      case "cancelled":
        return null;
    }
  }

  function handleSnapshot(prev: Snapshot | null, next: Snapshot): void {
    const trs = transitions(prev?.jobs ?? null, next.jobs, next.status.now);
    const meaningful = trs.filter((t) => t.kind !== "started" && t.kind !== "cancelled");
    if (meaningful.length > 0) recent = meaningful[meaningful.length - 1];
    for (const t of trs) {
      const info = toastFor(t);
      if (info === null) continue;
      enqueueToast(info.message, info.image);
      if (t.kind === "started") bounceKey += 1;
    }
  }

  const cpuMood = $derived.by(() => {
    const first = cpuActive.find((j) => j.state === "queued" && j.cpu?.position === 1);
    // In a cluster the count covers every machine.
    const running = [...cpuActive, ...peerCounted].filter((j) => j.state === "running").length;
    const state: MascotState = cpu.failed ? "hmm" : first ? "waiting" : running ? "busy" : "idle";
    const say = cpu.snapshot ? `${running} job${running === 1 ? "" : "s"} running` : "Connecting…";
    const sub = first ? `next up: ${first.name}` : cluster ? `across ${cluster.machines.length} machines` : "no GPU on this host";
    return { state, say, sub, banner: null };
  });

  const currentMood = $derived(!scheduler ? cpuMood :
    mood({
      status: live.snapshot?.status ?? null,
      jobs: cluster || live.snapshot?.status.local_gpu === false
        ? [...(live.snapshot?.jobs ?? []), ...cpuActive, ...peerCounted] : (live.snapshot?.jobs ?? []),
      tempC: latestTemp(live.gpu),
      recent,
      now: live.snapshot?.status.now ?? Date.now() / 1000,
    }),
  );

  let headerImage = $state(mascot.pick("thinking"));
  // Keyed on the mood state *and* whether the mascot manifest has loaded: without `mascot.loaded`
  // here, a snapshot arriving before mascot.load() resolves would pick (and then keep) the
  // built-in art for the current state, never re-picking once the user's own mascot art is ready.
  let lastMoodKey: string | null = null;
  $effect(() => {
    const key = `${currentMood.state}:${mascot.loaded}`;
    if (key !== lastMoodKey) {
      lastMoodKey = key;
      headerImage = mascot.pick(currentMood.state);
    }
  });

  $effect(() => {
    const jobs = [...(live.snapshot?.jobs ?? []), ...cpuActive, ...peerCounted];
    const r = jobs.filter((j) => j.state === "running").length;
    const q = jobs.filter((j) => j.state === "queued").length;
    document.title = `pasar · ${r} running, ${q} queued`;
  });

  // Queue jobs use the host's lease or ticket identity. Only native Pasar jobs have a GPU route.
  let selection = $state.raw<QueueRow | null>(null);
  let trigger: HTMLElement | SVGElement | null;
  function openQueue(row: QueueRow) {
    const target = document.activeElement;
    trigger = target instanceof HTMLElement || target instanceof SVGElement ? target : null;
    selection = row;
  }
  async function closeQueue() {
    selection = null;
    await tick();
    trigger?.focus({ preventScroll: true });
  }
  function cpuRows(machine?: string) {
    return (machine ? machines.find((m) => m.name === machine)?.cpu : cpu.snapshot)?.jobs ?? [];
  }
  const current = $derived.by(() => {
    if (!selection) return null;
    if (!("id" in selection)) return currentModal(selection, modalMerged ?? modal.snapshot);
    const row = currentCpu(selection, cpuRows(selection.machine));
    return row && { ...row, machine: selection.machine };
  });
  function openModal(row: ModalRow): void {
    if (row.pasar_job_id !== undefined) openJob(row.pasar_job_id, row.machine);
    else openQueue(row);
  }

  // `machine` comes only in a cluster; this machine's jobs keep `/jobs/<id>`.
  function openJob(id: number, machine?: string): void {
    if (id < 0) {
      const row = cpuRows(machine).find((j) => j.id === -id);
      if (row) openQueue({ ...row, machine });
    } else if (id > 0) router.go(jobPath(id, machine && machine !== selfName ? machine : null));
  }
  const selectedKey = $derived.by(() => {
    if (router.route.name === "job") {
      return jobKey({ id: router.route.id, machine: router.route.machine ?? selfName ?? undefined });
    }
    const row = current ?? selection;
    return row && "id" in row ? jobKey({ id: -row.id, machine: row.machine }) : null;
  });

  function maintenanceChanged(): void {
    void cpu.refresh();
    void clusterPoll.refresh();
  }

  function openSubmit(): void {
    showSubmit = true;
  }

  onMount(() => {
    const unsubscribe = live.onSnapshot(handleSnapshot);
    live.start();
    void cpu.refresh();
    void modal.refresh();
    void clusterPoll.refresh();
    void mascot.load();
    return () => {
      unsubscribe();
      live.stop();
      cpu.stop();
      modal.stop();
      clusterPoll.stop();
      peerGpu.stop();
      if (toastTimer !== null) clearTimeout(toastTimer);
    };
  });
</script>

<div class="wrap" inert={selection !== null}>
  <Header mood={currentMood} image={headerImage} {bounceKey} onsubmit={localGpu ? openSubmit : undefined} />
  <Banner banner={currentMood.banner} connected={live.connected || !scheduler} hasConnectedOnce={live.snapshot !== null} />

  {#if cluster}
    {#each machines as m (m.name)}
      {#if m.ready}
        <section class="machine" class:down={!m.reachable}>
          <div class="mname">
            <b>{m.name}</b>
            {#if m.cpu?.maintenance != null}<span class="mtag">maintenance</span>{/if}
            {#if !m.reachable}<span class="small faint">{m.lastSeen === null ? "never reached" : `last seen ${hm(m.lastSeen)}`}</span>{/if}
          </div>
          <div class="mbody">
            {#if m.cpu && m.cpu.maintenance !== undefined}
              <Maintenance name={m.name} peer={m.self ? null : m.name} since={m.cpu.maintenance} reachable={m.reachable}
                jobs={[...m.jobs, ...m.cpuJobs]} onchanged={maintenanceChanged} />
            {/if}
            <div class="mtiles">
            <Tiles status={gpuStatus(m.status)} modal={m.modal} jobs={[...m.jobs, ...m.cpuJobs]} gpu={m.gpu} cpu={m.cpu} cpuHistory={m.cpuHistory} />
            </div>
          </div>
        </section>
      {/if}
    {/each}
    {#each machines as m (m.name)}
      {#if m.cloud && m.status}
        <CloudCard
          cloud={m.cloud}
          jobs={m.jobs}
          now={m.status.now}
          machine={m.name}
          peer={!m.self}
          onopen={(id) => openJob(id, m.name)}
          onnotice={(message) => enqueueToast(message, "happy")}
        />
      {/if}
    {/each}
    <ModalQueue onopen={openModal} poll={modal} snapshot={modalMerged} />
  {:else}
  {#if cpu.snapshot && cpu.snapshot.maintenance !== undefined}
    <Maintenance name="this machine" peer={null} since={cpu.snapshot.maintenance}
      jobs={[...(live.snapshot?.jobs ?? []), ...cpuList]} onchanged={maintenanceChanged} />
  {/if}
  {#if live.snapshot || !scheduler}
    <Tiles status={localGpu} jobs={[...(live.snapshot?.jobs ?? []), ...cpuList]} gpu={live.gpu}
      cpu={cpu.snapshot} {cpuHistory} modal={modal.snapshot} />
  {/if}
  {#if live.snapshot?.cloud}
    <CloudCard
      cloud={live.snapshot.cloud}
      jobs={live.snapshot.jobs}
      now={live.snapshot.status.now}
      onopen={openJob}
      onnotice={(message) => enqueueToast(message, "happy")}
    />
  {/if}
  <ModalQueue onopen={openModal} poll={modal} />
  {/if}
  {#if live.snapshot || !scheduler}
    <Timeline
      jobs={cluster ? machines.flatMap((m) => [...m.jobs, ...m.cpuJobs]) : [...(live.snapshot?.jobs ?? []), ...cpuList]}
      machines={cluster ? machines.map((m) => ({
        name: m.name, self: m.self, pool: gpuStatus(m.status)?.pool ?? null, cpuSlots: m.cpu?.capacity?.max_jobs ?? 0,
      })) : undefined}
      pool={live.snapshot?.status.pool ?? 0}
      {now}
      cpuSlots={cpu.snapshot?.capacity?.max_jobs ?? 0}
      modal={cluster ? modalMerged : modal.snapshot}
      gpuChart={localGpu !== null}
      jobHistory={live.snapshot !== null}
      onopen={openJob}
      onmodal={openModal}
      dimModal={filterActive || cluster ? (j) => machines.some((m) => m.name === j.machine && !m.reachable)
        || (filterActive && !matchesModal(j, filter)) : undefined}
      dim={filterActive || cluster ? (j) => !!j.stale || (filterActive && !matches(j, filter)) : undefined}
    />
    <JobTable
      jobs={tableJobs}
      pool={live.snapshot?.status.pool ?? 0}
      {now}
      selected={selectedKey}
      {finishedCpu}
      onopen={openJob}
      {filter}
      total={source.length}
      counts={filterCounts}
      known={filterKnown}
      sourceJobs={source}
      sparks={sparks.data}
      machines={cluster ? machines.map((m) => m.name) : undefined}
      onfilter={setFilter}
    />
  {/if}

  {#if router.route.name === "job"}
    {@const jobId = router.route.id}
    {@const peer = router.route.machine ?? null}
    {@const on = peer ? machines.find((m) => m.name === peer) : undefined}
    {@const status = peer ? (on?.status ?? null) : (live.snapshot?.status ?? null)}
    {@const jobs = peer ? (on?.jobs ?? []) : (live.snapshot?.jobs ?? [])}
    {#key peer ?? ""}
      <JobPanel
        id={jobId}
        machine={peer ?? selfName}
        peer={peer !== null}
        live={jobs.find((j) => j.id === jobId) ?? null}
        now={status?.now ?? Date.now() / 1000}
        grafanaUrl={gpuStatus(status)?.grafana_url ?? null}
        localGpu={status?.local_gpu !== false}
        {jobs}
        onfilter={addTagFilter}
        onclose={() => router.go("/")}
        onrestartwith={(job) => { restartWith = job; restartPeer = peer; }}
      />
    {/key}
  {/if}

  {#if showSubmit}
    <JobForm mode="submit" onclose={() => (showSubmit = false)} ondone={afterFormDone} />
  {/if}
  {#if restartWith}
    <JobForm mode="restart" job={restartWith} machine={restartPeer} onclose={() => (restartWith = null)}
      ondone={(j) => router.go(jobPath(j.id, restartPeer))} />
  {/if}
</div>
{#if selection}
  {#key selection}
    <QueueJobPanel job={current ?? selection} {now}
      stale={!current || machines.some((m) => m.name === selection?.machine && !m.reachable)}
      peer={selection.machine && selection.machine !== selfName ? selection.machine : null}
      onclose={closeQueue} />
  {/key}
{/if}
<Toast message={toast?.message ?? null} image={toast?.image ?? ""} />
<Peek src={peekImage} />

<style>
  /* One row of tiles per machine in a cluster, named at the left. */
  .machine { display: grid; grid-template-columns: 78px minmax(0, 1fr); gap: 10px; align-items: start; }
  .mname { margin-top: 26px; display: flex; flex-direction: column; gap: 2px; font-weight: 900; overflow-wrap: anywhere; }
  .mtag { align-self: flex-start; font-size: 10.5px; padding: 1px 6px; border-radius: 99px; background: var(--stop-bg); color: #8a5a12; white-space: nowrap; }
  .machine.down .mtiles { opacity: .45; filter: grayscale(1); }
  @media (max-width: 760px) {
    .machine { grid-template-columns: 1fr; gap: 0; }
    .mname { margin-top: 8px; flex-direction: row; align-items: baseline; gap: 8px; }
  }
</style>
