import { fireEvent, render, screen, waitFor, within } from "@testing-library/svelte";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import ApproveDialog from "../components/ApproveDialog.svelte";
import CloudCard from "../components/CloudCard.svelte";
import * as api from "../lib/api";
import { ApiError } from "../lib/api";
import { mascot } from "../lib/mascot.svelte";
import { NOW } from "./fixtures";
import { awaitingFresh, awaitingReapproval, cloudBlock, cloudTarget, needsTime, queuedApproved, recent, running } from "./fixtures/cloud";

vi.mock("../lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../lib/api")>();
  return { ...actual, approve: vi.fn(), reject: vi.fn() };
});

function section(container: HTMLElement, name: string): HTMLElement {
  return container.querySelector(`[data-section="${name}"]`) as HTMLElement;
}

function row(container: HTMLElement, id: number): HTMLElement {
  return container.querySelector(`[data-job="${id}"]`) as HTMLElement;
}

describe("CloudCard", () => {
  it("drops the recent section once its last result passes 48 hours", async () => {
    const cloud = cloudBlock({ recent: [{ ...recent[0], end_time: NOW - 172800 }] });
    const { container, rerender } = render(CloudCard, { cloud, now: NOW });
    expect(section(container, "recent")).toBeTruthy();
    await rerender({ cloud, now: NOW + 1 });
    expect(section(container, "recent")).toBeNull();
  });

  beforeEach(() => {
    vi.mocked(api.approve).mockReset();
    vi.mocked(api.reject).mockReset();
  });

  it("shows each target's spend against its budgets, and its job cap", async () => {
    render(CloudCard, { cloud: cloudBlock(), jobs: running, now: NOW });
    expect(screen.queryByRole("meter")).toBeNull();
    await fireEvent.click(screen.getByRole("button", { name: /Cloud spend/ }));
    expect(screen.getByText(/modal-a · \$6\.40 today \/ \$30\.00/)).toBeInTheDocument();
    expect(screen.getByText(/today \/ \$30\.00 · job cap \$10\.00/)).toBeInTheDocument();
    expect(screen.queryByText(/\$18\.20 this month/)).toBeNull();
    const bar = screen.getByRole("meter", { name: "modal-a this month" });
    expect(bar.querySelector("i")!.getAttribute("style")).toContain("width: 60.6");
  });

  it("totals the month across accounts under their rows", async () => {
    const targets = [
      cloudTarget({ name: "modal-a", spent_today: 2.5, spent_month: 6, monthly_budget: 30 }),
      cloudTarget({ name: "modal-b", spent_today: 1.25, spent_month: 9, monthly_budget: 30 }),
    ];
    render(CloudCard, { cloud: cloudBlock({ targets }), jobs: running, now: NOW });
    expect(screen.queryByRole("meter")).toBeNull();
    await fireEvent.click(screen.getByRole("button", { name: /Cloud spend/ }));
    expect(screen.getByText(/all accounts · \$3\.75 today/)).toBeInTheDocument();
    expect(screen.getByText("$15.00 / $60.00")).toBeInTheDocument();
    const bar = screen.getByRole("meter", { name: "all accounts this month" });
    expect(bar.querySelector("i")!.getAttribute("style")).toContain("width: 25");
  });

  it("counts the provider's own spend when it exceeds what this machine launched", async () => {
    const targets = [
      cloudTarget({ name: "modal-a", spent_month: 0, credit_used: 28.35, monthly_budget: 30 }),
      cloudTarget({ name: "hf", spent_month: 2, credit_used: 1, monthly_budget: 150 }),
    ];
    render(CloudCard, { cloud: cloudBlock({ targets }), jobs: running, now: NOW });
    expect(screen.queryByRole("meter")).toBeNull();
    await fireEvent.click(screen.getByRole("button", { name: /Cloud spend/ }));
    expect(screen.getByText("$28.35 / $30.00")).toBeInTheDocument();
    expect(screen.getByText("$2.00 / $150.00")).toBeInTheDocument();
    expect(screen.getByText("$30.35 / $180.00")).toBeInTheDocument();
  });

  it("shows an awaiting job's note so the approver knows what it is for", () => {
    const noted = { ...awaitingFresh, note: "sweep weight decay at cosine schedule" };
    render(CloudCard, { cloud: cloudBlock({ awaiting: [noted] }), jobs: [], now: NOW });
    expect(screen.getByText("sweep weight decay at cosine schedule")).toBeInTheDocument();
  });

  it("leaves the total out when there is only one account", () => {
    render(CloudCard, { cloud: cloudBlock(), jobs: running, now: NOW });
    expect(screen.queryByText(/all accounts/)).toBeNull();
  });

  it("renders the three sections from the fixture", () => {
    const { container } = render(CloudCard, { cloud: cloudBlock(), jobs: running, now: NOW });

    const awaiting = section(container, "awaiting");
    expect(within(awaiting).getByText("Awaiting your OK")).toBeInTheDocument();
    expect(awaiting.querySelectorAll(".crow").length).toBe(2);
    const fresh = row(awaiting, 201);
    expect(within(fresh).getByText("sweep-wd-3")).toBeInTheDocument();
    expect(fresh.textContent).toContain("agent-3");
    expect(fresh.textContent).toContain("H100 · 80GB");
    expect(fresh.textContent).toContain("buys 3h00 · est $4.20 · up to $8.00");
    expect(fresh.textContent).toContain("$0.00 of $10.00 job cap spent");
    expect(fresh.querySelector(".reason")).toBeNull();
    const back = row(awaiting, 202);
    expect(back.textContent).toContain("A100 · 40GB");
    expect(back.textContent).toContain("$4.90 of $10.00 job cap spent");
    expect(within(back).getByText("paused at its approved run time; approve it again to carry on")).toBeInTheDocument();

    const run = section(container, "running");
    expect(run.querySelectorAll(".crow").length).toBe(3);
    // The one that needs a person comes first, flagged.
    const rows = run.querySelectorAll(".crow");
    expect(rows[0].getAttribute("data-job")).toBe("212");
    expect(rows[0].classList.contains("flag")).toBe(true);
    expect(rows[0].textContent).toContain("needs ~30m more");
    expect(rows[0].textContent).toContain("5h16 / 5h00 approved");
    expect(rows[0].textContent).toContain("$8.70 spent or held · cap $10.00");
    expect(within(row(run, 210)).getByText("starting")).toBeInTheDocument();
    expect(row(run, 210).textContent).toContain("30s / 2h00 approved");

    const res = section(container, "recent");
    expect(row(res, 220).textContent).toContain("pulled 0.5 GiB → /home/agent-3/pasar-pulled/220");
    expect(row(res, 221).textContent).toContain("copy at modal-a until Sep 27");
    expect(row(res, 222).textContent).toContain("nothing saved");
    expect(row(res, 223).textContent).toContain("at modal-a until Sep 24 · pulling…");
    expect(within(row(res, 220)).getByText("completed")).toBeInTheDocument();
    // Failed before it ever started a sandbox: nothing ran, so nothing was left to pull or
    // sweep, not "at modal-a until ... · pulling…".
    expect(row(res, 224).textContent).toContain("nothing saved");
  });

  it("keeps an approved job that hasn't launched yet in view, saying it waits to launch and why", () => {
    const { container } = render(CloudCard, { cloud: cloudBlock(), jobs: [...running, queuedApproved], now: NOW });
    const run = section(container, "running");
    expect(run.querySelectorAll(".crow").length).toBe(4);
    const waiting = row(run, 213);
    expect(within(waiting).getByText("waiting to launch")).toBeInTheDocument();
    expect(waiting.textContent).toContain("modal-a is running all it may");
    expect(waiting.textContent).toContain("2h00 approved");
    expect(within(waiting).queryByRole("button", { name: /more time/i })).toBeNull();
  });

  it("says a queued job waits on the budget when that's what holds it", () => {
    const onBudget = { ...queuedApproved, cloud: { ...queuedApproved.cloud!, blocked: "budget" as const } };
    const { container } = render(CloudCard, { cloud: cloudBlock(), jobs: [onBudget], now: NOW });
    expect(row(section(container, "running"), 213).textContent).toContain("modal-a's budget is spent");
  });

  it("links the provider's console only when the job has one", () => {
    const { container } = render(CloudCard, { cloud: cloudBlock(), jobs: running, now: NOW });
    const links = screen.getAllByRole("link", { name: "Modal ↗" });
    expect(links.length).toBe(1);
    expect(links[0].getAttribute("href")).toBe("https://modal.com/apps/placeholder/eval-batch");
    expect(within(row(container, 211)).getByRole("link")).toBe(links[0]);
  });

  it("names the console link after the job's provider", () => {
    const hf = running.map((j) => ({ ...j, cloud: j.cloud && { ...j.cloud, provider: "hf" } }));
    render(CloudCard, { cloud: cloudBlock(), jobs: hf, now: NOW });
    expect(screen.getByRole("link", { name: "Hugging Face ↗" })).toBeTruthy();
    expect(screen.queryByRole("link", { name: "Modal ↗" })).toBeNull();
  });

  it("hides empty sections", () => {
    const { container } = render(CloudCard, {
      cloud: cloudBlock({ awaiting: [], needs_time: [], recent: [] }),
      jobs: [],
      now: NOW,
    });
    expect(screen.getByText("Cloud")).toBeInTheDocument();
    expect(section(container, "awaiting")).toBeNull();
    expect(section(container, "running")).toBeNull();
    expect(section(container, "recent")).toBeNull();
  });

  it("renders nothing when there are no targets", () => {
    const { container } = render(CloudCard, { cloud: cloudBlock({ targets: [] }), jobs: running, now: NOW });
    expect(container.querySelector("section")).toBeNull();
  });

  it("names the job on each row's buttons, for a screen reader", () => {
    render(CloudCard, { cloud: cloudBlock(), jobs: running, now: NOW });
    expect(screen.getByRole("button", { name: "Approve… #201 sweep-wd-3" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Reject #202 finetune-a" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Give more time… #212 train-long" })).toBeInTheDocument();
  });

  it("offers Approve and Give more time only on rows a person must act on", () => {
    const { container } = render(CloudCard, { cloud: cloudBlock(), jobs: running, now: NOW });
    expect(screen.getAllByRole("button", { name: /^Approve…/ }).length).toBe(2);
    for (const b of screen.getAllByRole("button", { name: /^Approve…/ })) {
      expect(b.closest("[data-section]")!.getAttribute("data-section")).toBe("awaiting");
    }
    const more = screen.getAllByRole("button", { name: /^Give more time…/ });
    expect(more.length).toBe(1);
    expect(more[0].closest("[data-job]")!.getAttribute("data-job")).toBe("212");
    for (const id of [210, 211, 220, 221, 222]) {
      expect(within(row(container, id)).queryByRole("button", { name: /approve|more time|reject/i })).toBeNull();
    }
  });

  it("Approve opens the dialog with the facts and the worst case on its button", async () => {
    render(CloudCard, { cloud: cloudBlock(), jobs: running, now: NOW });
    const btns = screen.getAllByRole("button", { name: /^Approve…/ });
    await fireEvent.click(btns[1]); // #202, the re-approval

    const dialog = screen.getByRole("dialog", { name: "Approve #202 finetune-a?" });
    const text = dialog.textContent!;
    expect(text).toContain("A100 on modal-a");
    expect(text).not.toContain("First Owner");
    expect(text).toContain("40GB · $1.60/hour now");
    expect(text).toContain("1h00");
    expect(text).toContain("of the 1h30 it asked for; the job cap cuts it short");
    expect(text).toContain("$3.10");
    expect(text).toContain("up to $9.00");
    expect(text).toContain("$4.90 of $10.00 spent · $5.10 left");
    expect(text).toMatch(/pull directory/);
    expect(within(dialog).getByRole("button", { name: "Approve · up to $9.00" })).toBeInTheDocument();
    expect(api.approve).not.toHaveBeenCalled();
  });

  it("confirming approves (not extend), closes and tells the app", async () => {
    // The daemon prices it afresh when it approves: the toast says what it agreed to.
    vi.mocked(api.approve).mockResolvedValue({ ...awaitingFresh, state: "queued", cloud: { ...awaitingFresh.cloud!, max_cost: 7.9 } });
    const onnotice = vi.fn();
    render(CloudCard, { cloud: cloudBlock(), jobs: running, now: NOW, onnotice });
    await fireEvent.click(screen.getAllByRole("button", { name: /^Approve…/ })[0]);
    // It goes with the account the dialog showed, so a job moved since is refused, not approved.
    expect(screen.getByRole("dialog").textContent).toContain(`on ${awaitingFresh.cloud!.target}`);
    await fireEvent.click(screen.getByRole("button", { name: "Approve · up to $8.00" }));
    await waitFor(() => expect(api.approve).toHaveBeenCalledWith(201, false, awaitingFresh.cloud!.target));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(onnotice).toHaveBeenCalledWith("#201 approved · up to $7.90");
  });

  it("Give more time opens the dialog in extend mode and approves with extend", async () => {
    vi.mocked(api.approve).mockResolvedValue({ ...needsTime[0], cloud: { ...needsTime[0].cloud!, max_cost: 9.95 } });
    const onnotice = vi.fn();
    render(CloudCard, { cloud: cloudBlock(), jobs: running, now: NOW, onnotice });
    await fireEvent.click(screen.getByRole("button", { name: /^Give more time…/ }));
    const dialog = screen.getByRole("dialog", { name: "Give #212 train-long more time?" });
    expect(dialog.textContent).toContain("about 30m more");
    expect(dialog.textContent).toContain("priced at today's rate when you confirm");
    await fireEvent.click(within(dialog).getByRole("button", { name: "Give more time · up to $1.30 more" }));
    await waitFor(() => expect(api.approve).toHaveBeenCalledWith(212, true, needsTime[0].cloud!.target));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(onnotice).toHaveBeenCalledWith("#212 got more time · up to $9.95");
  });

  it("shows the server's refusal inline and keeps the dialog open", async () => {
    vi.mocked(api.approve).mockRejectedValue(new ApiError(409, "job 201's price rose to $3.10/hour; approve it again"));
    const onnotice = vi.fn();
    render(CloudCard, { cloud: cloudBlock(), jobs: running, now: NOW, onnotice });
    await fireEvent.click(screen.getAllByRole("button", { name: /^Approve…/ })[0]);
    await fireEvent.click(screen.getByRole("button", { name: "Approve · up to $8.00" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("job 201's price rose to $3.10/hour; approve it again");
    expect(screen.getByRole("dialog", { name: "Approve #201 sweep-wd-3?" })).toBeInTheDocument();
    expect(onnotice).not.toHaveBeenCalled();
    expect(api.approve).toHaveBeenCalledTimes(1);
  });

  it("Reject asks first, and only then calls the server", async () => {
    vi.mocked(api.reject).mockResolvedValue(awaitingReapproval);
    const onnotice = vi.fn();
    const { container } = render(CloudCard, { cloud: cloudBlock(), jobs: running, now: NOW, onnotice });
    await fireEvent.click(within(row(container, 202)).getByRole("button", { name: /^Reject/ }));
    const dialog = screen.getByRole("dialog", { name: "Reject #202?" });
    expect(dialog.textContent).toContain("Reject #202? It won't run.");
    expect(api.reject).not.toHaveBeenCalled();

    await fireEvent.click(within(dialog).getByRole("button", { name: "Keep it" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(api.reject).not.toHaveBeenCalled();

    await fireEvent.click(within(row(container, 202)).getByRole("button", { name: /^Reject/ }));
    await fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Reject" }));
    await waitFor(() => expect(api.reject).toHaveBeenCalledWith(202));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(onnotice).toHaveBeenCalledWith("#202 rejected");
  });

  it("reads the job live while the dialog is open: a new price shows on the button", async () => {
    const { rerender } = render(CloudCard, { cloud: cloudBlock(), jobs: running, now: NOW });
    await fireEvent.click(screen.getAllByRole("button", { name: /^Approve…/ })[0]);
    expect(screen.getByRole("button", { name: "Approve · up to $8.00" })).toBeEnabled();
    const repriced = { ...awaitingFresh, cloud: { ...awaitingFresh.cloud!, max_cost: 8.8 } };
    await rerender({ cloud: cloudBlock({ awaiting: [repriced, awaitingReapproval] }), jobs: running, now: NOW });
    expect(screen.getByRole("button", { name: "Approve · up to $8.80" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: "Approve · up to $8.00" })).toBeNull();
  });

  it("says so, and won't approve, once the job has left the awaiting list", async () => {
    const { rerender } = render(CloudCard, { cloud: cloudBlock(), jobs: running, now: NOW });
    await fireEvent.click(screen.getAllByRole("button", { name: /^Approve…/ })[0]);
    await rerender({ cloud: cloudBlock({ awaiting: [awaitingReapproval] }), jobs: running, now: NOW });
    const dialog = screen.getByRole("dialog", { name: "Approve #201 sweep-wd-3?" });
    expect(dialog.textContent).toContain("#201 isn't waiting for approval any more");
    const confirm = within(dialog).getByRole("button", { name: "Approve · up to $8.00" });
    expect(confirm).toBeDisabled();
    await fireEvent.click(confirm);
    expect(api.approve).not.toHaveBeenCalled();
  });

  it("won't close the approve dialog while its request is in flight", async () => {
    let settle!: (j: typeof awaitingFresh) => void;
    vi.mocked(api.approve).mockReturnValue(new Promise((resolve) => { settle = resolve; }));
    render(CloudCard, { cloud: cloudBlock(), jobs: running, now: NOW });
    await fireEvent.click(screen.getAllByRole("button", { name: /^Approve…/ })[0]);
    await fireEvent.click(screen.getByRole("button", { name: "Approve · up to $8.00" }));
    await fireEvent.keyDown(window, { key: "Escape" });
    for (const close of screen.getAllByRole("button", { name: "Close" })) await fireEvent.click(close);
    await fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.getByRole("dialog", { name: "Approve #201 sweep-wd-3?" })).toBeInTheDocument();
    settle({ ...awaitingFresh, state: "queued" });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("won't close the reject question while its request is in flight", async () => {
    let settle!: (j: typeof awaitingFresh) => void;
    vi.mocked(api.reject).mockReturnValue(new Promise((resolve) => { settle = resolve; }));
    const { container } = render(CloudCard, { cloud: cloudBlock(), jobs: running, now: NOW });
    await fireEvent.click(within(row(container, 201)).getByRole("button", { name: /^Reject/ }));
    await fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Reject" }));
    await fireEvent.keyDown(window, { key: "Escape" });
    for (const close of screen.getAllByRole("button", { name: "Close" })) await fireEvent.click(close);
    await fireEvent.click(screen.getByRole("button", { name: "Keep it" }));
    expect(screen.getByRole("dialog", { name: "Reject #201?" })).toBeInTheDocument();
    settle({ ...awaitingFresh, state: "cancelled" });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("opens a job's panel from its name", async () => {
    const onopen = vi.fn();
    render(CloudCard, { cloud: cloudBlock(), jobs: running, now: NOW, onopen });
    await fireEvent.click(screen.getByRole("button", { name: recent[0].name }));
    expect(onopen).toHaveBeenCalledWith(recent[0].id);
  });

  describe("job sprites", () => {
    afterEach(() => {
      mascot.manifest = {};
    });

    it("shows the cloud sprite beside an awaiting job's row", () => {
      mascot.manifest = { jobs: { local: {}, cloud: { awaiting: ["/mascot/jobs/cloud-awaiting.png"] } } };
      const { container } = render(CloudCard, { cloud: cloudBlock(), jobs: running, now: NOW });
      const img = within(row(container, awaitingFresh.id)).getByRole("img", { name: "cloud job, awaiting" });
      expect(img.querySelector("img")?.src).toContain("/mascot/jobs/cloud-awaiting.png");
    });

    it("shows nothing extra when the manifest has no job sprites", () => {
      mascot.manifest = {};
      const { container } = render(CloudCard, { cloud: cloudBlock(), jobs: running, now: NOW });
      expect(within(row(container, awaitingFresh.id)).queryByRole("img", { name: /^cloud job,/ })).toBeNull();
    });
  });
});

describe("ApproveDialog", () => {
  beforeEach(() => {
    vi.mocked(api.approve).mockReset();
  });

  it("won't approve a job it can't price: no one may approve a worst case they never saw", async () => {
    const unpriced = { ...awaitingFresh, cloud: { ...awaitingFresh.cloud!, estimated_cost: null, max_cost: null, approved_seconds: null } };
    render(ApproveDialog, { props: { job: unpriced, target: cloudTarget(), onclose: () => {} } });
    expect(screen.getByText("can't be priced right now")).toBeInTheDocument();
    const confirm = screen.getByRole("button", { name: "Approve" });
    expect(confirm).toBeDisabled();
    await fireEvent.click(confirm);
    expect(api.approve).not.toHaveBeenCalled();
  });

  it("puts the most an extension can add on its button, and won't extend a job with no cap", async () => {
    const job = needsTime[0]; // $8.70 spent or held of a $10.00 cap
    const { unmount } = render(ApproveDialog, { props: { job, target: cloudTarget(), extend: true, onclose: () => {} } });
    expect(screen.getByRole("button", { name: "Give more time · up to $1.30 more" })).toBeEnabled();
    unmount();

    const uncapped = { ...job, cloud: { ...job.cloud!, job_cap: null } };
    render(ApproveDialog, { props: { job: uncapped, target: null, extend: true, onclose: () => {} } });
    const confirm = screen.getByRole("button", { name: /^Give more time/ });
    expect(confirm).toBeDisabled();
    await fireEvent.click(confirm);
    expect(api.approve).not.toHaveBeenCalled();
  });

  it("offers to raise a capped job's --max-cost to what its pace needs, and sends that figure", async () => {
    vi.mocked(api.approve).mockResolvedValue(needsTime[0]);
    const job = { ...needsTime[0], cloud: { ...needsTime[0].cloud!, user_capped: true, max_cost: 6, job_cap: 10, job_spent: 6, approved_seconds: 3600, needs_more_time: 600 } };
    render(ApproveDialog, { props: { job, target: cloudTarget(), extend: true, onclose: () => {} } });
    expect(screen.getByText(/Raise this job's --max-cost to/)).toBeInTheDocument();
    expect(screen.getByRole("spinbutton")).toHaveValue(7.1); // 6 × (3600 + 600 × 1.1) / 3600
    await fireEvent.click(screen.getByRole("button", { name: "Raise to $7.10 · give more time" }));
    await waitFor(() => expect(api.approve).toHaveBeenCalledWith(job.id, true, job.cloud.target, 7.1));
  });

  it("shows the raise field once the server says --max-cost is what binds", async () => {
    vi.mocked(api.approve).mockRejectedValueOnce(new ApiError(409, "job 212 would need $6.95 to cover its current pace, above the $6.00 --max-cost it was submitted with"));
    const job = { ...needsTime[0], cloud: { ...needsTime[0].cloud!, user_capped: false, max_cost: 6, job_cap: 10, job_spent: 6 } };
    render(ApproveDialog, { props: { job, target: cloudTarget(), extend: true, onclose: () => {} } });
    expect(screen.queryByRole("spinbutton")).toBeNull();
    await fireEvent.click(screen.getByRole("button", { name: /^Give more time/ }));
    await fireEvent.click(await screen.findByRole("button", { name: "Raise to $6.95 · give more time" }));
    await waitFor(() => expect(api.approve).toHaveBeenLastCalledWith(job.id, true, job.cloud.target, 6.95));
  });

  it("approves a capped job at its own --max-cost, and raises only once the field is edited", async () => {
    // Job 53: --max-cost 2 at $5/h buys 24m of a 30m window.
    vi.mocked(api.approve).mockResolvedValue(awaitingFresh);
    const job = { ...awaitingFresh, cloud: { ...awaitingFresh.cloud!, user_capped: true, max_cost: 2, job_cap: 10, job_spent: 0, approved_seconds: 1440, full_seconds: 1800 } };
    render(ApproveDialog, { props: { job, target: cloudTarget(), onclose: () => {} } });
    expect(screen.getByRole("spinbutton")).toHaveValue(2);
    expect(screen.getByText(/raise to \$2\.50 for the full 30m/)).toBeInTheDocument();
    const approve = screen.getByRole("button", { name: "Approve · up to $2.00" });
    await fireEvent.input(screen.getByRole("spinbutton"), { target: { value: "2.5" } });
    expect(screen.getByRole("button", { name: "Raise to $2.50 · approve" })).toBe(approve);
    await fireEvent.input(screen.getByRole("spinbutton"), { target: { value: "2" } });
    await fireEvent.click(screen.getByRole("button", { name: "Approve · up to $2.00" }));
    await waitFor(() => expect(api.approve).toHaveBeenCalledWith(job.id, false, job.cloud.target));
  });

  it("names the submitter's own --max-cost when that is what shortens the run", () => {
    const capped = { ...awaitingFresh, cloud: { ...awaitingFresh.cloud!, user_capped: true, approved_seconds: 3600, full_seconds: 10800 } };
    render(ApproveDialog, { props: { job: capped, target: cloudTarget(), onclose: () => {} } });
    expect(screen.getByText(/of the 3h00 it asked for; its own --max-cost cuts it short/)).toBeInTheDocument();
  });
});
