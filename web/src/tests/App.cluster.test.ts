import { render, fireEvent, waitFor, within } from "@testing-library/svelte";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "../App.svelte";
import * as api from "../lib/api";
import { router } from "../lib/router.svelte";
import type { ClusterMachine } from "../lib/types";
import { job, jobDetail, status } from "./fixtures";

vi.mock("../lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../lib/api")>();
  return { ...actual, getGpu: vi.fn(), getMascot: vi.fn(), getAllJobs: vi.fn(), getSparks: vi.fn() };
});

class FakeEventSource {
  static last: FakeEventSource | null = null;
  onmessage: ((e: MessageEvent) => void) | null = null;
  onerror: ((e: Event) => void) | null = null;
  constructor(public url: string) {
    FakeEventSource.last = this;
  }
  close(): void {}
  emit(data: unknown): void {
    this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(data) }));
  }
}

function machine(name: string, over: Partial<ClusterMachine> = {}): ClusterMachine {
  return {
    name, self: false, url: `http://${name}.example.ts.net:8008`, reachable: true, last_seen: 1000, error: null,
    snapshot: null, cpu: null, modal: null, ...over,
  };
}

// Answers `fetch` from a table of paths; anything else is a 404, as on a pasard without it.
function serve(routes: Record<string, unknown>): ReturnType<typeof vi.fn> {
  const fetchMock = vi.fn(async (url: string) => {
    const path = url.split("?")[0];
    if (!(path in routes)) return new Response(JSON.stringify({ detail: "Not Found" }), { status: 404 });
    return new Response(JSON.stringify(routes[path]), { status: 200 });
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

function rows(): HTMLElement[] {
  return [...document.querySelectorAll<HTMLElement>("table tr.row")];
}

describe("App in a cluster", () => {
  beforeEach(() => {
    vi.mocked(api.getGpu).mockReset().mockResolvedValue({ power_w: [], temp_c: [], util_pct: [] });
    vi.mocked(api.getMascot).mockReset().mockResolvedValue({});
    vi.mocked(api.getAllJobs).mockReset().mockResolvedValue([]);
    vi.mocked(api.getSparks).mockReset().mockResolvedValue({});
    vi.stubGlobal("EventSource", FakeEventSource);
    vi.stubGlobal("confirm", () => true);
    history.pushState({}, "", "/");
    dispatchEvent(new PopStateEvent("popstate"));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("keeps two machines' job 12 apart and sends an action on spark·12 to spark", async () => {
    const mine = job({ id: 12, name: "mini-twelve", state: "running", start_time: 900 });
    const theirs = job({ id: 12, name: "spark-twelve", state: "running", start_time: 900 });
    const fetchMock = serve({
      "/api/cluster": {
        self: "mini",
        machines: [
          machine("mini", { self: true, url: null }),
          machine("spark", { snapshot: { status: status(), jobs: [theirs], cloud: null } }),
        ],
      },
      "/api/machines/spark/jobs/12": jobDetail({ id: 12, name: "spark-twelve", state: "running", start_time: 900 }),
      "/api/machines/spark/jobs/12/cancel": {},
    });

    render(App);
    FakeEventSource.last!.emit({ status: status(), jobs: [mine] });
    await waitFor(() => expect(rows()).toHaveLength(2));
    expect(rows().map((r) => r.textContent)).toEqual(
      expect.arrayContaining([expect.stringContaining("mini-twelve"), expect.stringContaining("spark-twelve")]),
    );

    await fireEvent.click(rows().find((r) => r.textContent!.includes("spark-twelve"))!);
    expect(router.route).toEqual({ name: "job", id: 12, machine: "spark" });
    const drawer = document.querySelector<HTMLElement>(".drawer")!;
    const cancel = await within(drawer).findByRole("button", { name: "cancel" });
    await fireEvent.click(cancel);
    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith("/api/machines/spark/jobs/12/cancel", expect.objectContaining({ method: "POST" })),
    );
    expect(fetchMock.mock.calls.map(([u]) => u)).not.toContain("/api/jobs/12/cancel");
  });

  it("stays a single-machine page when /api/cluster is not there", async () => {
    const fetchMock = serve({});
    render(App);
    FakeEventSource.last!.emit({ status: status(), jobs: [job({ id: 12, name: "alone", state: "running", start_time: 900 })] });
    await waitFor(() => expect(fetchMock.mock.calls.map(([u]) => u)).toContain("/api/cluster?peers_only=true"));
    await waitFor(() => expect(rows()).toHaveLength(1));
    expect(document.querySelector(".mtag")).toBeNull();
    expect(document.querySelector(".machine")).toBeNull();

    await fireEvent.click(rows()[0]);
    expect(router.route).toEqual({ name: "job", id: 12 });
    expect(location.pathname).toBe("/jobs/12");
  });

  it("lists an unreachable peer's running job with its last state, not as failed", async () => {
    serve({
      "/api/cluster": {
        self: "mini",
        machines: [
          machine("mini", { self: true, url: null }),
          machine("spare", {
            reachable: false, error: "timed out",
            snapshot: { status: status(), jobs: [job({ id: 5, name: "far-away", state: "running", start_time: 900 })], cloud: null },
          }),
        ],
      },
    });
    render(App);
    FakeEventSource.last!.emit({ status: status(), jobs: [] });
    await waitFor(() => expect(rows()).toHaveLength(1));
    const row = rows()[0];
    expect(row.classList.contains("stale")).toBe(true);
    expect(row.querySelector(".s-running")).not.toBeNull();
    expect(row.querySelector(".s-failed")).toBeNull();
  });
});
