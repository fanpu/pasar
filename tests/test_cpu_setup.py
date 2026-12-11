import os
import stat

import pytest

from pasar import cpu, cpu_setup
from pasar.cli import main

GIB = 1024**3


@pytest.mark.parametrize(("cpus", "memory_gib", "jobs", "threads"), [
    (1, 1, 1, 1), (2, 4, 1, 1), (12, 24, 2, 2), (64, 256, 24, 2),
    (1024, 4096, 64, 2), (None, 24, 1, 1), (12, None, 1, 1),
])
def test_recommendation_leaves_headroom(cpus, memory_gib, jobs, threads):
    capacity, rationale = cpu_setup.recommend(cpus, memory_gib * GIB if memory_gib else None)
    assert capacity == cpu.Capacity(jobs, threads)
    assert "host headroom" in rationale if cpus and memory_gib else "unavailable" in rationale


def test_non_linux_uses_platform_cpu_and_memory_without_cgroups(monkeypatch):
    monkeypatch.setattr(cpu_setup.sys, "platform", "darwin")
    monkeypatch.setattr(os, "process_cpu_count", lambda: 12, raising=False)
    monkeypatch.setattr(cpu_setup, "_physical_memory", lambda: 24 * GIB)
    monkeypatch.setattr(cpu_setup, "_cgroup_limits", lambda: pytest.fail("read Linux cgroups"))
    assert cpu_setup.detect_resources() == (12, 24 * GIB)


def test_linux_detects_affinity_and_inherited_cgroup_ceilings(monkeypatch):
    monkeypatch.setattr(cpu_setup.sys, "platform", "linux")
    monkeypatch.setattr(os, "process_cpu_count", lambda: 32, raising=False)
    monkeypatch.setattr(os, "sched_getaffinity", lambda _: set(range(12)), raising=False)
    monkeypatch.setattr(cpu_setup, "_physical_memory", lambda: 64 * GIB)
    contents = {
        "/proc/self/cgroup": "0::/tenant/worker",
        "/proc/self/mountinfo": "23 18 0:20 / /sys/fs/cgroup rw - cgroup2 cgroup rw",
        "/sys/fs/cgroup/tenant/cpu.max": "850000 100000",
        "/sys/fs/cgroup/tenant/worker/cpu.max": "max 100000",
        "/sys/fs/cgroup/tenant/memory.max": str(24 * GIB),
        "/sys/fs/cgroup/tenant/worker/memory.max": "max",
    }
    monkeypatch.setattr(cpu_setup, "_read", lambda path: contents.get(str(path), ""))
    assert cpu_setup.detect_resources() == (8, 24 * GIB)


def test_legacy_cgroup_mount_root_and_limit(monkeypatch):
    contents = {
        "/proc/self/cgroup": "2:cpu,cpuacct:/tenant/worker\n3:memory:/memory/worker",
        "/proc/self/mountinfo": (
            "23 18 0:20 /tenant /sys/fs/cgroup/cpu rw - cgroup cpu rw,cpu,cpuacct\n"
            "24 18 0:21 /memory /sys/fs/cgroup/memory rw - cgroup memory rw,memory"
        ),
        "/sys/fs/cgroup/cpu/worker/cpu.cfs_quota_us": "300000",
        "/sys/fs/cgroup/cpu/worker/cpu.cfs_period_us": "100000",
        "/sys/fs/cgroup/memory/memory.limit_in_bytes": str(12 * GIB),
    }
    monkeypatch.setattr(cpu_setup, "_read", lambda path: contents.get(str(path), ""))
    assert cpu_setup._cgroup_limits() == ([3], [12 * GIB])


def test_setup_initializes_private_file_and_preserves_manual_settings(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(cpu_setup, "detect_resources", lambda: (12, 24 * GIB))
    command = ["cpu", "setup", "--directory", str(tmp_path)]
    assert main(command) == 0
    path = tmp_path / "capacity.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert cpu.read_capacity(tmp_path) == cpu.Capacity(2, 2)
    assert "Recommended 2 job(s), 2 thread(s)" in capsys.readouterr().out
    manual_settings = '{"max_jobs": 1, "threads_per_job": 4}'
    path.write_text(manual_settings)
    assert main(command) == 0
    assert path.read_text() == manual_settings
    assert "Kept 1 job(s), 4 thread(s)" in capsys.readouterr().out
    assert main([*command, "--limit", "3"]) == 64
    assert path.read_text() == manual_settings
    assert main([*command, "--update", "--limit", "3", "--threads", "1"]) == 0
    assert cpu.read_capacity(tmp_path) == cpu.Capacity(3, 1)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["allocate.lock", "capacity.json"]
