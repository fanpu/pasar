"""Local history for Modal leases held outside Pasar's own job store."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing, contextmanager
from pathlib import Path

from pasar import modal_accounts
from pasar.cpu_history import _cpu_identity, _number

log = logging.getLogger("pasard")
SAMPLE_INTERVAL_S = 4.0
RETENTION_S = 30 * 86400
MAX_FINISHED = 20_000
_FINISHED_STATES = ("ended", "completed", "succeeded", "failed", "cancelled", "timeout",
                    "interrupted", "crashed")


def pasar_job_id(row: dict) -> int | None:
    """Recognize the native lease label written by Daemon._modal_label."""
    source, job = row.get("source"), row.get("job")
    if (row.get("client") == "pasar" and isinstance(source, str)
            and source.startswith("pasar:") and source.removeprefix("pasar:").strip()
            and type(job) is int and job > 0):
        return job
    return None


def _label(value) -> str | None:
    if (isinstance(value, str) and value.strip() and len(value) <= 512
            and not value.startswith(("/", "~/", "./", "../"))):
        return value
    return None


def _lease(key: str, account: str, row: dict, now: float) -> tuple[bytes, tuple]:
    labels = _cpu_identity(row)
    run = _label(labels["run"])
    project = _label(labels["project"])
    source = _label(row.get("source")) or _label(row.get("client")) or project
    name = _label(labels["name"]) or run or project or source or "Modal job"
    since = _number(row.get("since"))
    acquired = _number(row.get("acquired_at"))
    start = next((t for t in (since, acquired) if t is not None and 0 <= t <= now), now)

    # A coordinator can retake a run on another slot. Unnamed clients can instead run
    # several identically labelled jobs at once. Never store the slot or account key.
    if project and run and since is not None:
        identity = [source, project, run, float(since)]
    else:
        identity = [key, source, project, run, name, since, row.get("slot"), acquired]
    digest = hashlib.sha256(json.dumps(identity).encode()).digest()
    return digest, (account, name, run, project, source, start, now)


class ModalRecorder:
    def __init__(self, directory: Path | None = None, path: Path | None = None, *,
                 clock: Callable[[], float] = time.time):
        self.directory = modal_accounts.state_directory() if directory is None else directory
        self.path = self.directory.parent / "modal-jobs.db" if path is None else path
        self.clock = clock
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _holders(self, now: float) -> dict[bytes, tuple]:
        profiles = {a.key: a.profiles[0] for a in modal_accounts.accounts() if a.profiles}
        rows = {}
        for directory in self.directory.iterdir() if self.directory.is_dir() else ():
            if not directory.is_dir():
                continue
            key = directory.name
            account = _label(profiles.get(key)) or f"unknown account {key[:6]}"
            for holder in modal_accounts.status(directory)["holders"]:
                if pasar_job_id(holder) is None:
                    identity, row = _lease(key, account, holder, now)
                    rows[identity] = row
        return rows

    @contextmanager
    def _write(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not self.path.exists():
            self.path.touch(mode=0o600)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS leases (
                id BLOB PRIMARY KEY, account TEXT, name TEXT, run TEXT, project TEXT,
                source TEXT, since REAL, last_seen REAL, running INTEGER, state TEXT)""")
            db.execute("CREATE INDEX IF NOT EXISTS times ON leases(running, last_seen)")
            yield db

    @staticmethod
    def _prune(db: sqlite3.Connection, now: float, added: bool) -> None:
        db.execute("DELETE FROM leases WHERE running = 0 AND last_seen < ?", (now - RETENTION_S,))
        if added:
            db.execute("""DELETE FROM leases WHERE rowid IN (
                SELECT rowid FROM leases WHERE running = 0
                ORDER BY last_seen DESC, rowid DESC LIMIT -1 OFFSET ?)""", (MAX_FINISHED,))

    def sample(self) -> None:
        """Commit one complete snapshot. A vanished job ends at its last confirmed sighting."""
        with self._lock:
            now = self.clock()
            rows = self._holders(now)
            if not rows and not self.path.exists():
                return
            with self._write() as db:
                active = {r[0] for r in db.execute("SELECT id FROM leases WHERE running = 1")}
                ended = active - rows.keys()
                db.executemany("UPDATE leases SET running = 0 WHERE id = ?", [(k,) for k in ended])
                db.executemany("""
                    INSERT INTO leases VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, NULL)
                    ON CONFLICT(id) DO UPDATE SET running = 1, last_seen = excluded.last_seen,
                        account = excluded.account, name = excluded.name""",
                    [(k, *row) for k, row in rows.items()])
                self._prune(db, now, bool(ended))

    def import_history(self, rows: list[dict]) -> int:
        """Import finished external jobs once, ignoring malformed, stale or duplicate rows."""
        now = self.clock()
        records = []
        for row in rows:
            if not isinstance(row, dict) or pasar_job_id(row) is not None:
                continue
            account = _label(row.get("account"))
            since, end = _number(row.get("since")), _number(row.get("ended_at"))
            state = row.get("state")
            if (not account or since is None or end is None or not 0 <= since <= end <= now
                    or end < now - RETENTION_S or state is not None and state not in _FINISHED_STATES):
                continue
            if any(row.get(k) is not None and not _label(row[k])
                   for k in ("name", "run", "project", "source")):
                continue
            if not (row.get("name") or row.get("run")):
                continue
            identity, fields = _lease(account, account, row, end)
            records.append((identity, *fields, state))
        if not records:
            return 0
        with self._lock, self._write() as db:
            count = db.executemany(
                "INSERT OR IGNORE INTO leases VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
                records).rowcount
            self._prune(db, now, bool(count))
            return count

    def history(self) -> list[dict]:
        """Read only finished rows, independently of the polling thread and queue locks."""
        if not self.path.exists():
            return []
        try:
            with closing(sqlite3.connect(self.path)) as db:
                db.row_factory = sqlite3.Row
                rows = db.execute("""
                    SELECT account, name, run, project, source, since, last_seen AS ended_at, state
                    FROM leases WHERE running = 0 AND last_seen >= ?
                    ORDER BY last_seen DESC, rowid DESC LIMIT ?""",
                    (self.clock() - RETENTION_S, MAX_FINISHED))
                history = [dict(row) for row in rows]
                for job in history:
                    if job["state"] is None:
                        del job["state"]
                return history
        except sqlite3.Error:
            log.warning("Cannot read Modal lease history", exc_info=True)
            return []

    def start(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name="modal-recorder", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.sample()
            except Exception:
                log.exception("Modal queue sample failed")
            self._stop.wait(SAMPLE_INTERVAL_S)
