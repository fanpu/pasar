from fastapi.testclient import TestClient

from pasar import remote
from pasar.api import create_cpu_app
from pasar.config import Config
from pasar.cpu_history import CpuRecorder
from pasar.modal_history import ModalRecorder


def test_detail_requires_known_job_and_uses_its_own_project(tmp_path, monkeypatch, clock):
    cpu = CpuRecorder(path=tmp_path / "cpu.json", clock=clock)
    cpu_id = cpu.add_ended({"project": "one", "run": "R-1"}, 801, 900)["id"]
    modal = ModalRecorder(path=tmp_path / "modal.db", clock=clock)
    modal.import_history([{"account": "demo", "project": "two", "run": "R-1", "since": 800, "ended_at": 950}])
    client = TestClient(create_cpu_app(Config(), allowed_hosts=["testserver"], cpu_recorder=cpu,
                                       modal_recorder=modal))
    registry = tmp_path / "projects.toml"
    for name in ("one", "two"):
        folder = tmp_path / name / "runs" / "R-1"
        folder.mkdir(parents=True)
        (folder / "stdout.log").write_text(name)
        with registry.open("a") as stream:
            stream.write(f'[projects.{name}]\npath = "{tmp_path / name}"\n')
    counters = "".join(f'{{"step":1,"name":"counter_{i}","value":1}}\n' for i in range(70))
    (folder / "metrics.jsonl").write_text(counters + '{"step":1,"name":"loss","value":0.8}\n'
                                          '{"step":2,"name":"loss","value":NaN}\n{"step":')
    (folder / "modal.json").write_text('{"remote_started_at":810,"remote_ended_at":940}')
    (folder / "stderr.log").symlink_to(registry)
    url = "/api/modal-queue/detail?project=two&run=R-1"
    monkeypatch.delenv("PASAR_PROJECTS_FILE", raising=False)
    assert not client.get(url).json()["logs"]
    monkeypatch.setenv("PASAR_PROJECTS_FILE", str(registry))
    assert client.get(url.replace("two", "one")).status_code == 404
    detail = client.get(url).json()
    assert len(detail["metrics"]) == 71 and detail["metrics"]["loss"] == [[1, 0.8]]
    assert detail["logs"].endswith("two") and "projects" not in detail["logs"]
    assert (detail["started_at"], detail["ended_at"]) == (810, 940)
    assert client.get(f"/api/cpu/jobs/{cpu_id}/detail").json()["logs"].endswith("one")


def test_background_cpu_log_tail_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(remote, "default_directory", lambda: tmp_path)
    cpu = CpuRecorder(path=tmp_path / "cpu.json")
    job = cpu.add_ended({"name": "worker"}, 1, 2)
    ref = remote.new_ref()
    folder = tmp_path / ref
    folder.mkdir()
    (folder / remote.LOG_NAME).write_text("x" * 100000 + "done")
    remote.save({"ref": ref, "kind": "cpu", "cpu_id": job["id"]})
    client = TestClient(create_cpu_app(Config(), allowed_hosts=["testserver"], cpu_recorder=cpu))
    detail = client.get(f"/api/cpu/jobs/{job['id']}/detail").json()
    assert detail["logs"].endswith("done") and detail["truncated"] and len(detail["logs"]) < 100000
