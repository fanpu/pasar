"""One running-job cap per Modal account, shared by every launcher on this host.

Profiles in ~/.modal.toml that carry the same token_id are one account, so they share one queue
directory. The directory is named by a salted digest of the token_id: the token never reaches
the filesystem, and neither does anything that could be reversed into it.

Leases and tickets follow `pasar.cpu`: an flock on ``slot-N.lock`` holding a JSON label, and a
locked ticket file in ``waiting/`` per waiter, oldest first. A lease lasts as long as the file
descriptor it holds, so a launcher that restarts must take leases again for runs that are still
going before it starts new ones.
"""

from __future__ import annotations

import hashlib
import os
import tomllib
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

from pasar import cpu
from pasar.cloud.modal_profile import config_path, credentials

LIMIT = 10
_SALT = b"pasar-modal-account-v1\0"

Slot = cpu.Slot


@dataclass(frozen=True)
class Account:
    key: str
    profiles: list[str]  # in file order; empty for an environment-only default
    targets: list[str] = field(default_factory=list)


def account_key(token_id: str) -> str:
    return hashlib.sha256(_SALT + token_id.encode()).hexdigest()[:16]


def state_directory() -> Path:
    state_home = os.environ.get("XDG_STATE_HOME")
    return (Path(state_home) if state_home else Path.home() / ".local/state") / "pasar/modal"


def _profiles() -> dict:
    try:
        config = tomllib.loads(config_path().read_text())
    except (OSError, ValueError):
        return {}
    return {name: section for name, section in config.items() if isinstance(section, dict)}


def default_profile(profiles: dict | None = None) -> str:
    """The profile the Modal SDK uses when none is named: MODAL_PROFILE, the active one, or the
    only one."""
    if name := os.environ.get("MODAL_PROFILE"):
        return name
    if profiles is None:
        profiles = _profiles()
    active = [name for name, section in profiles.items() if section.get("active")]
    if len(active) == 1:
        return active[0]
    if len(profiles) == 1:
        return next(iter(profiles))
    raise KeyError(f"no active Modal profile in {config_path()}")


def directory(profile: str | None) -> Path:
    """The queue directory for the account behind ``profile``, or the default profile."""
    if not profile and (token_id := os.environ.get("MODAL_TOKEN_ID")):
        return state_directory() / account_key(token_id)
    token_id, _ = credentials(profile or default_profile())
    return state_directory() / account_key(token_id)


def accounts(target_profiles: Mapping[str, str] | None = None) -> list[Account]:
    """Group profiles and configured Modal targets by account, even when the queue is idle."""
    profiles = _profiles()
    grouped: dict[str, Account] = {}
    keys: dict[str, str] = {}
    for name, section in profiles.items():
        token_id = section.get("token_id")
        if token_id:
            key = account_key(str(token_id))
            grouped.setdefault(key, Account(key, [])).profiles.append(name)
            if section.get("token_secret"):
                keys[name] = key

    # Match directory(None) using the same file snapshot as the named profiles.
    if target_profiles and "" in target_profiles.values():
        if token_id := os.environ.get("MODAL_TOKEN_ID"):
            keys[""] = account_key(token_id)
        else:
            try:
                keys[""] = keys[default_profile(profiles)]
            except KeyError:
                pass  # No usable default. Named targets still resolve independently.
    for target, profile in (target_profiles or {}).items():
        if isinstance(profile, str) and profile in keys:
            key = keys[profile]
            grouped.setdefault(key, Account(key, [])).targets.append(target)
    return list(grouped.values())


def first_eligible(directory: Path) -> Path | None:
    """The oldest live ticket, removing tickets whose owner has gone."""
    with closing(cpu._waiting(directory, cleanup=True)) as waiters:
        return next((path for path, _, _ in waiters), None)


def ticket(directory: Path, label: dict):
    """A place in the account's queue. Call ``renew()`` at least every few seconds while
    waiting and ``release()`` when no longer waiting."""
    return cpu._Ticket(directory, LIMIT, label)


def try_acquire(
    directory: Path,
    label: dict,
    *,
    waiter_path: Path | None,
    first_eligible: Callable[[], Path | None],
    renew: Callable[[], None] | None = None,
    on_acquired: Callable[[], None] | None = None,
) -> Slot | None:
    """Take one of the account's ``LIMIT`` leases if one is free and the caller is next.

    ``first_eligible`` returns the ticket that is next in line, or None to admit a caller with
    no ticket. Pass ``lambda: None`` with ``waiter_path=None`` to retake a lease for a run that
    is already going, ahead of any waiter. Labels shown to others: name, project, source, since.
    """
    return cpu.try_acquire(
        directory, LIMIT, label, waiter_path=waiter_path,
        first_eligible=lambda _held: first_eligible(), renew=renew, on_acquired=on_acquired,
    )


def status(directory: Path) -> dict:
    """Held leases and live tickets, oldest ticket first."""
    return cpu.status(directory)
