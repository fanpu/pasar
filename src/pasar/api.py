"""HTTP API. Handlers that read or change GPU scheduler state run on the daemon's event loop."""

import asyncio
import hashlib
import json
import math
import os
import shlex
import shutil
import time
from dataclasses import asdict
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    StreamingResponse,
)
from pydantic import BaseModel, Field, StrictInt, field_validator
from starlette.middleware.gzip import DEFAULT_EXCLUDED_CONTENT_TYPES, GZipMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from pasar import __version__, cpu, modal_accounts, remote
from pasar.cluster import Cluster
from pasar.config import Config
from pasar.cpu_history import CpuRecorder, _cpu_identity
from pasar.daemon import UNSET, Conflict, Daemon, NotFound
from pasar.guide import load_guide
from pasar.mascot import manifest, resolve, resolve_builtin, resolve_job
from pasar.metrics import Prometheus
from pasar.modal_history import ModalRecorder, pasar_job_id
from pasar.models import TERMINAL, JobSpec, State
from pasar.queue_detail import queue_detail
from pasar.spend import Spend
from pasar.units import parse_duration, parse_size
from pasar.views import (
    attempt_view,
    budget_view,
    cloud_snapshot_view,
    cloud_status_view,
    job_view,
    schedule_projection,
    spark_view,
    status_view,
)

RECENT = 86400
MAX_SPARK_IDS = 200  # more rows than a dashboard ever shows at once
KEEPALIVE_INTERVAL = 15.0  # seconds of quiet before an SSE stream sends a `: keep-alive` comment
_MAX_INT = 2**62  # keeps user-supplied numbers well clear of sqlite's signed-64-bit columns

WEBUI_DIR = Path(__file__).parent / "webui"
_UNBUILT = ("<!doctype html><meta charset=utf-8><title>pasar</title>"
            "<p>pasar web UI is not built. In a clone: build it "
            "(<code>cd web && npm ci && npm run build</code>) and reinstall "
            "(<code>uv tool install --force --reinstall .</code>), or run pasard from the clone.</p>")


def _bounded(v):
    """A field_validator for fields that mix str and int (parsed later by parse_duration /
    parse_size): reject an out-of-range int, leave strings and None alone."""
    if isinstance(v, int) and not isinstance(v, bool) and not (0 <= v <= _MAX_INT):
        raise ValueError(f"out of range (0..{_MAX_INT}): {v}")
    return v


def _absolute(v):
    """A field_validator for a path the daemon will use directly: its own cwd is not the
    caller's, so a relative one would land somewhere nobody asked for. The CLI already resolves
    `--to` before sending it; this is what stops anyone talking to the API straight from getting
    a surprise instead."""
    if v is not None and not Path(v).is_absolute():
        raise ValueError(f"must be an absolute path, got {v!r}")
    return v


class SubmitBody(BaseModel):
    command: str
    time: str | int
    cwd: str
    mem: str | int | None = None
    bid: int | None = Field(default=None, ge=0, le=_MAX_INT)
    preempt: bool = False
    preemptible: bool = True
    grace: str | int | None = None
    retries: int = Field(default=0, ge=0, le=_MAX_INT)
    name: str = ""
    note: str = Field(min_length=1, pattern=r"\S")
    tags: list[str] = []
    submitter: str = ""
    env: dict[str, str] | None = None
    target: str = "local"
    gpu: str | None = None
    env_keys: list[str] = []
    data: list[str] = []
    max_cost: float | None = Field(default=None, ge=0)
    budget: str | None = None
    storage: str | int | None = None

    _bounded_mixed = field_validator("time", "mem", "grace", "storage")(_bounded)


class BudgetBody(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    amount: float = Field(gt=0, allow_inf_nan=False)
    targets: list[str]
    expires_in: float | None = Field(default=None, gt=0, allow_inf_nan=False)  # seconds
    passcode: str


class MaintenanceBody(BaseModel):
    on: bool


class RemoteJobBody(BaseModel):
    """The first line of `POST /api/remote/jobs`: a job sent from another machine, whose code
    follows as a tar. `rel_cwd` is the working directory inside that code."""
    argv: list[str] = Field(min_length=1)
    time: str | int
    cpu: bool = False
    mps: bool = False
    origin: str = ""
    rel_cwd: str = "."
    name: str = ""
    note: str = Field(min_length=1, pattern=r"\S")
    tags: list[str] = []
    submitter: str = ""
    mem: str | StrictInt | None = None
    bid: int | None = Field(default=None, ge=0, le=_MAX_INT)
    preempt: bool = False
    preemptible: bool = True
    grace: str | int | None = None
    retries: int = Field(default=0, ge=0, le=_MAX_INT)

    _bounded_mixed = field_validator("time", "mem", "grace")(_bounded)


class CpuJobBody(BaseModel):
    """A CPU job for this machine's queue, run in place in `cwd`."""
    argv: list[str] = Field(min_length=1)
    time: str | int
    cwd: str
    name: str = ""
    mem: str | StrictInt | None = None
    mps: bool = False

    _bounded_mixed = field_validator("time", "mem")(_bounded)
    _absolute_cwd = field_validator("cwd")(_absolute)


class PatchBody(BaseModel):
    bid: int | None = Field(default=None, ge=0, le=_MAX_INT)
    preempt: bool | None = None


class PullBody(BaseModel):
    to: str | None = None
    keep: bool = False

    _absolute_to = field_validator("to")(_absolute)


class RestartBody(BaseModel):
    mem: str | int | None = None
    whole_gpu: bool = False
    time: str | int | None = None
    bid: int | None = Field(default=None, ge=0, le=_MAX_INT)
    retries: int | None = Field(default=None, ge=0, le=_MAX_INT)
    preempt: bool = False  # never carried over from the previous run

    _bounded_mixed = field_validator("time", "mem")(_bounded)


def _sse(data: dict, event: str | None = None) -> str:
    head = f"event: {event}\n" if event else ""
    return f"{head}data: {json.dumps(data)}\n\n"


def _read_chunk(path: Path, offset: int, limit: int = 1 << 20) -> tuple[str, int]:
    if not path.exists():
        return "", offset
    with path.open("rb") as f:
        f.seek(offset)
        data = f.read(limit)
    return data.decode("utf-8", errors="replace"), offset + len(data)


async def _wait_or_sleep(shutdown: asyncio.Event | None, seconds: float) -> None:
    """The generators below poll every `seconds`; when a `shutdown` event is given, wake up
    immediately once it's set instead of finishing out the poll interval."""
    if shutdown is None:
        await asyncio.sleep(seconds)
        return
    try:
        await asyncio.wait_for(shutdown.wait(), timeout=seconds)
    except TimeoutError:
        pass


async def _follow_logs(daemon: Daemon, job_id: int, path: Path, offset: int,
                        shutdown: asyncio.Event | None = None):
    """SSE body for `GET .../logs?follow=1`: log text as it's written, a `: keep-alive` comment
    every `KEEPALIVE_INTERVAL` of quiet (so a client's read timeout doesn't trip), and an `end`
    event once the job is done or `shutdown` is set (daemon shutting down). A module-level
    function (rather than a route-local closure) so it can be driven directly in tests without
    a live HTTP stream."""
    off = offset
    last_sent = time.monotonic()
    while True:
        if shutdown is not None and shutdown.is_set():
            yield _sse({}, event="end")
            return
        text, new_off = _read_chunk(path, off)
        if text:
            off = new_off
            yield _sse({"text": text, "offset": off})
            last_sent = time.monotonic()
        elif daemon.job(job_id).state in TERMINAL:
            yield _sse({}, event="end")
            return
        else:
            if time.monotonic() - last_sent >= KEEPALIVE_INTERVAL:
                yield ": keep-alive\n\n"
                last_sent = time.monotonic()
            await _wait_or_sleep(shutdown, 0.5)


async def _stream_updates(daemon: Daemon, snapshot, limit: int | None,
                           shutdown: asyncio.Event | None = None):
    """SSE body for `GET /api/stream`: one snapshot per state change, plus the same keep-alive
    comment as `_follow_logs` if the daemon goes quiet for a while. Ends as soon as `shutdown`
    is set (daemon shutting down)."""
    seen, sent = None, 0
    last_sent = time.monotonic()
    while limit is None or sent < limit:
        if shutdown is not None and shutdown.is_set():
            return
        if daemon.version != seen:
            seen = daemon.version
            yield _sse(snapshot())
            sent += 1
            last_sent = time.monotonic()
        elif time.monotonic() - last_sent >= KEEPALIVE_INTERVAL:
            yield ": keep-alive\n\n"
            last_sent = time.monotonic()
        await _wait_or_sleep(shutdown, 0.5)


def _default_allowed_hosts(cfg: Config) -> list[str]:
    """Host allowlist for TrustedHostMiddleware: what pasard binds to (from `cfg.addresses()`,
    stripped of ports and brackets), always localhost, plus any extra names from
    `allowed_hosts` in config.toml (e.g. a Tailscale DNS name)."""
    hosts = {"localhost", "127.0.0.1", "::1", "[::1]"}
    for addr in cfg.addresses():
        host, _, _ = addr.rpartition(":")
        hosts.add(host.strip("[]"))
    hosts.update(cfg.allowed_hosts)
    return sorted(hosts)


def _new_app(cfg: Config, allowed_hosts: list[str] | None) -> FastAPI:
    app = FastAPI(title="pasar", version=__version__)
    # `allowed_hosts` here is *extra* names on top of the production defaults below (e.g.
    # TestClient's "testserver"); it must never be used to widen what production allows.
    hosts = _default_allowed_hosts(cfg)
    if allowed_hosts:
        hosts = [*hosts, *allowed_hosts]
    # The dashboard rereads its state every few seconds, often from a phone. Starlette skips event
    # streams by default, but each `/api/stream` message is a whole snapshot.
    app.add_middleware(GZipMiddleware, compresslevel=5, exclude_content_types=(
        *(t for t in DEFAULT_EXCLUDED_CONTENT_TYPES if t != "text/event-stream"),
        "application/x-tar"))
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)

    @app.middleware("http")
    async def same_origin_writes(request: Request, call_next):
        # Several POST routes run commands. A browser lets any page send a POST without a
        # preflight (text/plain or a bare blob), so refuse writes another site starts.
        if request.method not in ("GET", "HEAD", "OPTIONS") and _cross_site(request):
            return JSONResponse({"detail": "cross-site request refused"}, status_code=403)
        return await call_next(request)

    return app


def _cross_site(request: Request) -> bool:
    site = request.headers.get("sec-fetch-site")
    if site is not None:
        return site not in ("same-origin", "none")
    origin = request.headers.get("origin")
    if origin is None:
        return False
    return urlsplit(origin).hostname != urlsplit("//" + request.headers.get("host", "")).hostname


def create_app(daemon: Daemon, *, prom: Prometheus | None = None, wake=lambda: None,
               allowed_hosts: list[str] | None = None, webui_dir: Path | None = None,
               shutdown: asyncio.Event | None = None,
               cpu_recorder: CpuRecorder | None = None,
               modal_recorder: ModalRecorder | None = None,
               cluster: Cluster | None = None) -> FastAPI:
    cfg = daemon.cfg
    app = _new_app(cfg, allowed_hosts)

    @app.exception_handler(NotFound)
    async def _not_found(request: Request, exc: NotFound):
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(Conflict)
    async def _conflict(request: Request, exc: Conflict):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(ValueError)
    async def _invalid(request: Request, exc: ValueError):
        return JSONResponse({"detail": str(exc)}, status_code=422)

    def view(job, now=None, proj=None):
        now = daemon.clock() if now is None else now
        proj = schedule_projection(daemon, now) if proj is None else proj
        return job_view(daemon, job, now, proj)

    def listed(now: float, include_all: bool = False, state: str | None = None):
        jobs = daemon.store.list_jobs([State(state)] if state else None)
        if include_all or state:
            return jobs
        out = []
        for j in jobs:
            att = daemon.store.current_attempt(j.id)
            ended = att.end_time if att and att.end_time else j.queue_time
            if j.state not in TERMINAL or now - ended < RECENT:
                out.append(j)
        return out

    def snapshot() -> dict:
        now = daemon.clock()
        proj = schedule_projection(daemon, now)
        return {"status": status_view(daemon, now, proj),
                "jobs": [job_view(daemon, j, now, proj) for j in listed(now)],
                "cloud": cloud_snapshot_view(daemon, now, proj)}

    @app.post("/api/jobs", status_code=201)
    async def submit(body: SubmitBody):
        spec = JobSpec(
            command=body.command, est_runtime=parse_duration(body.time), cwd=body.cwd,
            mem_request=None if body.mem is None else parse_size(body.mem),
            bid=cfg.default_bid if body.bid is None else body.bid,
            preempt=body.preempt, preemptible=body.preemptible,
            grace=cfg.default_grace if body.grace is None else parse_duration(body.grace),
            retries=body.retries, name=body.name, note=body.note, tags=body.tags,
            submitter=body.submitter, env=body.env, target=body.target, gpu=body.gpu,
            env_keys=body.env_keys, data=body.data, max_cost=body.max_cost,
            storage=None if body.storage is None else parse_size(body.storage),
        )
        job = daemon.submit(spec, budget=body.budget)
        wake()
        return view(job)

    @app.get("/api/jobs")
    async def list_jobs(all: bool = False, state: str | None = None,
                        since: float | None = None, until: float | None = None):
        now = daemon.clock()
        proj = schedule_projection(daemon, now)
        if since is not None or until is not None:
            # Jobs that ran at some point in [since, until): the schedule chart's history.
            lo = since if since is not None else 0.0
            hi = until if until is not None else math.inf
            if math.isnan(lo) or math.isnan(hi) or hi <= lo:
                raise HTTPException(422, "need since < until")
            ids = daemon.store.job_ids_active_between(lo, hi)
            jobs = [j for j in (daemon.store.get_job(i) for i in ids) if j is not None]
            if state:
                jobs = [j for j in jobs if j.state == State(state)]
            return [job_view(daemon, j, now, proj) for j in jobs]
        return [job_view(daemon, j, now, proj) for j in listed(now, all, state)]

    @app.get("/api/jobs/{job_id}")
    async def get_job(job_id: int):
        job = daemon.job(job_id)
        return {**view(job), "attempts": [attempt_view(a) for a in daemon.store.attempts(job_id)]}

    @app.post("/api/jobs/{job_id}/cancel")
    async def cancel(job_id: int):
        job = daemon.cancel(job_id)
        wake()
        return view(job)

    # Deliberately no CLI equivalent: approval is a web-UI-only action, and the agent guide
    # tells agents never to call this — a person is meant to see the price before it launches.
    # `extend=1` is the same verb aimed at a different job: a *running* attempt whose own pace
    # projects it past its approved run time (`daemon.needs_more_time`), raising its ceiling
    # instead of admitting it to the queue. See `Daemon._extend`. `max_cost` is the person
    # raising the job's own --max-cost on the way (never lowering it, never past max_job_cost).
    # `target` is the account the approver was shown: a group job can move to another before
    # it launches, and a yes for one person's credit is refused rather than spent on another's.
    @app.post("/api/jobs/{job_id}/approve")
    async def approve(job_id: int, extend: bool = False, target: str | None = None,
                      max_cost: float | None = None):
        job = daemon.approve(job_id, extend=extend, target=target, max_cost=max_cost)
        wake()
        return view(job)

    @app.post("/api/jobs/{job_id}/reject")
    async def reject(job_id: int):
        job = daemon.reject(job_id)
        wake()
        return view(job)

    # Like approval, creating a budget is a person's call and has no CLI equivalent.
    @app.post("/api/budgets", status_code=201)
    async def create_budget(body: BudgetBody):
        budget = daemon.create_budget(body.name, body.amount, body.targets, body.expires_in,
                                      body.passcode)
        return budget_view(daemon, budget)

    @app.post("/api/budgets/{budget_id}/stop")
    async def stop_budget(budget_id: int):
        budget = daemon.stop_budget(budget_id)
        wake()
        return budget_view(daemon, budget)

    @app.patch("/api/jobs/{job_id}")
    async def patch(job_id: int, body: PatchBody):
        job = daemon.set_bid(job_id, body.bid, body.preempt)
        wake()
        return view(job)

    @app.post("/api/jobs/{job_id}/restart")
    async def restart(job_id: int, body: RestartBody | None = None):
        body = body or RestartBody()
        mem = UNSET
        if body.whole_gpu:
            mem = None
        elif body.mem is not None:
            mem = parse_size(body.mem)
        job = daemon.restart(
            job_id, mem_request=mem,
            est_runtime=None if body.time is None else parse_duration(body.time),
            bid=body.bid, retries=body.retries, preempt=body.preempt,
        )
        wake()
        return view(job)

    @app.post("/api/jobs/{job_id}/pull")
    async def pull(job_id: int, body: PullBody | None = None):
        body = body or PullBody()
        dest = Path(body.to) if body.to else None
        # A multi-GiB checkpoint can take minutes to fetch; off the event loop, like every other
        # provider call the daemon makes on its own tick.
        result = await asyncio.to_thread(daemon.pull, job_id, dest, body.keep)
        wake()
        return result

    # Deliberately not "/api/jobs/sparks": that would sit under the "/api/jobs/{job_id}" path and
    # only work as long as it stayed declared first, which is a trap for whoever reorders next.
    @app.get("/api/sparks")
    async def sparks(ids: str = ""):
        """Sparkline data for many jobs at once, so the dashboard table costs one request instead
        of one per row. Jobs without a plottable metric are simply absent from the result."""
        parts = [p for p in ids.split(",") if p]
        if len(parts) > MAX_SPARK_IDS:
            raise HTTPException(422, f"at most {MAX_SPARK_IDS} ids")
        try:
            job_ids = [int(p) for p in parts]
        except ValueError:
            raise HTTPException(422, "ids must be a comma-separated list of job ids") from None
        return spark_view(daemon.store, job_ids)

    @app.get("/api/jobs/{job_id}/events")
    async def events(job_id: int):
        daemon.job(job_id)
        return daemon.store.events(job_id)

    @app.get("/api/jobs/{job_id}/metrics")
    async def job_metrics(job_id: int):
        daemon.job(job_id)
        return daemon.store.metric_summaries(job_id)

    @app.get("/api/jobs/{job_id}/usage")
    async def job_usage(job_id: int):
        daemon.job(job_id)
        return [[t, v] for t, v in daemon.usage_history.get(job_id, ())]

    @app.get("/api/jobs/{job_id}/logs")
    async def logs(job_id: int, offset: int = Query(0, ge=0), follow: bool = False):
        daemon.job(job_id)
        path = daemon.job_dir(job_id) / "output.log"
        if not follow:
            text, new_offset = _read_chunk(path, offset)
            return {"text": text, "offset": new_offset}
        return StreamingResponse(_follow_logs(daemon, job_id, path, offset, shutdown=shutdown),
                                 media_type="text/event-stream")

    @app.get("/api/status")
    async def status():
        now = daemon.clock()
        return status_view(daemon, now, schedule_projection(daemon, now))

    @app.get("/api/cloud")
    async def cloud():
        now = daemon.clock()
        return cloud_status_view(daemon, now, schedule_projection(daemon, now))

    @app.get("/api/gpu")
    async def gpu(minutes: int = 30):
        if prom is None:
            return {"power_w": [], "temp_c": [], "util_pct": []}
        return await asyncio.to_thread(prom.gpu_series, minutes, daemon.clock())

    @app.get("/api/snapshot")
    async def snapshot_once():
        """One `/api/stream` snapshot, for a peer polling this machine."""
        return snapshot()

    @app.get("/api/stream")
    async def stream(limit: int | None = None):
        return StreamingResponse(_stream_updates(daemon, snapshot, limit, shutdown=shutdown),
                                 media_type="text/event-stream")

    @app.get("/llms.txt")
    async def llms_txt():
        return PlainTextResponse(load_guide())

    @app.get("/llms-cloud.txt")
    async def llms_cloud_txt():
        return PlainTextResponse(load_guide("cloud"))

    def _remote_workdir(job_id: int) -> Path:
        if daemon.job(job_id).state not in TERMINAL:
            raise HTTPException(409, f"job {job_id} has not finished; pull it once it has")
        record = remote.find("gpu", job_id)
        if record is None or not record.get("workdir"):
            raise HTTPException(404, f"job {job_id} was not sent from another machine, or its "
                                     "work directory was already removed")
        return record

    @app.get("/api/jobs/{job_id}/workdir")
    async def gpu_workdir(job_id: int):
        """The work directory of a job sent here from another machine, as a tar."""
        record = _remote_workdir(job_id)
        return StreamingResponse(remote.tar_stream(Path(record["workdir"])),
                                 media_type="application/x-tar")

    @app.delete("/api/jobs/{job_id}/workdir")
    async def gpu_workdir_delete(job_id: int):
        remote.remove_workdir(_remote_workdir(job_id))
        return {"deleted": True}

    def cloud_spend() -> list[dict]:
        # The usage tracker covers Modal only. Other providers' accounts come from the credit
        # pasard already read from each provider's own books.
        rows = []
        for target in cfg.clouds.values():
            if target.provider == "modal":
                continue
            cached = daemon.cached_credit(target)
            credit = cached[1] if cached else None
            used = credit.used if credit else None
            limit = credit.limit if credit else None
            rows.append({"name": target.name, "provider": target.provider, "aliases": [],
                         "error": credit is None,
                         "metered": used, "credits_used": used, "credits_spend_limit": limit,
                         "billed": max(0.0, used - limit) if credit and limit is not None else None})
        return rows

    _add_dashboard_routes(app, cfg, webui_dir, gpu_dashboard=True, recorder=cpu_recorder,
                          modal_recorder=modal_recorder, cluster=cluster, snapshot=snapshot,
                          submit_gpu=submit if daemon.executor is not None else None,
                          cloud_spend=cloud_spend, wake=wake)
    return app


def create_cpu_app(cfg: Config, *, allowed_hosts: list[str] | None = None,
                   webui_dir: Path | None = None,
                   cpu_recorder: CpuRecorder | None = None,
                   modal_recorder: ModalRecorder | None = None,
                   cluster: Cluster | None = None) -> FastAPI:
    """Serve the CPU queue dashboard without starting a GPU scheduler or opening its database."""
    app = _new_app(cfg, allowed_hosts)

    @app.post("/api/jobs")
    async def no_gpu_scheduler():
        raise HTTPException(405, "This pasard serves CPU jobs only. For Modal, configure cloud "
                            "targets and start pasard --cpu-and-cloud, or set PASAR_URL to a "
                            "cloud scheduler.", headers={"Allow": "GET"})

    @app.get("/api/cloud")
    async def no_cloud():
        return {"targets": [], "awaiting": [], "needs_time": [], "disabled": True}

    _add_dashboard_routes(app, cfg, webui_dir, gpu_dashboard=False, recorder=cpu_recorder,
                          modal_recorder=modal_recorder, cluster=cluster)
    return app


def _read_job_labels(path: Path) -> dict[tuple[str | None, str], dict]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("labels"), dict):
        return {}
    out = {}
    for project, runs in data["labels"].items():
        for run, entry in runs.items() if isinstance(runs, dict) else ():
            name = entry.get("name") if isinstance(entry, dict) else None
            if not isinstance(name, str) or not name.strip() or len(name) > 200:
                continue
            note = entry.get("note")
            out[project, run] = {"name": name, "note": note if isinstance(note, str) and len(note) <= 300 else None}
    legacy = data.get("legacy_cpu_tickets")
    for ticket, entry in legacy.items() if isinstance(legacy, dict) else ():
        if not isinstance(entry, dict):
            continue
        project, name, run, note = (entry.get(k) for k in ("project", "name", "run", "note"))
        if not all(isinstance(v, str) and v.strip() and len(v) <= 200 for v in (project, name)):
            continue
        out[None, ticket] = {"project": project, "name": name,
                             "run": run if isinstance(run, str) and len(run) <= 200 else None,
                             "question": note if isinstance(note, str) and len(note) <= 300 else None}
    return out


class _JobLabels:
    """Display names for (project, run) from PASAR_JOB_LABELS_FILE, written by a job's client.
    Read again when the file changes. They change only what the dashboard shows."""

    def __init__(self):
        self._key, self._labels = None, {}

    def read(self) -> dict:
        path = os.environ.get("PASAR_JOB_LABELS_FILE")
        if not path:
            return {}
        try:
            stat = os.stat(path)
        except OSError:
            return {}
        if (key := (path, stat.st_mtime_ns, stat.st_size)) != self._key:
            self._key, self._labels = key, _read_job_labels(Path(path))
        return self._labels

    def get(self, project: str | None, run: str | None) -> dict | None:
        return self.read().get((project, run)) if run is not None else None


_job_labels = _JobLabels()


def _modal_identity(row: dict) -> dict:
    # Only these fields leave the host's lock files; the rest of a label is its client's own.
    labels = _cpu_identity(row)
    source = row.get("source") or row.get("client") or labels["project"]
    since = row.get("since")
    shown = (_job_labels.get(labels["project"], labels["run"]) if labels["project"] else None) or {}
    identity = {"name": shown.get("name") or labels["name"] or labels["run"], "run": labels["run"],
                "note": shown.get("note"), "project": labels["project"],
                "source": source if isinstance(source, str) else None,
                "since": since if isinstance(since, int | float) and not isinstance(since, bool) else None}
    if (job := pasar_job_id(row)) is not None:
        identity["pasar_job_id"] = job
    return identity


def _wait_reasons(held: int, slots: int, limits: list[int],
                  blocks: list[str | None] | None = None) -> list[str]:
    """Explain queue order, skipping waiters blocked by slot, project or memory limits."""
    next_position = None
    reasons = []
    for i, limit in enumerate(limits):
        limit = min(limit, slots)
        if blocks is not None and blocks[i]:
            reasons.append(blocks[i])
        elif held >= limit:
            reasons.append(f"no slot free, {held}/{slots} running" if limit == slots
                           else f"waits for fewer than {limit} running")
        elif next_position is None:
            next_position = i + 1
            reasons.append(f"next · {slots - held} free, its launcher has not taken one")
        else:
            reasons.append(f"behind #{next_position}")
    return reasons


def _add_dashboard_routes(app: FastAPI, cfg: Config, webui_dir: Path | None, *, gpu_dashboard: bool,
                          recorder: CpuRecorder | None, cluster: Cluster | None = None,
                          modal_recorder: ModalRecorder | None = None, snapshot=None, submit_gpu=None,
                          cloud_spend=None, wake=lambda: None):
    recorder = CpuRecorder() if recorder is None else recorder
    cluster = Cluster(cfg.cluster) if cluster is None else cluster
    spend = Spend()

    @app.get("/api/spend")
    def spend_view():
        """Spend per account: Modal from the usage tracker's cache file, other providers from
        pasard's credit reads. Null when there are neither."""
        view = spend.view()
        if view is not None:  # the tracker reads Modal workspaces only
            view = {**view, "accounts": [{**a, "provider": "modal"} for a in view["accounts"]]}
        extra = cloud_spend() if cloud_spend else []
        if not extra:
            return view
        if view is None:
            view = {"status": "fresh", "link": None, "month": time.strftime("%Y-%m", time.gmtime()),
                    "as_of": time.time(), "accounts": [], "projects": []}
        return {**view, "accounts": view["accounts"] + extra}

    @app.get("/api/cpu")
    def cpu_status():
        """Running, queued and recently ended jobs from the default host-local CPU pool."""
        # File locking may wait for an admission in progress. FastAPI runs sync endpoints
        # in a worker thread, keeping both the GPU scheduler and the dashboard responsive.
        try:
            capacity = cpu.read_capacity(recorder.directory)
            if not recorder.running:  # no pasard sampler: read the queue for this request
                recorder.sample()
        except (OSError, ValueError):
            raise HTTPException(503, "Cannot read the CPU queue") from None
        return {
            "gpu_dashboard": gpu_dashboard,
            "capacity": asdict(capacity) if capacity else None,
            "maintenance": cpu.maintenance_since(recorder.directory),
            "memory_bytes": recorder.memory_bytes,
            "memory_reserved": recorder.memory_reserved,
            "host": recorder.host(),
            "jobs": _cpu_jobs(),
        }

    @app.post("/api/maintenance")
    async def maintenance(body: MaintenanceBody):
        """Hold or release every job that would start on this machine. Running jobs carry on."""
        since = await asyncio.to_thread(cpu.set_maintenance, recorder.directory, body.on)
        wake()
        return {"maintenance": since}

    def _cpu_jobs() -> list[dict]:
        started = {r["cpu_id"]: r for r in remote.records() if r.get("kind") == "cpu"}
        rows = recorder.jobs()
        capacity = cpu.read_capacity(recorder.directory)
        queued = sorted((j for j in rows if j["state"] == "queued"), key=lambda j: j["position"] or 0)
        if capacity:
            held = sum(j["state"] == "running" for j in rows)
            limits = [j["limit"] or capacity.max_jobs for j in queued]
            reasons = _wait_reasons(held, capacity.max_jobs, limits, [j["blocked"] for j in queued])
            for job, reason in zip(queued, reasons):
                job["blocked"] = reason
        if cpu.maintenance_since(recorder.directory) is not None:
            for job in queued:
                job["blocked"] = "held for maintenance"
        jobs = []
        for job in rows:
            record = started.get(job["id"])
            if job["state"] == "queued" and not any(job[k] for k in ("project", "name", "run")):
                key = (recorder.record(job["id"]) or {}).get("key", "")
                if key.startswith("ticket:"):
                    job = {**job, **(_job_labels.get(None, key[7:]) or {})}
            elif job["project"] and (shown := _job_labels.get(job["project"], job["run"])):
                job = {**job, "name": shown["name"], "question": shown["note"] or job["question"]}
            # `origin`: the machine a job was sent from. `logs`: GET .../logs has its output.
            jobs.append({**job, "origin": (record or {}).get("origin") or None,
                         "logs": bool(record and Path(record["log"]).exists())})
        return jobs

    def _start_cpu(*, ref: str, run_dir: Path, cwd: Path, argv: list[str], time_, name: str,
                   mem: str | int | None, mps: bool, origin: str,
                   workdir: Path | None) -> dict:
        try:
            seconds = parse_duration(time_)
            mem_request = None if mem is None else parse_size(mem)
            cpu.validate_memory(recorder.directory, mem_request)
        except (ValueError, OverflowError) as exc:
            raise HTTPException(422, str(exc)) from None
        name = name or Path(argv[0]).name or "job"
        proc = remote.spawn_cpu(ref=ref, run_dir=run_dir, cwd=cwd, argv=argv, name=name,
                                time_=f"{seconds}s", queue_dir=recorder.directory,
                                mem_request=mem_request, mps=mps)
        record = {"ref": ref, "kind": "cpu", "origin": origin, "pid": proc.pid,
                  "workdir": str(workdir) if workdir else None,
                  "log": str(run_dir / remote.LOG_NAME), "cpu_id": None,
                  "created_at": time.time()}
        remote.save(record)
        label = {"name": name, "run": name, "project": "Pasar", "est_runtime": seconds,
                 "mem_request": mem_request}
        found = remote.wait_for_cpu_id(recorder, proc, label)
        if found is None:
            raise HTTPException(504, f"the CPU job did not queue within "
                                     f"{remote.CPU_ID_WAIT_S:g} s; its log is {record['log']}")
        record["cpu_id"] = found["id"]
        remote.save(record)
        job = next(j for j in _cpu_jobs() if j["id"] == found["id"])
        return {"machine": cluster.name, "kind": "cpu", "id": found["id"], "ref": ref, "job": job}

    @app.post("/api/cpu/jobs", status_code=201)
    def cpu_submit(body: CpuJobBody):
        """Queue a background CPU job on this machine, run in place in `cwd`."""
        if not Path(body.cwd).is_dir():
            raise HTTPException(422, f"working directory does not exist: {body.cwd}")
        ref = remote.new_ref()
        return _start_cpu(ref=ref, run_dir=remote.default_directory() / ref, cwd=Path(body.cwd),
                          argv=body.argv, time_=body.time, name=body.name, mem=body.mem, mps=body.mps,
                          origin="", workdir=None)

    @app.post("/api/remote/jobs", status_code=201)
    async def remote_submit(request: Request):
        """A job from another machine: one JSON line (RemoteJobBody), a newline, then a tar of
        its code. The code is unpacked under this machine's state directory and the job runs
        there, a GPU job through this machine's queue and a CPU job through its CPU slots."""
        directory = remote.default_directory()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        ref = remote.new_ref()
        tar_path, workdir = directory / f".{ref}.tar", directory / ref
        head, body, size, out = b"", None, 0, None
        try:
            async for chunk in request.stream():
                if body is None:
                    head += chunk
                    if b"\n" not in head:
                        if len(head) > remote.HEADER_MAX:
                            raise HTTPException(400, "the job line is missing or too long")
                        continue
                    line, chunk = head.split(b"\n", 1)
                    try:
                        body = RemoteJobBody.model_validate_json(line)
                    except ValueError as exc:
                        raise HTTPException(422, f"bad job line: {exc}") from None
                    if not body.cpu and submit_gpu is None:
                        raise HTTPException(400, f"{cluster.name} has no GPU queue for local "
                                                 "execution. Choose a GPU host or use --cpu.")
                    out = tar_path.open("wb")
                size += len(chunk)
                if size > remote.BODY_MAX:
                    raise HTTPException(413, f"bundle is over the "
                                             f"{remote.BODY_MAX // (1 << 20)} MiB limit")
                out.write(chunk)
            if body is None:
                raise HTTPException(400, "the job line is missing")
            out.close()
            try:
                await asyncio.to_thread(remote.extract, tar_path, workdir)
            except remote.BundleRejected as exc:
                raise HTTPException(400, str(exc)) from None
            rel = Path(body.rel_cwd)
            cwd = (workdir / rel).resolve()
            if rel.is_absolute() or not cwd.is_relative_to(workdir.resolve()) or not cwd.is_dir():
                raise HTTPException(400, f"working directory {body.rel_cwd!r} is not inside the "
                                         "bundle")
            if body.cpu:
                return await asyncio.to_thread(
                    _start_cpu, ref=ref, run_dir=workdir, cwd=cwd, argv=body.argv,
                    time_=body.time, name=body.name, mem=body.mem, mps=body.mps, origin=body.origin,
                    workdir=workdir)
            submitter = f"{body.submitter}@{body.origin}" if body.origin else body.submitter
            command = body.argv[0] if len(body.argv) == 1 else shlex.join(body.argv)
            job = await submit_gpu(SubmitBody(
                command=command, time=body.time, cwd=str(cwd), mem=body.mem, bid=body.bid,
                preempt=body.preempt, preemptible=body.preemptible, grace=body.grace,
                retries=body.retries, name=body.name, note=body.note, tags=body.tags,
                submitter=submitter))
            remote.save({"ref": ref, "kind": "gpu", "origin": body.origin, "job_id": job["id"],
                         "workdir": str(workdir), "created_at": time.time()})
            return {"machine": cluster.name, "kind": "gpu", "id": job["id"], "ref": ref,
                    "job": job}
        except BaseException:
            if not (directory / f"{ref}.json").exists():
                shutil.rmtree(workdir, ignore_errors=True)
            raise
        finally:
            if out is not None:
                out.close()
            tar_path.unlink(missing_ok=True)

    def _cpu_job(job_id: int) -> dict:
        job = recorder.record(job_id)
        if job is None:
            raise HTTPException(404, f"no CPU job {job_id}")
        return job

    def _live(job: dict) -> bool:
        """Whether a lease or ticket in the queue right now belongs to `job`'s process."""
        if job["state"] == "ended" or job.get("pid") is None:
            return False
        snap = cpu.status(recorder.directory)
        for row in snap["holders"] + snap["waiters"]:
            labels = _cpu_identity(row)
            if (row.get("pid") == job["pid"] and labels["name"] == job.get("name")
                    and labels["run"] == job.get("run")):
                return True
        return False

    @app.post("/api/cpu/jobs/{job_id}/cancel")
    def cpu_cancel(job_id: int):
        """SIGTERM a running or queued CPU job: the process holding its lease or ticket."""
        recorder.sample()
        job = _cpu_job(job_id)
        if not _live(job):
            raise HTTPException(409, f"CPU job {job_id} is not running or queued")
        record = remote.find("cpu", job_id)
        remote.signal_cpu_job(job["pid"], spawned=bool(record and record.get("pid") == job["pid"]))
        recorder.sample()
        return next(j for j in _cpu_jobs() if j["id"] == job_id)

    def _cpu_record(job_id: int) -> dict:
        record = remote.find("cpu", job_id)
        if record is None:
            raise HTTPException(404, f"CPU job {job_id} was not started by pasard (pasar submit "
                                     "--cpu), so it has no kept output")
        return record

    @app.get("/api/cpu/jobs/{job_id}/logs")
    def cpu_logs(job_id: int, offset: int = Query(0, ge=0)):
        record = _cpu_record(job_id)
        text, new_offset = _read_chunk(Path(record["log"]), offset)
        return {"text": text, "offset": new_offset}

    def _cpu_workdir(job_id: int) -> dict:
        record = _cpu_record(job_id)
        if not record.get("workdir"):
            raise HTTPException(404, f"CPU job {job_id} ran in place, or its work directory "
                                     "was already removed")
        recorder.sample()
        if _live(_cpu_job(job_id)):
            raise HTTPException(409, f"CPU job {job_id} has not finished; pull it once it has")
        return record

    @app.get("/api/cpu/jobs/{job_id}/workdir")
    def cpu_workdir(job_id: int):
        """The work directory of a CPU job sent here from another machine, as a tar."""
        record = _cpu_workdir(job_id)
        return StreamingResponse(remote.tar_stream(Path(record["workdir"])),
                                 media_type="application/x-tar")

    @app.delete("/api/cpu/jobs/{job_id}/workdir")
    def cpu_workdir_delete(job_id: int):
        remote.remove_workdir(_cpu_workdir(job_id))
        return {"deleted": True}

    @app.get("/api/modal-queue")
    def modal_queue(history_version: str = ""):
        """Each Modal account's shared running-job cap: who holds a lease and who waits."""
        limit = modal_accounts.LIMIT

        def account_row(account: modal_accounts.Account) -> dict:
            snapshot = modal_accounts.status(modal_accounts.state_directory() / account.key)
            waiters = [_modal_identity(row) for row in snapshot["waiters"]]
            reasons = _wait_reasons(len(snapshot["holders"]), limit, [limit] * len(waiters))
            name = account.profiles[0] if account.profiles else f"unknown account {account.key[:6]}"
            return {"name": name, "aliases": account.profiles[1:], "limit": limit,
                    "targets": account.targets,
                    "holders": [_modal_identity(row) for row in snapshot["holders"]],
                    "waiters": [{**w, "bid": raw["bid"], "blocked": r}
                                for w, raw, r in zip(waiters, snapshot["waiters"], reasons)]}

        try:
            known = modal_accounts.accounts({name: t.profile for name, t in cfg.clouds.items()
                                             if t.provider == "modal"})
            rows = [account_row(a) for a in known]
            # Queues for an account no longer in ~/.modal.toml, or written by an older launcher.
            keys = {a.key for a in known}
            state = modal_accounts.state_directory()
            for path in sorted(state.iterdir()) if state.is_dir() else []:
                if path.is_dir() and path.name not in keys:
                    other = account_row(modal_accounts.Account(path.name, []))
                    if other["holders"] or other["waiters"]:
                        rows.append(other)
        except (OSError, ValueError):
            raise HTTPException(503, "Cannot read the Modal queue") from None
        history = modal_recorder.history() if modal_recorder else []
        if not history:
            return {"accounts": rows}
        # A display label may have changed since a job finished. Read the map once per poll.
        labels = _job_labels.read()
        for job in history:
            if shown := labels.get((job["project"], job["run"])):
                job.update(name=shown["name"], note=shown["note"])
        # The live queue changes every few seconds. Avoid resending a month of identical bars.
        version = hashlib.sha256(json.dumps(history).encode()).hexdigest()
        result = {"accounts": rows, "history_version": version}
        if history_version != version:
            result["history"] = history
        return result

    @app.get("/api/cpu/jobs/{job_id}/detail")
    def cpu_detail(job_id: int):
        return JSONResponse(queue_detail(_cpu_job(job_id), remote.find("cpu", job_id)),
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/modal-queue/detail")
    def modal_detail(project: str, run: str):
        # A registry entry alone never makes a project's other runs visible.
        queue = modal_queue()
        jobs = [j for a in queue["accounts"] for j in a["holders"] + a["waiters"]]
        jobs.extend(queue.get("history", []))
        for job in jobs:
            if job.get("project") == project and job.get("run") == run and "pasar_job_id" not in job:
                return JSONResponse(queue_detail({**job, "modal": True}), headers={"Cache-Control": "no-store"})
        raise HTTPException(404, "Modal job is no longer in the queue or history")

    async def _or_none(read):
        try:
            return await asyncio.to_thread(read)
        except HTTPException:
            return None

    @app.get("/api/cluster")
    async def cluster_view(peers_only: bool = False):
        """This machine's state, read now, and each peer's last read. Never asks a peer for its
        own /api/cluster, so reads do not recurse. `peers_only` leaves this machine's state null,
        for the dashboard, which reads it from the stream and polls."""
        if peers_only:
            return cluster.view({"snapshot": None, "cpu": None, "modal": None})
        return cluster.view({"snapshot": snapshot() if snapshot else None,
                             "cpu": await _or_none(cpu_status),
                             "modal": await _or_none(modal_queue)})

    @app.api_route("/api/machines/{name}/{path:path}", methods=["GET", "POST", "PATCH", "DELETE"])
    async def machine_proxy(name: str, path: str, request: Request):
        """Writes go to the machine that owns the job: forward to its `/api/{path}`."""
        return await cluster.forward(name, path, request)

    @app.get("/api/mascot")
    async def mascot_manifest():
        return manifest(Path(cfg.mascot_dir))

    @app.get("/mascot/builtin/{filename}")
    async def mascot_builtin(filename: str):
        path = resolve_builtin(filename)
        if path is None:
            raise HTTPException(404)
        return FileResponse(path, headers={"Cache-Control": "max-age=300"})

    @app.get("/mascot/jobs/{filename}")
    async def mascot_job_file(filename: str):
        path = resolve_job(Path(cfg.mascot_dir), filename)
        if path is None:
            raise HTTPException(404)
        return FileResponse(path, headers={"Cache-Control": "max-age=300"})

    @app.get("/mascot/{filename}")
    async def mascot_file(filename: str):
        path = resolve(Path(cfg.mascot_dir), filename)
        if path is None:
            raise HTTPException(404)
        return FileResponse(path, headers={"Cache-Control": "max-age=300"})

    ui = WEBUI_DIR if webui_dir is None else webui_dir
    assets = (ui / "assets").resolve()

    @app.get("/assets/{name:path}")
    async def asset(name: str):
        path = (assets / name).resolve()
        if not path.is_relative_to(assets) or not path.is_file():
            raise HTTPException(404)
        return FileResponse(path, headers={"Cache-Control": "public, max-age=31536000, immutable"})

    @app.get("/{path:path}", include_in_schema=False)
    async def spa(path: str):
        if path.startswith(("api/", "mascot/")) or path.rstrip("/") in ("api", "mascot", "cpu"):
            raise HTTPException(404)
        index = ui / "index.html"
        if not index.is_file():
            return HTMLResponse(_UNBUILT, status_code=503)
        return FileResponse(index, headers={"Cache-Control": "no-cache"})
