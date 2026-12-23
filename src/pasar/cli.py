"""`pasar`: command-line client and host-local CPU queue."""

import argparse
import getpass
import json
import os
import shlex
import sys
import tempfile
import time
from dataclasses import asdict
from pathlib import Path

import httpx

from pasar import cpu, cpu_setup, modal_accounts, remote
from pasar.cloud.bundle import BundleError, snapshot_code
from pasar.cloud.check import CloudCheckResult, check_targets
from pasar.config import DEFAULT_ADDRESS, load_config
from pasar.guide import TOPICS, load_guide
from pasar.units import fmt_duration, fmt_gib, parse_duration, parse_size

EX_USAGE, EX_UNAVAILABLE, EX_API = 64, 69, 70
EX_CLOUD_CHECK = 1  # pasar cloud check: a target is unusable, or two share a workspace
WAIT_TIMEOUT = 4
OOM_REASONS = {"oom", "gpu_oom", "kernel_oom"}


class ApiError(Exception):
    pass


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        print(f"pasar: error: {message}", file=sys.stderr)
        raise SystemExit(EX_USAGE)


def wait_code(job: dict) -> int:
    if job["state"] == "completed":
        return 0
    if job["state"] == "cancelled":
        return 3
    if job.get("reason") in OOM_REASONS:
        return 2
    return 1


def base_url() -> str:
    if os.environ.get("PASAR_URL"):
        return os.environ["PASAR_URL"]
    return "http://" + DEFAULT_ADDRESS


def _error_message(detail) -> str:
    """Format an API error `detail`, which is either a plain string (our own handlers) or a
    list of FastAPI request-validation error dicts (each with a `msg` field)."""
    if isinstance(detail, str):
        return detail
    if isinstance(detail, list):
        return "; ".join(
            item.get("msg", json.dumps(item)) if isinstance(item, dict) else str(item)
            for item in detail
        )
    return json.dumps(detail)


def _response_detail(r: httpx.Response):
    """Pull an error `detail` out of a response body, without assuming it's a dict (a
    non-JSON or non-dict body degrades to the raw text/body instead of raising)."""
    try:
        body = r.json()
    except ValueError:
        return r.text
    return body.get("detail") if isinstance(body, dict) else body


def call(client: httpx.Client, method: str, path: str, **kw):
    try:
        r = client.request(method, path, **kw)
    except httpx.TransportError as e:
        raise ConnectionError(f"cannot reach pasard at {client.base_url}: {e}") from e
    if r.status_code >= 400:
        raise ApiError(_error_message(_response_detail(r)))
    return r.json()


def _money(n: float | None) -> str:
    return f"${n:.2f}" if n is not None else "?"


def _mem(job: dict) -> str:
    cloud = job.get("cloud")
    if cloud is not None:
        label = cloud["gpu"] or cloud["target"]
        cost = cloud.get("estimated_cost")
        bits = [f"~{_money(cost)}"] if cost is not None else []
        if cloud.get("owner"):
            bits.append(cloud["owner"])
        return f"{label} ({' · '.join(bits)})" if bits else label
    if job["mode"] == "whole":
        return "whole GPU"
    if job.get("usage") is not None:
        return f"{fmt_gib(job['usage'])} / {fmt_gib(job['limit'])}"
    return fmt_gib(job["mem_request"])


def _cap_note(cloud: dict) -> str:
    """Which dollar cap set the ceiling, when one did: the submitter's `--max-cost`, or the job's
    lifetime cap. A shortened run nobody passed `--max-cost` for is the job cap's doing, and
    saying "your --max-cost" there would blame a flag nobody used."""
    if cloud.get("user_capped"):
        return " (your --max-cost)"
    approved, full = cloud.get("approved_seconds"), cloud.get("full_seconds")
    if approved and full and approved < full:
        return " (the job cap)"
    return ""


def _approved_run(cloud: dict) -> str:
    """How much run time one approval buys, and — when a dollar cap (`--max-cost`, or the job's
    lifetime cap) is what limits it — how much time that cap is costing. A dollar cap is enforced
    by pausing the job early, which is not what somebody who capped dollars expects to have
    bought, so it is said plainly rather than left to be discovered when the job pauses."""
    approved, full = cloud.get("approved_seconds"), cloud.get("full_seconds")
    if not approved:
        return ""
    if full and approved < full:
        who = ("your --max-cost" if cloud.get("user_capped")
               else f"the {_money(cloud.get('job_cap'))} job cap")
        return f"{fmt_duration(approved)} of run time ({who} cuts it from {fmt_duration(full)})"
    return f"{fmt_duration(approved)} of run time"


def _expected(job: dict) -> str:
    """Expected total run time, e.g. `~48m`; `~48m*` when projected from progress reports."""
    total = job["expected_runtime"]
    return f"~{fmt_duration(total)}" + ("*" if job["eta_source"] == "progress" else "")


def _when(job: dict) -> str:
    if job["state"] in ("running", "stopping"):
        return f"{fmt_duration(job['run_time'])} / {_expected(job)}"
    if job["state"] == "queued":
        if job["projected"]:
            return "starts ~" + time.strftime("%H:%M", time.localtime(job["projected"][0][0]))
        return "held (maintenance)" if job.get("held") else "blocked"
    ended = job.get("end_time")
    return "ended " + time.strftime("%H:%M", time.localtime(ended)) if ended else ""


def _state(job: dict) -> str:
    if job["state"] in ("failed", "cancelled") and job.get("reason"):
        return f"{job['state']} ({job['reason']})"
    if job["state"] == "queued" and job["preemptions"]:
        return f"queued (preempted x{job['preemptions']})"
    cloud = job.get("cloud")
    if cloud and cloud.get("needs_more_time"):
        return f"{job['state']} (needs more time)"
    return job["state"]


def _cpu_when(job: dict) -> str:
    if job["state"] == "running" and job.get("started_at"):
        return fmt_duration(time.time() - job["started_at"])
    ended = job.get("ended_at")
    return "ended " + time.strftime("%H:%M", time.localtime(ended)) if ended else ""


def print_table(jobs: list[dict]) -> None:
    rows = [("ID", "NAME", "STATE", "BID", "MEMORY", "TIME", "BY")]
    for j in jobs:
        if j.get("cpu"):  # a CPU job this machine sent to a peer (see peer_jobs)
            mem = f"{fmt_gib(j['mem_request'])} RAM" if j.get("mem_request") else "CPU"
            rows.append((str(j["id"]), j["name"] or "", j["state"], str(j.get("bid") or 1000),
                         mem, _cpu_when(j), f"@{j['origin']}"))
            continue
        rows.append((str(j["id"]), j["name"], _state(j), str(j["bid"]), _mem(j), _when(j),
                     j["submitter"]))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip())
    if any(r[5].endswith("*") for r in rows[1:]):
        print("* projected from the job's progress reports")


def _time_line(job: dict) -> str:
    ran = fmt_duration(job["run_time"])
    if job["eta_source"] == "progress" and job["state"] in ("running", "stopping"):
        return (f"{ran} of ~{fmt_duration(job['expected_runtime'])} from progress"
                f" (estimated {fmt_duration(job['est_runtime'])})")
    return f"{ran} of ~{fmt_duration(job['est_runtime'])}"


def _clock(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def _persist_fields(job_id: int, target: str, persist: dict) -> list[tuple[str, str]]:
    """What a finished cloud job left behind: where a pull put it, what is still at the provider
    and when the retention sweep deletes it there, and what the sweep already did. Said with a
    date, because results left at a provider do not stay there for good."""
    fields = []
    if persist["files"]:
        kept = "remote copy deleted" if persist["remote_deleted"] else "remote copy kept"
        pulled = (f"{persist['files']} file(s), {fmt_gib(persist['bytes'])} to "
                  f"{persist['pulled_to']} at {_clock(persist['pulled_at'])} ({kept})")
        fields.append(("pulled", pulled))
    held = persist["remote_bytes"]
    if persist["sweeps_at"] is not None and held != 0:
        what = "whatever it left is" if held is None else f"{fmt_gib(held)} still"
        line = (f"{what} at {target}, deleted there by the retention sweep after "
                f"{_clock(persist['sweeps_at'])}")
        if not persist["files"]:
            line += f"; pull it before then: pasar pull {job_id} --to <dir>"
        fields.append(("remote", line))
        fields.append(("last pull", persist["last_error"]))
    if persist["swept_at"] is not None and persist["swept_bytes"]:
        swept = (f"nobody pulled it: {fmt_gib(persist['swept_bytes'])} deleted from {target} "
                 f"at {_clock(persist['swept_at'])}")
        fields.append(("swept", swept))
    return fields


def _storage_note(cloud: dict) -> str:
    source = {"submitted": "from --storage", "similar": "from similar finished jobs",
              "default": "the target's default; pass --storage to say what it needs"}
    return (f"{fmt_gib(cloud['storage_need'])} of storage at {cloud['target']} "
            f"({source[cloud['storage_from']]})")


def print_job(job: dict) -> None:
    attempts = job["attempts"]
    cloud = job.get("cloud")
    fields = [
        ("job", f"#{job['id']} {job['name']}"), ("state", _state(job)),
        ("summary", job["summary"]), ("bid", f"{job['bid']} (may preempt lower bids)" if job["preempt"] else job["bid"]),
        ("memory", _mem(job)),
        ("time", _time_line(job)),
        ("attempts", len(attempts) if isinstance(attempts, list) else attempts),
        ("command", job["command"]), ("cwd", job["cwd"]),
        ("note", job["note"]), ("by", job["submitter"]), ("git", job["git_commit"] or ""),
    ]
    if cloud is not None:
        cost = (f"est {_money(cloud['estimated_cost'])}, "
                f"capped at {_money(cloud['max_cost'])}{_cap_note(cloud)}")
        # `phase` is the live attempt's own, and is absent between attempts; the job's state is
        # already on its own line, so there is nothing to fall back to and nothing to repeat.
        where = f" · {cloud['phase']}" if cloud["phase"] else ""
        owner = f" ({cloud['owner']}'s account)" if cloud.get("owner") else ""
        fields.append(("cloud", f"{cloud['target']}{owner} · {cloud['gpu']}{where}"))
        fields.append(("cost", cost))
        fields.append(("approved", _approved_run(cloud)))
        if cloud.get("job_cap") is not None:
            spent = f"{_money(cloud['job_spent'])} of its {_money(cloud['job_cap'])} job cap"
            fields.append(("spent", spent))
        if cloud.get("storage_need") is not None:
            fields.append(("storage", _storage_note(cloud)))
        if cloud.get("budget"):
            why = f" (not paying: {cloud['budget_refusal']})" if cloud.get("budget_refusal") else ""
            fields.append(("budget", cloud["budget"] + why))
        if cloud.get("needs_more_time"):
            pace = (f"projected to run {fmt_duration(cloud['needs_more_time'])} past its "
                    "approved time; extend it in the web UI to keep it running "
                    "(POST .../approve?extend=1)")
            fields.append(("pace", pace))
        if cloud["console_url"]:
            fields.append(("console", cloud["console_url"]))
        if cloud.get("persist"):
            fields += _persist_fields(job["id"], cloud["target"], cloud["persist"])
    for k, v in fields:
        if v not in ("", None):
            print(f"{k:>9}  {v}")


def _gpu_mem(memory_gb: float | None) -> str:
    return f"{memory_gb:g}GB" if memory_gb is not None else "?"


def _extra_rates(rates: dict) -> str:
    """The RATES column: what a GPU's $/hour is added to (the sandbox's CPU and memory) and
    storage, not the whole price list. GPUs have a table of their own, and a provider's list
    also prices model endpoints nothing here runs — Modal's runs to dozens of keys. `--json`
    keeps every key. Sub-cent rates keep their digits: 32 GiB at $0.024 is not 32 at $0.02."""
    kept = {k: v for k, v in rates.items()
            if not k.startswith(("gpu_hour_cost_", "machine_hour_cost_")) and "endpoint" not in k}
    return ", ".join(f"{k}=${v:.4g}" for k, v in sorted(kept.items())) or "none"


def print_cloud(body: dict) -> None:
    targets = body["targets"]
    if body.get("disabled"):
        print("Cloud submission is disabled on this CPU-only daemon. Configure targets and "
              "start pasard --cpu-and-cloud, or set PASAR_URL to a cloud scheduler.")
        return
    if not targets:
        print("no cloud targets configured")
    else:
        rows = [("TARGET", "OWNER", "GROUP", "PROVIDER", "RUNNING", "TODAY", "MONTH", "JOB CAP",
                 "STORED", "RATES")]
        for t in targets:
            today = f"{_money(t['spent_today'])} / {_money(t['daily_budget'])}"
            month = f"{_money(t['spent_month'])} / {_money(t['monthly_budget'])}"
            # pasar's own budgets, each under its own column (the lane gates on both, and
            # `budget_exhausted` is whichever runs out first), then the provider's own books
            # where pasard has read them.
            if t["spent_today"] >= t["daily_budget"]:
                today += " (budget exhausted)"
            if t["spent_month"] >= t["monthly_budget"]:
                month += " (budget exhausted)"
            if t.get("credit_exhausted"):
                month += " (credit exhausted)"
            running = f"{t['running']}/{t['max_running']}"
            rates = _extra_rates(t["rates"])
            name = t["name"] + ("" if t["configured"] else " (no provider)")
            stored = f"{fmt_gib(t['known_stored_bytes'])} ({t['known_stored_jobs']} job(s))"
            rows.append((name, t.get("owner") or "-", t.get("group") or "-", t["provider"],
                        running, today, month, _money(t.get("max_job_cost")), stored, rates))
        widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
        for r in rows:
            print("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip())
        print("STORED is at least what finished jobs left at the provider, as a pull last "
              "measured it;\nrunning and paused jobs' checkpoints are not counted. Storage is "
              "billed even when nothing runs.")
        for t in targets:
            gpus = t.get("gpus") or []
            if not gpus:
                continue
            print(f"\n{t['name']} GPUs (what --gpu accepts):")
            grows = [("GPU", "$/HOUR", "MEMORY")]
            for g in gpus:
                grows.append((g["name"], _money(g["hourly_rate"]), _gpu_mem(g["memory_gb"])))
            gwidths = [max(len(r[i]) for r in grows) for i in range(len(grows[0]))]
            for r in grows:
                print("  " + "  ".join(c.ljust(w) for c, w in zip(r, gwidths)).rstrip())
    budgets = body.get("budgets") or []
    if budgets:
        print("\nagent budgets (pasar submit --budget NAME):")
        rows = [("NAME", "LEFT", "SPENT", "HELD", "AMOUNT", "ENDS", "ACCOUNTS")]
        for b in budgets:
            ends = ("ended" if not b["active"] else "never" if b["expires"] is None
                    else time.strftime("%Y-%m-%d %H:%M", time.localtime(b["expires"])))
            rows.append((b["name"], _money(b["left"]), _money(b["spent"]), _money(b["held"]),
                         _money(b["amount"]), ends, ", ".join(b["targets"])))
        widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
        for r in rows:
            print("  " + "  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip())
    awaiting = body["awaiting"]
    print()
    if awaiting:
        print(f"{len(awaiting)} job(s) awaiting approval:")
        print_table(awaiting)
    else:
        print("nothing awaiting approval")
    needs_time = body.get("needs_time", [])
    print()
    if needs_time:
        print(f"{len(needs_time)} job(s) running past the pace their approval allows for:")
        print_table(needs_time)
    else:
        print("nothing running past its approved pace")


def print_cloud_check(result: CloudCheckResult) -> None:
    if not result.targets:
        print("no cloud targets with a profile configured")
        return
    # LEFT OF BUDGET is pasar's own monthly budget for the target less what Modal says is used,
    # not Modal's own allowance, which its billing summary does not report.
    rows = [("TARGET", "OWNER", "GROUP", "WORKSPACE", "STATUS", "CREDIT USED", "LEFT OF BUDGET",
             "CYCLE")]
    for t in result.targets:
        status = "ok" if t.ok else f"UNUSABLE: {t.error}"
        if t.exhausted:
            status += " (credit exhausted)"
        used = _money(t.credit_used) if t.credit_used is not None else "?"
        left = _money(t.budget_left) if t.budget_left is not None else "?"
        cycle = (f"{_clock(t.cycle_start)}..{_clock(t.cycle_end)}"
                 if t.cycle_start is not None and t.cycle_end is not None else "?")
        rows.append((t.name, t.owner, t.group or "-", t.workspace or "-", status, used, left,
                    cycle))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip())
    for ws, names in sorted(result.collisions.items()):
        print(f"\nWARNING: {', '.join(sorted(names))} all reach the same workspace ({ws}); "
              "headroom() would count its allowance once per target, so the group could "
              "overspend. Configure only one target for it.")
    if result.ok:
        print("\nevery target checked out")
    else:
        print("\nsee above: some target needs attention")


def build_parser() -> Parser:
    p = Parser(prog="pasar", description="Manage GPU jobs and queue local CPU commands.")
    sub = p.add_subparsers(dest="cmd", required=True, parser_class=Parser)

    def add(name, help_):
        sp = sub.add_parser(name, help=help_)
        sp.add_argument("--json", action="store_true", help="machine-readable output")
        return sp

    cpu_parser = sub.add_parser("cpu", help="queue or inspect local CPU commands")
    cpu_sub = cpu_parser.add_subparsers(dest="cpu_cmd", required=True)
    cpu_run = cpu_sub.add_parser("run", help="queue a foreground command")
    cpu_status = cpu_sub.add_parser("status", help="list current holders and waiting commands")
    setup = cpu_sub.add_parser("setup", help="recommend and initialize this CPU pool's capacity")
    for parser in (cpu_run, cpu_status, setup):
        parser.add_argument("--directory", type=Path,
                            help="shared queue directory (default: the Pasar state directory)")
    cpu_run.add_argument("--limit", type=int,
                         help="start below this many occupied slots (default: pool capacity or 1)")
    cpu_run.add_argument("--threads", type=int,
                         help="math library thread cap (default: pool thread ceiling or 1)")
    cpu_run.add_argument("--name", help="label shown in queue status (default: executable name)")
    cpu_run.add_argument("--time", help="estimated runtime shown on the dashboard, e.g. 2h30m")
    cpu_run.add_argument("--mem", help="estimated peak RAM, e.g. 2G (required in pools with a RAM budget)")
    cpu_run.add_argument("--mps", action="store_true",
                         help="the command uses the Mac's GPU: run one --mps job at a time")
    cpu_run.add_argument("command", nargs=argparse.REMAINDER,
                         help="command and arguments, following --")
    cpu_status.add_argument("--json", action="store_true", help="machine-readable output")
    setup.add_argument("--memory", help="set shared RAM budget, e.g. 18G, and require --mem on new jobs")
    setup.add_argument("--update", action="store_true", help="replace existing pool settings")
    setup.add_argument("--limit", type=int, help="override recommended maximum jobs")
    setup.add_argument("--threads", type=int, help="override recommended threads per job")

    queue_parser = sub.add_parser("queue", help="change waiting tickets in a CPU or Modal account queue")
    queue_sub = queue_parser.add_subparsers(dest="queue_cmd", required=True)
    qb = queue_sub.add_parser(
        "bid", help="set the bid of waiting tickets; higher bids are admitted first, within every "
                    "limit, and running jobs are never stopped")
    qb.add_argument("bid", type=int)
    which = qb.add_mutually_exclusive_group(required=True)
    which.add_argument("--cpu", action="store_true", help="this machine's CPU queue")
    which.add_argument("--modal", metavar="PROFILE", help="the queue of this Modal profile's account")
    qb.add_argument("--directory", type=Path, help="CPU queue directory (default: the Pasar state directory)")
    qb.add_argument("--project", help="tickets attributed to exactly this project")
    qb.add_argument("--run", help="tickets for this run id; fails if it names runs in more than one project")
    qb.add_argument("--ticket", help="one ticket, by file name or the token after its second dash")

    s = add("submit", "queue a job")
    s.add_argument("--time", required=True, help="estimated runtime, e.g. 2h30m")
    s.add_argument("--mem", help="with --cpu, estimate peak RAM (required in pools with a RAM budget). "
                   "For GPU jobs, reserve this much GPU memory (e.g. 24G) or omit for the whole GPU (recommended)")
    s.add_argument("--bid", type=int, help="priority (default 1000); higher bids go first")
    s.add_argument("--preempt", action="store_true", help="may stop running jobs with a lower bid to start now (never carried over)")
    s.add_argument("--non-preemptible", action="store_true",
                   help="other jobs may never stop this one")
    s.add_argument("--grace", help="time to save a checkpoint when stopped (default 120s)")
    s.add_argument("--retries", type=int, default=0)
    s.add_argument("--name", default="")
    s.add_argument("--note", required=True, help="required: what the job is for, shown in the dashboard and `pasar show`")
    s.add_argument("--tag", action="append", default=[])
    s.add_argument("--by", default=None, help="who is submitting (default: $USER)")
    s.add_argument("--cwd", default=None)
    s.add_argument("--no-env", action="store_true", help="don't pass your environment")
    s.add_argument("--on", dest="target", default="local",
                   help="run on another machine of the cluster (its code is bundled and sent "
                        "along), on `any` machine that can start it soonest, or on this cloud "
                        "target instead of the local GPU (e.g. modal), or on one account of a "
                        "group of them, picked at submit; a cloud job lands awaiting approval "
                        "instead of running right away")
    s.add_argument("--cpu", action="store_true",
                   help="queue a background CPU job in the machine's CPU slots instead of a "
                        "GPU job; its output is kept for `pasar` logs on the dashboard")
    s.add_argument("--mps", action="store_true",
                   help="with --cpu, the job uses the Mac's GPU: run one --mps job at a time")
    s.add_argument("--gpu", help="cloud only: GPU type, e.g. H100 or H100:4")
    s.add_argument("--data", action="append", default=[],
                   help="cloud only: not wired up yet (rejected) — a cloud job's input data "
                        "has to arrive with the provider work, not through pasar submit")
    s.add_argument("--env", dest="env_keys", action="append", default=[], metavar="KEY",
                   help="cloud only: pass this environment variable through by name "
                        "(repeatable); local jobs already capture the whole environment")
    s.add_argument("--max-cost", type=float,
                   help="cloud only: dollars one attempt may spend. Refuses the submit if the "
                        "estimate already exceeds it, and otherwise pauses the job once it has "
                        "spent that much — which is sooner than --time x the target's timeout "
                        "factor, so a cap buys fewer hours as well as fewer dollars")
    s.add_argument("--storage", metavar="SIZE",
                   help="cloud only: how much the job will leave in its persist dir, e.g. 6G, for "
                        "a target with a storage limit (Hugging Face). More jobs run at once when "
                        "each says what it needs; without it pasar goes by similar finished jobs")
    s.add_argument("--budget", metavar="NAME",
                   help="cloud only: pay from this budget a person created on the web UI, so the "
                        "job launches without a separate approval while the budget covers it. "
                        "Without --on it uses the budget's account, if it has just one")
    s.add_argument("command", nargs=argparse.REMAINDER, help="-- command to run")

    ls = add("ls", "list jobs")
    ls.add_argument("--all", action="store_true", help="include older finished jobs")
    ls.add_argument("--state")

    for name, help_ in (("show", "show one job"), ("cancel", "cancel a job")):
        add(name, help_).add_argument("id", type=int)

    lg = add("logs", "print a job's output (MACHINE·ID for a job sent to another machine)")
    lg.add_argument("id")
    lg.add_argument("-f", "--follow", action="store_true")

    b = add("bid", "change a job's bid")
    b.add_argument("id", type=int)
    b.add_argument("bid", type=int)
    b.add_argument("--preempt", action="store_true", help="may stop running jobs with a lower bid to start now (never carried over)")

    r = add("restart", "requeue a finished job")
    r.add_argument("id", type=int)
    r.add_argument("--mem")
    r.add_argument("--whole-gpu", action="store_true")
    r.add_argument("--time")
    r.add_argument("--bid", type=int)
    r.add_argument("--retries", type=int)
    r.add_argument("--preempt", action="store_true", help="may stop running jobs with a lower bid to start now (never carried over)")

    w = add("wait", "wait for a job to finish; exit code reflects the outcome "
                    "(MACHINE·ID for a job sent to another machine)")
    w.add_argument("id")
    w.add_argument("--timeout", type=float, default=None, help="seconds")
    w.add_argument("--interval", type=float, default=2.0, help=argparse.SUPPRESS)

    pl = add("pull", "fetch a finished cloud job's results, or the work directory of a job sent "
                     "to another machine (MACHINE·ID, or MACHINE·cID for a CPU job), to local "
                     "disk, then delete the remote copy")
    pl.add_argument("id")
    pl.add_argument("--to", help="destination directory (default: the daemon's pull_dir/<id>/ "
                                 "for a cloud job, ./pasar-pulls/<machine>-<id>/ for a machine)")
    pl.add_argument("--keep", action="store_true", help="leave the remote copy in place instead of deleting it once verified")

    add("status", "machine and memory pool status")
    mt = add("maintenance", "hold new jobs on this machine so it can be shut down once the "
                            "running ones finish; the queue is kept, also across a reboot")
    mt.add_argument("switch", nargs="?", choices=("on", "off"), help="omit to see the state")
    c = add("cloud", "cloud targets: budgets, spend, rates and jobs awaiting approval")
    csub = c.add_subparsers(dest="cloud_cmd")
    chk = csub.add_parser("check", help="verify every configured target's profile, workspace "
                          "and credit; exits non-zero if any is unusable or two share a "
                          "workspace. Works without a daemon running")
    chk.add_argument("--json", action="store_true", help="machine-readable output")
    g = sub.add_parser("guide", help="print the agent guide (works without a daemon running)")
    g.add_argument("topic", nargs="?", choices=sorted(TOPICS),
                   help="print one topic's guide instead, e.g. `cloud` before any cloud work")
    return p


def run(args, client: httpx.Client) -> int:
    if args.cmd == "guide":
        sys.stdout.write(load_guide(args.topic))
        return 0
    if args.cmd == "cloud" and getattr(args, "cloud_cmd", None) == "check":
        # Never talks to pasard: it reads pasar's own config file directly, so it still works as
        # a health check when pasard is down.
        result = check_targets(sorted(load_config().clouds.values(), key=lambda t: t.group))
        if args.json:
            print(json.dumps({"ok": result.ok, "collisions": result.collisions,
                              "targets": [asdict(t) for t in result.targets]}, indent=2))
        else:
            print_cloud_check(result)
        return 0 if result.ok else EX_CLOUD_CHECK
    out = (lambda obj: print(json.dumps(obj, indent=2))) if args.json else None
    if args.cmd == "submit":
        command = args.command[1:] if args.command[:1] == ["--"] else args.command
        if not command:
            raise SystemExit(EX_USAGE)
        if args.mps and not args.cpu:
            raise ApiError("--mps needs --cpu: a Mac GPU job runs in a CPU slot")
        if args.mps and args.target == "any":
            raise ApiError("--mps needs a named Mac, not --on any")
        if args.budget and args.cpu:
            raise ApiError("--budget pays for cloud jobs; a CPU job costs nothing")
        cwd = os.path.abspath(args.cwd or os.getcwd())
        machine = None
        if args.target != "local":
            cluster = call(client, "GET", "/api/cluster")
            if args.target == "any":
                machine, why = choose_machine(cluster, args)
                print(why, file=sys.stderr)
            elif args.target in {m["name"] for m in cluster["machines"]}:
                machine = args.target
            elif args.cpu:
                raise ApiError(f"no machine named {args.target!r} in this cluster")
            if machine is not None and args.budget:
                raise ApiError("--budget pays for cloud jobs: name one of its accounts with --on")
            if machine is not None and machine != cluster["self"]:
                return submit_remote(client, args, machine, cluster["self"], command, cwd, out)
        if args.cpu:
            body = {"argv": command, "cwd": cwd, "time": args.time, "name": args.name,
                    "mem": args.mem, "mps": args.mps}
            result = call(client, "POST", "/api/cpu/jobs", json=body)
            if out:
                out(result)
            else:
                print_submitted(result)
            return 0
        body = {
            "command": command[0] if len(command) == 1 else shlex.join(command),
            "time": args.time, "cwd": cwd,
            "mem": args.mem, "bid": args.bid, "preempt": args.preempt, "preemptible": not args.non_preemptible,
            "grace": args.grace, "retries": args.retries, "name": args.name, "note": args.note,
            "tags": args.tag, "submitter": args.by or getpass.getuser(),
            "env": None if args.no_env else dict(os.environ),
            "target": "local" if machine else args.target, "gpu": args.gpu,
            "env_keys": args.env_keys,
            "data": args.data, "max_cost": args.max_cost, "budget": args.budget,
            "storage": args.storage,
        }
        job = call(client, "POST", "/api/jobs", json=body)
        if out:
            out(job)
        elif job.get("cloud"):
            c = job["cloud"]
            cap_note = _cap_note(c)
            owner = f" ({c['owner']}'s account)" if c.get("owner") else ""
            print(f"submitted #{job['id']} {job['name']} ({_state(job)}) on {c['target']}{owner}")
            print(f"  estimated {_money(c['estimated_cost'])}, "
                  f"capped at {_money(c['max_cost'])}{cap_note} for this run")
            if c.get("full_seconds") and (c.get("approved_seconds") or 0) < c["full_seconds"]:
                print(f"  it will be paused after {fmt_duration(c['approved_seconds'])}"
                      f" instead of {fmt_duration(c['full_seconds'])}, to stay under that cap")
            if c.get("storage_need") is not None:
                print(f"  reserves {_storage_note(c)}")
            if c.get("budget") and job["state"] != "awaiting":
                print(f"  approved from budget {c['budget']}; it launches when {c['target']} has "
                      "room")
            else:
                if c.get("budget_refusal"):
                    print(f"  not paid from budget {c['budget']} yet: {c['budget_refusal']}")
                print("  a person has to approve it before it launches: Approve… on the web UI's "
                      "Cloud card")
        else:
            print(f"submitted #{job['id']} {job['name']} ({_state(job)})")
    elif args.cmd == "ls":
        params = {"all": args.all}
        if args.state:
            params["state"] = args.state
        jobs = call(client, "GET", "/api/jobs", params=params) + peer_jobs(client, args)
        out(jobs) if out else print_table(jobs)
    elif args.cmd == "show":
        job = call(client, "GET", f"/api/jobs/{args.id}")
        out(job) if out else print_job(job)
    elif args.cmd == "cancel":
        job = call(client, "POST", f"/api/jobs/{args.id}/cancel")
        out(job) if out else print(f"#{job['id']} {job['state']}")
    elif args.cmd == "bid":
        body = {"bid": args.bid, "preempt": args.preempt}
        job = call(client, "PATCH", f"/api/jobs/{args.id}", json=body)
        extra = ", may preempt lower bids" if job["preempt"] else ""
        out(job) if out else print(f"#{job['id']} bid is now {job['bid']}{extra}")
    elif args.cmd == "restart":
        body = {"mem": args.mem, "whole_gpu": args.whole_gpu, "time": args.time,
                "bid": args.bid, "retries": args.retries, "preempt": args.preempt}
        job = call(client, "POST", f"/api/jobs/{args.id}/restart", json=body)
        out(job) if out else print(f"#{job['id']} requeued")
    elif args.cmd == "pull":
        if not args.id.isdigit():
            return pull_remote(client, args, out)
        body = {"to": os.path.abspath(args.to) if args.to else None, "keep": args.keep}
        # No read timeout: a multi-GiB checkpoint can take a long time to fetch, and the server
        # sends nothing back until the whole thing (download, verify, maybe delete) is done.
        result = call(client, "POST", f"/api/jobs/{args.id}/pull", json=body,
                      timeout=httpx.Timeout(30, read=None))
        if out:
            out(result)
        elif result["files"] == 0:
            print(f"#{args.id}: nothing on the volume to pull")
        else:
            where = "deleted the remote copy" if result["deleted"] else "kept the remote copy"
            print(f"#{args.id}: pulled {result['files']} file(s), {fmt_gib(result['bytes'])} "
                  f"to {result['dest']} ({where})")
            if result.get("note"):
                print(result["note"])
    elif args.cmd == "logs":
        machine, kind, number = parse_id(args.id)
        path = job_path(machine, kind, number) + "/logs"
        if kind:
            return cpu_logs(client, machine, number, path, args.follow, out)
        if args.follow:
            try:
                # The server sends a comment every ~15 s of quiet (see KEEPALIVE_INTERVAL), so
                # this stream can safely wait past the client's normal read timeout; only the
                # initial connect still needs to time out promptly.
                with client.stream("GET", path, params={"follow": True},
                                   timeout=httpx.Timeout(30, read=None)) as r:
                    if r.status_code >= 400:
                        r.read()
                        raise ApiError(_error_message(_response_detail(r)))
                    for line in r.iter_lines():
                        # SSE comment lines (e.g. ": keep-alive") and the blank lines between
                        # events are not data; only "data: " lines carry log text.
                        if line.startswith("data: "):
                            sys.stdout.write(json.loads(line[6:]).get("text", ""))
                            sys.stdout.flush()
            except httpx.TransportError as e:
                raise ConnectionError(f"cannot reach pasard at {client.base_url}: {e}") from e
        else:
            r = call(client, "GET", path)
            out(r) if out else sys.stdout.write(r["text"])
    elif args.cmd == "wait":
        machine, kind, number = parse_id(args.id)
        label = f"#{number}" if machine is None else args.id
        deadline = None if args.timeout is None else time.monotonic() + args.timeout
        while True:
            if kind:
                job = cpu_job(client, machine, number)
                done = job["state"] == "ended"
            else:
                job = call(client, "GET", job_path(machine, kind, number))
                done = job["state"] in ("completed", "failed", "cancelled")
            if done:
                if out:
                    out(job)
                elif kind:  # CPU jobs keep no exit status
                    print(f"{label} ended")
                else:
                    print(f"{label} {_state(job)} {job['summary']}".rstrip())
                return 0 if kind else wait_code(job)
            if deadline is not None and time.monotonic() >= deadline:
                out(job) if out else print(f"{label} still {job['state']}")
                return WAIT_TIMEOUT
            time.sleep(args.interval)
    elif args.cmd == "maintenance":
        if args.switch:
            call(client, "POST", "/api/maintenance", json={"on": args.switch == "on"})
        body = call(client, "GET", "/api/cpu")
        since = body["maintenance"]
        cpu_running = sum(j["state"] == "running" for j in body["jobs"])
        # A CPU-only pasard has no GPU jobs to list.
        jobs = call(client, "GET", "/api/jobs") if body["gpu_dashboard"] else []
        local = [j for j in jobs if not j["cloud"]]
        gpu_running = [j for j in local if j["state"] in ("running", "stopping")]
        queued = sum(j["state"] == "queued" for j in local)
        cpu_queued = sum(j["state"] == "queued" for j in body["jobs"])
        running = len(gpu_running) + cpu_running
        if out:
            out({"maintenance": since, "running": running, "queued": queued,
                 "cpu_queued": cpu_queued, "safe_to_shut_down": since is not None and not running})
        elif since is None:
            print("Maintenance is off. Jobs start as usual.")
        else:
            print(f"Maintenance is on since {_clock(since)}. {queued} queued job(s) held.")
            if running:
                left = max((j["remaining"] for j in gpu_running), default=0)
                print(f"Waiting for {running} running job(s) to finish"
                      + (f", about {fmt_duration(left)} left." if left and not cpu_running else "."))
            else:
                print("No jobs are running here: safe to shut down.")
            if cpu_queued:
                print(f"{cpu_queued} waiting CPU job(s) will be lost if the machine shuts down.")
    elif args.cmd == "status":
        s = call(client, "GET", "/api/status")
        if out:
            out(s)
        elif s.get("local_gpu") is False:
            print("No local GPU. Use pasar cloud for cloud targets and pasar cpu status for CPU jobs.")
        else:
            if s.get("maintenance") is not None:
                print("maintenance is on: nothing new starts (pasar maintenance off to end it)")
            print(f"pool      {fmt_gib(s['reserved'])} reserved of {fmt_gib(s['pool'])}, "
                  f"{fmt_gib(max(0, s['free']))} free")
            print(f"external  {fmt_gib(s['external'])} used outside pasar")
            print(f"memory    {fmt_gib(s['mem_available'])} available, "
                  f"pressure {s['psi_some_avg10']:.1f}%")
    elif args.cmd == "cloud":
        body = call(client, "GET", "/api/cloud")
        out(body) if out else print_cloud(body)
    return 0


def print_submitted(result: dict) -> None:
    job = result["job"]
    prefix = "c" if result["kind"] == "cpu" else ""
    print(f"submitted {result['machine']}·{prefix}{result['id']} {job['name']} ({job['state']})")


def choose_machine(cluster: dict, args) -> tuple[str, str]:
    """For `--on any`: a reachable machine that can start the job now, else the one with the
    fewest jobs queued ahead of it, this machine on a tie. Returns it and a line saying why."""
    try:
        mem = parse_size(args.mem) if args.mem is not None else None
    except (ValueError, OverflowError) as exc:
        raise ApiError(f"invalid --mem value {args.mem!r}") from exc
    if args.cpu and mem is not None and mem <= 0:
        raise ApiError("--mem must be positive")
    rows = []
    rejected = False
    for m in cluster["machines"]:
        if not m["reachable"]:
            continue
        held = (m.get("cpu") or {}).get("maintenance") is not None
        if args.cpu:
            if not m.get("cpu"):
                continue
            budget = m["cpu"].get("memory_bytes")
            if budget is not None and (mem is None or mem > budget):
                rejected = True
                continue
            jobs = m["cpu"]["jobs"]
            slots = (m["cpu"].get("capacity") or {}).get("max_jobs") or 1
            free = slots - sum(j["state"] == "running" for j in jobs)
            queued = sum(j["state"] == "queued" for j in jobs)
            can = free > 0 and queued == 0
            room = f"{free} free CPU slot(s)"
            if budget is not None:
                available = max(0, budget - m["cpu"].get("memory_reserved", 0))
                can = can and available >= mem
                room += f", {fmt_gib(available)} RAM free"
        else:
            if not m.get("snapshot"):
                continue
            status = m["snapshot"]["status"]
            if status.get("local_gpu") is False:
                continue
            queued = sum(j["state"] == "queued" and not j.get("cloud")
                         for j in m["snapshot"]["jobs"])
            can = status["free"] >= (mem if mem is not None else status["pool"]) and queued == 0
            room = f"{fmt_gib(max(0, status['free']))} GPU memory free"
        rows.append((held, held or not can, queued, not m["self"], m["name"], room))
    if not rows:
        if rejected:
            if mem is None:
                raise ApiError("all reachable CPU pools require --mem with an estimate of peak RAM")
            raise ApiError(f"--mem {args.mem} exceeds every reachable CPU pool's RAM budget")
        kind = "CPU queue" if args.cpu else "GPU"
        raise ApiError(f"--on any: no reachable machine has a {kind}")
    held, cannot, queued, _, name, room = min(rows)
    if held:
        return name, f"--on any: {name}, held until its maintenance ends"
    if not cannot:
        return name, f"--on any: {name}, where it can start now ({room})"
    others = ", ".join(f"{r[4]} {r[2]}" for r in sorted(rows) if r[4] != name)
    return name, (f"--on any: {name}, where the fewest jobs are queued ahead ({queued}"
                  + (f"; {others}" if others else "") + ")")


def submit_remote(client: httpx.Client, args, machine: str, origin: str, command: list[str],
                  cwd: str, out) -> int:
    """Bundle the code around `cwd` and send the job from `origin`, this machine, to `machine`
    through this machine's pasard."""
    job = {"argv": command, "time": args.time, "cpu": args.cpu, "mps": args.mps, "name": args.name,
           "note": args.note, "tags": args.tag, "submitter": args.by or getpass.getuser(),
           "mem": args.mem, "bid": args.bid, "preempt": args.preempt,
           "preemptible": not args.non_preemptible, "grace": args.grace,
           "retries": args.retries}
    with tempfile.TemporaryDirectory(prefix="pasar-bundle-") as tmp:
        tar = Path(tmp) / "code.tar"
        try:
            _, rel_cwd, _ = snapshot_code(cwd, tar, remote.BUNDLE_MAX)
        except BundleError as e:
            raise ApiError(str(e)) from None
        line = json.dumps({**job, "rel_cwd": rel_cwd, "origin": origin}).encode()

        def body():
            yield line + b"\n"
            with tar.open("rb") as stream:
                while chunk := stream.read(1 << 20):
                    yield chunk

        result = call(client, "POST", f"/api/machines/{machine}/remote/jobs", content=body(),
                      headers={"content-type": "application/octet-stream"},
                      timeout=httpx.Timeout(30, read=None))
    out(result) if out else print_submitted(result)
    return 0


def parse_id(text: str) -> tuple[str | None, str, int]:
    """A job id: `12` here, or `spark·12` / `spark·c3` (CPU) on another machine, with `:`
    accepted for `·`. Returns (machine or None, "cpu/" or "", number)."""
    if text.isdigit():
        return None, "", int(text)
    machine, sep, job = text.replace(":", "·").partition("·")
    kind = "cpu/" if job.startswith("c") else ""
    number = job[1:] if kind else job
    if not sep or not machine or not number.isdigit():
        raise ApiError(f"expected a job id like 12, spark·12 or spark·c3, got {text!r}")
    return machine, kind, int(number)


def job_path(machine: str | None, kind: str, number: int) -> str:
    """The API path of a job, through this machine's pasard when it ran elsewhere."""
    return f"/api/{kind}jobs/{number}" if machine is None else \
        f"/api/machines/{machine}/{kind}jobs/{number}"


def cpu_job(client: httpx.Client, machine: str | None, number: int) -> dict:
    path = "/api/cpu" if machine is None else f"/api/machines/{machine}/cpu"
    for job in call(client, "GET", path)["jobs"]:
        if job["id"] == number:
            return job
    raise ApiError(f"no CPU job {number}" + (f" on {machine}" if machine else ""))


def cpu_logs(client: httpx.Client, machine: str | None, number: int, path: str, follow: bool,
             out) -> int:
    """A CPU job's output. Its endpoint cannot stream, so -f polls until the job has ended."""
    r = call(client, "GET", path)
    if out and not follow:
        out(r)
        return 0
    sys.stdout.write(r["text"])
    sys.stdout.flush()
    while follow:
        ended = cpu_job(client, machine, number)["state"] == "ended"
        r = call(client, "GET", path, params={"offset": r["offset"]})
        sys.stdout.write(r["text"])
        sys.stdout.flush()
        if ended:
            break
        time.sleep(1)
    return 0


def peer_jobs(client: httpx.Client, args) -> list[dict]:
    """Jobs this machine sent to its peers, with ids like `spark·12` and `spark·c3`. A peer
    that cannot be read is named on stderr and skipped."""
    try:
        cluster = call(client, "GET", "/api/cluster")
    except ApiError:
        return []  # a pasard without cluster support
    me, jobs = cluster["self"], []
    for m in cluster["machines"]:
        if m["self"]:
            continue
        name = m["name"]
        try:
            if m.get("snapshot"):  # it has a GPU queue
                params = {"all": args.all, **({"state": args.state} if args.state else {})}
                for j in call(client, "GET", f"/api/machines/{name}/jobs", params=params):
                    if j["submitter"].endswith(f"@{me}"):
                        jobs.append({**j, "id": f"{name}·{j['id']}", "machine": name})
            for j in call(client, "GET", f"/api/machines/{name}/cpu")["jobs"]:
                if j.get("origin") == me and args.state in (None, j["state"]):
                    jobs.append({**j, "id": f"{name}·c{j['id']}", "machine": name, "cpu": True})
        except (ApiError, ConnectionError) as e:
            print(f"pasar: skipped {name}: {e}", file=sys.stderr)
    return jobs


def pull_remote(client: httpx.Client, args, out) -> int:
    """`pasar pull MACHINE·ID`: fetch a finished job's work directory from the machine it ran
    on, unpack it, and delete it there unless --keep."""
    machine, kind, number = parse_id(args.id)
    job = ("c" if kind else "") + str(number)
    dest = Path(args.to or Path("pasar-pulls") / f"{machine}-{job}").resolve()
    if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
        raise ApiError(f"{dest} already exists and is not empty")
    path = job_path(machine, kind, number) + "/workdir"
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dest.parent, prefix=".pasar-pull-", suffix=".tar") as tmp:
        try:
            with client.stream("GET", path, follow_redirects=True,
                               timeout=httpx.Timeout(30, read=None)) as r:
                if r.status_code >= 400:
                    r.read()
                    raise ApiError(_error_message(_response_detail(r)))
                for chunk in r.iter_bytes():
                    tmp.write(chunk)
        except httpx.TransportError as e:
            raise ConnectionError(f"cannot reach pasard at {client.base_url}: {e}") from e
        tmp.flush()
        try:
            remote.extract(Path(tmp.name), dest, max_bytes=None)
        except remote.BundleRejected as e:
            raise ApiError(str(e)) from None
    if not args.keep:
        call(client, "DELETE", path, follow_redirects=True)
    result = {"id": args.id, "dest": str(dest), "deleted": not args.keep}
    if out:
        out(result)
    else:
        where = "deleted the remote copy" if not args.keep else "kept the remote copy"
        print(f"{args.id}: pulled to {dest} ({where})")
    return 0


def run_queue(args: argparse.Namespace) -> int:
    from pasar.cpu_history import _cpu_identity

    if args.project is None and args.run is None and args.ticket is None:
        raise ValueError("name the tickets with --project, --run or --ticket")
    if args.cpu:
        directory = (args.directory or cpu.default_directory()).expanduser()
    else:
        directory = modal_accounts.directory(args.modal)
    matched = []
    for row in cpu.status(directory)["waiters"]:
        identity = _cpu_identity(row)
        if (args.ticket is not None and args.ticket not in (row["ticket"], cpu.ticket_token(row["ticket"]))
                or args.project is not None and identity["project"] != args.project
                or args.run is not None and identity["run"] != args.run):
            continue
        matched.append((row, identity))
    if not matched:
        raise ValueError("no waiting ticket matches")
    projects = {identity["project"] for _, identity in matched}
    if args.run is not None and args.project is None and len(projects) > 1:
        names = ", ".join(sorted(str(p) for p in projects))
        raise ValueError(f"run {args.run} is waiting in more than one project ({names}); add --project")
    cpu.set_bids(directory, {cpu.ticket_token(row["ticket"]): args.bid for row, _ in matched})
    tokens = {cpu.ticket_token(row["ticket"]) for row, _ in matched}
    for position, row in enumerate(cpu.status(directory)["waiters"], 1):
        if cpu.ticket_token(row["ticket"]) in tokens:
            identity = _cpu_identity(row)
            label = " ".join(filter(None, (identity["project"], identity["run"] or identity["name"])))
            print(f"#{position}  bid {row['bid']}  {label or row['ticket']}")
    return 0


def run_cpu(args: argparse.Namespace) -> int:
    directory = (args.directory or cpu.default_directory()).expanduser()
    if args.cpu_cmd == "setup":
        recommended, rationale = cpu_setup.recommend(*cpu_setup.detect_resources())
        try:
            memory = parse_size(args.memory) if args.memory is not None else None
        except OverflowError as exc:
            raise ValueError("invalid --memory value") from exc
        capacity, wrote = cpu_setup.install(
            directory, recommended, update=args.update, limit=args.limit, threads=args.threads,
            memory=memory,
        )
        budget = cpu.memory_budget(directory)
        if budget is None:
            print(rationale)
            print(f"Recommended {recommended.max_jobs} job(s), "
                  f"{recommended.threads_per_job} thread(s) per job.")
        print(f"{'Saved' if wrote else 'Kept'} {capacity.max_jobs} job(s), "
              f"{capacity.threads_per_job} thread(s) per job in {directory / 'capacity.json'}.")
        if budget is not None:
            print(f"CPU RAM budget {fmt_gib(budget)}. New jobs require --mem.")
        return 0
    if args.cpu_cmd == "run":
        command = args.command[1:] if args.command[:1] == ["--"] else args.command
        if not command or not command[0]:
            raise ValueError("a command is required; use pasar cpu run -- COMMAND [ARG ...]")
        name = args.name if args.name is not None else Path(command[0]).name
        if not name.strip():
            raise ValueError("name must not be blank")
        est_runtime = None if args.time is None else parse_duration(args.time)
        try:
            mem_request = parse_size(args.mem) if args.mem is not None else None
        except OverflowError as exc:
            raise ValueError(f"invalid --mem value {args.mem!r}") from exc
        cpu.run(directory, args.limit, name, command, threads=args.threads, est_runtime=est_runtime,
                mem_request=mem_request, mps=args.mps)
        return 0

    snapshot = cpu.status(directory)
    if args.json:
        print(json.dumps(snapshot))
        return 0
    if capacity := snapshot["capacity"]:
        threads = capacity["threads_per_job"]
        unit = "thread" if threads == 1 else "threads"
        print(f"Pool capacity is {capacity['max_jobs']} jobs and {threads} {unit} per job.")
    budget = snapshot["memory_bytes"]
    if budget is not None:
        print(f"RAM reserved {fmt_gib(snapshot['memory_reserved'])} of {fmt_gib(budget)}. New jobs require --mem.")

    def ram(row):
        if type(row.get("mem_request")) is int:
            return f"  RAM {fmt_gib(row['mem_request'])}"
        return "  RAM unknown (legacy)" if budget is not None else ""

    for entry in snapshot["holders"]:
        label = entry.get("name") or entry.get("run") or "unnamed"
        print(f"running  slot {entry['slot']}  {label} (pid {entry.get('pid', '?')}){ram(entry)}")
    for entry in snapshot["waiters"]:
        label = entry.get("name") or entry.get("run") or "unnamed"
        print(f"waiting  limit {entry['limit']}  bid {entry['bid']}  {label} (pid {entry.get('pid', '?')}){ram(entry)}")
    if not snapshot["holders"] and not snapshot["waiters"]:
        print("CPU queue is empty.")
    return 0


def main(argv: list[str] | None = None, client: httpx.Client | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as e:
        return int(e.code or 0)
    if args.cmd == "queue":
        try:
            return run_queue(args)
        except (OSError, ValueError) as e:
            print(f"pasar queue: {e}", file=sys.stderr)
            return EX_USAGE if isinstance(e, ValueError) else EX_UNAVAILABLE
    if args.cmd == "cpu":
        try:
            return run_cpu(args)
        except KeyboardInterrupt:
            return 130
        except (cpu.CommandError, OSError, ValueError) as e:
            print(f"pasar cpu: {e}", file=sys.stderr)
            if isinstance(e, cpu.CommandError):
                return e.exit_code
            return EX_USAGE if isinstance(e, ValueError) else EX_UNAVAILABLE
    try:
        client = client or httpx.Client(base_url=base_url(), timeout=30, follow_redirects=True)
        return run(args, client)
    except SystemExit as e:
        return int(e.code or 0)
    except ConnectionError as e:
        print(f"pasar: {e}", file=sys.stderr)
        return EX_UNAVAILABLE
    except ApiError as e:
        print(f"pasar: {e}", file=sys.stderr)
        return EX_API


if __name__ == "__main__":
    sys.exit(main())
