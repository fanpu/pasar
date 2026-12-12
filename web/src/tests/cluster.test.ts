import { expect, it } from "vitest";
import { mergeModal } from "../lib/cluster";

it("keeps external Modal history scoped to its machine, even after account removal", () => {
  const job = { name: "train", project: "demo", source: "external", account: "shared", since: 100, ended_at: 200 };
  const merged = mergeModal([
    { machine: "one", snapshot: { accounts: [], history: [job] } },
    { machine: "two", snapshot: { accounts: [], history: [job] } },
    { machine: "legacy", snapshot: { accounts: [] } },
    { machine: "offline", snapshot: null },
  ]);
  expect(merged?.history).toEqual([{ ...job, machine: "one" }, { ...job, machine: "two" }]);
});
