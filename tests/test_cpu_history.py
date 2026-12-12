import fcntl
import json
import os
from contextlib import ExitStack

from pasar import cpu
from pasar.cpu_history import CpuRecorder


def _recorder(tmp_path, now):
    return CpuRecorder(tmp_path / "queue", tmp_path / "state" / "cpu-jobs.json", clock=lambda: now,
                       processes=lambda: None, resources=(8, None))


def _lease(directory, label):
    return cpu.try_acquire(directory, 8, label, waiter_path=None, first_eligible=lambda _: None)


def _foreign_lease(stack, directory, slot, label):
    """A lease held by another client's process, whose label we choose (pid, no timestamps)."""
    directory.mkdir(exist_ok=True)
    stream = stack.enter_context((directory / f"slot-{slot}.lock").open("w"))
    fcntl.flock(stream, fcntl.LOCK_EX)
    json.dump(label, stream)
    stream.flush()


def _by_name(recorder):
    return {job["name"]: job for job in recorder.jobs()}


def test_restart_keeps_ids_and_start_times_and_ends_jobs_that_left_while_down(tmp_path):
    queue = tmp_path / "queue"
    with ExitStack() as stack:
        kept = _lease(queue, {"name": "kept"})
        stack.callback(kept.release)
        _foreign_lease(stack, queue, 5, {"name": "older", "pid": 1})
        gone = _lease(queue, {"name": "gone"})
        _recorder(tmp_path, 100.0).sample()
        gone.release()

        restarted = _recorder(tmp_path, 200.0)
        restarted.sample()
        jobs = _by_name(restarted)
        acquired_at = next(h for h in cpu.status(queue)["holders"]
                           if h["name"] == "kept")["acquired_at"]
        assert (jobs["kept"]["id"], jobs["kept"]["started_at"]) == (1, acquired_at)
        assert (jobs["older"]["id"], jobs["older"]["started_at"]) == (3, 100.0)
        assert jobs["gone"] | {"id": 2, "state": "ended", "ended_at": 200.0, "slot": 1} == jobs["gone"]
        assert {job["state"] for job in (jobs["kept"], jobs["older"])} == {"running"}


def test_ticket_that_becomes_a_lease_keeps_its_id(tmp_path):
    queue = tmp_path / "queue"
    label = {"project": "demo-project", "run": "tokenize-shards", "pid": os.getpid()}
    ticket = cpu._Ticket(queue, 1, label)
    recorder = _recorder(tmp_path, 100.0)
    recorder.sample()
    [queued] = recorder.jobs()
    ticket.release()
    lease = _lease(queue, label)
    try:
        recorder.sample()
    finally:
        lease.release()
    [running] = recorder.jobs()
    assert (queued["state"], running["state"]) == ("queued", "running")
    assert (running["id"], running["queued_at"], running["limit"]) == (1, queued["queued_at"], 1)


def test_cpu_pct_sums_descendants_and_is_null_for_a_shared_pid(tmp_path):
    queue = tmp_path / "queue"
    with ExitStack() as stack:
        for name in ("shared-a", "shared-b"):
            stack.callback(_lease(queue, {"name": name}).release)
        _foreign_lease(stack, queue, 5, {"name": "alone", "pid": 4000})
        shared = os.getpid()
        samples = iter([
            (100.0, {shared: (1, 10.0), 4000: (1, 1.0), 4001: (4000, 0.0), 1: (0, 0.0)}),
            (102.0, {shared: (1, 14.0), 4000: (1, 2.0), 4001: (4000, 1.0), 1: (0, 0.0)}),
        ])
        state = {}

        def clock():
            state["now"], state["processes"] = next(samples)
            return state["now"]

        recorder = CpuRecorder(queue, tmp_path / "state.json", clock=clock,
                               processes=lambda: state["processes"], resources=(8, None))
        recorder.sample()
        recorder.sample()
    jobs = _by_name(recorder)
    assert [jobs[name]["cpu_pct"] for name in ("shared-a", "shared-b", "alone")] == [None, None, 100]
    assert recorder.host()["cpu_pct"] == (17.0 - 11.0) / (8 * 2) * 100


def test_legacy_ticket_label_is_display_only(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from pasar.api import create_cpu_app
    from pasar.config import Config

    recorder = _recorder(tmp_path, 1234)
    waiting = recorder.directory / "waiting"
    waiting.mkdir(parents=True, exist_ok=True)
    (recorder.directory / "allocate.lock").touch()
    ticket = waiting / "00000000000000000123-1-abc"
    labels = tmp_path / "labels.json"
    monkeypatch.setenv("PASAR_JOB_LABELS_FILE", str(labels))
    labels.write_text(json.dumps({"version": 1, "labels": {}, "legacy_cpu_tickets": {
        ticket.name: {"project": "demo", "name": "Width 4 · pending seeds 2–9"}}}))
    with ticket.open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        recorder.sample()
        client = TestClient(create_cpu_app(Config(), allowed_hosts=["testserver"], cpu_recorder=recorder))
        [row] = client.get("/api/cpu").json()["jobs"]
        assert row["project"] == "demo" and row["name"] == "Width 4 · pending seeds 2–9"
        assert row["run"] is None and ticket.name not in json.dumps(row)
        assert recorder.jobs()[0]["name"] is None and ticket.read_bytes() == b""
