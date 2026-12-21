import io
import json
import subprocess
import tarfile
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pasar import cpu, remote
from pasar.api import create_app, create_cpu_app
from pasar.cli import EX_API, build_parser, choose_machine, main
from pasar.cluster import Cluster
from pasar.config import ClusterConfig, Config
from pasar.units import GiB
from tests.test_cluster import Peers


def _tar(path, members):
    with tarfile.open(path, "w") as tar:
        for name, kind, value in members:
            info = tarfile.TarInfo(name)
            if kind == "file":
                info.size = len(value)
                tar.addfile(info, io.BytesIO(value))
            else:
                info.type, info.linkname = kind, value
                tar.addfile(info)
    return path


@pytest.mark.parametrize("members", [
    [("../escape.txt", "file", b"x")],
    [("/tmp/escape.txt", "file", b"x")],
    [("link", tarfile.SYMTYPE, "../.."), ("link/escape.txt", "file", b"x")],
    [("link", tarfile.SYMTYPE, "/etc")],
    [("hard", tarfile.LNKTYPE, "../escape.txt")],
    [("big.bin", "file", b"x" * 2048)],
])
def test_extract_refuses_anything_that_leaves_the_directory_or_the_limit(tmp_path, members):
    dest = tmp_path / "box" / "work"
    with pytest.raises(remote.BundleRejected):
        remote.extract(_tar(tmp_path / "b.tar", members), dest, max_bytes=1024)
    assert not (tmp_path / "escape.txt").exists() and not (tmp_path / "box" / "escape.txt").exists()


SPARK = "http://spark.example.ts.net:8750"
CPUBOX = "http://cpubox.example.ts.net:8750"


@pytest.fixture
def mini(daemon):
    """`pasar` on a cpu-only `mini`, whose peers are the GPU host `spark` (the shared `daemon`)
    and a cpu-only `cpubox`, all served in-process."""
    daemon.cfg.cluster = ClusterConfig(name="spark")
    cpubox = Config(cluster=ClusterConfig(name="cpubox"))
    peers = Peers({
        "spark.example.ts.net": create_app(daemon, allowed_hosts=["spark.example.ts.net"]),
        "cpubox.example.ts.net": create_cpu_app(cpubox, allowed_hosts=["cpubox.example.ts.net"]),
    })
    cfg = Config(cluster=ClusterConfig(name="mini", peers={"spark": SPARK, "cpubox": CPUBOX}))
    cluster = Cluster(cfg.cluster, transport=peers)
    return TestClient(create_cpu_app(cfg, allowed_hosts=["testserver"], cluster=cluster))


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "train.py").write_text("print('hi')\n")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    monkeypatch.chdir(root / "src")
    return root


def pasar(client, capsys, *argv):
    code = main(list(argv), client=client)
    out = capsys.readouterr()
    return code, out.out + out.err


def wait_until(check, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not (value := check()):
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.1)
    return value


def test_gpu_job_goes_to_the_gpu_peer_and_a_cpu_only_peer_refuses_it(mini, daemon, repo,
                                                                      capsys, tmp_path):
    code, out = pasar(mini, capsys, "submit", "--note", "t", "--on", "cpubox", "--time", "1h", "--",
                      "python", "train.py")
    assert code == EX_API and "cpubox has no GPU queue" in out

    code, out = pasar(mini, capsys, "submit", "--note", "t", "--on", "spark", "--time", "1h", "--by", "fan",
                      "--", "python", "train.py")
    assert code == 0 and "spark·1" in out
    job = daemon.job(1)
    cwd = Path(job.spec.cwd)
    assert cwd.is_relative_to(remote.default_directory()) and cwd.name == "src"
    assert (cwd / "train.py").read_text() == "print('hi')\n"
    assert job.spec.submitter == "fan@mini"

    (cwd / "out.txt").write_text("result")
    code, out = pasar(mini, capsys, "pull", "spark·1")
    assert code == EX_API and "has not finished" in out
    daemon.cancel(1)
    code, out = pasar(mini, capsys, "wait", "spark·1", "--timeout", "10")
    assert code == 3 and "spark·1 cancelled" in out
    dest = tmp_path / "pulled"
    code, out = pasar(mini, capsys, "pull", "spark·1", "--to", str(dest))
    assert code == 0, out
    assert (dest / "src" / "out.txt").read_text() == "result"
    assert not cwd.exists()  # pulled without --keep: removed on spark


@pytest.fixture
def budget():
    directory = cpu.default_directory()
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "memory.json").write_text(json.dumps({"memory_bytes": 2 * GiB}))


def test_cpu_job_runs_on_the_peer_and_cancel_frees_its_slot(mini, repo, capsys, budget):
    code, out = pasar(mini, capsys, "submit", "--note", "t", "--cpu", "--on", "cpubox", "--time", "1m",
                      "--mem", "1.5G", "--mps", "--name", "sleeper", "--json", "--", "python3", "-c",
                      "print('started', flush=True); import time; time.sleep(60)")
    assert code == 0, out
    result = json.loads(out)
    assert result["machine"] == "cpubox" and result["kind"] == "cpu"
    job_id = result["id"]
    base = f"/api/machines/cpubox/cpu/jobs/{job_id}"

    wait_until(lambda: "started" in mini.get(f"{base}/logs").json()["text"])
    code, out = pasar(mini, capsys, "logs", f"cpubox:c{job_id}")
    assert code == 0 and "started" in out
    listed = mini.get("/api/machines/cpubox/cpu").json()
    (job,) = [j for j in listed["jobs"] if j["id"] == job_id]
    assert job["name"] == "sleeper" and job["origin"] == "mini" and job["logs"]
    assert job["state"] == "running"
    assert cpu.status(cpu.default_directory())["holders"][0]["mps"] is True
    assert listed["memory_bytes"] == 2 * GiB
    assert listed["memory_reserved"] == job["mem_request"] == 1536 * 1024**2

    assert mini.post(f"{base}/cancel").status_code == 200
    wait_until(lambda: next(j for j in mini.get("/api/machines/cpubox/cpu").json()["jobs"]
                            if j["id"] == job_id)["state"] == "ended")
    assert cpu.status(cpu.default_directory())["holders"] == []
    code, out = pasar(mini, capsys, "wait", f"cpubox·c{job_id}", "--timeout", "10")
    assert code == 0 and f"cpubox·c{job_id} ended" in out
    assert mini.post(f"{base}/cancel").status_code == 409


def test_a_local_cpu_job_that_ends_between_samples_still_gets_an_id(mini, repo, capsys, budget):
    code, out = pasar(mini, capsys, "submit", "--note", "t", "--cpu", "--time", "1m", "--mem", "1G", "--json", "--",
                      "python3", "-c", "open('done.txt', 'w').write('ok')")
    assert code == 0, out
    job_id = json.loads(out)["id"]
    wait_until(lambda: (repo / "src" / "done.txt").exists())  # ran in place
    (job,) = [j for j in mini.get("/api/cpu").json()["jobs"] if j["id"] == job_id]
    assert job["origin"] is None and job["logs"]
    assert job["mem_request"] == GiB


@pytest.mark.parametrize(("target", "mem"), [("local", []), ("cpubox", ["--mem", "3G"])])
def test_cpu_rejects_missing_or_oversized_ram_before_launch(mini, repo, capsys, budget, target, mem):
    code, out = pasar(mini, capsys, "submit", "--note", "t", "--cpu", "--on", target, "--time", "1m",
                      *mem, "--", "true")
    assert code == EX_API and "--mem" in out, out
    assert not remote.records()


def _machine(name, me, *, cpu_slots=None, cpu_states=(), budget=None, reserved=0, free=None, queued=0):
    snapshot = None if free is None else {
        "status": {"free": free, "pool": 100}, "jobs": [{"state": "queued"}] * queued}
    return {"name": name, "self": me, "reachable": True, "snapshot": snapshot,
            "cpu": {"capacity": {"max_jobs": cpu_slots} if cpu_slots else None,
                    "memory_bytes": budget, "memory_reserved": reserved,
                    "jobs": [{"state": s} for s in cpu_states]}}


@pytest.mark.parametrize(("machines", "argv", "chosen"), [
    # This machine's only CPU slot is taken; the peer has one free.
    ([_machine("mini", True, cpu_states=["running"]), _machine("spark", False, cpu_slots=2)],
     ["--cpu"], "spark"),
    ([_machine("spark", False, cpu_slots=2), _machine("mini", True, cpu_slots=2)],
     ["--cpu"], "mini"),
    # A free slot also needs enough unreserved RAM. An undersized pool cannot queue the job.
    ([_machine("mini", True, cpu_slots=2, cpu_states=["running"], budget=40, reserved=30),
      _machine("spark", False, budget=40)], ["--cpu", "--mem", "20"], "spark"),
    ([_machine("mini", True, budget=10),
      _machine("spark", False, cpu_states=["running"], budget=40)], ["--cpu", "--mem", "20"], "spark"),
    # Neither can start it now: fewest queued ahead, this machine on a tie.
    ([_machine("mini", True, cpu_states=["running", "queued"]),
      _machine("spark", False, cpu_states=["running", "queued"])], ["--cpu"], "mini"),
    # GPU: only machines with a GPU count, and free memory must cover --mem.
    ([_machine("mini", True), _machine("spark", False, free=40, queued=0)],
     ["--mem", "30"], "spark"),
    ([_machine("big", False, free=10, queued=1), _machine("spark", True, free=10, queued=2)],
     ["--mem", "30"], "big"),
    # A machine in maintenance starts nothing, however free it is.
    ([{**_machine("spark", True, free=90), "cpu": {"maintenance": 1.0}},
      _machine("big", False, free=10, queued=3)], ["--mem", "30"], "big"),
])
def test_on_any_prefers_a_machine_that_can_start_now_then_this_one(machines, argv, chosen):
    args = build_parser().parse_args(["submit", "--note", "t", "--note", "t", "--on", "any", "--time", "1h", *argv,
                                      "--", "x"])
    assert choose_machine({"self": "mini", "machines": machines}, args)[0] == chosen
