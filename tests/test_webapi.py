from contextlib import ExitStack

import pytest
from fastapi.testclient import TestClient

from pasar import cpu, mascot
from pasar.api import create_app, create_cpu_app
from pasar.daemon import USAGE_HISTORY
from pasar.models import State
from pasar.units import GiB


def client_for(daemon):
    return TestClient(create_app(daemon, allowed_hosts=["testserver"]))


def submit(client, tmp_path, **kw):
    body = {"command": "python train.py", "time": "1h", "cwd": str(tmp_path), "note": "t", **kw}
    return client.post("/api/jobs", json=body).json()


def test_spans_empty_for_queued_job(daemon, tmp_path):
    c = client_for(daemon)
    job = submit(c, tmp_path, mem="4G")
    assert job["spans"] == []


def test_spans_and_usage_history_for_running_job(daemon, executor, probe, tmp_path):
    c = client_for(daemon)
    job = submit(c, tmp_path, mem="4G")
    daemon.tick()
    cg = executor.units["pasar-job-1-1"].control_group
    probe.cg_mem[cg] = 3 * GiB
    probe.cg_pids[cg] = []
    daemon.clock.advance(2)
    daemon.tick()
    daemon.clock.advance(2)
    daemon.tick()
    view = c.get(f"/api/jobs/{job['id']}").json()
    start, end, kind = view["spans"][0]
    assert end is None and kind is None and start > 0
    hist = c.get(f"/api/jobs/{job['id']}/usage").json()
    assert len(hist) >= 2 and hist[-1][1] == 3 * GiB
    assert hist[0][0] < hist[-1][0]


def test_usage_unknown_job_404(daemon):
    assert client_for(daemon).get("/api/jobs/99/usage").status_code == 404


def test_usage_history_is_bounded_and_resets_per_attempt(daemon, executor, probe, make_spec):
    daemon.submit(make_spec(mem_request=4 * GiB))
    daemon.tick()
    cg = executor.units["pasar-job-1-1"].control_group
    probe.cg_mem[cg] = 1 * GiB
    for _ in range(USAGE_HISTORY + 5):
        daemon.clock.advance(2)
        daemon.tick()
    assert len(daemon.usage_history[1]) == USAGE_HISTORY

    executor.exit("pasar-job-1-1", code=1)
    daemon.clock.advance(2)
    daemon.tick()  # fails; retries default 0, so it stays failed until an explicit restart
    assert daemon.job(1).state == State.FAILED

    # Restart so a second attempt launches and history restarts.
    daemon.restart(1)
    daemon.clock.advance(2)
    daemon.tick()
    assert len(daemon.usage_history[1]) <= 2


def make_webui(tmp_path):
    ui = tmp_path / "webui"
    (ui / "assets").mkdir(parents=True)
    (ui / "index.html").write_text("<!doctype html><title>pasar</title>")
    (ui / "assets" / "app-abc123.js").write_text("console.log(1)")
    return ui


def test_spa_fallback_and_assets(daemon, tmp_path):
    c = TestClient(create_app(daemon, allowed_hosts=["testserver"], webui_dir=make_webui(tmp_path)))
    for path in ["/", "/jobs/42"]:
        r = c.get(path)
        assert r.status_code == 200 and "<title>pasar</title>" in r.text
        assert r.headers["cache-control"] == "no-cache"
    r = c.get("/assets/app-abc123.js")
    assert r.status_code == 200 and "immutable" in r.headers["cache-control"]
    assert c.get("/assets/missing.js").status_code == 404
    r = c.get("/api/nope")
    assert r.status_code == 404 and r.headers["content-type"].startswith("application/json")


def test_assets_traversal_is_404(daemon, tmp_path):
    ui = make_webui(tmp_path)
    outside = tmp_path / "secret.txt"
    outside.write_text("nope")
    link = ui / "assets" / "escape"
    link.symlink_to(outside)
    c = TestClient(create_app(daemon, allowed_hosts=["testserver"], webui_dir=ui))
    assert c.get("/assets/..%2Findex.html").status_code == 404
    assert c.get("/assets/%2e%2e/%2e%2e/etc/passwd").status_code == 404
    assert c.get("/assets/escape").status_code == 404


def test_unbuilt_ui_says_how_to_build(daemon, tmp_path):
    c = TestClient(create_app(daemon, allowed_hosts=["testserver"], webui_dir=tmp_path / "none"))
    r = c.get("/")
    assert r.status_code == 503
    assert "npm run build" in r.text
    assert "uv tool install --force --reinstall ." in r.text


def test_mascot_routes(daemon, tmp_path, monkeypatch):
    builtin = tmp_path / "builtin"
    builtin.mkdir()
    (builtin / "idle.png").write_bytes(b"\x89PNG")
    monkeypatch.setattr(mascot, "BUILTIN_DIR", builtin)
    custom = tmp_path / "custom"
    custom.mkdir()
    (custom / "happy.png").write_bytes(b"\x89PNG")
    daemon.cfg.mascot_dir = str(custom)
    c = TestClient(create_app(daemon, allowed_hosts=["testserver"], webui_dir=tmp_path / "none"))
    m = c.get("/api/mascot").json()
    assert m["happy"] == ["/mascot/happy.png"] and m["idle"] == ["/mascot/builtin/idle.png"]
    assert c.get("/mascot/happy.png").content == b"\x89PNG"
    assert c.get("/mascot/builtin/idle.png").status_code == 200
    assert c.get("/mascot/secret.png").status_code == 404
    assert c.get("/mascot/builtin/nope.png").status_code == 404


def test_mascot_job_sprite_routes(daemon, tmp_path):
    custom = tmp_path / "custom"
    (custom / "jobs").mkdir(parents=True)
    (custom / "jobs" / "local-running.png").write_bytes(b"\x89PNG")
    (custom / "jobs" / "secret.png").write_bytes(b"nope")  # not a job sprite name, must 404
    daemon.cfg.mascot_dir = str(custom)
    c = TestClient(create_app(daemon, allowed_hosts=["testserver"], webui_dir=tmp_path / "none"))
    m = c.get("/api/mascot").json()
    assert m["jobs"]["local"]["running"] == ["/mascot/jobs/local-running.png"]
    assert m["jobs"]["cloud"] == {}
    assert c.get("/mascot/jobs/local-running.png").content == b"\x89PNG"
    assert c.get("/mascot/jobs/secret.png").status_code == 404
    assert c.get("/mascot/jobs/cloud-idle.png").status_code == 404  # valid name, no file
    assert c.get("/mascot/jobs/..%2Fsecret.png").status_code == 404


def test_jobs_in_time_range(daemon, executor, make_spec):
    c = client_for(daemon)
    t0 = daemon.clock()
    daemon.submit(make_spec(mem_request=4 * GiB))
    daemon.tick()
    daemon.clock.advance(100)
    executor.exit("pasar-job-1-1", code=0)
    daemon.tick()  # job 1 ran [t0, t0 + 100]
    daemon.clock.advance(200)
    daemon.submit(make_spec(mem_request=4 * GiB))
    daemon.tick()  # job 2 running since t0 + 300
    daemon.submit(make_spec(mem_request=None, bid=1))  # whole GPU: stays queued

    def ids(**q):
        return [j["id"] for j in c.get("/api/jobs", params=q).json()]

    assert ids(since=t0 - 50, until=t0 + 50) == [1]
    assert ids(since=t0 + 150, until=t0 + 250) == []
    assert ids(since=t0 + 50, until=t0 + 10_000) == [1, 2]
    assert ids(since=t0 + 250) == [2]  # no until: open-ended; the running job has no end yet
    assert ids(since=t0 + 50, until=t0 + 10_000, state="completed") == [1]
    assert c.get("/api/jobs", params={"since": 10, "until": 5}).status_code == 422


@pytest.mark.parametrize("gpu_dashboard", [False, True])
def test_cpu_api_projects_live_locks_and_ticket_order(daemon, tmp_path, monkeypatch, gpu_dashboard):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    app = create_app(daemon) if gpu_dashboard else create_cpu_app(daemon.cfg)
    client = TestClient(app, base_url="http://localhost")
    empty = client.get("/api/cpu").json()
    assert (empty["gpu_dashboard"], empty["capacity"], empty["jobs"]) == (gpu_dashboard, None, [])
    assert empty["host"].keys() == {"cpus", "memory_bytes", "cpu_pct", "reserved_cpus",
                                    "reserved_memory_bytes", "memory_per_job_bytes"}
    directory = cpu.default_directory()
    assert not directory.exists()

    private = {"command": "secret command", "root": "/private/checkout/example", "token": "secret"}
    job = {"slot": None, "position": None, "limit": None, "threads": None, "queued_at": None,
           "started_at": None, "ended_at": None, "est_runtime": None, "est_kind": None,
           "cpu_pct": None, "question": None, "origin": None, "logs": False,
           "blocked": None, "bid": None}
    with ExitStack() as stack:
        holder = cpu.try_acquire(
            directory, 1, {**private, "name": "train", "run": "run-1", "project": "demo-project",
                           "question": "Does warmup matter?", "threads": 4, "est_runtime": 600, "timeout_s": 900},
            waiter_path=None, first_eligible=lambda held: None,
        )
        stack.callback(holder.release)
        (directory / "capacity.json").write_text('{"max_jobs": 1, "threads_per_job": 4}')
        ticket = cpu._Ticket(directory, 1, {**private, "run": "run-2", "timeout_s": 900})
        stack.callback(ticket.release)
        holder_row, = cpu.status(directory)["holders"]
        ticket_row, = cpu.status(directory)["waiters"]
        body = client.get("/api/cpu").json()
        assert body["capacity"] == {"max_jobs": 1, "threads_per_job": 4}
        assert body["jobs"] == [
            {**job, "id": 1, "name": "train", "run": "run-1", "project": "demo-project",
             "question": "Does warmup matter?", "state": "running", "slot": 0, "threads": 4,
             "started_at": holder_row["acquired_at"], "est_runtime": 600, "est_kind": "estimate"},
            {**job, "id": 2, "name": None, "run": "run-2", "project": "example",
             "state": "queued", "position": 1, "limit": 1, "queued_at": ticket_row["queued_at"],
             "est_runtime": 900, "est_kind": "timeout", "blocked": "no slot free, 1/1 running", "bid": 1000},
        ]
        ticket.release()
        assert [j["state"] for j in client.get("/api/cpu").json()["jobs"]] == ["running", "ended"]
    (directory / "capacity.json").write_text("broken")
    response = client.get("/api/cpu")
    assert response.status_code == 503 and str(directory) not in response.text


def test_cpu_wait_reasons_skip_project_at_cap_and_keep_roots_private(daemon):
    client = client_for(daemon)
    directory = cpu.default_directory()
    label = {"project": "shared", "root": "/work/alpha"}
    with ExitStack() as stack:
        holders = [cpu.try_acquire(directory, 4, label, waiter_path=None) for _ in range(2)]
        for holder in holders:
            stack.callback(holder.release)
        for root in ("/work/alpha", "/other/alpha", "/work/beta"):
            ticket = cpu._Ticket(directory, 4, {**label, "root": root,
                                                "max_project_local_parallel": 2})
            stack.callback(ticket.release)

        def reasons():
            response = client.get("/api/cpu")
            assert "/work/" not in response.text and "/other/" not in response.text
            return [j["blocked"] for j in response.json()["jobs"] if j["state"] == "queued"]

        assert reasons() == ["project limit, 2/2 running", None, None]
        (directory / "capacity.json").write_text('{"max_jobs": 4, "threads_per_job": 1}')
        assert reasons() == ["project limit, 2/2 running",
                             "next · 2 free, its launcher has not taken one", "behind #2"]
        holders[0].release()
        assert reasons() == ["next · 3 free, its launcher has not taken one", "behind #1", "behind #1"]


def test_cpu_only_dashboard_and_host_restrictions(daemon, tmp_path):
    daemon.cfg.allowed_hosts = ["pasar.example.test"]
    client = TestClient(create_cpu_app(daemon.cfg, webui_dir=make_webui(tmp_path)),
                        base_url="http://pasar.example.test")
    assert client.get("/").text == "<!doctype html><title>pasar</title>"
    for path in ("/cpu", "/cpu/"):
        assert client.get(path, follow_redirects=False).status_code == 404
    assert client.get("/assets/app-abc123.js").text == "console.log(1)"
    assert client.get("/mascot/builtin/idle.png").status_code == 200
    assert client.get("/api/cpu", headers={"Host": "other.example.test"}).status_code == 400
    assert client.get("/api/jobs").status_code == 404
    response = client.post("/api/jobs", json={})
    assert response.status_code == 405
    assert "--cpu-and-cloud" in response.json()["detail"]
    assert client.get("/api/cloud").json()["disabled"] is True
