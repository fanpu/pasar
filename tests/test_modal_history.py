from contextlib import ExitStack

from pasar import modal_accounts, modal_history
from pasar.modal_history import ModalRecorder


def _hold(stack, directory, **label):
    lease = modal_accounts.try_acquire(directory, label, waiter_path=None, first_eligible=lambda: None)
    assert lease is not None
    stack.callback(lease.release)


def test_restart_closes_missing_leases_at_last_sighting_and_keeps_live_runs(tmp_path, monkeypatch, clock):
    config = tmp_path / "modal.toml"
    config.write_text('[alice]\ntoken_id = "ak-private"\ntoken_secret = "as-private"\n'
                      '[alias]\ntoken_id = "ak-private"\ntoken_secret = "as-private"\n')
    monkeypatch.setenv("MODAL_CONFIG_PATH", str(config))
    directory = modal_accounts.directory("alias")
    recorder = ModalRecorder(clock=clock)
    with ExitStack() as held:
        _hold(held, directory, run="R-1", project="other", source="coresearch", since=950)
        _hold(held, directory, client="pasar", job=5, source="pasar:gpu", name="native", since=940)
        ticket = modal_accounts.ticket(directory, {"name": "waiting", "since": 920})
        held.callback(ticket.release)
        with ExitStack() as released:
            for _ in range(2):
                _hold(released, directory, run="R-1", root="/private/checkout/demo", since=900,
                      client="coresearch", token_secret="as-private", command="private-command")
            recorder.sample()
            clock.advance(4)
            recorder.sample()
            assert recorder.history() == []

        clock.advance(500)
        restarted = ModalRecorder(clock=clock)
        restarted.sample()
        assert restarted.history() == [
            {"account": "alice", "project": "demo", "name": "R-1", "run": "R-1",
             "source": "coresearch", "since": 900, "ended_at": 1004}]
    clock.advance(4)
    restarted.sample()
    assert [(r["project"], r["ended_at"]) for r in ModalRecorder(clock=clock).history()] == [
        ("other", 1504), ("demo", 1004)]
    stored = recorder.path.read_bytes()
    for private in (b"ak-private", b"as-private", b"/private/checkout", b"private-command",
                    directory.name.encode()):
        assert private not in stored


def test_unconfigured_account_keeps_simultaneous_jobs_with_the_same_name(tmp_path, monkeypatch, clock):
    monkeypatch.setenv("MODAL_CONFIG_PATH", str(tmp_path / "missing.toml"))
    recorder = ModalRecorder(directory=tmp_path / "queues", clock=clock)
    with ExitStack() as stack:
        for _ in range(2):
            _hold(stack, recorder.directory / ("ab" * 8), name="train", since=987)
        recorder.sample()
    recorder.sample()
    assert [r["account"] for r in recorder.history()] == ["unknown account ababab"] * 2


def test_import_is_idempotent_and_retains_only_recent_valid_finished_runs(tmp_path, clock, monkeypatch):
    monkeypatch.setattr(modal_history, "MAX_FINISHED", 2)
    recorder = ModalRecorder(path=tmp_path / "history.db", clock=clock)
    job = {"account": "alice", "source": "coresearch", "project": "demo", "run": "R-1",
           "name": "sweep", "since": 810, "ended_at": 910, "state": "succeeded"}
    bad = [{"since": True}, {"ended_at": float("inf")}, {"ended_at": 800}, {"state": "running"},
           {"source": "/private/path"}, {"project": []}, {"account": None}]
    assert recorder.import_history([job, *[job | change for change in bad]]) == 1
    assert recorder.import_history([job | {"since": 810.0, "name": "alias"}]) == 0
    assert recorder.history() == [job]
    other = job | {"project": "other", "ended_at": 920}
    newest = job | {"run": "R-2", "ended_at": 930}
    assert recorder.import_history([other, newest]) == 2
    assert recorder.history() == [newest, other]
    clock.advance(30 * 86400)
    assert recorder.history() == []
    assert recorder.import_history([job]) == 0
