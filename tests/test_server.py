import asyncio

import pytest
from fastapi.testclient import TestClient

from pasar import server
from pasar.cli import ApiError, build_parser, choose_machine
from pasar.config import DEFAULT_ADDRESS, CloudTarget, Config
from pasar.server import build, split_bind, tick_and_housekeep, uvicorn_servers


def test_split_bind():
    assert split_bind("127.0.0.1:8750") == ("127.0.0.1", 8750)
    assert split_bind("[::1]:9000") == ("::1", 9000)


def test_build_creates_data_dir(tmp_path):
    cfg = Config(data_dir=str(tmp_path / "data"), mascot_dir=str(tmp_path / "m"))
    _daemon, app = build(cfg)
    assert (tmp_path / "data" / "pasar.db").exists()
    assert any(r.path == "/api/status" for r in app.routes)


def test_build_hands_the_daemon_its_providers(tmp_path, monkeypatch):
    """The single line that decides whether a configured cloud target can run anything at all."""
    monkeypatch.setattr("pasar.server.build_providers", lambda cfg, data: {"modal": object()})
    cloud = CloudTarget(name="modal", provider="modal", daily_budget=1.0, monthly_budget=10.0)
    cfg = Config(data_dir=str(tmp_path), mascot_dir=str(tmp_path / "m"), clouds={"modal": cloud})
    daemon, _app = build(cfg)
    assert "modal" in daemon.executors


def test_cpu_and_cloud_scheduler_routes_group_jobs_and_rejects_local_gpu(tmp_path, monkeypatch):
    from tests.fakes_cloud import FakeProvider

    cloud = CloudTarget(name="demo", provider="modal", group="modal", daily_budget=10,
                        monthly_budget=10, rates={"gpu_hour_cost_l4": 0.8})
    provider = FakeProvider()
    monkeypatch.setattr(server, "build_providers", lambda cfg, data: {"demo": provider})
    monkeypatch.setattr(server, "Probe", lambda: pytest.fail("local GPU probe"))
    monkeypatch.setattr(server, "SystemdExecutor", lambda: pytest.fail("systemd"))
    cfg = Config(data_dir=str(tmp_path / "data"), clouds={"demo": cloud})
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    queue = tmp_path / "pasar" / "cpu"
    queue.mkdir(parents=True)
    (queue / "memory.json").write_text('{"memory_bytes":1073741824}')
    daemon, app = build(cfg, local_gpu=False)
    client = TestClient(app, base_url="http://localhost")
    assert client.get("/api/cpu").json()["gpu_dashboard"]
    cpu = client.post("/api/cpu/jobs", json={"argv": ["true"], "cwd": str(tmp_path),
                                             "time": "1m"})
    assert cpu.status_code == 422 and "--mem" in cpu.json()["detail"]
    cluster = client.get("/api/cluster").json()
    assert cluster["machines"][0]["snapshot"]["status"]["local_gpu"] is False
    args = build_parser().parse_args(["submit", "--note", "t", "--on", "any", "--time", "1h", "--", "true"])
    with pytest.raises(ApiError, match="no reachable machine"):
        choose_machine(cluster, args)
    body = {"command": "true", "cwd": str(tmp_path), "time": "10m", "note": "t"}
    local = client.post("/api/jobs", json=body)
    assert local.status_code == 422 and "no local GPU" in local.json()["detail"]
    # An unaffordable L4 must reach the cloud cost check, before packaging or launch.
    refused = client.post("/api/jobs", json={**body, "target": "modal", "gpu": "L4",
                                            "max_cost": 0.001})
    assert refused.status_code == 422 and "--max-cost" in refused.json()["detail"]
    assert not daemon.store.list_jobs() and not provider.boxes


def test_tick_and_housekeep_survives_a_tick_exception(caplog):
    # A tick that raises must not kill the scheduler loop; the next pass should still run.
    class FlakyDaemon:
        def __init__(self):
            self.ticks = 0
            self.housekept = 0

        def tick(self):
            self.ticks += 1
            if self.ticks == 1:
                raise RuntimeError("boom")

        def housekeep(self):
            self.housekept += 1

    daemon = FlakyDaemon()
    with caplog.at_level("ERROR"):
        last_housekeep = tick_and_housekeep(daemon, 0.0)
    assert daemon.ticks == 1 and daemon.housekept == 0  # housekeep skipped: tick raised first
    assert "tick failed" in caplog.text

    last_housekeep = tick_and_housekeep(daemon, last_housekeep)
    assert daemon.ticks == 2 and daemon.housekept == 1  # loop kept going on the next pass


def test_uvicorn_servers_bind_to_addresses_not_just_extra_bind(tmp_path):
    """cfg.bind holds only extra addresses; the server must still listen on
    DEFAULT_ADDRESS (via cfg.addresses()), plus any extra bind entries."""
    cfg = Config(data_dir=str(tmp_path / "data"), mascot_dir=str(tmp_path / "m"),
                 bind=["100.64.0.1:9001"])
    _daemon, app = build(cfg)
    servers = uvicorn_servers(app, cfg.addresses())
    hosts_ports = [(s.config.host, s.config.port) for s in servers]
    assert hosts_ports == [split_bind(DEFAULT_ADDRESS), ("100.64.0.1", 9001)]



@pytest.mark.parametrize(("platform", "flag"), [("darwin", False), ("linux", True)])
def test_cpu_only_server_never_builds_gpu_daemon(tmp_path, monkeypatch, platform, flag):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    cfg = Config(data_dir=str(tmp_path / "unused"))
    monkeypatch.setattr(server.sys, "platform", platform)
    monkeypatch.setattr(server, "build", lambda *a, **kw: pytest.fail("GPU scheduler started"))

    class Listener:
        async def serve(self):
            pass

    def listeners(app, addresses):
        assert "/api/cpu" in {route.path for route in app.routes}
        assert addresses == cfg.addresses()
        return [Listener()]

    monkeypatch.setattr(server, "uvicorn_servers", listeners)
    asyncio.run(server.serve(cfg, cpu_only=flag))
    assert not (tmp_path / "unused").exists()
