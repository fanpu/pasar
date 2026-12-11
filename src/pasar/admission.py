"""Serialize admission decisions in a shared, host-local queue directory."""

from __future__ import annotations

import fcntl
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol, TypeVar


class Lease(Protocol):
    def release(self) -> None: ...


_Lease = TypeVar("_Lease", bound=Lease)


@contextmanager
def allocation_lock(directory: Path) -> Iterator[None]:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / "allocate.lock").open("a+") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def admit(
    directory: Path,
    *,
    waiter_path: Path | None,
    first_eligible: Callable[[], Path | None],
    claim: Callable[[], _Lease | None],
    renew: Callable[[], None] | None = None,
    on_acquired: Callable[[], None] | None = None,
) -> _Lease | None:
    """Renew, check queue order, claim a lease and consume the ticket under one lock.

    The caller owns ticket storage and lease implementation. ``claim`` returns None when
    capacity is unavailable. Use a separate directory for each independent queue.
    """
    with allocation_lock(directory):
        if renew is not None:
            renew()
        if first_eligible() != waiter_path:
            return None
        lease = claim()
        if lease is not None and on_acquired is not None:
            try:
                on_acquired()
            except BaseException:
                lease.release()
                raise
        return lease
