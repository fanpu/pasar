import { render } from "@testing-library/svelte";
import { afterEach, describe, expect, it } from "vitest";
import JobSprite from "../components/JobSprite.svelte";
import { mascot } from "../lib/mascot.svelte";
import { job } from "./fixtures";

describe("JobSprite", () => {
  afterEach(() => {
    mascot.manifest = {};
  });

  it("renders the sprite at the manifest's URL when the job's kind/state has one", () => {
    mascot.manifest = { jobs: { local: { running: ["/mascot/jobs/local-running.png"] }, cloud: {} } };
    const { container } = render(JobSprite, { job: job({ id: 1, state: "running" }) });
    const img = container.querySelector<HTMLImageElement>("img");
    expect(img).not.toBeNull();
    expect(img!.src).toContain("/mascot/jobs/local-running.png");
    expect(img!.alt).toBe("");
    expect(container.querySelector('[role="img"]')?.getAttribute("aria-label")).toBe("local job, running");
  });

  it("renders nothing when the manifest has no job sprites at all", () => {
    mascot.manifest = {};
    const { container } = render(JobSprite, { job: job({ id: 1, state: "running" }) });
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector('[role="img"]')).toBeNull();
  });

  it("renders nothing when the job's kind has sprites but none the fallback chain reaches", () => {
    mascot.manifest = { jobs: { local: {}, cloud: { running: ["/mascot/jobs/cloud-running.png"] } } };
    const { container } = render(JobSprite, { job: job({ id: 1, state: "running" }) });
    expect(container.querySelector("img")).toBeNull();
  });

  it("keeps the sheet URL shared while a Modal run moves through the queue and history", async () => {
    const sheet = "/mascot/sheet-1.png";
    const frame = (index: number) => [sheet + "#grid=4,3," + index];
    mascot.manifest = { jobs: { local: {}, cloud: {
      queued: frame(0), running: frame(6), completed: frame(11), idle: frame(4),
    } } };
    const row = { name: "train", project: "demo", account: "a", source: "launcher", since: 100 };
    const { container, rerender } = render(JobSprite, { job: { ...row, position: 1 } });
    const image = () => container.querySelector("img")!;
    expect(image().getAttribute("src")).toBe(sheet);
    expect(image().style.left).toBe("0%");
    await rerender({ job: row });
    expect(image().style.left).toBe("-200%");
    expect(image().style.top).toBe("-100%");
    await rerender({ job: { ...row, ended_at: 200 } });
    expect(image().style.left).toBe("0%");
    await rerender({ job: { ...row, ended_at: 200, state: "completed" } });
    expect(image().getAttribute("src")).toBe(sheet);
    expect(image().style.left).toBe("-300%");
    expect(image().style.top).toBe("-200%");
  });
});
