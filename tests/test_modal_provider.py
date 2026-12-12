"""ModalProvider against a fake SDK: no network, no credentials, no money."""

import logging
import threading
import time
from datetime import UTC, datetime

import pytest

from pasar.cloud import container as c
from pasar.cloud import modal_provider
from pasar.cloud.base import PersistFile, Phase
from pasar.cloud.bundle import EnvSpec
from pasar.cloud.modal_provider import HANDLE_TAG, ModalProvider
from pasar.config import CloudTarget
from tests.fakes_cloud import launch_request
from tests.fakes_modal import FakeSDK, FileEntryType, billing_summary
from tests.fakes_modal import wait_until as _wait


def _target(**kw):
    return CloudTarget(name="modal", provider="modal", daily_budget=10.0, monthly_budget=100.0,
                       **kw)


@pytest.fixture
def provider(tmp_path):
    sdk = FakeSDK()
    p = ModalProvider(_target(), tmp_path / "state", sdk=sdk)
    yield p, sdk
    p.close()


def _running(p, sdk, tmp_path, **kw):
    """A launched attempt whose sandbox exists and whose watcher is following it."""
    p.prepare_image(EnvSpec({}, "img"))
    req = launch_request(tmp_path, **kw)
    # `list()` finds a target's sandboxes by this tag, and fakes_cloud does not set it: the
    # executor is what adds it in production (CloudExecutor.launch), not the request builder.
    req.tags["pasar_target"] = "modal"
    handle = p.launch(req)
    box = sdk.wait_for_sandbox()
    assert _wait(lambda: p.status(handle).phase is Phase.RUNNING)
    return handle, box


class _FakeClock:
    """A clock the provider's own sleeps advance, so a two-minute wait costs no real time."""

    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


# ---- preparing to run
def test_prepare_image_writes_the_env_files_and_caches_by_key(provider, tmp_path):
    p, _sdk = provider
    env = EnvSpec({"pyproject.toml": b"[project]", "packages/x/pyproject.toml": b"[project]"},
                  "k1")
    assert p.prepare_image(env) == "k1"
    written = tmp_path / "state" / "env" / "k1"
    assert (written / "pyproject.toml").read_bytes() == b"[project]"
    assert (written / "packages" / "x" / "pyproject.toml").read_bytes() == b"[project]"
    first = p._images["k1"]
    assert p.prepare_image(env) == "k1"
    assert p._images["k1"] is first  # cached: a second job on the same lockfile rebuilds nothing


def test_launching_an_image_nobody_prepared_refuses_before_anything_is_created(provider,
                                                                               tmp_path):
    """The executor can handle a refusal it sees synchronously; an attempt that failed inside
    the watcher thread has already been recorded, and costs a sandbox to find out."""
    p, sdk = provider
    with pytest.raises(KeyError):
        p.launch(launch_request(tmp_path))
    assert sdk.sandboxes == []
    assert p.status("h-1-1-nothing").phase is Phase.GONE


# ---- launching
def test_launch_returns_before_any_network_call(provider, tmp_path):
    """The daemon's tick runs on the loop that serves the web UI, and a cold image build takes
    minutes; a launch that waited for one would freeze the dashboard."""
    p, sdk = provider
    p.prepare_image(EnvSpec({}, "img"))
    p._pause_before_create.set()   # hold the watcher thread where a real image build would be
    try:
        handle = p.launch(launch_request(tmp_path, job_id=7, attempt=2))
        assert handle.startswith("h-7-2-")
        assert p.status(handle).phase is Phase.PENDING
        assert sdk.sandboxes == []
        time.sleep(0.05)           # and it is the hook holding it, not just the head start
        assert sdk.sandboxes == []
    finally:
        p._pause_before_create.clear()


def test_launch_tags_the_sandbox_with_our_handle(provider, tmp_path):
    p, sdk = provider
    p.prepare_image(EnvSpec({}, "img"))
    handle = p.launch(launch_request(tmp_path))
    box = sdk.wait_for_sandbox()
    assert box.tags[HANDLE_TAG] == handle
    assert box.tags["pasar_job"] == "1"


def test_launch_passes_the_gpu_count_persist_volume_and_entry_script(provider, tmp_path):
    p, sdk = provider
    p.prepare_image(EnvSpec({}, "img"))
    req = launch_request(tmp_path)
    req.gpu, req.gpu_count, req.timeout = "H100", 4, 3600
    req.volumes = {"/data": "datasets"}
    p.launch(req)
    box = sdk.wait_for_sandbox()
    assert box.kwargs["gpu"] == "H100:4"
    assert box.kwargs["timeout"] == 3600
    assert set(box.kwargs["volumes"]) == {c.PERSIST, "/data"}
    assert box.kwargs["env"]["PASAR_PERSIST_DIR"] == "/pasar/persist/1"
    assert box.args[0] == "bash" and box.args[1] == "-c"
    assert "tar -xf" in box.args[2]


def test_a_sandbox_with_no_gpu_asks_modal_for_none(provider, tmp_path):
    """A CPU-only attempt must not be billed for an accelerator it never asked for."""
    p, sdk = provider
    p.prepare_image(EnvSpec({}, "img"))
    req = launch_request(tmp_path)
    req.gpu, req.gpu_count = "", 0
    p.launch(req)
    box = sdk.wait_for_sandbox()
    assert "gpu" not in box.kwargs


def test_the_persist_volume_is_created_but_a_named_one_is_not(provider, tmp_path):
    """Creating a volume the target named but the workspace does not have would mount an empty
    directory where a dataset was meant to be, and the job would fail minutes in, having paid."""
    p, sdk = provider
    p.prepare_image(EnvSpec({}, "img"))
    req = launch_request(tmp_path)
    req.volumes = {"/data": "datasets"}
    p.launch(req)
    sdk.wait_for_sandbox()
    by_name = {v.name: v.create_if_missing for v in sdk.volumes}
    assert by_name["pasar-modal"] is True
    assert by_name["datasets"] is False


def test_a_launch_that_fails_ends_the_attempt_with_the_reason_in_its_log(provider, tmp_path):
    p, sdk = provider
    sdk.create_error = "no capacity for H100"
    p.prepare_image(EnvSpec({}, "img"))
    handle = p.launch(launch_request(tmp_path))
    assert _wait(lambda: p.status(handle).phase is Phase.EXITED)
    assert p.status(handle).exit_code != 0
    data, _ = p.read_output(handle, 0)
    assert b"no capacity for H100" in data
    assert data.endswith(b"\n")  # the pump only ever consumes whole lines


SPEND_LIMIT = "Workspace ac-1 has exceeded its spend limit"


def _refused(p, sdk, tmp_path, error=SPEND_LIMIT, kind="ResourceExhaustedError", job_id=1):
    """Launch one attempt into a `Sandbox.create` that raises `error` as `kind`, and wait for
    the attempt to end."""
    sdk.create_error, sdk.create_error_type = error, kind
    p.prepare_image(EnvSpec({}, "img"))
    handle = p.launch(launch_request(tmp_path, job_id=job_id))
    assert _wait(lambda: p.status(handle).phase is Phase.EXITED)
    return handle


def test_a_spend_limit_refusal_marks_the_account_unusable(provider, tmp_path):
    """Only a real launch can see this: the account's billing reads exactly like a healthy
    one's."""
    p, sdk = provider
    handle = _refused(p, sdk, tmp_path)
    assert p.health() is not None and "spend limit" in p.health()
    st = p.status(handle)
    assert st.unusable is not None and "spend limit" in st.unusable
    assert sdk.sandboxes == []  # refused before any sandbox existed: nothing was spent


def test_a_spend_limit_is_recognised_by_its_message_under_any_type(provider, tmp_path):
    """A type match alone misses the same refusal re-wrapped on its way out of the SDK."""
    p, sdk = provider
    _refused(p, sdk, tmp_path, kind=None)
    assert "spend limit" in p.health()


def test_refused_credentials_mark_the_account_unusable(provider, tmp_path):
    p, sdk = provider
    _refused(p, sdk, tmp_path, error="token rejected", kind="AuthError")
    assert "token rejected" in p.health()


@pytest.mark.parametrize("error, kind", [
    ("no capacity for H100 right now", None),
    # RESOURCE_EXHAUSTED is also how Modal says "slow down" or "too many at once": both pass on
    # their own, and taking the account out of the group for one would be taking it out for
    # nothing.
    ("rate limit exceeded, retry later", "ResourceExhaustedError"),
    ("too many concurrent GPUs for this workspace", "ResourceExhaustedError"),
])
def test_an_ordinary_launch_failure_does_not_mark_the_account_unusable(provider, tmp_path,
                                                                       error, kind):
    """A bad GPU type or a transient error is this job's problem, not the account's; taking an
    account out of rotation for one is how a whole group goes dark over nothing."""
    p, sdk = provider
    handle = _refused(p, sdk, tmp_path, error=error, kind=kind)
    assert p.health() is None
    assert p.status(handle).unusable is None


def test_a_successful_launch_clears_the_mark(provider, tmp_path):
    p, sdk = provider
    _refused(p, sdk, tmp_path)
    assert p.health() is not None
    sdk.create_error = None
    p.launch(launch_request(tmp_path, job_id=2))
    sdk.wait_for_sandbox()
    assert _wait(lambda: p.health() is None)


def test_an_unusable_account_is_tried_again_after_a_while(tmp_path):
    """Nothing is ever launched on an account out of the rotation, so without this a spend
    limit somebody raised would keep it out for good."""
    sdk = FakeSDK()
    clock = _FakeClock()
    p = ModalProvider(_target(), tmp_path / "state", sdk=sdk, clock=clock, sleep=clock.sleep)
    try:
        _refused(p, sdk, tmp_path)
        clock.now += modal_provider.HEALTH_RETRY - 1
        assert p.health() is not None
        clock.now += 1
        assert p.health() is None
    finally:
        p.close()


def test_a_failure_to_find_a_running_attempt_never_marks_it_refused(provider, tmp_path):
    """Re-attaching after a restart follows a sandbox that may well exist and be billing; an
    error there is not a refusal to launch, and must never be reported as one — a refused job
    is moved to another account."""
    p, sdk = provider
    sdk.list_error, sdk.create_error_type = SPEND_LIMIT, "ResourceExhaustedError"
    handle = "h-1-1-abcd"
    assert _wait(lambda: p.status(handle).phase in (Phase.EXITED, Phase.GONE))
    assert p.status(handle).unusable is None
    assert p.health() is None


def test_a_watcher_that_dies_still_ends_the_attempt(provider, tmp_path):
    """A box left in a phase nothing will move again wedges the job for ever: the daemon sees
    `done=False` on every tick while the sandbox goes on billing to its own timeout."""
    p, sdk = provider

    def no_threads_left(box, sb):
        raise RuntimeError("can't start new thread")

    p._stream = no_threads_left
    p.prepare_image(EnvSpec({}, "img"))
    handle = p.launch(launch_request(tmp_path))
    box = sdk.wait_for_sandbox()
    assert _wait(lambda: p.status(handle).phase is Phase.EXITED)
    assert _wait(lambda: box.terminated)
    assert b"can't start new thread" in p.read_output(handle, 0)[0]


# ---- following an attempt's output
def test_output_is_served_from_exactly_the_cursor_asked_for(provider, tmp_path):
    p, sdk = provider
    handle, box = _running(p, sdk, tmp_path)
    box.emit("alpha\nbeta\n")
    assert _wait(lambda: p.read_output(handle, 0)[0] == b"alpha\nbeta\n")
    assert p.read_output(handle, 6)[0] == b"beta\n"
    assert p.read_output(handle, 11)[0] == b""
    box.emit("gamma\n")
    assert _wait(lambda: p.read_output(handle, 11)[0] == b"gamma\n")
    assert p.read_output(handle, 17) == (b"", 17)


def test_reading_forward_then_back_to_an_unconsumed_tail_still_works(provider, tmp_path):
    """The pump stops at the last complete line, so it re-asks for the tail it did not take."""
    p, sdk = provider
    handle, box = _running(p, sdk, tmp_path)
    box.emit("one\ntwo")
    assert _wait(lambda: p.read_output(handle, 0)[0] == b"one\n")
    box.emit(" more\n")
    assert _wait(lambda: p.read_output(handle, 4)[0] == b"two more\n")
    assert p.read_output(handle, 4)[0] == b"two more\n"   # asking twice returns the same bytes


def test_reading_behind_what_was_already_handed_over_refuses(provider, tmp_path):
    """Serving a window that starts anywhere but the cursor splices the job's log together out
    of order, silently; a cursor that has gone backwards is a bug worth hearing about."""
    p, sdk = provider
    handle, box = _running(p, sdk, tmp_path)
    box.emit("alpha\nbeta\n")
    assert _wait(lambda: p.read_output(handle, 6)[0] == b"beta\n")
    with pytest.raises(ValueError, match="behind"):
        p.read_output(handle, 0)


def test_stderr_lands_in_the_same_stream(provider, tmp_path):
    p, sdk = provider
    handle, box = _running(p, sdk, tmp_path)
    box.emit("Traceback\n", stream="stderr")
    assert _wait(lambda: b"Traceback\n" in p.read_output(handle, 0)[0])


def test_a_partial_line_never_splices_into_the_other_stream(provider, tmp_path):
    """Both streams share one buffer, and the wrapper's \x1e control lines are the only record
    of a job's exit status, its events and its GPU samples: half a line of stdout landing inside
    one loses all of it, and the attempt then ends with no account of itself."""
    p, sdk = provider
    handle, box = _running(p, sdk, tmp_path)
    box.emit("\x1epasar:control-")
    assert _wait(lambda: box.stdout.handed == 1)   # the reader has it, and is holding it
    assert p.read_output(handle, 0)[0] == b""
    box.emit("TRACEBACK\n", stream="stderr")
    assert _wait(lambda: p.read_output(handle, 0)[0] == b"TRACEBACK\n")
    box.emit("line\n")
    assert _wait(lambda: p.read_output(handle, 0)[0] == b"TRACEBACK\n\x1epasar:control-line\n")


def test_a_last_line_with_no_newline_still_reaches_the_log(provider, tmp_path):
    """The pump only consumes whole lines, so a job whose last write has no newline would
    otherwise have it dropped — including a traceback's last frame."""
    p, sdk = provider
    handle, box = _running(p, sdk, tmp_path)
    box.emit("no newline here")
    box.finish(0)
    assert _wait(lambda: p.status(handle).phase is Phase.EXITED)
    assert p.read_output(handle, 0)[0] == b"no newline here\n"


# ---- how it ended
def test_status_reports_the_exit_code_once_the_sandbox_ends(provider, tmp_path):
    p, sdk = provider
    handle, box = _running(p, sdk, tmp_path)
    box.finish(0)
    assert _wait(lambda: p.status(handle).phase is Phase.EXITED)
    st = p.status(handle)
    assert st.exit_code == 0 and st.ended_by_provider is False
    assert st.console_url.startswith("https://modal.test/")
    assert st.gpu_type == "H100"


def test_an_unexplained_137_reads_as_the_provider_ending_it(provider, tmp_path):
    """Modal reports 137 for every termination, so the executor needs to know when pasar did not
    ask — that is a reclaim, and a reclaim pauses the job instead of failing it."""
    p, sdk = provider
    handle, box = _running(p, sdk, tmp_path)
    box.finish(137)
    assert _wait(lambda: p.status(handle).phase is Phase.EXITED)
    assert p.status(handle).ended_by_provider is True


def test_a_137_pasar_asked_for_is_not_a_reclaim(provider, tmp_path):
    p, sdk = provider
    handle, _box = _running(p, sdk, tmp_path)
    p.terminate(handle)
    assert _wait(lambda: p.status(handle).phase is Phase.EXITED)
    st = p.status(handle)
    assert st.exit_code == 137 and st.ended_by_provider is False


def test_an_exit_status_that_never_arrives_is_a_failure_not_a_reclaim(tmp_path):
    """Pasar being unable to read a status is not evidence that Modal took the machine away.
    Recording a reclaim there pauses the job, asks a person to approve another paid attempt, and
    does not count toward PAUSE_LIMIT, so it can repeat without bound."""
    sdk = FakeSDK()
    clock = _FakeClock()
    p = ModalProvider(_target(), tmp_path / "state", sdk=sdk, clock=clock, sleep=clock.sleep)
    try:
        handle, box = _running(p, sdk, tmp_path)
        box.hangup()                      # output ends; no exit code is ever reported
        assert _wait(lambda: p.status(handle).phase is Phase.EXITED)
        st = p.status(handle)
        assert st.exit_code is None
        assert st.ended_by_provider is False
        assert b"never reported an exit status" in p.read_output(handle, 0)[0]
    finally:
        p.close()


def test_output_that_stops_early_says_so_in_the_job_log(provider, tmp_path):
    """A stream that drops cannot be reconnected, so the log simply stops. Unmarked, that reads
    exactly like a job that went quiet, which is hours of guessing on a long run."""
    p, sdk = provider
    handle, box = _running(p, sdk, tmp_path)
    box.stdout.fail("the stream was reset")
    assert _wait(lambda: b"modal stopped sending this attempt's stdout" in
                 p.read_output(handle, 0)[0])


# ---- stopping an attempt
def test_request_stop_signals_pid_one(provider, tmp_path):
    p, sdk = provider
    handle, box = _running(p, sdk, tmp_path)
    p.request_stop(handle)
    assert box.execs == [("bash", "-c", "kill -TERM 1")]


def test_terminate_before_the_sandbox_exists_still_ends_it(provider, tmp_path):
    """The window between launch() returning and Sandbox.create landing is exactly where a
    sandbox nobody is watching would go on billing to its own 24-hour timeout."""
    p, sdk = provider
    p.prepare_image(EnvSpec({}, "img"))
    p._pause_before_create.set()     # test hook: hold the thread just before Sandbox.create
    handle = p.launch(launch_request(tmp_path))
    p.terminate(handle)
    p._pause_before_create.clear()
    box = sdk.wait_for_sandbox()
    assert _wait(lambda: box.terminated)


def test_a_terminate_modal_refuses_reaches_the_caller(provider, tmp_path):
    """CloudExecutor._end turns a raise into a False and asks again at TERMINATE_RETRY. A
    refusal reported as success is a rented GPU billing on with pasar sure it has ended."""
    p, sdk = provider
    handle, box = _running(p, sdk, tmp_path)
    box.terminate_error = "503 from the control plane"
    with pytest.raises(RuntimeError, match="503"):
        p.terminate(handle)
    assert box.terminated is False


def test_terminating_a_handle_this_process_never_launched_finds_it_by_tag(provider, tmp_path):
    """After a pasard restart the provider has no box for a live attempt; a terminate that
    quietly did nothing would leave it billing with nobody's name on it."""
    p, sdk = provider
    handle, box = _running(p, sdk, tmp_path)
    fresh = ModalProvider(_target(), tmp_path / "state2", sdk=sdk)
    try:
        fresh.terminate(handle)
        assert box.terminated is True
    finally:
        fresh.close()


def test_stopping_a_handle_this_process_never_launched_finds_it_by_tag(provider, tmp_path):
    p, sdk = provider
    handle, box = _running(p, sdk, tmp_path)
    fresh = ModalProvider(_target(), tmp_path / "state2", sdk=sdk)
    try:
        fresh.request_stop(handle)
        assert box.execs == [("bash", "-c", "kill -TERM 1")]
    finally:
        fresh.close()


# ---- re-attaching, listing, pricing
def test_status_of_an_unknown_handle_finds_it_by_tag(provider, tmp_path):
    """After a pasard restart the provider has never seen the handle, but the attempt is still
    running and still billing; the tag is how it is picked back up."""
    p, sdk = provider
    handle, box = _running(p, sdk, tmp_path)
    fresh = ModalProvider(_target(), tmp_path / "state2", sdk=sdk)
    try:
        assert _wait(lambda: fresh.status(handle).phase is Phase.RUNNING)
        box.emit("after the restart\n")
        assert _wait(lambda: b"after the restart\n" in fresh.read_output(handle, 0)[0])
    finally:
        fresh.close()


def test_status_of_a_handle_no_sandbox_carries_is_gone(provider, tmp_path):
    p, _sdk = provider
    assert _wait(lambda: p.status("h-9-1-deadbeef").phase is Phase.GONE)


def test_list_returns_our_handles_with_their_tags(provider, tmp_path):
    p, sdk = provider
    handle, box = _running(p, sdk, tmp_path)
    assert p.list() == [(handle, box.tags)]
    box.finish(0)
    assert p.list() == []  # a sandbox that has ended is not a stray to go and terminate


def test_rates_are_served_from_memory_after_the_first_call(provider, tmp_path):
    p, sdk = provider
    assert _wait(lambda: p.rates())   # warmed on a thread when the provider was built
    assert p.rates()["gpu_hour_cost_t4"] == 0.59
    sdk.rates_value = {"gpu_hour_cost_t4": 99.0}
    assert p.rates()["gpu_hour_cost_t4"] == 0.59  # still cached; a thread refreshes it later


def test_the_first_rates_call_never_waits_on_the_network(tmp_path):
    """`rates()` is read on the daemon's tick, and the first call used to fetch Modal's price
    list right there. Now the provider starts that fetch on a thread when it is built, and a
    call before it lands gets an empty table, which every caller reads as "can't price it right
    now" rather than waiting."""
    sdk = FakeSDK()
    gate = threading.Event()
    callers: list[str] = []
    real = sdk.Workspace.from_context

    def slow(*, client=None):
        callers.append(threading.current_thread().name)
        gate.wait(5)
        return real(client=client)

    sdk.Workspace.from_context = staticmethod(slow)
    p = ModalProvider(_target(), tmp_path / "state", sdk=sdk)
    try:
        assert p.rates() == {}
        assert not p.rates_ready()  # so that empty table is "not loaded yet", nothing more
        assert threading.current_thread().name not in callers
        gate.set()
        assert _wait(lambda: p.rates().get("gpu_hour_cost_t4") == 0.59)
        assert p.rates_ready()
        assert threading.current_thread().name not in callers
    finally:
        gate.set()
        p.close()


def test_a_failing_price_list_is_fetched_again_at_most_every_rate_retry(tmp_path, caplog):
    """Every tick reads `rates()`, and an empty table used to start a fetch each time: while
    Modal's billing API was down that was a thread, and a traceback in the log, every tick."""
    sdk = FakeSDK()
    now = [1000.0]
    calls: list[int] = []

    def down(*, client=None):
        calls.append(1)
        raise RuntimeError("billing is down")

    sdk.Workspace.from_context = staticmethod(down)
    with caplog.at_level(logging.WARNING, logger=modal_provider.log.name):
        p = ModalProvider(_target(), tmp_path / "state", sdk=sdk, clock=lambda: now[0])
        try:
            assert _wait(lambda: calls and not p._rates_thread.is_alive())
            for _ in range(20):
                assert p.rates() == {}
            now[0] += modal_provider.RATE_RETRY - 1
            assert p.rates() == {}
            assert not p._rates_thread.is_alive() and len(calls) == 1
            now[0] += 1
            assert p.rates() == {}
            assert _wait(lambda: len(calls) == 2 and not p._rates_thread.is_alive())
            assert not p.rates_ready()
        finally:
            p.close()
    failures = [r for r in caplog.records if "could not refresh" in r.getMessage()]
    assert len(failures) == 2
    assert failures[0].exc_info is not None      # the first of the run, with its traceback
    assert failures[1].exc_info is None          # and after that one line each
    assert "billing is down" in failures[1].getMessage()


def test_an_account_whose_prices_never_load_stops_counting_as_loading(tmp_path):
    """A token without billing access, a changed SDK, an outage: a fetch may never succeed, and
    an account "still loading" for good would refuse every submit and hold every job it
    touches. Once a fetch has failed and `RATE_WARMUP` has passed, it is ready with no table."""
    sdk = FakeSDK()
    now = [1000.0]
    gate = threading.Event()
    real = sdk.Workspace.from_context
    broken = [True]

    def fetch(*, client=None):
        gate.wait(5)
        if broken[0]:
            raise RuntimeError("billing is down")
        return real(client=client)

    sdk.Workspace.from_context = staticmethod(fetch)
    p = ModalProvider(_target(), tmp_path / "state", sdk=sdk, clock=lambda: now[0])
    try:
        now[0] += modal_provider.RATE_WARMUP
        assert not p.rates_ready()  # the first fetch has not finished: nothing is known yet
        assert p.rates_error() is None
        now[0] -= modal_provider.RATE_WARMUP
        gate.set()
        assert _wait(lambda: p.rates_error() is not None and not p._rates_thread.is_alive())
        assert p.rates_error() == "RuntimeError: billing is down"
        assert not p.rates_ready()  # failed, but not for long enough yet
        now[0] += modal_provider.RATE_WARMUP - 1
        assert not p.rates_ready()
        now[0] += 1
        assert p.rates_ready() and p.rates() == {}
        broken[0] = False           # it recovers, and the next fetch (after the backoff) works
        now[0] += modal_provider.RATE_RETRY
        assert _wait(lambda: p.rates().get("gpu_hour_cost_t4") == 0.59)
        assert p.rates_ready() and p.rates_error() is None
    finally:
        gate.set()
        p.close()


def _fresh_rates(p):
    """The price list as a fetch made now would have it, for tests that change the fake's
    rates after the provider has already warmed its table."""
    return p._fetch_rates()


def test_rates_are_aliased_so_a_gpu_spelt_with_a_dash_is_priced(provider, tmp_path):
    """`--gpu A100-80GB` becomes the key `gpu_hour_cost_a100-80gb`, and Modal spells its own with
    underscores; an unpriced GPU refuses to estimate, so the job would never start."""
    p, _sdk = provider
    rates = _fresh_rates(p)
    assert rates["gpu_hour_cost_a100-80gb"] == 2.5
    assert rates["gpu_hour_cost_a100_80gb"] == 2.5


def test_a10_and_rtx_pro_6000_are_aliased_to_modals_own_billing_spelling(provider, tmp_path):
    """Modal's billing calls these `a10g` and `rtx6000`, but `Sandbox.create(gpu=...)` wants `A10`
    and `RTX-PRO-6000`; `--gpu A10` and `--gpu RTX-PRO-6000` must both find a rate, or the job
    would price fine and then fail to launch."""
    p, sdk = provider
    sdk.rates_value = {**sdk.rates_value, "gpu_hour_cost_a10g": 1.1,
                       "gpu_hour_cost_rtx6000": 6.0}
    rates = _fresh_rates(p)
    assert rates["gpu_hour_cost_a10"] == 1.1
    assert rates["gpu_hour_cost_rtx-pro-6000"] == 6.0


# ---- gpus(): one clean row per real GPU
def test_gpus_collapses_aliases_to_one_row_named_as_gpu_accepts_it(provider, tmp_path):
    p, sdk = provider
    sdk.rates_value = {"gpu_hour_cost_a100_80gb": 2.5, "gpu_hour_cost_a100-80gb": 2.5}
    rows = {r.name: r for r in p.gpus(_fresh_rates(p))}
    assert list(rows) == ["A100-80GB"]
    assert rows["A100-80GB"].hourly_rate == 2.5
    assert rows["A100-80GB"].memory_gb == 80


def test_gpus_uses_modals_own_name_for_a10_and_rtx_pro_6000(provider, tmp_path):
    p, sdk = provider
    sdk.rates_value = {"gpu_hour_cost_a10g": 1.1, "gpu_hour_cost_rtx6000": 6.0}
    rows = {r.name: r for r in p.gpus(_fresh_rates(p))}
    assert set(rows) == {"A10", "RTX-PRO-6000"}
    assert rows["A10"].memory_gb == 24
    assert rows["RTX-PRO-6000"].memory_gb == 96


def test_gpus_excludes_endpoint_and_cpu_memory_rates(provider, tmp_path):
    p, sdk = provider
    sdk.rates_value = {
        "gpu_hour_cost_h100": 3.95, "cpu_hour_cost_sandbox": 0.1419,
        "mem_gib_hour_cost_sandbox": 0.024, "volume_storage_gib_month_cost": 0.05,
        "endpoints_llama_3_1_8b_instruct": 0.1,
    }
    names = {r.name for r in p.gpus(_fresh_rates(p))}
    assert names == {"H100"}


def test_gpus_lists_an_unknown_gpu_with_its_memory_blank(provider, tmp_path):
    """A GPU Modal adds tomorrow, not yet in the memory table, still lists — priced — rather than
    vanishing from `pasar cloud`."""
    p, sdk = provider
    sdk.rates_value = {"gpu_hour_cost_b400": 9.0}
    rows = {r.name: r for r in p.gpus(_fresh_rates(p))}
    assert rows["B400"].hourly_rate == 9.0
    assert rows["B400"].memory_gb is None


def test_gpus_sort_by_price(provider, tmp_path):
    p, sdk = provider
    sdk.rates_value = {"gpu_hour_cost_h100": 3.95, "gpu_hour_cost_t4": 0.59,
                       "gpu_hour_cost_h200": 4.5}
    rows = p.gpus(_fresh_rates(p))
    assert [r.name for r in rows] == ["T4", "H100", "H200"]
    assert [r.hourly_rate for r in rows] == sorted(r.hourly_rate for r in rows)


# ---- credit(): the account's own books
def test_modal_says_it_can_report_credit(provider):
    p, _ = provider
    assert p.caps.credit is True


def test_credit_reads_the_workspace_billing_summary(provider):
    p, sdk = provider
    sdk.billing_summary = billing_summary(metered=7.5, billed=0.0)
    c = p.credit()
    assert c.used == 7.5 and c.exhausted is False and c.limit is None
    assert c.cycle_start == datetime(2026, 9, 1, tzinfo=UTC).timestamp()
    assert c.cycle_end == datetime(2026, 10, 1, tzinfo=UTC).timestamp()


def test_a_positive_billed_cost_means_the_free_credit_is_gone(provider):
    """The adjustment that zeroes a free tier stops applying the moment it is used up, so this
    is the one signal that does not depend on pasar's arithmetic at all."""
    p, sdk = provider
    sdk.billing_summary = billing_summary(metered=32.0, billed=2.0)
    assert p.credit().exhausted is True


def test_credit_counts_the_breakdown_when_it_says_more_than_the_metered_total(provider):
    """Measured on a real account: `metered_cost` was not the sum of its own breakdown, and
    nothing yet shows which one GPU time lands in. Over-counting is the safe direction."""
    p, sdk = provider
    sdk.billing_summary = billing_summary(metered=0.5, breakdown={"Volumes": 0.5, "GPU": 4.0})
    assert p.credit().used == pytest.approx(4.5)
    sdk.billing_summary = billing_summary(metered=6.0, breakdown={"Volumes": 0.5})
    assert p.credit().used == pytest.approx(6.0)


def test_credit_that_cannot_be_read_is_unknown_not_zero(provider, caplog):
    """A billing API that is down must not stop jobs running; it only stops them being checked
    against anything but the ledger."""
    p, sdk = provider
    sdk.billing_error = "503"
    assert p.credit() is None
    assert "billing summary" in caplog.text


# ---- one client per account
def test_the_provider_passes_its_own_client_to_every_call(tmp_path, monkeypatch):
    """Four accounts in one process: a call that forgets the client runs on whichever profile
    happens to be active in ~/.modal.toml, and bills the wrong person."""
    config = tmp_path / "modal.toml"
    config.write_text('[alice]\ntoken_id = "alice"\ntoken_secret = "alice-secret"\n')
    monkeypatch.setenv("MODAL_CONFIG_PATH", str(config))
    sdk = FakeSDK()
    target = _target(profile="alice")
    p = ModalProvider(target, tmp_path / "s", sdk=sdk)
    try:
        p.prepare_image(EnvSpec({}, "img"))
        req = launch_request(tmp_path)
        req.tags["pasar_target"] = "modal"
        handle = p.launch(req)
        box = sdk.wait_for_sandbox()
        assert box.kwargs["client"] is sdk.clients["alice"]
        assert sdk.app_clients == [sdk.clients["alice"]]
        assert all(c is sdk.clients["alice"] for c in sdk.volume_clients)
        assert _wait(lambda: p.rates())  # warmed on a thread, with alice's client
        assert sdk.workspace_clients == [sdk.clients["alice"]]
        p.credit()  # whose credit it reads is the whole point of reading it
        assert sdk.workspace_clients == [sdk.clients["alice"]] * 2
        # Listing too: a `_find` that dropped the client would look in the wrong account, find
        # nothing, and settle a live job as lost — which then gets pulled and deleted under it.
        assert p.list() == [(handle, box.tags)]
        fresh = ModalProvider(target, tmp_path / "s2", sdk=sdk)  # a restart: finds it by tag
        try:
            fresh.terminate(handle)
            assert box.terminated is True
        finally:
            fresh.close()
        assert len(sdk.list_clients) == 2
        assert all(c is sdk.clients["alice"] for c in sdk.list_clients)
    finally:
        p.close()


def test_a_target_with_no_profile_passes_no_client(provider, tmp_path):
    """Single-account setups are unchanged: no `profile` means no client, which is what the SDK
    does on its own when the argument is left out entirely."""
    p, sdk = provider
    p.prepare_image(EnvSpec({}, "img"))
    p.launch(launch_request(tmp_path))
    box = sdk.wait_for_sandbox()
    assert box.kwargs["client"] is None
    assert sdk.app_clients == [None]


def test_persist_usage_asks_for_the_volume_with_the_target_client(tmp_path, monkeypatch):
    """persist_usage, download_persist and delete_persist all go through `_volume`, so this one
    stands in for all three: whichever volume they fetch has to carry the target's client too."""
    config = tmp_path / "modal.toml"
    config.write_text('[alice]\ntoken_id = "alice"\ntoken_secret = "alice-secret"\n')
    monkeypatch.setenv("MODAL_CONFIG_PATH", str(config))
    sdk = FakeSDK()
    target = _target(profile="alice")
    p = ModalProvider(target, tmp_path / "s", sdk=sdk)
    try:
        assert p.persist_usage(1) == (0, 0)
        assert sdk.volume_clients == [sdk.clients["alice"]]
    finally:
        p.close()


def test_upload_says_it_is_not_built(provider):
    p, _ = provider
    with pytest.raises(NotImplementedError):
        p.upload(["/tmp/x"], "k")
    assert p.billed_cost(["h-1-1-aa"], 0.0) is None


# ---- a job's persist dir
def test_persist_usage_of_a_job_with_no_directory_is_zero(provider, tmp_path):
    p, _sdk = provider
    assert p.persist_usage(1) == (0, 0)


def test_persist_usage_counts_files_and_bytes_under_the_job(provider, tmp_path):
    p, _sdk = provider
    volume = p._volume("pasar-modal", create=False)
    volume.files["1/ckpt.txt"] = b"checkpoint bytes"
    volume.files["1/sub/log.txt"] = b"a log line\n" * 50
    assert p.persist_usage(1) == (2, len(b"checkpoint bytes") + len(b"a log line\n" * 50))
    # a sibling job's files are never counted
    volume.files["2/other.txt"] = b"not this job's"
    assert p.persist_usage(1) == (2, len(b"checkpoint bytes") + len(b"a log line\n" * 50))


def test_download_persist_writes_every_file_with_its_bytes_intact(provider, tmp_path):
    p, _sdk = provider
    volume = p._volume("pasar-modal", create=False)
    ckpt, log = b"checkpoint bytes", b"a log line\n" * 50
    volume.files["1/ckpt.txt"] = ckpt
    volume.files["1/log.txt"] = log
    dest = tmp_path / "out"
    counts = p.download_persist(1, dest)
    assert counts == (2, len(ckpt) + len(log))
    assert (dest / "ckpt.txt").read_bytes() == ckpt
    assert (dest / "log.txt").read_bytes() == log


def test_download_persist_of_no_directory_writes_nothing(provider, tmp_path):
    p, _sdk = provider
    dest = tmp_path / "out"
    assert p.download_persist(1, dest) == (0, 0)
    assert not dest.exists()


def test_download_persist_of_a_nested_path_recreates_the_nesting(provider, tmp_path):
    p, _sdk = provider
    volume = p._volume("pasar-modal", create=False)
    volume.files["1/a/b/c.txt"] = b"deep"
    dest = tmp_path / "out"
    assert p.download_persist(1, dest) == (1, 4)
    assert (dest / "a" / "b" / "c.txt").read_bytes() == b"deep"


def test_delete_persist_removes_only_that_jobs_directory(provider, tmp_path):
    p, _sdk = provider
    volume = p._volume("pasar-modal", create=False)
    volume.files["1/ckpt.txt"] = b"job one"
    volume.files["2/ckpt.txt"] = b"job two"
    p.delete_persist(1)
    assert p.persist_usage(1) == (0, 0)
    assert volume.files == {"2/ckpt.txt": b"job two"}


def test_delete_persist_of_an_absent_directory_does_not_raise(provider, tmp_path):
    p, _sdk = provider
    p.delete_persist(1)  # nothing was ever written; no exception


def test_persist_manifest_lists_each_file_relative_to_the_job(provider, tmp_path):
    p, _sdk = provider
    volume = p._volume("pasar-modal", create=False)
    volume.files["1/ckpt.txt"] = b"checkpoint bytes"
    volume.files["1/sub/log.txt"] = b"a log line\n"
    volume.files["2/other.txt"] = b"not this job's"
    assert [(f.path, f.size) for f in p.persist_manifest(1)] == [
        ("ckpt.txt", len(b"checkpoint bytes")), ("sub/log.txt", len(b"a log line\n"))]
    assert p.persist_manifest(3) == []


def test_delete_persist_files_removes_only_what_it_was_given(provider, tmp_path):
    """A pull deletes what it verified and nothing else: a file written to the volume after the
    pull listed the dir stays, and so does every directory above it."""
    p, _sdk = provider
    volume = p._volume("pasar-modal", create=False)
    volume.files["1/ckpt-100.pt"] = b"early"
    volume.files["1/sub/metrics.json"] = b"{}"
    manifest = p.persist_manifest(1)
    volume.files["1/final.pt"] = b"the last one"  # committed after the listing

    p.delete_persist_files(1, manifest)

    assert volume.files == {"1/final.pt": b"the last one"}
    assert all(not recursive for _path, recursive in volume.removed)
    assert "1" in volume.dirs and "1/sub" not in volume.dirs
    assert [f.path for f in p.persist_manifest(1)] == ["final.pt"]


def test_delete_persist_files_removes_the_dirs_it_emptied_then_the_job_dir(provider, tmp_path):
    p, _sdk = provider
    volume = p._volume("pasar-modal", create=False)
    volume.files["1/a/b/deep.pt"] = b"deep"
    volume.files["1/top.pt"] = b"top"
    volume.files["2/other.pt"] = b"job two"

    p.delete_persist_files(1, p.persist_manifest(1))

    assert volume.files == {"2/other.pt": b"job two"}
    assert not any(d == "1" or d.startswith("1/") for d in volume.dirs)
    assert all(not recursive for _path, recursive in volume.removed)
    assert p.persist_usage(1) == (0, 0)


def test_delete_persist_files_keeps_a_dir_holding_a_file_it_never_listed(provider, tmp_path):
    p, _sdk = provider
    volume = p._volume("pasar-modal", create=False)
    volume.files["1/ckpts/step-100.pt"] = b"early"
    manifest = p.persist_manifest(1)
    volume.files["1/ckpts/step-200.pt"] = b"late"

    p.delete_persist_files(1, manifest)

    assert volume.files == {"1/ckpts/step-200.pt": b"late"}
    assert {"1", "1/ckpts"} <= volume.dirs


def test_delete_persist_files_skips_a_file_already_gone(provider, tmp_path):
    p, _sdk = provider
    volume = p._volume("pasar-modal", create=False)
    volume.files["1/ckpt.pt"] = b"weights"
    manifest = p.persist_manifest(1)
    del volume.files["1/ckpt.pt"]  # somebody else's delete got there first
    p.delete_persist_files(1, manifest)
    assert p.persist_usage(1) == (0, 0)


def test_delete_persist_files_refuses_a_path_outside_the_job_dir(provider, tmp_path):
    p, _sdk = provider
    volume = p._volume("pasar-modal", create=False)
    volume.files["2/other.pt"] = b"job two"
    with pytest.raises(ValueError):
        p.delete_persist_files(1, [PersistFile("../2/other.pt", 7, 0)])
    assert volume.files == {"2/other.pt": b"job two"}


def test_download_persist_raises_if_a_file_writes_short(provider, tmp_path):
    """The caller compares this method's return against `persist_usage`'s before deleting the
    only copy; that check is worthless if the return is just the remote listing's sizes copied
    back, rather than a count of what was actually written to disk."""
    p, _sdk = provider
    volume = p._volume("pasar-modal", create=False)
    volume.files["1/ckpt.txt"] = b"checkpoint bytes"
    volume.short_reads.add("1/ckpt.txt")  # read_file yields one byte fewer than listdir reported
    with pytest.raises(RuntimeError):
        p.download_persist(1, tmp_path / "out")


def test_persist_usage_raises_on_an_entry_it_does_not_understand(provider, tmp_path):
    """A symlink (e.g. a `latest -> step_1000` checkpoint pointer) silently dropped from the
    count would still be destroyed, unnoticed, by a later recursive delete."""
    p, _sdk = provider
    volume = p._volume("pasar-modal", create=False)
    volume.files["1/ckpt.txt"] = b"checkpoint bytes"
    volume.special["1/latest"] = FileEntryType.SYMLINK
    with pytest.raises(RuntimeError):
        p.persist_usage(1)


def test_download_persist_raises_on_an_entry_it_does_not_understand(provider, tmp_path):
    p, _sdk = provider
    volume = p._volume("pasar-modal", create=False)
    volume.files["1/ckpt.txt"] = b"checkpoint bytes"
    volume.special["1/latest"] = FileEntryType.SYMLINK
    with pytest.raises(RuntimeError):
        p.download_persist(1, tmp_path / "out")


def test_volume_cache_keys_on_the_create_flag(provider, tmp_path):
    """A non-creating handle fetched for persist_usage must not be handed back to launch(),
    which needs a creating one — see `_volume`."""
    p, sdk = provider
    p.persist_usage(1)  # caches a non-creating handle for "pasar-modal"
    p.prepare_image(EnvSpec({}, "img"))
    p.launch(launch_request(tmp_path))
    box = sdk.wait_for_sandbox()
    assert box.kwargs["volumes"][c.PERSIST].create_if_missing is True


@pytest.mark.parametrize("bad", [0, -1, "1", True, 1.5])
def test_persist_methods_reject_a_bad_job_id(provider, tmp_path, bad):
    """Stringified into a recursive delete, an empty, negative or otherwise wrong job_id could
    land on or above the volume root; `bool` is an `int` subclass, so it must be rejected too."""
    p, _sdk = provider
    with pytest.raises(ValueError):
        p.persist_usage(bad)
    with pytest.raises(ValueError):
        p.download_persist(bad, tmp_path / "out")
    with pytest.raises(ValueError):
        p.delete_persist(bad)
    with pytest.raises(ValueError):
        p.persist_manifest(bad)
    with pytest.raises(ValueError):
        p.delete_persist_files(bad, [])


def test_download_persist_rejects_a_path_that_escapes_the_job_dir(provider, tmp_path):
    """`PurePosixPath.relative_to` does not normalise `..`, so a server-supplied entry path
    like `1/../../escape.txt` must be rejected rather than written outside `dest`."""
    p, _sdk = provider
    volume = p._volume("pasar-modal", create=False)
    volume.files["1/../../escape.txt"] = b"nope"
    with pytest.raises(ValueError):
        p.download_persist(1, tmp_path / "out")


# ---- shutting down
def test_close_stops_following_and_late_output_goes_nowhere(provider, tmp_path):
    """A reader thread cannot be interrupted, so the one thing close() can promise is that a
    reader still delivering chunks grows nothing nobody will ever read."""
    p, sdk = provider
    handle, box = _running(p, sdk, tmp_path)
    box.emit("before\n")
    assert _wait(lambda: p.read_output(handle, 0)[0] == b"before\n")
    p.close()
    box.emit("after\n")
    time.sleep(0.1)
    assert p.read_output(handle, 7)[0] == b""


def test_close_spends_one_join_budget_on_every_watcher_not_one_each(provider, tmp_path,
                                                                    monkeypatch):
    """A watcher parked inside Sandbox.create cannot notice `_closing` at all. Waiting each of
    those out in turn stalls a systemd stop until it turns into a SIGKILL — which is itself how
    a sandbox is orphaned."""
    p, sdk = provider
    monkeypatch.setattr(modal_provider, "JOIN_TIMEOUT", 0.3)
    gate = threading.Event()
    real_create = sdk.Sandbox.create

    def slow_create(*args, **kwargs):
        gate.wait(5.0)      # a cold image build, as far as the watcher can tell
        return real_create(*args, **kwargs)

    monkeypatch.setattr(sdk.Sandbox, "create", staticmethod(slow_create))
    p.prepare_image(EnvSpec({}, "img"))
    for _ in range(3):
        p.launch(launch_request(tmp_path))
    started = time.monotonic()
    p.close()
    elapsed = time.monotonic() - started
    gate.set()
    assert elapsed < 0.9    # one 0.3s budget for all three, not 0.3s each


def test_recovery_never_creates_an_app_on_unused_accounts(provider, monkeypatch):
    p, sdk = provider

    def absent(name, *, create_if_missing, client):
        assert not create_if_missing
        raise sdk.exception.NotFoundError(name)

    monkeypatch.setattr(sdk.App, "lookup", absent)
    assert p.list() == []
    assert p._find("missing") is None
