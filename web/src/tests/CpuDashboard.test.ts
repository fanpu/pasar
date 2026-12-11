import { render, screen, fireEvent, within } from "@testing-library/svelte";
import { afterEach, describe, expect, it, vi } from "vitest";
import CpuDashboard from "../CpuDashboard.svelte";
import type { CpuSnapshot } from "../lib/types";

const pool: CpuSnapshot = {
  gpu_dashboard: true,
  capacity: { max_jobs: 3, threads_per_job: 2 },
  holders: [{ slot: 0, name: "Build index", run: "build-1", project: "Search" }],
  waiters: [
    { position: 1, limit: 1, name: "Pack results", run: null, project: null },
    { position: 2, limit: 3, name: null, run: "audit-2", project: null },
    { position: 3, limit: 2, name: null, run: null, project: null },
  ],
};

function response(snapshot: CpuSnapshot) {
  return new Response(JSON.stringify(snapshot));
}

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("CPU dashboard", () => {
  it("shows the configured pool, running slot and FIFO positions after loading", async () => {
    let finish!: (response: Response) => void;
    const fetcher = vi.fn((_url: string) => new Promise<Response>((resolve) => { finish = resolve; }));
    vi.stubGlobal("fetch", fetcher);
    render(CpuDashboard);
    expect(screen.getByRole("status")).toHaveTextContent("Reading the CPU queue");
    finish(response(pool));

    expect(await screen.findByRole("list", { name: "Occupied slots" })).toHaveTextContent("slot 0 Build index Search · build-1");
    const waiting = screen.getByRole("list", { name: "Jobs in ticket order" });
    const rows = within(waiting).getAllByRole("listitem");
    expect(rows[0]).toHaveTextContent("#1 Pack results Needs an empty pool");
    expect(rows[1]).toHaveTextContent("#2 audit-2 Eligible below 3 occupied slots");
    expect(rows[2]).toHaveTextContent("#3 Unlabelled job Eligible below 2 occupied slots");
    expect(screen.getByText("2 free")).toBeInTheDocument();
    expect(screen.getByText("Threads per job").parentNode).toHaveTextContent("2");
    expect(screen.getByRole("link", { name: "GPU" })).toHaveAttribute("href", "/");
    expect(screen.getByRole("link", { name: "CPU" })).toHaveAttribute("aria-current", "page");
    expect(fetcher.mock.calls.map((call) => call[0])).toEqual(["/api/cpu"]);
  });

  it("keeps the last snapshot on failure and replaces it on manual refresh", async () => {
    const fetcher = vi.fn().mockResolvedValueOnce(response(pool))
      .mockResolvedValueOnce(new Response(null, { status: 503 }))
      .mockResolvedValueOnce(response({ capacity: null, gpu_dashboard: false, holders: [], waiters: [] }));
    vi.stubGlobal("fetch", fetcher);
    render(CpuDashboard);
    await screen.findByText("Build index");
    await fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Showing the last update");
    expect(screen.getByText("Build index")).toBeInTheDocument();
    await fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(await screen.findByText("No pool ceiling configured")).toBeInTheDocument();
    expect(screen.getByText("No jobs are using a slot.")).toBeInTheDocument();
    expect(screen.getByText("No jobs are waiting for a slot.")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("link", { name: "GPU" })).toBeNull();
  });

  it("recovers from initial failure on the next poll and stops polling when closed", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const fetcher = vi.fn().mockRejectedValueOnce(new Error("offline")).mockResolvedValueOnce(response(pool));
    vi.stubGlobal("fetch", fetcher);
    const { unmount } = render(CpuDashboard);
    await vi.advanceTimersByTimeAsync(0);
    expect(screen.getByRole("alert")).toHaveTextContent("CPU queue unavailable");
    await vi.advanceTimersByTimeAsync(5000);
    expect(screen.getByText("Build index")).toBeInTheDocument();
    expect(fetcher).toHaveBeenCalledTimes(2);
    unmount();
    await vi.advanceTimersByTimeAsync(10_000);
    expect(fetcher).toHaveBeenCalledTimes(2);
  });
});
