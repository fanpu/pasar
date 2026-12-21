"""Jobs sent here from another machine, and CPU jobs pasard starts in the background.

A submission from another machine arrives as one JSON line, a newline, then a tar of the
submitter's code (see `pasar.cloud.bundle.snapshot_code`). It is unpacked into
`<state>/remote/<ref>/`, and `<state>/remote/<ref>.json` records where it came from and which
job it became. See docs/cluster.md."""

import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import uuid
from pathlib import Path

from pasar import cpu

BUNDLE_MAX = 256 * 1024 * 1024  # the same default as a cloud target's bundle_max
# A tar adds a 512-byte header to each file and pads it to 512 bytes, so 64 MiB of headroom
# covers the framing of about 65,000 files at the full content limit.
BODY_MAX = BUNDLE_MAX + 64 * 1024 * 1024
HEADER_MAX = 1024 * 1024
LOG_NAME = "pasar-cpu.log"
CPU_ID_WAIT_S = 10.0


class BundleRejected(ValueError):
    pass


def default_directory() -> Path:
    return cpu.default_directory().parent / "remote"


def new_ref() -> str:
    return uuid.uuid4().hex[:12]


def extract(tar_path: Path, dest: Path, max_bytes: int | None = BUNDLE_MAX) -> None:
    """Unpack `tar_path` into `dest`, refusing anything that would land outside it: absolute
    names, `..`, links that leave `dest`, and device files (tarfile's "data" filter), as well
    as more than `max_bytes` of file content."""
    dest.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(tar_path) as tar:
            members = tar.getmembers()
            for m in members:
                # The data filter would strip a leading "/" and extract inside; refuse instead.
                if m.name.startswith("/") or ".." in Path(m.name).parts:
                    raise BundleRejected(f"bundle member {m.name!r} points outside it")
            total = sum(m.size for m in members if m.isfile())
            if max_bytes is not None and total > max_bytes:
                raise BundleRejected(f"bundle holds {total // (1 << 20)} MiB of files, over the "
                                     f"{max_bytes // (1 << 20)} MiB limit")
            tar.extractall(dest, members=members, filter="data")
    except (tarfile.TarError, OSError) as exc:
        raise BundleRejected(f"bundle cannot be unpacked safely: {exc}") from None


def tar_stream(root: Path):
    """Yield `root` as an uncompressed tar, member names relative to it. Symlinks are sent as
    links, never followed."""
    read_fd, write_fd = os.pipe()

    def produce():
        try:
            with os.fdopen(write_fd, "wb") as out, tarfile.open(fileobj=out, mode="w|") as tar:
                for dirpath, dirnames, filenames in os.walk(root):  # never follows links
                    dirnames.sort()
                    for name in dirnames + sorted(filenames):
                        path = Path(dirpath, name)
                        tar.add(path, arcname=str(path.relative_to(root)), recursive=False)
        except BrokenPipeError:
            pass  # the reader went away

    threading.Thread(target=produce, daemon=True).start()
    with os.fdopen(read_fd, "rb") as stream:
        while chunk := stream.read(1 << 16):
            yield chunk


# ---- records: <state>/remote/<ref>.json

def save(record: dict, directory: Path | None = None) -> None:
    directory = default_directory() if directory is None else directory
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=directory, prefix=".rec-")
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(record, stream)
    os.replace(name, directory / f"{record['ref']}.json")


def records(directory: Path | None = None) -> list[dict]:
    directory = default_directory() if directory is None else directory
    out = []
    for path in directory.glob("*.json"):
        try:
            value = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(value, dict) and "ref" in value:
            out.append(value)
    return out


def find(kind: str, job_id: int, directory: Path | None = None) -> dict | None:
    key = "cpu_id" if kind == "cpu" else "job_id"
    return next((r for r in records(directory) if r.get("kind") == kind and r.get(key) == job_id),
                None)


def remove_workdir(record: dict, directory: Path | None = None) -> None:
    if record.get("workdir"):
        shutil.rmtree(record["workdir"], ignore_errors=True)
        record["workdir"] = None
        save(record, directory)


# ---- background CPU jobs

def spawn_cpu(*, ref: str, run_dir: Path, cwd: Path, argv: list[str], name: str, time_: str,
              queue_dir: Path, mem_request: int | None = None,
              mps: bool = False) -> subprocess.Popen:
    """Start `pasar cpu run` for `argv` in `cwd`, in a session of its own so it outlives a
    pasard restart, with its output in `run_dir`."""
    run_dir.mkdir(parents=True, exist_ok=True)
    command = [sys.executable, "-m", "pasar.cli", "cpu", "run", "--directory", str(queue_dir),
               "--name", name, "--time", time_]
    if mem_request is not None:
        command.extend(["--mem", str(mem_request)])
    if mps:
        command.append("--mps")
    command.extend(["--", *argv])
    with (run_dir / LOG_NAME).open("ab") as log:
        proc = subprocess.Popen(command, cwd=cwd, stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, start_new_session=True)
    # Reap it when it ends, so a finished job does not linger as a zombie of pasard's.
    threading.Thread(target=proc.wait, name=f"cpu-job-{ref}", daemon=True).start()
    return proc


def wait_for_cpu_id(recorder, proc: subprocess.Popen, label: dict,
                    timeout: float = CPU_ID_WAIT_S) -> dict | None:
    """The recorder's job for `proc`, once its ticket or lease shows up. A job that ends before
    a sample sees it is recorded as ended. None if it has not queued within `timeout`."""
    started_at, deadline = time.time(), time.monotonic() + timeout
    while True:
        ended = proc.poll() is not None
        recorder.sample()
        record = recorder.record_for_pid(proc.pid)
        if record is not None:
            return record
        if ended:
            return recorder.add_ended({**label, "pid": proc.pid}, started_at, time.time())
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.1)


def signal_cpu_job(pid: int, spawned: bool) -> None:
    """SIGTERM a CPU job. One pasard started leads its own session, so its whole process group
    is signalled; anything else gets the signal on its own pid."""
    try:
        if spawned:
            os.killpg(pid, signal.SIGTERM)
        else:
            os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass  # it ended between the check and the signal
