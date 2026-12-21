import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from contextlib import ExitStack

import pytest

from pasar import cpu
from pasar.admission import admit
from pasar.cli import main


def _try(directory, limit=1, **kwargs):
    return cpu.try_acquire(
        directory, limit, {"name": "test"},
        **{"waiter_path": None, **kwargs},
    )


def _assert_allocation_locked(directory):
    with (directory / "allocate.lock").open() as lock, pytest.raises(BlockingIOError):
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_slots_count_higher_indices_and_survive_parent_release(tmp_path):
    first = _try(tmp_path, 2)
    second = _try(tmp_path, 2)
    assert (first.index, second.index) == (0, 1)
    assert _try(tmp_path, 2) is None
    with subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE, pass_fds=(second.fd,),
    ) as worker:
        first.release()
        second.release()
        assert _try(tmp_path) is None
        [holder] = cpu.status(tmp_path)["holders"]
        assert holder == {"slot": 1, "name": "test", "pid": os.getpid(),
                          "acquired_at": holder["acquired_at"]}
        worker.communicate(timeout=5)
    replacement = _try(tmp_path)
    assert replacement.index == 0
    replacement.release()


def test_slots_invoke_callbacks_inside_lock_and_release_if_callback_fails(tmp_path):
    ticket = tmp_path / "waiting" / "ticket"
    calls = []

    def renew():
        _assert_allocation_locked(tmp_path)
        calls.append("renew")

    def first_eligible(held):
        _assert_allocation_locked(tmp_path)
        assert held == 0
        calls.append("choose")
        return ticket

    def on_acquired():
        _assert_allocation_locked(tmp_path)
        calls.append("consume")
        raise RuntimeError("could not consume ticket")

    assert _try(tmp_path, first_eligible=first_eligible, renew=renew) is None
    with pytest.raises(RuntimeError, match="could not consume ticket"):
        _try(tmp_path, first_eligible=first_eligible, waiter_path=ticket,
             on_acquired=on_acquired, renew=renew)
    assert calls == ["renew", "choose", "renew", "choose", "consume"]
    assert cpu.status(tmp_path)["holders"] == []


def test_admit_checks_order_and_releases_lease_if_ticket_consumption_fails(tmp_path):
    ticket = tmp_path / "ticket"
    calls = []

    class Lease:
        def release(self):
            _assert_allocation_locked(tmp_path)
            calls.append("release")

    def record(entry):
        _assert_allocation_locked(tmp_path)
        calls.append(entry)

    def select():
        record("choose")
        return ticket

    def claim():
        record("claim")
        return Lease()

    def consume():
        record("consume")
        raise OSError("ticket")

    assert admit(tmp_path, waiter_path=None, first_eligible=select, claim=claim) is None
    with pytest.raises(OSError, match="ticket"):
        admit(tmp_path, waiter_path=ticket, first_eligible=select, claim=claim,
              renew=lambda: record("renew"), on_acquired=consume)
    assert calls == ["choose", "renew", "choose", "claim", "consume", "release"]


def _wait_for_snapshot(directory, predicate):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        snapshot = cpu.status(directory)
        if predicate(snapshot):
            return snapshot
        time.sleep(0.025)
    pytest.fail(f"queue did not reach expected state: {cpu.status(directory)}")


def _start(stack, directory, name, limit, gate, *flags):
    launcher = [sys.executable, "-c", "from pasar.cli import main; raise SystemExit(main())"]
    workload = [sys.executable, "-c", "import sys; sys.stdin.read(); sys.exit(int(sys.argv[1]))", "7"]
    process = subprocess.Popen(
        [*launcher, "cpu", "run", "--directory", str(directory), "--limit", str(limit),
         "--name", name, *flags, "--", *workload], stdin=subprocess.PIPE, stderr=subprocess.PIPE,
    )

    def cleanup():
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=5)

    stack.callback(cleanup)
    _wait_for_snapshot(directory, gate)
    return process


def _labels(snapshot, key):
    return [row["name"] for row in snapshot[key]]


def test_cli_admits_in_fifo_order_among_eligible_tickets(tmp_path):
    with ExitStack() as procs:
        one = _start(procs, tmp_path, "one", 1, lambda s: _labels(s, "holders") == ["one"])
        two = _start(procs, tmp_path, "two", 1, lambda s: _labels(s, "waiters") == ["two"])
        three = _start(procs, tmp_path, "three", 2,
                       lambda s: _labels(s, "holders") == ["one", "three"])
        four = _start(procs, tmp_path, "four", 1,
                      lambda s: _labels(s, "waiters") == ["two", "four"])
        one.communicate(timeout=5)
        three.communicate(timeout=5)
        _wait_for_snapshot(tmp_path, lambda s: _labels(s, "holders") == ["two"])
        assert four.poll() is None
        two.communicate(timeout=5)
        _wait_for_snapshot(tmp_path, lambda s: _labels(s, "holders") == ["four"])
        four.communicate(timeout=5)
        assert [job.returncode for job in (one, two, three, four)] == [7, 7, 7, 7]
    assert cpu.status(tmp_path)["holders"] == cpu.status(tmp_path)["waiters"] == []


def test_mps_jobs_run_one_at_a_time_while_other_jobs_pass(tmp_path):
    with ExitStack() as procs:
        first = _start(procs, tmp_path, "first", 3, lambda s: _labels(s, "holders") == ["first"], "--mps")
        second = _start(procs, tmp_path, "second", 3, lambda s: _labels(s, "waiters") == ["second"], "--mps")
        _start(procs, tmp_path, "plain", 3, lambda s: _labels(s, "holders") == ["first", "plain"])
        assert _labels(cpu.status(tmp_path), "waiters") == ["second"]
        first.communicate(timeout=5)
        _wait_for_snapshot(tmp_path, lambda s: sorted(_labels(s, "holders")) == ["plain", "second"])
        second.communicate(timeout=5)
        assert second.returncode == 7


def test_cli_skips_project_at_cap_until_its_lease_ends(tmp_path):
    root = "/projects/alpha"
    with ExitStack() as stack:
        holder = cpu.try_acquire(tmp_path, 3, {"root": root}, waiter_path=None)
        stack.callback(holder.release)
        ticket = cpu._Ticket(tmp_path, 3, {"root": root, "max_project_local_parallel": 1})
        stack.callback(ticket.release)
        cpu.set_bids(tmp_path, {cpu.ticket_token(ticket.path.name): 5000})
        assert cpu.try_acquire(tmp_path, 3, {"root": root}, waiter_path=ticket.path) is None
        job = _start(stack, tmp_path, "independent", 3,
                     lambda s: any(h.get("name") == "independent" for h in s["holders"]))
        job.communicate(timeout=5)
        assert job.returncode == 7

        holder.release()
        # The free slot still contains the old root. The high bidder is now eligible again.
        assert json.loads(holder.path.read_text())["root"] == root
        later = cpu._Ticket(tmp_path, 3, {"name": "later"})
        stack.callback(later.release)
        assert cpu.try_acquire(tmp_path, 3, {}, waiter_path=later.path) is None
        admitted = cpu.try_acquire(tmp_path, 3, {"root": root}, waiter_path=ticket.path)
        assert admitted is not None
        stack.callback(admitted.release)


@pytest.mark.parametrize("cap", [None, 0, -1, True, "1", 1.0, 2])
def test_project_ticket_needs_a_positive_integer_cap_reached_by_its_holders(tmp_path, cap):
    with ExitStack() as stack:
        label = {"root": "/projects/alpha", "project": "shared"}
        for root in (label["root"], "/archive/alpha"):
            stack.callback(cpu.try_acquire(tmp_path, 3, {**label, "root": root},
                                           waiter_path=None).release)
        ticket = cpu._Ticket(tmp_path, 3, {**label, "max_project_local_parallel": cap})
        stack.callback(ticket.release)
        lease = cpu.try_acquire(tmp_path, 3, label, waiter_path=ticket.path)
        assert lease is not None
        stack.callback(lease.release)


@pytest.mark.parametrize("signum", [signal.SIGKILL, signal.SIGTERM])
def test_dead_ticket_is_ignored_and_does_not_block_waiters(tmp_path, signum):
    with ExitStack() as procs:
        one = _start(procs, tmp_path, "one", 1, lambda s: _labels(s, "holders") == ["one"])
        two = _start(procs, tmp_path, "two", 1, lambda s: _labels(s, "waiters") == ["two"])
        dead_ticket = next((tmp_path / "waiting").glob("*.json"))
        two.send_signal(signum)
        two.communicate(timeout=5)
        assert cpu.status(tmp_path)["waiters"] == []
        three = _start(procs, tmp_path, "three", 1, lambda s: _labels(s, "waiters") == ["three"])
        one.communicate(timeout=5)
        _wait_for_snapshot(tmp_path, lambda s: _labels(s, "holders") == ["three"])
        three.communicate(timeout=5)
        assert not dead_ticket.exists()


def test_configured_capacity_bounds_low_level_and_cli_admission(tmp_path, capsys):
    (tmp_path / "capacity.json").write_text('{"max_jobs": 1, "threads_per_job": 2}')
    first = _try(tmp_path, 64)
    try:
        assert _try(tmp_path, 64) is None
        status = ["cpu", "status", "--directory", str(tmp_path), "--json"]
        assert main(status) == 0
        assert json.loads(capsys.readouterr().out)["capacity"] == {
            "max_jobs": 1, "threads_per_job": 2,
        }
        run = ["cpu", "run", "--directory", str(tmp_path)]
        assert main([*run, "--limit", "2", "--", "unused"]) == 64
        assert main([*run, "--threads", "3", "--", "unused"]) == 64
    finally:
        first.release()


@pytest.mark.parametrize("payload", [
    "broken", '{"max_jobs": 1}', '{"max_jobs": true, "threads_per_job": 1}',
    '{"max_jobs": 1, "threads_per_job": 65}',
])
def test_invalid_capacity_blocks_admission(tmp_path, payload):
    (tmp_path / "capacity.json").write_text(payload)
    with pytest.raises(ValueError, match="capacity.json"):
        _try(tmp_path)


def test_run_applies_thread_defaults_and_labels_the_lease(tmp_path, monkeypatch):
    (tmp_path / "capacity.json").write_text('{"max_jobs": 2, "threads_per_job": 3}')
    monkeypatch.setenv("OMP_NUM_THREADS", "1")
    monkeypatch.setenv("OPENBLAS_NUM_THREADS", "20")
    monkeypatch.delenv("MKL_NUM_THREADS", raising=False)
    program = ("import os, sys; print(os.environ['OMP_NUM_THREADS'], "
               "os.environ['OPENBLAS_NUM_THREADS'], os.environ['MKL_NUM_THREADS']); "
               "print(open(sys.argv[1]).read())")
    command = [sys.executable, "-c", program, str(tmp_path / "slot-0.lock")]
    result = subprocess.run(
        [sys.executable, "-c", "from pasar.cli import main; raise SystemExit(main())",
         "cpu", "run", "--directory", str(tmp_path), "--time", "1h30m", "--", *command],
        capture_output=True, text=True, timeout=8, check=True,
    )
    env, label = result.stdout.split("\n", 1)
    assert env == "1 3 3"
    assert json.loads(label)["est_runtime"] == 5400
    assert json.loads(label)["threads"] == 3


def test_cli_reports_invalid_launch_without_holding_a_slot(tmp_path, capsys):
    run = ["cpu", "run", "--directory", str(tmp_path)]
    assert main(run) == 64
    assert main([*run, "--", str(tmp_path / "missing-command")]) == 127
    assert "missing-command" in capsys.readouterr().err
    assert cpu.status(tmp_path)["holders"] == cpu.status(tmp_path)["waiters"] == []


def test_bids_order_waiters_but_never_lift_a_limit(tmp_path, capsys):
    def runs():
        return [(w["run"], w["bid"]) for w in cpu.status(tmp_path)["waiters"]]

    def bid(*argv):
        return main(["queue", "bid", *argv, "--cpu", "--directory", str(tmp_path)])

    with ExitStack() as stack:
        stack.callback(_try(tmp_path, 2).release)
        a = cpu._Ticket(tmp_path, 2, {"run": "R-1", "project": "alpha"})
        b = cpu._Ticket(tmp_path, 1, {"run": "R-2", "project": "beta", "bid": 5000})
        c = cpu._Ticket(tmp_path, 2, {"run": "R-3", "project": "beta"})
        d = cpu._Ticket(tmp_path, 2, {"run": "R-1", "project": "beta"})
        for ticket in (a, b, c, d):
            stack.callback(ticket.release)
        assert runs() == [("R-2", 5000), ("R-1", 1000), ("R-3", 1000), ("R-1", 1000)]
        # R-2 outbids everyone but runs only on an empty pool, so the next ticket is admitted.
        assert _try(tmp_path, 2, waiter_path=b.path) is None

        assert bid("3000", "--project", "bet") == 64
        assert bid("3000", "--run", "R-1") == 64
        assert "more than one project" in capsys.readouterr().err
        assert bid("3000", "--project", "beta", "--run", "R-1") == 0
        # A client renaming its ticket's limit keeps the ticket's bid.
        renamed = c.path.with_name(c.path.name.replace("-2-", "-1-", 1))
        c.path.rename(renamed)
        c.path = renamed
        assert bid("4000", "--ticket", cpu.ticket_token(c.path.name)) == 0
        assert runs() == [("R-2", 5000), ("R-3", 4000), ("R-1", 3000), ("R-1", 1000)]
        lease = _try(tmp_path, 2, waiter_path=d.path)
        assert lease is not None
        stack.callback(lease.release)


def test_configured_ram_requires_estimates_and_checks_both_limits(tmp_path):
    gib = 1 << 30
    pool = ["--directory", str(tmp_path)]
    assert main(["cpu", "setup", *pool, "--memory", "18G", "--limit", "8", "--threads", "1"]) == 0
    assert cpu.read_capacity(tmp_path) == cpu.Capacity(8, 1)
    for size in ([], ["--mem", "0"], ["--mem", "19G"]):
        assert main(["cpu", "run", *pool, *size, "--", "true"]) == 64
    assert not cpu.status(tmp_path)["waiters"]
    with pytest.raises(ValueError, match="--mem"):
        _try(tmp_path)

    def acquire(size):
        return cpu.try_acquire(tmp_path, 10, {"mem_request": size * gib},
                               waiter_path=None, first_eligible=lambda held: None)

    with ExitStack() as stack:
        for _ in range(8):
            slot = acquire(2)
            assert slot is not None
            stack.callback(slot.release)
        assert cpu.status(tmp_path)["memory_reserved"] == 16 * gib
        assert acquire(1) is None
        slot.release()
        assert acquire(5) is None
        last = acquire(4)
        assert last is not None
        stack.callback(last.release)
        assert cpu.status(tmp_path)["memory_reserved"] == 18 * gib
    assert cpu.status(tmp_path)["memory_reserved"] == 0


def test_only_preexisting_tickets_may_omit_ram(tmp_path):
    with ExitStack() as stack:
        old = cpu._Ticket(tmp_path, 2, {"name": "old"})
        stack.callback(old.release)
        assert main(["cpu", "setup", "--directory", str(tmp_path), "--memory", "2G"]) == 0
        new = cpu._Ticket(tmp_path, 2, {"name": "new"})
        stack.callback(new.release)
        with pytest.raises(ValueError, match="--mem"):
            _try(tmp_path, waiter_path=new.path)
        slot = _try(tmp_path, waiter_path=old.path, on_acquired=old.release)
        assert slot is not None
        stack.callback(slot.release)
        assert cpu.status(tmp_path)["memory_reserved"] == 2 << 30
        assert cpu.try_acquire(tmp_path, 2, {"mem_request": 1}, waiter_path=None,
                               first_eligible=lambda held: None) is None


def test_maintenance_holds_new_jobs_until_it_ends(tmp_path):
    running = _try(tmp_path, 2)
    cpu.set_maintenance(tmp_path, True)
    assert _try(tmp_path, 2) is None
    assert len(cpu.status(tmp_path)["holders"]) == 1
    running.release()
    cpu.set_maintenance(tmp_path, False)
    _try(tmp_path, 2).release()
