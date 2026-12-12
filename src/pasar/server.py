"""`pasard`: run the scheduler loop and the HTTP API in one process."""

import argparse
import asyncio
import contextlib
import logging
import signal
import sys
import time
from pathlib import Path

import uvicorn

from pasar.api import create_app, create_cpu_app
from pasar.cloud.providers import build_providers
from pasar.cluster import Cluster
from pasar.config import Config, load_config
from pasar.cpu_history import CpuRecorder
from pasar.daemon import Daemon
from pasar.db import Store
from pasar.executor.systemd import SystemdExecutor
from pasar.metrics import MetricsRecorder, Prometheus
from pasar.modal_history import ModalRecorder
from pasar.probes import Probe

log = logging.getLogger("pasard")
HOUSEKEEP_EVERY = 3600
GRACEFUL_SHUTDOWN_TIMEOUT = 3  # seconds uvicorn waits for in-flight requests before cancelling
SHUTDOWN_SIGNALS = (signal.SIGTERM, signal.SIGINT)


def split_bind(bind: str) -> tuple[str, int]:
    host, _, port = bind.rpartition(":")
    return host.strip("[]"), int(port)


def build(cfg: Config, wake=lambda: None, shutdown: asyncio.Event | None = None,
          cpu_recorder: CpuRecorder | None = None, cluster: Cluster | None = None,
          modal_recorder: ModalRecorder | None = None, *, local_gpu: bool = True):
    data = Path(cfg.data_dir)
    (data / "jobs").mkdir(parents=True, exist_ok=True)
    store = Store(data / "pasar.db")
    prom = Prometheus(cfg.prometheus_url) if local_gpu and cfg.prometheus_url else None
    metrics = MetricsRecorder(prom, store) if prom else None
    daemon = Daemon(cfg, store, SystemdExecutor() if local_gpu else None,
                    Probe() if local_gpu else None, data, metrics=metrics,
                    providers=build_providers(cfg, data))
    return daemon, create_app(daemon, prom=prom, wake=wake, shutdown=shutdown,
                              cpu_recorder=cpu_recorder, cluster=cluster, modal_recorder=modal_recorder)


class _Server(uvicorn.Server):
    """A `uvicorn.Server` whose own SIGTERM/SIGINT capture is disabled. `serve()` below runs
    one of these per bind address on a shared loop and installs a single shared signal
    handler itself (via `loop.add_signal_handler`); without this override, each server's
    default `capture_signals()` would call `signal.signal()` on top of the others', and
    whichever registers last would win."""

    @contextlib.contextmanager
    def capture_signals(self):
        yield


def uvicorn_servers(app, addresses: list[str]) -> list[uvicorn.Server]:
    """Build one uvicorn server per address. `addresses` should come from
    `cfg.addresses()`, not `cfg.bind` directly: `cfg.bind` holds only extra
    addresses, and the server must always listen on DEFAULT_ADDRESS too."""
    servers = []
    for addr in addresses:
        host, port = split_bind(addr)
        config = uvicorn.Config(app, host=host, port=port, log_level="info",
                                 timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_TIMEOUT)
        servers.append(_Server(config))
    return servers


def tick_and_housekeep(daemon: Daemon, last_housekeep: float) -> float:
    """One scheduling pass (and housekeeping if due), isolated so an exception from either
    doesn't kill the loop. Returns the (possibly updated) last-housekeep timestamp."""
    try:
        daemon.tick()
        if time.time() - last_housekeep > HOUSEKEEP_EVERY:
            daemon.housekeep()
            last_housekeep = time.time()
    except Exception:
        log.exception("tick failed")
    return last_housekeep


async def _schedule(daemon: Daemon, tick: float, wakeup: asyncio.Event,
                    shutdown: asyncio.Event) -> None:
    last_housekeep = 0.0
    while not shutdown.is_set():
        last_housekeep = tick_and_housekeep(daemon, last_housekeep)
        try:
            await asyncio.wait_for(wakeup.wait(), timeout=tick)
        except TimeoutError:
            pass
        wakeup.clear()


async def serve(cfg: Config, *, cpu_only: bool = False, cpu_and_cloud: bool = False) -> None:
    wakeup = asyncio.Event()
    shutdown = asyncio.Event()
    recorder = CpuRecorder()
    modal_recorder = ModalRecorder()
    cluster = Cluster(cfg.cluster)
    if cpu_only or (sys.platform == "darwin" and not cpu_and_cloud):
        app = create_cpu_app(cfg, cpu_recorder=recorder, cluster=cluster, modal_recorder=modal_recorder)
        daemon = None
    else:
        daemon, app = build(cfg, wake=wakeup.set, shutdown=shutdown, cpu_recorder=recorder,
                            cluster=cluster, modal_recorder=modal_recorder, local_gpu=not cpu_and_cloud)
        daemon.reconcile()
    recorder.start()
    modal_recorder.start()

    addresses = cfg.addresses()
    servers = uvicorn_servers(app, addresses)
    log.info("pasard listening on %s", ", ".join(addresses))

    def request_shutdown():
        # Idempotent: a second SIGTERM/SIGINT while already shutting down is a no-op here
        # (uvicorn's own graceful-shutdown timeout still bounds how long we wait).
        if shutdown.is_set():
            return
        log.info("shutting down")
        shutdown.set()
        wakeup.set()  # let the tick loop notice `shutdown` immediately, not after cfg.tick
        for s in servers:
            s.should_exit = True

    running_loop = asyncio.get_running_loop()
    for sig in SHUTDOWN_SIGNALS:
        running_loop.add_signal_handler(sig, request_shutdown)

    try:
        tasks = [_schedule(daemon, cfg.tick, wakeup, shutdown)] if daemon is not None else []
        await asyncio.gather(*tasks, cluster.run(shutdown), *(s.serve() for s in servers))
    finally:
        modal_recorder.stop()
        recorder.stop()
        for sig in SHUTDOWN_SIGNALS:
            running_loop.remove_signal_handler(sig)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per peer poll otherwise
    parser = argparse.ArgumentParser(description="Serve the Pasar scheduler and dashboard")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--cpu-only", action="store_true",
                      help="serve CPU jobs and the dashboard (default on macOS)")
    mode.add_argument("--cpu-and-cloud", action="store_true",
                      help="serve CPU jobs and configured cloud GPUs without a local GPU")
    args = parser.parse_args()
    asyncio.run(serve(load_config(), cpu_only=args.cpu_only, cpu_and_cloud=args.cpu_and_cloud))
