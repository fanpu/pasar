"""One running-job cap per Modal account, however many profiles and targets point at it."""

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from pasar import modal_accounts
from pasar.api import create_cpu_app
from pasar.config import CloudTarget, Config
from pasar.daemon import Daemon
from pasar.db import Store
from pasar.models import State
from tests.fakes_cloud import FakeProvider, run_now
from tests.test_daemon_cloud import cloud_spec, handle_of, repo  # noqa: F401

TOKEN_ID = "ak-fake-token-id-0123456789"


@pytest.fixture(autouse=True)
def modal_toml(tmp_path, monkeypatch):
    path = tmp_path / "modal.toml"
    # Two profiles for one account, and a second account nobody launches on.
    path.write_text(f'[p1]\ntoken_id = "{TOKEN_ID}"\ntoken_secret = "as-fake-1"\n'
                    f'[p2]\ntoken_id = "{TOKEN_ID}"\ntoken_secret = "as-fake-2"\n'
                    '[other]\ntoken_id = "ak-fake-other"\ntoken_secret = "as-fake-3"\n')
    monkeypatch.setenv("MODAL_CONFIG_PATH", str(path))
    monkeypatch.delenv("MODAL_PROFILE", raising=False)
    monkeypatch.delenv("MODAL_TOKEN_ID", raising=False)
    return path


@pytest.fixture
def make(tmp_path, clock, executor, probe, platform_check):
    data = tmp_path / "data"
    data.mkdir()
    providers = {"a": FakeProvider(), "b": FakeProvider()}

    def build():
        base = {"provider": "modal", "daily_budget": 1000.0, "monthly_budget": 5000.0,
                "max_running": 20}
        cfg = Config(clouds={"a": CloudTarget(name="a", profile="p1", **base),
                             "b": CloudTarget(name="b", profile="p2", **base)})
        daemon = Daemon(cfg, Store(data / "pasar.db"), executor, probe, data, clock=clock,
                        providers=providers, platform_check=platform_check, background=run_now)
        daemon.pull_settle = 0
        return daemon

    return build, providers


def submit_eleven(daemon, repo):  # noqa: F811
    ids = []
    for i in range(11):
        job = daemon.submit(cloud_spec(repo, target="ab"[i % 2], name=f"run-{i}"))
        daemon.approve(job.id)
        ids.append(job.id)
    daemon.tick()
    return ids


def states(daemon, ids):
    return [daemon.job(i).state for i in ids]


def test_eleven_launches_on_two_aliases_run_ten_and_the_eleventh_waits(make, repo):  # noqa: F811
    build, providers = make
    daemon = build()
    ids = submit_eleven(daemon, repo)
    assert states(daemon, ids).count(State.RUNNING) == 10
    [waiting] = [i for i in ids if daemon.job(i).state == State.QUEUED]
    assert daemon.cloud_decisions[daemon.job(waiting).spec.target].blocked[waiting] == "concurrency"

    client = TestClient(create_cpu_app(daemon.cfg, allowed_hosts=["testserver"]))
    queue = client.get("/api/modal-queue").json()["accounts"]
    assert client.get("/api/cluster").json()["machines"][0]["modal"]["accounts"] == queue
    account = next(a for a in queue if a["name"] == "p1")
    assert account["aliases"] == ["p2"] and account["limit"] == 10
    assert account["targets"] == ["a", "b"]
    assert len(account["holders"]) == 10 and len(account["waiters"]) == 1
    assert {h["pasar_job_id"] for h in account["holders"]} == set(ids) - {waiting}
    assert set(account["waiters"][0]) == {"name", "run", "note", "project", "source", "since",
                                          "bid", "blocked", "pasar_job_id"}
    assert account["waiters"][0]["pasar_job_id"] == waiting
    assert account["waiters"][0]["source"] in ("pasar:a", "pasar:b")
    assert account["waiters"][0]["blocked"] == "no slot free, 10/10 running"

    done = ids[0]
    providers[daemon.job(done).spec.target].finish(handle_of(daemon, done), 0)
    daemon.tick()
    assert daemon.job(done).state == State.COMPLETED
    assert daemon.job(waiting).state == State.RUNNING
    assert len(modal_accounts.status(modal_accounts.directory("p1"))["holders"]) == 10


def test_only_pasar_can_label_a_job_id():
    directory = modal_accounts.directory("p1")
    label = {"client": "pasar", "source": "pasar:a", "job": 4, "pasar_job_id": 5, "key": "hidden"}
    invalid = [{"client": "other"}, {"client": None}, {"source": "other:a"},
               {"source": "pasar:"}, {"source": "pasar: "}, {"source": None}, {"source": 4},
               *({"job": job} for job in (None, "4", 4.0, True, 0, -1))]
    tickets = [modal_accounts.ticket(directory, {**label, **change}) for change in invalid]
    try:
        client = TestClient(create_cpu_app(Config(), allowed_hosts=["testserver"]))
        response = client.get("/api/modal-queue")
        assert len(response.json()["accounts"][0]["waiters"]) == len(invalid)
        assert "pasar_job_id" not in response.text and "hidden" not in response.text
    finally:
        for ticket in tickets:
            ticket.release()


def test_idle_targets_follow_profile_aliases_and_default_precedence(modal_toml, monkeypatch):
    modal_toml.write_text(modal_toml.read_text() + 'active = true\n[broken]\ntoken_id = "bad"\n')
    profiles = {"a": "p2", "b": "p1", "c": "other", "auto": "", "auto2": "",
                "missing": "gone", "invalid": [], "broken": "broken"}
    cfg = Config(clouds={n: CloudTarget(n, "modal", 1, 1, p) for n, p in profiles.items()})
    cfg.clouds["fake"] = CloudTarget("fake", "fake", 1, 1, "p1")
    client = TestClient(create_cpu_app(cfg, allowed_hosts=["testserver"]))

    def targets():
        with patch.object(modal_accounts, "_profiles", wraps=modal_accounts._profiles) as read:
            response = client.get("/api/modal-queue")
            read.assert_called_once()
        for private in (TOKEN_ID, "as-fake", modal_accounts.account_key(TOKEN_ID)):
            assert private not in response.text
        return {a["name"]: a["targets"] for a in response.json()["accounts"]}

    assert targets() == {"p1": ["a", "b"], "other": ["c", "auto", "auto2"], "broken": []}
    monkeypatch.setenv("MODAL_PROFILE", "p2")
    assert targets()["p1"] == ["a", "b", "auto", "auto2"]
    monkeypatch.setenv("MODAL_TOKEN_ID", "ak-fake-other")
    assert targets()["other"] == ["c", "auto", "auto2"]


def test_unresolved_defaults_and_unreadable_profiles_leave_the_queue_available(modal_toml, monkeypatch):
    cfg = Config(clouds={"auto": CloudTarget("auto", "modal", 1, 1)})
    client = TestClient(create_cpu_app(cfg, allowed_hosts=["testserver"]))

    def accounts():
        return client.get("/api/modal-queue").json()["accounts"]

    assert all(a["targets"] == [] for a in accounts())  # No active profile.
    modal_toml.write_text('[p1]\ntoken_id = "id"\ntoken_secret = "secret"\n')
    assert accounts()[0]["targets"] == ["auto"]  # Only profile.
    modal_toml.write_text("[bad")
    assert accounts() == []
    modal_toml.unlink()
    assert accounts() == []
    monkeypatch.setenv("MODAL_TOKEN_ID", TOKEN_ID)
    [default] = accounts()
    assert default["name"] == f"unknown account {modal_accounts.account_key(TOKEN_ID)[:6]}"
    assert default["targets"] == ["auto"]


def test_a_restarted_daemon_retakes_leases_before_launching_more(make, repo):  # noqa: F811
    build, _ = make
    first = build()
    ids = submit_eleven(first, repo)
    # The process dies: its locks go with it, its sandboxes keep running.
    for lease in first._modal_leases.values():
        lease.release()
    for ticket in first._modal_tickets.values():
        ticket.release()

    second = build()
    second.reconcile()
    second.tick()
    assert states(second, ids).count(State.RUNNING) == 10
    directory = modal_accounts.directory("p2")
    assert len(modal_accounts.status(directory)["holders"]) == 10
    outsider = modal_accounts.try_acquire(directory, {"name": "x"}, waiter_path=None,
                                          first_eligible=lambda: None)
    assert outsider is None


def test_the_account_key_never_contains_the_token(tmp_path):
    p1, p2, other = (modal_accounts.directory(p) for p in ("p1", "p2", "other"))
    assert p1 == p2 != other
    assert TOKEN_ID not in str(p1) and len(p1.name) == 16
    lease = modal_accounts.try_acquire(p1, {"name": "x"}, waiter_path=None,
                                       first_eligible=lambda: None)
    try:
        for path in (tmp_path / "state").rglob("*"):
            assert TOKEN_ID not in path.name
            assert not path.is_file() or TOKEN_ID not in path.read_text()
    finally:
        lease.release()


def test_a_queue_for_an_account_missing_from_modal_toml_is_still_shown(tmp_path):
    directory = modal_accounts.state_directory() / ("ab" * 8)
    ticket = modal_accounts.ticket(directory, {"name": "R-1", "project": "demo", "source": "old"})
    try:
        queue = TestClient(create_cpu_app(Config(), allowed_hosts=["testserver"])).get(
            "/api/modal-queue").json()["accounts"]
    finally:
        ticket.release()
    [unknown] = [a for a in queue if a["name"] == "unknown account ababab"]
    assert unknown["holders"] == []
    assert [(w["name"], w["blocked"]) for w in unknown["waiters"]] == [
        ("R-1", "next · 10 free, its launcher has not taken one")]


def test_display_labels_rename_queue_rows_without_touching_tickets(tmp_path, monkeypatch):
    labels = tmp_path / "labels.json"
    labels.write_text('{"version": 1, "labels": {"demo": {"R-1": {"name": "lr sweep s1", "note": "Q-1 Warmup"},'
                      ' "R-2": {"name": 5}}, "other": []}}')
    monkeypatch.setenv("PASAR_JOB_LABELS_FILE", str(labels))
    directory = modal_accounts.directory("p1")
    tickets = [modal_accounts.ticket(directory, {"run": run, "project": "demo", "source": "x"})
               for run in ("R-1", "R-2")]
    names = [t.path.name for t in tickets]
    try:
        account = next(a for a in TestClient(create_cpu_app(Config(), allowed_hosts=["testserver"])).get(
            "/api/modal-queue").json()["accounts"] if a["name"] == "p1")
        assert [(w["name"], w["run"], w["note"]) for w in account["waiters"]] == [
            ("lr sweep s1", "R-1", "Q-1 Warmup"), ("R-2", "R-2", None)]
        assert sorted(p.name for p in (directory / "waiting").iterdir()) == sorted(names)
    finally:
        for ticket in tickets:
            ticket.release()


def test_queue_history_keeps_live_accounts_and_refreshes_changed_labels(tmp_path, monkeypatch, clock):
    from pasar.modal_history import ModalRecorder

    history = ModalRecorder(path=tmp_path / "history.db", clock=clock)
    history.import_history([{"account": "p1", "project": "demo", "run": "R-2",
                             "since": 800, "ended_at": 950}])
    labels = tmp_path / "labels.json"
    monkeypatch.setenv("PASAR_JOB_LABELS_FILE", str(labels))
    client = TestClient(create_cpu_app(Config(), allowed_hosts=["testserver"], modal_recorder=history))
    first = client.get("/api/modal-queue").json()
    assert first["history"][0]["name"] == "R-2"
    params = {"history_version": first["history_version"]}
    again = client.get("/api/modal-queue", params=params).json()
    assert "history" not in again and again["accounts"] == first["accounts"]
    labels.write_text('{"version":1,"labels":{"demo":{"R-2":{"name":"Train"}}}}')
    updated = client.get("/api/modal-queue", params=params).json()
    assert updated["history"][0]["name"] == "Train"
    assert updated["history_version"] != first["history_version"]
    assert client.get("/api/cluster").json()["machines"][0]["modal"] == updated
