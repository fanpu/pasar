import { fireEvent, render, screen } from "@testing-library/svelte";
import { describe, expect, it } from "vitest";
import SpendPanel from "../components/SpendPanel.svelte";
import type { SpendSnapshot } from "../lib/types";

const spend: SpendSnapshot = {
  status: "fresh", link: null, month: "2026-01", as_of: 1,
  accounts: [{ name: "workspace", aliases: [], error: false, metered: 15, billed: 0,
    credits_used: 15, credits_spend_limit: 30 }],
};
const projects = [{ name: "blue", daily: [4, 0, 2] }, { name: "red", daily: [1, 3, 0] }];
const button = (name: string) => screen.getByRole("button", { name });

describe("Spend by project", () => {
  it("keeps the account view for tracker files without project history", () => {
    render(SpendPanel, { spend, now: 2 });
    expect(screen.getByRole("table", { name: "Monthly spend" })).toBeInTheDocument();
    expect(screen.queryByText("Spend by project")).not.toBeInTheDocument();
  });

  it("shows the unassigned difference, daily breakdown and cumulative totals", async () => {
    render(SpendPanel, { spend: { ...spend, projects }, now: 2 });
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
