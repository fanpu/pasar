"""Which of several interchangeable accounts a cloud job should go to.

A group's members differ only in whose credit pays, how much of it is left and how busy each one
is, so the choice is about those and nothing else. It is made against the same ledger the budget
gate reads, but only checks the monthly budget — the gate also checks the daily one, so it can
still refuse the account this module picks.
"""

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


def choose(members: list[CloudTarget], ledger: Ledger, need: float,
           load: Callable[[str], int], credit: CreditOf = _no_credit,
           claimed: Mapping[str, float] | None = None,
           health: HealthOf = _healthy) -> CloudTarget | None:
    """The least busy account that can still pay for the whole run, the one with the most
    monthly headroom among equally busy ones, or None if none can pay. Only the monthly budget is
    checked; the launch-time gate also checks the daily one, so it may still refuse the account
    this returns.

    Spreading rather than packing: every account runs at most its `max_running` at once, so a
    job put behind a busy account waits while another sits idle, and the month's spend is
    shared out rather than one account being emptied first. The price is a fresh image build on
    each account a job lands on for the first time.

    `load` is how many jobs each account already has — running and waiting to launch — and is
    weighed against its `max_running`, so an account with a free slot always beats a full one.
    It must return an int for every member of `members`, not just the ones it expects to matter.

    `credit` gives the provider's own figure for each account (see `headroom`), and `claimed`
    dollars per account already spoken for by jobs waiting on it (see `headroom`).

    `health` is each account's `Provider.health()` by name; an account it has a reason for is
    never chosen, however much it has left.
    """
    claimed = claimed or {}

    def left(t: CloudTarget) -> float:
        return headroom(ledger, t, credit(t.name), claimed.get(t.name, 0.0))

    def busy(t: CloudTarget) -> float:
        return load(t.name) / t.max_running if t.max_running > 0 else float("inf")

    fits = [t for t in members if health(t.name) is None and left(t) >= need]
    if not fits:
        return None
    # `members` order breaks a tie, because a choice that moves with dictionary ordering is one
    # nobody can reproduce from a bug report.
    return min(fits, key=lambda t: (busy(t), -left(t), members.index(t)))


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
