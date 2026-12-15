import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient

from pasar.api import create_app, create_cpu_app
from pasar.cluster import Cluster
from pasar.config import ClusterConfig, Config

SPARK = "http://spark.example.ts.net:8750"
CPUBOX = "http://cpubox.example.ts.net:8750"


class Peers(httpx.AsyncBaseTransport):
    """Real peer apps served in-process, any of which can be switched off."""

    def __init__(self, apps: dict[str, object]):
        self.apps = {host: httpx.ASGITransport(app=app) for host, app in apps.items()}
        self.down: set[str] = set()

    async def handle_async_request(self, request):
        if request.url.host in self.down:
            raise httpx.ConnectError("refused", request=request)
        return await self.apps[request.url.host].handle_async_request(request)


@pytest.fixture
def mini(daemon):
    """A cpu-only `mini` whose peers are a GPU host `spark` (the shared `daemon`) and a cpu-only
    `cpubox`."""
    peers = Peers({
        "spark.example.ts.net": create_app(daemon, allowed_hosts=["spark.example.ts.net"]),
        "cpubox.example.ts.net": create_cpu_app(Config(),
                                                allowed_hosts=["cpubox.example.ts.net"]),
    })
    cfg = Config(cluster=ClusterConfig(name="mini", peers={"spark": SPARK, "cpubox": CPUBOX}))
    cluster = Cluster(cfg.cluster, transport=peers)
    client = TestClient(create_cpu_app(cfg, allowed_hosts=["testserver"], cluster=cluster))
    return client, cluster, peers


def test_cluster_keeps_a_down_peers_last_state(mini):
    client, cluster, peers = mini
    asyncio.run(cluster.poll_once())
    body = client.get("/api/cluster").json()
    assert body["self"] == "mini"
    me, spark, cpubox = body["machines"]
    assert [m["name"] for m in body["machines"]] == ["mini", "spark", "cpubox"]
    assert me["self"] and me["url"] is None and me["snapshot"] is None and me["cpu"] is not None
    assert spark["reachable"] and spark["error"] is None and spark["url"] == SPARK
    assert set(spark["snapshot"]) == {"status", "jobs", "cloud"}
    assert spark["cpu"]["gpu_dashboard"] and "accounts" in spark["modal"]
    # A cpu-only peer has no GPU snapshot; that is not a fault.
    assert cpubox["reachable"] and cpubox["error"] is None and cpubox["snapshot"] is None

    peers.down.add("spark.example.ts.net")
    asyncio.run(cluster.poll_once())
    stale = client.get("/api/cluster").json()["machines"][1]
    assert not stale["reachable"] and stale["error"] == "cannot connect"
    assert stale["last_seen"] == spark["last_seen"] and stale["snapshot"] == spark["snapshot"]


def test_proxy_forwards_to_the_owner_and_stays_under_api(mini, tmp_path):
    client, _cluster, peers = mini
    body = {"command": "python train.py", "time": "1h", "cwd": str(tmp_path), "note": "t"}
    r = client.post("/api/machines/spark/jobs", json=body)
    assert r.status_code == 201 and r.json()["id"] == 1
    r = client.patch("/api/machines/spark/jobs/1", json={"bid": -1})
    assert r.status_code == 422 and "detail" in r.json()
    assert client.get("/api/machines/spark/jobs/99").status_code == 404
    assert client.get("/api/machines/spark/jobs", params={"all": 1}).json()[0]["id"] == 1

    assert client.get("/api/machines/nowhere/jobs").status_code == 404
    for escape in ("%2e%2e/llms.txt", "jobs/%2e%2e/%2e%2e/x", "http:%2f%2fevil.example/x"):
        assert client.get(f"/api/machines/spark/{escape}").status_code == 400, escape

    peers.down.add("spark.example.ts.net")
    r = client.post("/api/machines/spark/jobs/1/cancel")
    assert r.status_code == 502 and "spark" in r.json()["detail"]
