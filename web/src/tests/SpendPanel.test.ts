import { fireEvent, render, screen } from "@testing-library/svelte";
import { describe, expect, it, vi } from "vitest";
import SpendPanel from "../components/SpendPanel.svelte";
import ModalQueue from "../components/ModalQueue.svelte";
import * as api from "../lib/api";
import { QueuePoll } from "../lib/queuepoll.svelte";
import type { ModalQueueSnapshot, SpendSnapshot } from "../lib/types";

const spend: SpendSnapshot = {
  status: "fresh", link: null, month: "2026-01", as_of: 1,
  accounts: [{ name: "workspace", provider: "modal", aliases: [], error: false, metered: 15, billed: 0,
    credits_used: 15, credits_spend_limit: 30 }],
};
const projects = [{ name: "blue", daily: [4, 0, 2] }, { name: "red", daily: [1, 3, 0] }];
const button = (name: string) => screen.getByRole("button", { name });

describe("Spend by project", () => {
  it("keeps the account view for tracker files without project history", async () => {
    render(SpendPanel, { spend, now: 2 });
    await fireEvent.click(screen.getByRole("button", { name: /Spend/ }));
    expect(screen.getByRole("table", { name: "Monthly spend" })).toBeInTheDocument();
    expect(screen.queryByText("Spend by project")).not.toBeInTheDocument();
  });

  it("shows the unassigned difference, daily breakdown and cumulative totals", async () => {
    render(SpendPanel, { spend: { ...spend, projects }, now: 2 });
    await fireEvent.click(screen.getByRole("button", { name: /Spend/ }));
    expect(screen.getByText(/\$5.00 of \$15.00/)).toBeInTheDocument();
    expect(button("blue $6.00")).toBeInTheDocument();
    expect(button("Cumulative")).toHaveAttribute("aria-pressed", "true");
    expect(button("Through Jan 2, $8.00")).toBeInTheDocument();
    await fireEvent.click(button("Daily"));
    const day = button("Jan 2, $3.00");
    await fireEvent.focus(day);
    expect(button("blue $0.00")).toBeInTheDocument();
    expect(button("red $3.00")).toBeInTheDocument();
    await fireEvent.blur(day);
    await fireEvent.click(button("Cumulative"));
    await fireEvent.pointerEnter(button("Through Jan 2, $8.00"));
    expect(button("red $4.00")).toBeInTheDocument();
    expect(button("blue $4.00")).toBeInTheDocument();
    await fireEvent.pointerLeave(button("Through Jan 2, $8.00"));
    await fireEvent.click(button("blue $6.00"));
    expect(button("Through Jan 2, $4.00")).toBeInTheDocument();
    await fireEvent.click(button("Daily"));
    expect(button("Jan 2, $0.00")).toBeInTheDocument();
    await fireEvent.click(button("Show all"));
    expect(button("Jan 2, $3.00")).toBeInTheDocument();
  });

  it("can isolate a small project below the fold and flags partial reports", async () => {
    const accounts = [...spend.accounts, { ...spend.accounts[0], name: "other", error: true }];
    const many = Array.from({ length: 9 }, (_, i) => ({ name: `study-${i}`, daily: [0.001] }));
    render(SpendPanel, { spend: { ...spend, projects: many, accounts }, now: 2 });
    await fireEvent.click(screen.getByRole("button", { name: /Spend/ }));
    expect(screen.getByText("Some accounts could not be read.")).toBeInTheDocument();
    expect(button("Through Jan 1, $0.01")).toBeInTheDocument();
    const chart = screen.getByRole("region", { name: "Spend by project" });
    expect(chart.querySelectorAll("polyline")).toHaveLength(9);
    expect(chart.querySelectorAll(".point")).toHaveLength(9);
    await fireEvent.click(button("+ 2 more projects <$0.01"));
    await fireEvent.click(button("study-7 <$0.01"));
    expect(chart.querySelectorAll("polyline")).toHaveLength(1);
    expect(button("Through Jan 1, <$0.01")).toBeInTheDocument();
  });
});

it("joins queue aliases to one spending row and retains untracked jobs", async () => {
  const read = vi.spyOn(api, "getSpend").mockResolvedValue(spend);
  const job = { name: "trainer", project: "demo", source: "external", since: 1 };
  const snapshot: ModalQueueSnapshot = { accounts: [
    { name: "profile", aliases: ["workspace"], limit: 10, holders: [job], waiters: [] },
    { name: "extra", aliases: [], limit: 10, holders: [], waiters: [{ ...job, name: "next" }] },
  ] };
  const poll = new QueuePoll<ModalQueueSnapshot>(async () => snapshot, false);
  const onopen = vi.fn();
  try {
    render(ModalQueue, { poll, snapshot, onopen });
    const toggle = await screen.findByRole("button", { name: /Cloud jobs and spend/ });
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.getByText(/1 running · 1 queued/)).toBeInTheDocument();
    expect(screen.getByText(/\$15.00 credits left/)).toBeInTheDocument();
    await fireEvent.click(toggle);
    const expand = await screen.findByRole("button", { name: "workspace · 1 running · 0 queued" });
    expect(screen.queryByText("trainer")).toBeNull();
    expect(button("extra · 0 running · 1 queued")).toBeInTheDocument();
    expect(screen.getByText("No billing data")).toBeInTheDocument();
    await fireEvent.click(expand);
    await fireEvent.click(screen.getByText("trainer"));
    expect(onopen).toHaveBeenCalledWith(expect.objectContaining({ account: "profile", project: "demo" }));
    await fireEvent.click(expand);
    expect(screen.queryByText("trainer")).toBeNull();
  } finally {
    read.mockRestore();
  }
});
