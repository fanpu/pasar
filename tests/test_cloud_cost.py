import datetime as dt

import pytest

from pasar.cloud.cost import Ledger, estimate, hourly_rate
from pasar.db import Store
from pasar.models import Attempt, JobSpec
from tests.fakes import FakeClock

RATES = {"gpu_hour_cost_h100": 3.95, "cpu_hour_cost_sandbox": 0.1419,
         "mem_gib_hour_cost_sandbox": 0.024}


def test_rate_counts_gpus_cpu_and_memory():
    r = hourly_rate(RATES, "H100", 2, cpu=4.0, mem_gib=32.0)
    assert r == pytest.approx(2 * 3.95 + 4 * 0.1419 + 32 * 0.024)


def test_rate_scales_with_gpu_count():
    one = hourly_rate(RATES, "H100", 1, cpu=0.0, mem_gib=0.0)
    three = hourly_rate(RATES, "H100", 3, cpu=0.0, mem_gib=0.0)
    assert three == pytest.approx(3 * one)


def test_rate_is_case_insensitive_about_gpu_names():
    assert hourly_rate(RATES, "h100", 1) == hourly_rate(RATES, "H100", 1)


def test_unknown_gpu_raises_so_nothing_is_approved_blind():
    with pytest.raises(KeyError):
        hourly_rate(RATES, "B200", 1)


def test_missing_cpu_rate_raises():
    rates = {"gpu_hour_cost_h100": 3.95, "mem_gib_hour_cost_sandbox": 0.024}
    with pytest.raises(KeyError):
        hourly_rate(rates, "H100", 1)


def test_missing_mem_rate_raises():
    rates = {"gpu_hour_cost_h100": 3.95, "cpu_hour_cost_sandbox": 0.1419}
    with pytest.raises(KeyError):
        hourly_rate(rates, "H100", 1)


def test_zero_gpu_rate_raises():
    rates = {**RATES, "gpu_hour_cost_h100": 0.0}
    with pytest.raises(KeyError):
        hourly_rate(rates, "H100", 1)


def test_negative_cpu_rate_raises():
    rates = {**RATES, "cpu_hour_cost_sandbox": -0.1}
    with pytest.raises(KeyError):
        hourly_rate(rates, "H100", 1)


def test_estimate_is_rate_times_hours():
    assert estimate(4.0, 5400) == pytest.approx(6.0)


def test_estimate_of_zero_duration_is_zero():
    assert estimate(4.0, 0) == 0.0


def test_estimate_of_negative_duration_is_zero():
    assert estimate(4.0, -100) == 0.0


# ---- Ledger

def spec(**kw):
    return JobSpec(**{"command": "python a.py", "est_runtime": 3600, "cwd": "/tmp", **kw})


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "pasar.db")


@pytest.fixture
def clock():
    return FakeClock(1_700_000_000.0)


@pytest.fixture
def ledger(store, clock):
    return Ledger(store, clock)


def test_empty_ledger_reports_zero(ledger):
    assert ledger.committed("modal") == 0.0
    assert ledger.spent_day("modal") == 0.0
    assert ledger.spent_month("modal") == 0.0


def test_record_and_spent_day_sums_todays_rows(store, ledger, clock):
    j1 = store.insert_job(spec(), 1000, clock(), None)
    j2 = store.insert_job(spec(), 1000, clock(), None)
    ledger.record("modal", j1, 1, 5.0)
    ledger.record("modal", j2, 1, 2.5)
    ledger.record("other", j1, 1, 100.0)
    assert ledger.spent_day("modal") == pytest.approx(7.5)


def test_spent_month_sums_the_whole_month(store, ledger, clock):
    j1 = store.insert_job(spec(), 1000, clock(), None)
    ledger.record("modal", j1, 1, 5.0)
    clock.advance(10 * 86400)
    j2 = store.insert_job(spec(), 1000, clock(), None)
    ledger.record("modal", j2, 1, 2.5)
    assert ledger.spent_month("modal") == pytest.approx(7.5)
    assert ledger.spent_day("modal") == pytest.approx(2.5)


def test_record_overwrites_the_estimate_with_billed_when_given(store, ledger, clock):
    j = store.insert_job(spec(), 1000, clock(), None)
    ledger.record("modal", j, 1, 5.0)
    assert ledger.spent_day("modal") == pytest.approx(5.0)
    ledger.record("modal", j, 1, 5.0, billed=7.25)
    assert ledger.spent_day("modal") == pytest.approx(7.25)


def test_committed_never_drops_below_the_estimate_while_running(store, ledger, clock):
    """A running job is still billing, so its estimate can never be counted as already spent —
    not even once it is partway through its own estimated runtime, where elapsed/est_runtime
    alone would suggest a smaller number."""
    j = store.insert_job(spec(est_runtime=3600), 1000, clock(), None)
    store.insert_attempt(Attempt(j, 1, "cloud:modal:sb-1", clock()))
    ledger.record("modal", j, 1, 4.0)
    clock.advance(1800)  # half the estimated runtime has elapsed
    assert ledger.committed("modal") == pytest.approx(4.0)


def test_committed_grows_past_the_estimate_once_a_job_overruns_it(store, ledger, clock):
    j = store.insert_job(spec(est_runtime=3600), 1000, clock(), None)
    store.insert_attempt(Attempt(j, 1, "cloud:modal:sb-1", clock()))
    ledger.record("modal", j, 1, 4.0)
    clock.advance(7200)  # twice the estimated runtime has elapsed
    assert ledger.committed("modal") == pytest.approx(8.0)


def test_committed_treats_a_non_positive_est_runtime_as_full_estimate(store, ledger, clock):
    j = store.insert_job(spec(est_runtime=0), 1000, clock(), None)
    store.insert_attempt(Attempt(j, 1, "cloud:modal:sb-1", clock()))
    ledger.record("modal", j, 1, 4.0)
    clock.advance(9999)
    assert ledger.committed("modal") == pytest.approx(4.0)


def test_committed_can_price_one_attempt_at_a_figure_not_yet_written(store, ledger, clock):
    """What an extension needs to ask before it writes anything: the new ceiling replaces this
    attempt's commitment rather than adding a second one beside it."""
    j1 = store.insert_job(spec(est_runtime=3600), 1000, clock(), None)
    j2 = store.insert_job(spec(est_runtime=3600), 1000, clock(), None)
    store.insert_attempt(Attempt(j1, 1, "cloud:modal:sb-1", clock()))
    store.insert_attempt(Attempt(j2, 1, "cloud:modal:sb-2", clock()))
    ledger.record("modal", j1, 1, 4.0)
    ledger.record("modal", j2, 1, 1.0)
    assert ledger.committed("modal") == pytest.approx(5.0)
    assert ledger.committed("modal", replacing=(j1, 1, 9.0)) == pytest.approx(10.0)
    assert ledger.committed("modal", replacing=(j1, 2, 9.0)) == pytest.approx(5.0)  # another
    assert ledger.committed("modal") == pytest.approx(5.0)  # asking changes nothing


def test_committed_ignores_finished_attempts(store, ledger, clock):
    j = store.insert_job(spec(est_runtime=3600), 1000, clock(), None)
    store.insert_attempt(Attempt(j, 1, "cloud:modal:sb-1", clock(), end_time=clock() + 100))
    ledger.record("modal", j, 1, 4.0)
    assert ledger.committed("modal") == 0.0


def test_committed_ignores_billed_rows(store, ledger, clock):
    j = store.insert_job(spec(est_runtime=3600), 1000, clock(), None)
    store.insert_attempt(Attempt(j, 1, "cloud:modal:sb-1", clock()))
    ledger.record("modal", j, 1, 4.0, billed=3.0)
    assert ledger.committed("modal") == 0.0


def test_record_keeps_billed_when_re_recorded_with_none(store, ledger, clock):
    """A restart re-running launch-time bookkeeping calls record() again with billed=None; a
    real billed figure already on the row must survive that, not revert to the estimate."""
    j = store.insert_job(spec(), 1000, clock(), None)
    ledger.record("modal", j, 1, 5.0, billed=7.25)
    ledger.record("modal", j, 1, 5.0)
    assert ledger.spent_day("modal") == pytest.approx(7.25)


def test_committed_ignores_a_stale_attempt_after_a_retry(store, ledger, clock):
    """A row recorded for attempt 1 must not still count once the job is on attempt 2."""
    j = store.insert_job(spec(est_runtime=3600), 1000, clock(), None)
    store.insert_attempt(Attempt(j, 1, "cloud:modal:sb-1", clock(), end_time=clock() + 10))
    ledger.record("modal", j, 1, 4.0)
    store.insert_attempt(Attempt(j, 2, "cloud:modal:sb-2", clock() + 10))
    assert ledger.committed("modal") == 0.0


def test_day_boundary_splits_spend_between_days(store, ledger, clock):
    """Days are local calendar days: build the boundary from naive local datetimes (Python
    interprets a naive `.timestamp()` using the host's own timezone, DST and all, for that
    date) rather than hardcoding UTC, so this stays correct wherever the daemon runs and needs
    no real wall-clock date."""
    midnight = dt.datetime(2026, 1, 2, 0, 0, 0)  # noqa: DTZ001 - naive on purpose, see docstring
    before = (midnight - dt.timedelta(seconds=1)).timestamp()
    after = (midnight + dt.timedelta(seconds=1)).timestamp()

    clock.t = before
    j1 = store.insert_job(spec(), 1000, clock(), None)
    ledger.record("modal", j1, 1, 5.0)

    clock.t = after
    j2 = store.insert_job(spec(), 1000, clock(), None)
    ledger.record("modal", j2, 1, 9.0)

    assert ledger.spent_day("modal") == pytest.approx(9.0)

    clock.t = before
    assert ledger.spent_day("modal") == pytest.approx(5.0)


# ---- settled_day / settled_month


def test_settled_day_excludes_a_running_attempt_that_spent_day_includes(store, ledger, clock):
    j = store.insert_job(spec(est_runtime=3600), 1000, clock(), None)
    store.insert_attempt(Attempt(j, 1, "cloud:modal:sb-1", clock()))
    ledger.record("modal", j, 1, 4.0)
    assert ledger.spent_day("modal") == pytest.approx(4.0)
    assert ledger.settled_day("modal") == 0.0


def test_settled_month_excludes_a_running_attempt_that_spent_month_includes(store, ledger, clock):
    j = store.insert_job(spec(est_runtime=3600), 1000, clock(), None)
    store.insert_attempt(Attempt(j, 1, "cloud:modal:sb-1", clock()))
    ledger.record("modal", j, 1, 4.0)
    assert ledger.spent_month("modal") == pytest.approx(4.0)
    assert ledger.settled_month("modal") == 0.0


def test_settled_day_includes_billed_and_finished_rows(store, ledger, clock):
    j1 = store.insert_job(spec(est_runtime=3600), 1000, clock(), None)
    store.insert_attempt(Attempt(j1, 1, "cloud:modal:sb-1", clock(), end_time=clock() + 10))
    ledger.record("modal", j1, 1, 4.0)  # never billed, but the attempt has ended: closed

    j2 = store.insert_job(spec(), 1000, clock(), None)
    ledger.record("modal", j2, 1, 5.0, billed=6.0)  # billed: closed

    assert ledger.settled_day("modal") == pytest.approx(10.0)


def test_settled_day_plus_committed_counts_a_running_attempt_exactly_once(store, ledger, clock):
    """The contract `decide_cloud` relies on: settled_day() and committed() must never both
    price the same open attempt, and together must not miss it either."""
    j = store.insert_job(spec(est_runtime=3600), 1000, clock(), None)
    store.insert_attempt(Attempt(j, 1, "cloud:modal:sb-1", clock()))
    ledger.record("modal", j, 1, 4.0)
    clock.advance(1800)  # half the estimated runtime: committed() still reports the flat 4.0

    assert ledger.settled_day("modal") + ledger.committed("modal") == pytest.approx(4.0)

    clock.advance(5400)  # now well past the estimated runtime: committed() paces up
    assert ledger.settled_day("modal") == 0.0
    assert ledger.settled_day("modal") + ledger.committed("modal") == pytest.approx(
        ledger.committed("modal")
    )


def test_rate_defaults_to_the_sandbox_the_provider_actually_bills():
    """pasar asks Modal for no CPU or memory, so a sandbox bills for what it uses, and a
    training loop uses little: about $0.20 per GPU-hour on top of the GPU across 22 GPU-hours
    of real September 2026 bills. Pricing it at 4 cores and 32 GiB overstated every job by a
    quarter and had accounts reading as spent with $6 of credit left."""
    assert hourly_rate(RATES, "H100", 1) == pytest.approx(3.95 + 1.0 * 0.1419 + 2.0 * 0.024)


def test_settled_month_takes_the_providers_figure_when_it_is_larger(store, ledger, clock):
    """The provider's own books count what pasar never saw (an image build, a sandbox started
    by hand); the ledger counts what pasar priced itself. Neither contains the other, so the
    larger of the two stands for the month, and a provider that cannot say leaves the ledger."""
    from pasar.cloud.base import Credit

    def credit(used):
        return Credit(used=used, limit=None, exhausted=False, cycle_start=0.0, cycle_end=1.0)
    ledger.record("modal", 99, 1, estimated=5.0, billed=5.0)
    assert ledger.settled_month("modal") == pytest.approx(5.0)
    assert ledger.settled_month("modal", credit(12.0)) == pytest.approx(12.0)
    assert ledger.settled_month("modal", credit(2.0)) == pytest.approx(5.0)
    assert ledger.settled_month("modal", None) == pytest.approx(5.0)
