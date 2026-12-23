"""Agent budgets: money a person sets aside once, for cloud jobs that then launch without a tap.

A budget does not replace the approval step, it answers it: every attempt is still approved at a
price, and still held to the job cap, the target's own budgets and the price-rise guard. What it
adds is one more ceiling, the budget's amount, checked against the most each attempt can bill.
"""

import hashlib
import hmac
import os
from collections.abc import Callable

from pasar.models import Job, State

MIN_PASSCODE = 6
PASSCODE_TRIES = 5
PASSCODE_LOCK = 600  # seconds


def normal_name(name: str) -> str:
    return "-".join(name.lower().split())


def _hash(code: str, salt: bytes) -> bytes:
    return hashlib.scrypt(code.encode(), salt=salt, n=2**14, r=8, p=1)


class Passcode:
    """What tells a person creating a budget from an agent doing it: the API has no login. The
    first code used becomes the code. A guardrail, not a boundary: agents that run as the same
    user can edit the database."""

    def __init__(self, store, clock: Callable[[], float]):
        self.store = store
        self.clock = clock
        self._failed = 0
        self._locked_until = 0.0

    def is_set(self) -> bool:
        return self.store.passcode() is not None

    def refusal(self, code: str) -> str | None:
        """Why `code` is not accepted, or None. Sets the code if there is none yet."""
        saved = self.store.passcode()
        if saved is None:
            if len(code) < MIN_PASSCODE:
                return f"choose a passcode of at least {MIN_PASSCODE} characters"
            salt = os.urandom(16)
            self.store.set_passcode(salt, _hash(code, salt))
            self.store.add_machine_event(self.clock(), "budget_passcode", "budget passcode set")
            return None
        if self.clock() < self._locked_until:
            return "too many wrong passcodes; try again in a few minutes"
        if hmac.compare_digest(_hash(code, saved[0]), saved[1]):
            self._failed = 0
            return None
        self._failed += 1
        if self._failed >= PASSCODE_TRIES:
            self._failed = 0
            self._locked_until = self.clock() + PASSCODE_LOCK
        return "wrong passcode"


class AgentBudgets:
    def __init__(self, store, clock: Callable[[], float]):
        self.store = store
        self.clock = clock

    def active(self, budget: dict) -> bool:
        return budget["stopped"] is None and (budget["expires"] is None
                                              or self.clock() < budget["expires"])

    def named(self, name: str) -> dict | None:
        """The latest budget called `name`: a name may be used again once its budget has ended."""
        wanted = normal_name(name)
        return next((b for b in self.store.budgets() if b["name"] == wanted), None)

    def of_job(self, job_id: int) -> dict | None:
        row = self.store.budget_jobs().get(job_id)
        if row is None:
            return None
        return next((b for b in self.store.budgets() if b["id"] == row["budget_id"]), None)

    def jobs(self, budget: dict) -> list[Job]:
        ids = [j for j, row in self.store.budget_jobs().items() if row["budget_id"] == budget["id"]]
        return [job for job in map(self.store.get_job, ids) if job is not None]

    def used(self, budget: dict) -> tuple[float, float]:
        """(spent, held) dollars: what the budget's ended attempts cost, and the most its running
        and its approved but unlaunched ones may still bill. Every attempt of its jobs counts,
        including one a person approved after the budget could not."""
        spent = held = 0.0
        for job in self.jobs(budget):
            attempt = self.store.current_attempt(job.id)
            live = attempt.n if attempt is not None and attempt.end_time is None else None
            grace = {a["attempt"]: grace_cost(job, a["hourly_rate"] or 0.0)
                     for a in self.store.approvals(job.id)}
            for row in self.store.cloud_spend_of_job(job.id):
                if row["billed"] is not None:
                    spent += row["billed"]
                elif row["attempt"] == live:
                    held += row["estimated"] + grace.get(live, 0.0)
                else:
                    spent += row["estimated"]
            if job.state == State.QUEUED:
                n = len(self.store.attempts(job.id)) + 1
                held += sum((a["max_cost"] or 0.0) + grace[n]
                            for a in self.store.approvals(job.id) if a["attempt"] == n)
        return spent, held

    def left(self, budget: dict) -> float:
        return max(0.0, budget["amount"] - sum(self.used(budget)))


def grace_cost(job: Job, hourly_rate: float) -> float:
    """What a job stopped at its ceiling may still bill while it saves its checkpoint."""
    return hourly_rate * job.spec.grace / 3600
