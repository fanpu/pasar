"""Which of several interchangeable accounts a cloud job should go to.

By default, prefer the account with the least monthly headroom that fits the job.
Credit-only groups rotate among accounts that can cover it under both budget limits.
"""

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from pasar.cloud.base import Credit
from pasar.cloud.cost import Ledger
from pasar.config import CloudTarget

# What the provider's own books say an account has used, by target name; None where it cannot
# say. `Daemon.cloud_credit`, cached — never a network call of its own.
CreditOf = Callable[[str], Credit | None]
# Each account's `Provider.health()`, by target name: None when it can launch, or why it cannot.
HealthOf = Callable[[str], str | None]


def _no_credit(_name: str) -> None:
    return None


def _healthy(_name: str) -> str | None:
    return None


def credit_budget(ledger: Ledger, target: CloudTarget, credit: Credit | None) -> float:
    """Unspent credit before reservations. An unknown balance cannot fund a strict target."""
    if (credit is None or credit.exhausted or not math.isfinite(credit.used)
            or credit.used < 0 or not math.isfinite(target.monthly_budget)
            or not math.isfinite(target.daily_budget)):
        return 0.0
    limit = target.monthly_budget
    if credit.limit is not None:
        if not math.isfinite(credit.limit):
            return 0.0
        limit = min(limit, credit.limit)
    # The provider may already count some ongoing usage. Reserving the full open attempt
    # on top of this balance is intentionally conservative.
    left = limit - max(ledger.settled_month(target.name), credit.used)
    return max(0.0, min(left, target.daily_budget - ledger.settled_day(target.name)))


def headroom(ledger: Ledger, target: CloudTarget, credit: Credit | None = None,
             claimed: float = 0.0, health: str | None = None) -> float:
    """Dollars left on `target` this month: its budget, less what is already settled and what
    running attempts have already promised, and less `claimed` — what jobs waiting on it that
    the ledger cannot see yet will need. Never negative — an overspent account has no headroom,
    and how far past the line it went is not a number any caller here can use.

    `credit` is the provider's own figure for the account, where it has one: an account it says
    is past its free allowance has no headroom at all, whatever the ledger thinks.

    `health` is the account's `Provider.health()`: an account that refuses every launch has no
    usable money, whatever its balance says, so anything but None is no headroom at all."""
    if health is not None:
        return 0.0
    if target.credits_only:
        return max(0.0, credit_budget(ledger, target, credit) - ledger.committed(target.name) - claimed)
    used = ledger.settled_month(target.name) + ledger.committed(target.name)
    if credit is not None:
        if credit.exhausted:
            return 0.0
        # The provider counts what pasar could not see — an image build, somebody else's job on
        # the same account. pasar counts what has been promised but not yet billed. Neither is a
        # superset of the other, so the larger of the two is the only safe figure. They are
        # compared, never added, because they are two views of one cycle that need not even be
        # the same window: Modal's is the UTC calendar month, the ledger's the local one, and
        # another provider may bill on a cycle of its own.
        used = max(used, credit.used)
    # `claimed` is money for jobs that have not launched, so neither view has seen it yet: it
    # is added to whichever of the two is larger.
    return max(0.0, target.monthly_budget - used - claimed)


def choose(members: list[CloudTarget], ledger: Ledger, need: float | Callable[[CloudTarget], float],
           running: Callable[[str], int], credit: CreditOf = _no_credit,
           claimed: Mapping[str, float] | None = None,
           health: HealthOf = _healthy) -> CloudTarget | None:
    """Return an account that can cover the run or None if none can.
    Credit-only groups check daily and monthly budgets and use the supplied rotation order.
    Other groups check monthly headroom here and both budgets at launch.

    Packing rather than spreading: each account has its own image cache and its own volumes, so
    a job moved to a fresh account pays a fresh environment build out of credit meant for
    compute, and a job that pauses can only ever resume on the account that holds its
    checkpoint. Concentrating the work keeps both of those cheap.

    `running` must return an int for every member of `members`, not just the ones it expects to
    matter — `choose` calls it on every account that still fits before it can know which of them
    a free slot will decide between.

    `credit` gives the provider's own figure for each account (see `headroom`), and `claimed`
    dollars per account already spoken for by jobs waiting on it (see `headroom`).

    `health` is each account's `Provider.health()` by name; an account it has a reason for is
    never chosen, however much it has left.
    """
    claimed = claimed or {}

    def left(t: CloudTarget) -> float:
        return headroom(ledger, t, credit(t.name), claimed.get(t.name, 0.0))

    def enough(t: CloudTarget) -> bool:
        cost = need(t) if callable(need) else need
        return (not t.credits_only or cost > 0) and left(t) >= cost

    fits = [t for t in members if health(t.name) is None and enough(t)]
    if not fits:
        return None
    free = [t for t in fits if running(t.name) < t.max_running]
    if all(t.credits_only for t in members):
        # The caller starts the list after the last successful submission.
        return (free or fits)[0]
    # Least headroom first; `members` order breaks a tie, because a choice that moves with
    # dictionary ordering is one nobody can reproduce from a bug report.
    return min(free or fits, key=lambda t: (left(t), members.index(t)))


@dataclass(frozen=True)
class Shortfall:
    name: str
    owner: str
    left: float
    budget: float
    unusable: str | None = None  # why it refuses every launch, if it does: see `headroom`


def shortfall(members: list[CloudTarget], ledger: Ledger, credit: CreditOf = _no_credit,
              health: HealthOf = _healthy) -> list[Shortfall]:
    """What every account has left, for the message a person reads when none of them is enough
    — and, for an account refusing to launch, why, since that is fixed by somebody doing
    something quite different from topping up credit."""
    rows = []
    for t in members:
        why = health(t.name)
        rows.append(Shortfall(t.name, t.owner, headroom(ledger, t, credit(t.name), health=why),
                              t.monthly_budget, why))
    return rows
