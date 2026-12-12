import { render, screen, fireEvent, waitFor } from "@testing-library/svelte";
import { beforeEach, describe, expect, it, vi } from "vitest";
import Timeline from "../components/Timeline.svelte";
import * as api from "../lib/api";
import { jobColor } from "../lib/colors";
import { GIB, job, NOW } from "./fixtures";
import { cloudJob } from "./fixtures/cloud";

vi.mock("../lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../lib/api")>()),
  getJobsBetween: vi.fn(),
}));

// jsdom has no PointerEvent; a MouseEvent carrying the pointer fields is enough here.
if (!("PointerEvent" in globalThis)) {
  class PointerEvent extends MouseEvent {
    pointerId: number;
    pointerType: string;
    constructor(type: string, init: PointerEventInit = {}) {
      super(type, init);
      this.pointerId = init.pointerId ?? 0;
      this.pointerType = init.pointerType ?? "mouse";
    }
  }
  vi.stubGlobal("PointerEvent", PointerEvent);
}

beforeEach(() => {
  vi.mocked(api.getJobsBetween).mockReset().mockResolvedValue([]);
});

describe("Timeline", () => {
  it("renders blocks as buttons that open the job", async () => {
    const onopen = vi.fn();
    render(Timeline, { jobs: [job({ id: 42, name: "llama", state: "running", limit: 30 * GIB, spans: [[NOW - 600, null, null]], projected: [[NOW - 600, NOW + 600]] })], pool: 105 * GIB, now: NOW, onopen });
    const b = screen.getByRole("button", { name: /#42 llama/ });
    await fireEvent.click(b);
    await fireEvent.keyDown(b, { key: "Enter" });
    expect(onopen).toHaveBeenCalledTimes(2);
    expect(onopen).toHaveBeenCalledWith(42);
  });
  it("leaves cloud jobs off the chart: they hold none of this machine's memory", () => {
    const spans: [number, number | null, null][] = [[NOW - 600, null, null]];
    const local = job({ id: 42, name: "llama", state: "running", limit: 30 * GIB, spans, projected: [[NOW - 600, NOW + 600]] });
    const cloud = job({ id: 43, name: "far-away", state: "running", limit: 105 * GIB, spans, projected: [[NOW - 600, NOW + 600]], cloud: cloudJob() });
    render(Timeline, { jobs: [local, cloud], pool: 105 * GIB, now: NOW, onopen: () => {} });
    expect(screen.getByRole("button", { name: /#42 llama/ })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /#43 far-away, running until/ })).toBeNull();
    // It gets a lane of its own under the chart instead.
    expect(screen.getByRole("button", { name: /#43 far-away on modal-a/ })).toBeInTheDocument();
  });
  it("shows an empty state", () => {
    render(Timeline, { jobs: [], pool: 105 * GIB, now: NOW, onopen: () => {} });
    expect(screen.getByText("Nothing scheduled.")).toBeInTheDocument();
  });

  it("fades blocks the given dim predicate matches, and leaves the rest alone", () => {
    const kept = job({ id: 42, name: "keep", state: "running", spans: [[NOW - 600, null, null]], projected: [[NOW - 600, NOW + 600]] });
    const faded = job({ id: 43, name: "fade", state: "running", spans: [[NOW - 600, null, null]], projected: [[NOW - 600, NOW + 600]] });
    const cpu = job({ ...faded, id: -1, name: "build",
      cpu: { slot: 0, position: null, threads: 1, cpu_pct: null, est_kind: null, starts: null, blocked: null } });
    render(Timeline, { jobs: [kept, faded, cpu], pool: 105 * GIB, now: NOW, onopen: () => {}, dim: (j) => j.id !== 42 });
    expect(screen.getByRole("button", { name: /#42 keep/ })).not.toHaveClass("dimmed");
    expect(screen.getByRole("button", { name: /#43 fade/ })).toHaveClass("dimmed");
    expect(screen.getByRole("button", { name: /#c1 build/ })).toHaveClass("dimmed");
  });

  it("clips a block's label so long names can't spill into neighbouring blocks", () => {
    const { container } = render(Timeline, {
      jobs: [job({ id: 42, name: "llama-sft-lr3e-5-a-very-long-experiment-name", state: "running", limit: 30 * GIB, spans: [[NOW - 600, null, null]], projected: [[NOW - 600, NOW + 600]] })],
      pool: 105 * GIB,
      now: NOW,
      onopen: () => {},
    });
    const text = container.querySelector("text.blklabel");
    expect(text).not.toBeNull();
    const clipPath = text!.getAttribute("clip-path");
    expect(clipPath).toMatch(/^url\(#.+\)$/);
    const id = clipPath!.slice("url(#".length, -1);
    expect(container.querySelector(`clipPath#${id}`)).not.toBeNull();
  });

  it("activates a block with the Space key too", async () => {
    const onopen = vi.fn();
    render(Timeline, { jobs: [job({ id: 42, name: "llama", state: "running", limit: 30 * GIB, spans: [[NOW - 600, null, null]], projected: [[NOW - 600, NOW + 600]] })], pool: 105 * GIB, now: NOW, onopen });
    const b = screen.getByRole("button", { name: /#42 llama/ });
    await fireEvent.keyDown(b, { key: " " });
    expect(onopen).toHaveBeenCalledWith(42);
  });

  it("pans back, shows the range, and returns with now", async () => {
    render(Timeline, { jobs: [], pool: 105 * GIB, now: NOW, onopen: () => {} });
    expect(screen.queryByRole("button", { name: "now" })).toBeNull();
    await fireEvent.keyDown(window, { key: "a" });
    await fireEvent.keyUp(window, { key: "a" });
    expect(screen.getByText(/12:47 – 18:17/)).toBeInTheDocument();
    expect(screen.getByText("Nothing ran in this window.")).toBeInTheDocument();
    await fireEvent.click(screen.getByRole("button", { name: "now" }));
    expect(screen.getByText("memory over time")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "now" })).toBeNull();
  });

  it("fetches older jobs when the window reaches past the live snapshot", async () => {
    const old = job({ id: 7, name: "old-sweep", state: "completed", spans: [[NOW - 5 * 86400, NOW - 5 * 86400 + 7200, "completed"]] });
    vi.mocked(api.getJobsBetween).mockResolvedValue([old]);
    render(Timeline, { jobs: [], pool: 105 * GIB, now: NOW, onopen: () => {} });
    await fireEvent.click(screen.getByRole("button", { name: "1d" }));
    expect(api.getJobsBetween).not.toHaveBeenCalled();
    await fireEvent.click(screen.getByRole("button", { name: "1w" }));
    expect(screen.getByRole("button", { name: "1w" })).toHaveAttribute("aria-pressed", "true");
    await waitFor(() => expect(api.getJobsBetween).toHaveBeenCalledTimes(1));
    const [since, until] = vi.mocked(api.getJobsBetween).mock.calls[0];
    expect(since).toBeLessThanOrEqual(NOW - 6 * 86400);
    expect(until).toBeGreaterThanOrEqual(NOW);
    expect(await screen.findByRole("button", { name: /#7 old-sweep, ran Sep 16/ })).toBeInTheDocument();
  });

  it("prefers the live copy of a job over its fetched one", async () => {
    const live = job({ id: 9, name: "fresh", state: "running", spans: [[NOW - 600, null, null]], projected: [[NOW - 600, NOW + 600]] });
    vi.mocked(api.getJobsBetween).mockResolvedValue([{ ...live, name: "stale" }]);
    render(Timeline, { jobs: [live], pool: 105 * GIB, now: NOW, onopen: () => {} });
    await fireEvent.click(screen.getByRole("button", { name: "1w" }));
    await waitFor(() => expect(api.getJobsBetween).toHaveBeenCalled());
    expect(screen.getByRole("button", { name: /#9 fresh/ })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /stale/ })).toBeNull();
  });

  it("A and D move the window; W/S zoom", async () => {
    render(Timeline, { jobs: [], pool: 105 * GIB, now: NOW, onopen: () => {} });
    await fireEvent.keyDown(window, { key: "a" });
    await fireEvent.keyUp(window, { key: "a" });
    // a tap moves 0.8 × 5.5h / 30 = 8.8 min earlier: 12:56 → 12:47
    expect(screen.getByText(/12:47 – 18:17/)).toBeInTheDocument();
    await fireEvent.keyDown(window, { key: "W" });
    await fireEvent.keyUp(window, { key: "W" });
    expect(screen.queryByText(/12:47 – 18:17/)).toBeNull();
  });

  it("zooms with a two-finger pinch", async () => {
    const { container } = render(Timeline, { jobs: [], pool: 105 * GIB, now: NOW, onopen: () => {} });
    const svg = container.querySelector("svg.tl")!;
    const touch = (id: number, clientX: number) => ({ pointerId: id, pointerType: "touch", clientX, button: 0 });
    await fireEvent.pointerDown(svg, touch(1, 244));
    await fireEvent.pointerDown(svg, touch(2, 544));
    await fireEvent.pointerMove(svg, touch(1, 94));
    await fireEvent.pointerMove(svg, touch(2, 694));
    await fireEvent.pointerUp(svg, touch(1, 94));
    await fireEvent.pointerUp(svg, touch(2, 694));
    // spreading the fingers to twice as far apart halves the 5.5h window around their midpoint
    const [a, b] = screen.getByText(/\d\d:\d\d – \d\d:\d\d/).textContent!.match(/\d\d:\d\d/g)!
      .map((m) => Number(m.slice(0, 2)) * 60 + Number(m.slice(3)));
    expect(b - a).toBeGreaterThanOrEqual(164);
    expect(b - a).toBeLessThanOrEqual(166);
  });

  it("gives a finished block a muted version of the job's colour instead of the old gray", () => {
    render(Timeline, {
      jobs: [job({ id: 42, name: "llama", state: "completed", spans: [[NOW - 3600, NOW - 1800, "completed"]] })],
      pool: 105 * GIB,
      now: NOW,
      onopen: () => {},
    });
    const block = screen.getByRole("button", { name: /#42 llama, ran/ });
    const rect = block.querySelector("rect")!;
    const c = jobColor({ id: 42, tags: [] });
    expect(rect.getAttribute("fill")).toBe(`${c}17`);
    expect(rect.getAttribute("stroke")).toBe(`${c}66`);
    expect(rect.getAttribute("fill")).not.toBe("#f2edf0");
    expect(rect.getAttribute("stroke")).not.toBe("#e4d9df");
    // no left stripe on finished blocks, unlike running/projected ones (the clipPath's own
    // rect doesn't count — it's nested a level deeper)
    expect(block.querySelectorAll(":scope > rect").length).toBe(1);
  });

  it("ignores the keys while typing or while a dialog is open", async () => {
    render(Timeline, { jobs: [], pool: 105 * GIB, now: NOW, onopen: () => {} });
    const input = document.createElement("input");
    document.body.appendChild(input);
    await fireEvent.keyDown(input, { key: "d" });
    const dialog = document.createElement("div");
    dialog.setAttribute("aria-modal", "true");
    document.body.appendChild(dialog);
    await fireEvent.keyDown(window, { key: "d" });
    await fireEvent.keyDown(window, { key: "d", ctrlKey: true });
    expect(screen.getByText("memory over time")).toBeInTheDocument();
    input.remove();
    dialog.remove();
  });
});

describe("Timeline cloud lanes", () => {
  const running = job({ id: 43, name: "far-away", state: "running", tags: ["sft"], spans: [[NOW - 1800, null, null]], cloud: cloudJob({ target: "modal-b", owner: "Second Owner", approved_seconds: 3600, phase: "running", job_spent: 2.5 }) });
  const paused = job({ id: 44, name: "resumed", state: "running", spans: [[NOW - 5000, NOW - 4000, "preempted"], [NOW - 1200, null, null]], cloud: cloudJob({ approved_seconds: 3600 }) });
  const waiting = job({ id: 45, name: "not-yet", state: "awaiting", cloud: cloudJob() });

  it("draws a lane per unmapped target under the chart, one bar per attempt, and opens the job on click", async () => {
    const onopen = vi.fn();
    const { container } = render(Timeline, { jobs: [running, paused, waiting], pool: 105 * GIB, now: NOW, onopen });
    const lanes = [...container.querySelectorAll("svg.tl g.lane")];
    expect(lanes.map((l) => l.getAttribute("data-lane"))).toEqual(["modal-a", "modal-b"]);
    expect(lanes[1].textContent).toContain("modal-b");
    expect(lanes[1].textContent).not.toContain("Second");
    expect(screen.getAllByRole("button", { name: /#44 resumed on modal-a/ })).toHaveLength(2);
    expect(screen.queryByRole("button", { name: /#45 not-yet/ })).toBeNull();

    // The lanes sit below the memory chart's own plot, inside the same svg.
    const svg = container.querySelector("svg.tl") as SVGSVGElement;
    const chartHeight = 220;
    expect(parseFloat(svg.style.height)).toBeGreaterThan(chartHeight);
    const bar = screen.getByRole("button", { name: /#43 far-away on modal-b, running since/ });
    const rects = bar.querySelectorAll("rect");
    for (const r of rects) expect(Number(r.getAttribute("y"))).toBeGreaterThan(chartHeight);
    // Solid to now, dashed to the end of its approved window, in the job's tag colour.
    expect(rects[0].getAttribute("stroke-dasharray")).toBe("5 3");
    expect(rects[1].getAttribute("fill")).toBe(`${jobColor(running)}2e`);

    await fireEvent.click(bar);
    expect(onopen).toHaveBeenCalledWith(43);
    await fireEvent.keyDown(bar, { key: "Enter" });
    expect(onopen).toHaveBeenCalledTimes(2);
  });

  it("combines clickable Pasar attempts and external Modal jobs with their accounts and times", async () => {
    const onopen = vi.fn();
    const holder = { name: "far-away", project: "demo", since: NOW - 1800 };
    const modal = {
      accounts: [{ name: "shared", aliases: [], targets: ["modal-b"], limit: 10, waiters: [],
        holders: [{ ...holder, source: "pasar:modal-b", pasar_job_id: 43 }, { ...holder, source: "external" }] }],
      history: [{ ...holder, source: "demo", account: "old", run: "R-1", since: NOW - 3600, ended_at: NOW - 1800 }],
    };
    const { container } = render(Timeline, { jobs: [running], modal, pool: 105 * GIB, now: NOW, onopen,
      dimModal: (m) => !m.run });
    expect(screen.queryByText("Nothing scheduled.")).toBeNull();
    expect(container.querySelectorAll("g.lane")).toHaveLength(1);
    const lane = container.querySelector('g[data-lane="Modal"]')!;
    expect(lane.querySelector(".lanename")).toHaveTextContent("Modal · 2 running · 0 queued");
    const leases = lane.querySelectorAll("g.mblk");
    expect(leases).toHaveLength(2);
    const [past, live] = leases;
    expect(past.querySelector("title")).toHaveTextContent("far-away · R-1 · demo Modal · old · ended · 13:26–13:56");
    expect(past.querySelector(".lanelabel.past")).toHaveTextContent("far-away · R-1");
    expect(live.querySelector("title")).toHaveTextContent(/external.*Modal · shared · running since 13:56/);
    expect(past).not.toHaveClass("dimmed");
    expect(live).toHaveClass("dimmed");
    expect(past.querySelector("rect")!.getAttribute("stroke")).toBe(`${live.querySelector("rect")!.getAttribute("stroke")}66`);
    const bar = screen.getByRole("button", { name: /#43 far-away on Modal · shared/ });
    expect(bar.querySelector('[stroke-dasharray="5 3"]')).toBeInTheDocument();
    await fireEvent.click(bar);
    expect(onopen).toHaveBeenCalledWith(43);
  });

  it("shows the job, account, state and cost on hover", async () => {
    render(Timeline, { jobs: [running], pool: 105 * GIB, now: NOW, onopen: () => {} });
    await fireEvent.mouseMove(screen.getByRole("button", { name: /#43 far-away/ }), { clientX: 100, clientY: 300 });
    const tip = document.querySelector(".tip") as HTMLElement;
    expect(tip.textContent).toContain("#43 far-away");
    expect(tip.textContent).toContain("H100 on modal-b");
    expect(tip.textContent).not.toContain("Second");
    expect(tip.textContent).toContain("running");
    expect(tip.textContent).toContain("$2.50 spent or held");
  });

  it("has no lanes when no cloud attempt is in view", () => {
    const { container } = render(Timeline, { jobs: [waiting, job({ id: 1, state: "running", spans: [[NOW - 600, null, null]], projected: [[NOW - 600, NOW + 600]] })], pool: 105 * GIB, now: NOW, onopen: () => {} });
    expect(container.querySelector("g.lane")).toBeNull();
    expect((container.querySelector("svg.tl") as SVGSVGElement).style.height).toBe("220px");
  });
});
