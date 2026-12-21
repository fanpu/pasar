"""HFProvider against an in-memory stand-in for the `huggingface_hub` calls it makes."""

import dataclasses
import itertools
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from pasar.cloud.base import PersistFile, Phase
from pasar.cloud.bundle import EnvSpec
from pasar.cloud.cost import hourly_rate
from pasar.cloud.hf_provider import HANDLE_LABEL, HFProvider, hardware, target_volumes
from pasar.config import CloudTarget
from tests.fakes_cloud import launch_request
from tests.fakes_modal import wait_until as _wait


def _flavor(name, cost, unit="minute", model=None, count=1, vram=None):
    acc = (SimpleNamespace(type="gpu", model=model, quantity=count, vram=vram)
           if model else None)
    return SimpleNamespace(name=name, unit_cost_usd=cost, unit_label=unit, accelerator=acc)


FLAVORS = [
    _flavor("cpu-basic", 0.0001, unit="second"),
    _flavor("a10g-small", 0.0167, model="A10G", vram="24 GB"),
    _flavor("a10g-large", 0.025, model="A10G", vram="24 GB"),
    _flavor("h200x4", 0.4, model="H200", count=4, vram="564 GB"),
]


class HTTPError(Exception):
    def __init__(self, status, text):
        super().__init__(text)
        self.response = SimpleNamespace(status_code=status)


class FakeApi:
    def __init__(self, sdk):
        self.sdk = sdk
        self.lock = threading.Lock()
        self.jobs: dict[str, SimpleNamespace] = {}
        self.bucket: dict[str, bytes] = {}
        self.runs: list[dict] = []
        self.cancelled: list[str] = []
        self.run_error: Exception | None = None
        self.log_breaks = 0           # how many follow streams break after one line
        self.ids = itertools.count(1)

    def whoami(self):
        return {"name": "me"}

    def create_bucket(self, bucket, private, exist_ok):
        pass

    def batch_bucket_files(self, bucket, add=(), delete=()):
        with self.lock:
            for src, dst in add:
                self.bucket[dst] = src if isinstance(src, bytes) else Path(src).read_bytes()
            for path in delete:
                self.bucket.pop(path, None)

    def run_job(self, **kw):
        if self.run_error is not None:
            raise self.run_error
        self.runs.append(kw)
        job = SimpleNamespace(id=f"j{next(self.ids)}", url="https://hf.co/jobs/x",
                              labels=kw["labels"], logs=[],
                              status=SimpleNamespace(stage="SCHEDULING", message=None))
        self.jobs[job.id] = job
        return job

    def inspect_job(self, job_id, namespace):
        return self.jobs[job_id]

    def list_jobs(self, labels, namespace):
        return [j for j in self.jobs.values()
                if all(j.labels.get(k) == v for k, v in labels.items())]

    def cancel_job(self, job_id, namespace):
        self.cancelled.append(job_id)
        self.jobs[job_id].status.stage = "CANCELED"

    def fetch_job_logs(self, job_id, follow, namespace):
        job = self.jobs[job_id]
        breaking = follow and self.log_breaks > 0
        if breaking:
            self.log_breaks -= 1
        i = 0
        while True:
            if i < len(job.logs):
                yield job.logs[i]
                i += 1
                if breaking:
                    raise ConnectionError("stream reset")
            elif not follow or job.status.stage in ("COMPLETED", "ERROR", "CANCELED"):
                return
            else:
                time.sleep(0.001)

    def list_jobs_hardware(self):
        return FLAVORS

    def list_bucket_tree(self, bucket, prefix, recursive):
        when = datetime(2026, 12, 1, tzinfo=UTC)
        return [SimpleNamespace(path=p, size=len(d), type="file", mtime=when, uploaded_at=None)
                for p, d in sorted(self.bucket.items()) if p.startswith(prefix)]

    def download_bucket_files(self, bucket, files, raise_on_missing_files):
        for src, dst in files:
            Path(dst).write_bytes(self.bucket[src])

    def get_credits(self, namespace):
        return SimpleNamespace(billing_mode="prepaid", balance_usd=12.5)


class FakeHF:
    def __init__(self):
        self.api = FakeApi(self)
        self.utils = SimpleNamespace(get_stored_tokens=lambda: {"mine": "hf_fake"})
        self.Volume = lambda **kw: SimpleNamespace(**kw)

    def HfApi(self, token=None):
        return self.api


def _target(**kw):
    return CloudTarget(name="hfx", provider="hf", daily_budget=10.0, monthly_budget=100.0, **kw)


def _provider(tmp_path, sdk):
    p = HFProvider(_target(), tmp_path / "state", sdk=sdk, sleep=lambda s: time.sleep(0.001))
    assert _wait(p.rates_ready)
    return p


@pytest.fixture
def hf(tmp_path):
    sdk = FakeHF()
    p = _provider(tmp_path, sdk)
    yield p, sdk.api
    p.close()


def _req(tmp_path, gpu="A10G", **kw):
    env = kw.pop("env", {})
    return dataclasses.replace(launch_request(tmp_path, **kw), gpu=gpu, env=env)


def _launch(p, api, tmp_path, **kw):
    (tmp_path / "b.tar").write_bytes(b"bundle")
    p.prepare_image(EnvSpec({"uv.lock": b"lock"}, "img"))
    req = _req(tmp_path, **kw)
    req.tags["pasar_target"] = "hfx"
    handle = p.launch(req)
    assert _wait(lambda: len(api.runs) == 1)
    return handle, api.jobs["j1"]


def _output(p, handle):
    return p.read_output(handle, 0)[0].decode()


# ---- pricing
def test_each_shape_is_priced_and_launched_at_its_cheapest_flavor():
    hw = hardware(FLAVORS)
    assert hw.rates["machine_hour_cost_a10g:1"] == pytest.approx(0.0167 * 60)
    assert hw.flavors[("a10g", 1)] == "a10g-small"
    assert hw.flavors[("a10", 1)] == "a10g-small"        # Modal's name for the same card
    assert hw.flavors[("a10g-large", 1)] == "a10g-large"  # a flavor by its own name
    assert hw.rates["machine_hour_cost_cpu-basic:1"] == pytest.approx(0.36)
    assert [r.name for r in hw.rows] == ["A10G", "H200:4"]
    assert hw.rows[1].memory_gb == 141
    # The machine price is the whole price: no CPU or memory rate is added on top.
    assert hourly_rate(hw.rates, "H200", 4) == pytest.approx(24.0)


def test_target_volumes_read_hub_paths():
    sdk = FakeHF()
    vols = target_volumes(sdk, {"/d": "hf://datasets/org/set", "/m": "org/model"})
    assert [(v.type, v.source, v.mount_path) for v in vols] == [
        ("dataset", "org/set", "/d"), ("model", "org/model", "/m")]
    with pytest.raises(ValueError):
        target_volumes(sdk, {"/d": "datasets/only-one-part"})


# ---- running
def test_a_job_runs_to_completion_and_its_bundle_is_removed(hf, tmp_path):
    p, api = hf
    handle, job = _launch(p, api, tmp_path, env={"API_KEY": "fake-key"})
    run = api.runs[0]
    assert run["flavor"] == "a10g-small"
    assert run["labels"][HANDLE_LABEL] == handle
    assert run["secrets"] == {"API_KEY": "fake-key"}  # the submitter's env never goes in plain
    assert "API_KEY" not in run["env"] and run["env"]["PASAR_PERSIST_DIR"] == "/pasar/persist/1"
    assert f"attempts/{handle}/bundle.tar" in api.bucket and "envs/img.tar" in api.bucket
    assert p.status(handle).phase is Phase.STARTING

    job.status.stage = "RUNNING"
    assert _wait(lambda: p.status(handle).phase is Phase.RUNNING)
    job.logs += ["epoch 1\n", "epoch 2"]
    assert _wait(lambda: _output(p, handle) == "epoch 1\nepoch 2\n")
    job.status.stage = "COMPLETED"
    assert _wait(lambda: p.status(handle).phase is Phase.EXITED)
    assert p.status(handle).exit_code == 0
    assert _wait(lambda: f"attempts/{handle}/bundle.tar" not in api.bucket)


@pytest.mark.parametrize("stage, asked, code, by_provider", [
    ("ERROR", False, 1, False),
    ("CANCELED", False, 137, True),   # nobody here asked: the Hub took the machine away
    ("CANCELED", True, 137, False),
])
def test_how_a_job_ended_is_read_from_its_stage(hf, tmp_path, stage, asked, code, by_provider):
    p, api = hf
    handle, job = _launch(p, api, tmp_path)
    if asked:
        p.terminate(handle)
        assert api.cancelled == ["j1"]
    job.status.stage = stage
    assert _wait(lambda: p.status(handle).phase is Phase.EXITED)
    st = p.status(handle)
    assert (st.exit_code, st.ended_by_provider) == (code, by_provider)


def test_a_broken_log_stream_is_followed_again_without_repeating_lines(hf, tmp_path):
    p, api = hf
    api.log_breaks = 1
    handle, job = _launch(p, api, tmp_path)
    job.logs += ["a\n", "b\n"]
    job.status.stage = "RUNNING"
    assert _wait(lambda: _output(p, handle) == "a\nb\n")
    job.logs.append("c\n")
    job.status.stage = "COMPLETED"
    assert _wait(lambda: p.status(handle).phase is Phase.EXITED)
    assert _output(p, handle) == "a\nb\nc\n"


def test_a_graceful_stop_writes_the_file_the_entry_script_watches(hf, tmp_path):
    p, api = hf
    handle, job = _launch(p, api, tmp_path)
    assert f"/pasar/bucket/attempts/{handle}/stop" in api.runs[0]["command"][2]
    assert _wait(lambda: p._boxes[handle].remote is not None)
    p.request_stop(handle)
    assert api.bucket[f"attempts/{handle}/stop"] == b"stop\n"
    job.status.stage = "CANCELED"
    assert _wait(lambda: p.status(handle).phase is Phase.EXITED)
    assert not p.status(handle).ended_by_provider
    assert _wait(lambda: f"attempts/{handle}/stop" not in api.bucket)


def test_only_a_refusal_that_is_the_accounts_takes_it_out_of_the_rotation(hf, tmp_path):
    p, api = hf
    api.run_error = HTTPError(500, "no capacity")
    (tmp_path / "b.tar").write_bytes(b"bundle")
    p.prepare_image(EnvSpec({}, "img"))
    h1 = p.launch(_req(tmp_path))
    assert _wait(lambda: p.status(h1).phase is Phase.EXITED)
    assert p.status(h1).unusable is None and p.health() is None
    api.run_error = HTTPError(402, "payment required")
    h2 = p.launch(_req(tmp_path, attempt=2))
    assert _wait(lambda: p.status(h2).phase is Phase.EXITED)
    assert "payment required" in p.status(h2).unusable and p.health() is not None


def test_a_gpu_the_hub_does_not_sell_is_refused_before_anything_starts(hf, tmp_path):
    p, api = hf
    p.prepare_image(EnvSpec({}, "img"))
    with pytest.raises(KeyError, match="no flavor"):
        p.launch(_req(tmp_path, gpu="B300"))
    assert api.runs == []


def test_a_restarted_provider_finds_its_job_by_label(hf, tmp_path):
    p, api = hf
    handle, job = _launch(p, api, tmp_path)
    job.status.stage = "RUNNING"
    job.logs.append("hello\n")
    again = _provider(tmp_path, SimpleNamespace(api=api, HfApi=lambda token=None: api,
                                                utils=None, Volume=None))
    try:
        assert _wait(lambda: _output(again, handle) == "hello\n")
        assert [h for h, _ in again.list()] == [handle]
        again.terminate(handle)
        assert "j1" in api.cancelled
    finally:
        again.close()


# ---- persist dirs
def test_persist_is_downloaded_and_deleted_by_manifest(hf, tmp_path):
    p, api = hf
    api.bucket.update({"persist/1/ckpt/a.pt": b"aaaa", "persist/1/b.txt": b"b",
                       "persist/12/other": b"x"})
    assert p.persist_usage(1) == (2, 5)
    manifest = p.persist_manifest(1)
    assert sorted(f.path for f in manifest) == ["b.txt", "ckpt/a.pt"]
    assert p.download_persist(1, tmp_path / "out") == (2, 5)
    assert (tmp_path / "out" / "ckpt" / "a.pt").read_bytes() == b"aaaa"
    api.bucket["persist/1/late.pt"] = b"late"          # written after the listing
    p.delete_persist_files(1, manifest)
    assert sorted(api.bucket) == ["persist/1/late.pt", "persist/12/other"]
    with pytest.raises(ValueError):
        p.delete_persist_files(1, [PersistFile("../12/other", 1, 0.0)])
    assert "persist/12/other" in api.bucket


def test_credit_is_the_prepaid_balance(hf):
    p, _ = hf
    credit = p.credit()
    assert credit.limit == 12.5 and credit.used == 0.0 and not credit.exhausted


def test_credit_counts_spend_against_the_starting_credit(hf):
    p, _ = hf
    p.target.starting_credit = 150.0
    credit = p.credit()
    assert (credit.used, credit.limit) == (137.5, 150.0)
    p.target.starting_credit = 10.0  # topped up past it: fall back to the bare balance
    assert (p.credit().used, p.credit().limit) == (0.0, 12.5)


def test_stored_adds_up_the_bucket_by_job(hf):
    p, api = hf
    api.bucket.update({"persist/1/ckpt/a.pt": b"aaaa", "persist/1/b.txt": b"b",
                       "persist/12/c.pt": b"cc", "envs/x.tar": b"eee"})
    assert p.stored() == {1: 5, 12: 2, 0: 3}
