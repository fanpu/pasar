"""Daemon settings from ~/.config/pasar/config.toml."""

import os
import re
import socket
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from urllib.parse import urlsplit

from pasar.units import GiB, parse_duration, parse_size

DEFAULT_ADDRESS = "127.0.0.1:8750"

_SIZE_KEYS = {"system_reserve", "mem_margin_min", "log_retention_size", "pull_min_free",
              "pull_max"}
_DURATION_KEYS = {"default_grace", "pressure_sustain"}


@dataclass
class CloudTarget:
    """Cloud provider target; budget.daily or budget.monthly gates whether it can be used."""
    name: str
    provider: str
    daily_budget: float
    monthly_budget: float
    profile: str = ""
    # Hugging Face only: the user or organization whose Jobs, bucket and credits this target
    # uses. Empty means the account the token belongs to.
    namespace: str = ""
    # Hugging Face only: the prepaid credit the account started with, so spend can be shown as
    # this less the balance. 0 means unknown, and the balance alone is shown as what is left.
    starting_credit: float = 0.0
    owner: str = ""
    group: str = ""
    max_running: int = 2
    timeout_factor: float = 1.5
    max_runtime: int = 86400          # seconds; Modal's own ceiling
    approval_ttl: int = 86400
    env_passthrough: list[str] = field(default_factory=list)
    volumes: dict[str, str] = field(default_factory=dict)
    bundle_max: int = 256 * 1024 * 1024
    data_max: int = 4 * GiB
    base_image: str = ""
    rates: dict[str, float] = field(default_factory=dict)
    # When the budget says a job is unaffordable, let one through anyway and take the provider's
    # answer as the real one. Off by default: it is only safe where the provider has a spending
    # limit of its own, and where it does not this budget is the only thing between a job and a
    # bill. Turn it on for a target whose provider will refuse a launch it cannot pay for.
    probe_past_budget: bool = False
    # The most one job may spend over its whole life: every attempt, every re-approval after a
    # pause or a reclaim, every extension. `--max-cost` bounds one attempt only, so without this
    # a job paused five times could spend five of them. Config rather than a constant because it
    # is meant to be raised as the jobs earn trust, and only by whoever owns this file.
    max_job_cost: float = 10.0
    # True when `provider` above was never set explicitly and was inherited from `group` instead
    # of falling back to this target's own name. `build_providers` reads this to name the actual
    # fix — set `provider =` on every member of the group — when that inherited name turns out
    # not to be a provider pasar has.
    provider_from_group: bool = False
    # Require a fresh provider balance and reserve the whole attempt against free credit.
    credits_only: bool = False
    # Hugging Face only: bytes the target's bucket may hold, and how much of that one job is
    # expected to fill. A job launches only when its share fits beside what is already stored
    # and what the running jobs may still write. 0 means no limit.
    storage_limit: int = 0
    storage_per_job: int = 0


def _cloud_target(name: str, raw: dict) -> CloudTarget:
    known_keys = {"budget", "provider", "profile", "owner", "group", "max_running",
                  "timeout_factor", "max_runtime", "approval_ttl", "env_passthrough", "volumes",
                  "bundle_max", "data_max", "base_image", "rates", "probe_past_budget",
                  "max_job_cost", "credits_only", "namespace", "starting_credit",
                  "storage_limit", "storage_per_job"}
    unknown = sorted(set(raw) - known_keys)
    if unknown:
        raise ValueError(f"unknown config keys in cloud target {name!r}: {', '.join(unknown)}")

    credits_only = raw.get("credits_only", False)
    if credits_only is not True and credits_only is not False:
        raise ValueError(f"cloud target {name!r} needs a boolean credits_only")
    if credits_only and raw.get("probe_past_budget"):
        raise ValueError(f"cloud target {name!r} cannot combine credits_only and probe_past_budget")

    budget = raw.get("budget") or {}
    if "daily" not in budget and "monthly" not in budget:
        raise ValueError(f"cloud target {name!r} needs budget.daily or budget.monthly before it "
                         "can be used")
    # An account whose whole allowance is a monthly credit has no natural daily slice, so the
    # daily cap defaults to the month's: present, so every existing gate still has a number to
    # compare against, but never the binding one.
    daily_budget = float(budget["daily"]) if "daily" in budget else float(budget["monthly"])
    if daily_budget <= 0:
        raise ValueError(f"cloud target {name!r} budget.daily must be positive, got {daily_budget}")

    monthly_budget = float(budget.get("monthly", daily_budget * 10))
    if monthly_budget <= 0:
        raise ValueError(f"cloud target {name!r} budget.monthly must be positive, got {monthly_budget}")

    max_job_cost = float(raw.get("max_job_cost", 10.0))
    if max_job_cost <= 0:
        raise ValueError(f"cloud target {name!r} max_job_cost must be positive, got {max_job_cost}")

    provider = raw.get("provider") or raw.get("group") or name
    storage_limit = parse_size(raw.get("storage_limit", 0))
    storage_per_job = parse_size(raw.get("storage_per_job", 0))
    if storage_limit or storage_per_job:
        if provider != "hf":
            raise ValueError(f"cloud target {name!r}: storage_limit works only with provider = \"hf\"")
        if not 0 < storage_per_job <= storage_limit:
            raise ValueError(f"cloud target {name!r} needs both storage_limit and storage_per_job, "
                             "with storage_per_job no larger than storage_limit")

    return CloudTarget(
        name=name,
        # A group's members are meant to be interchangeable, so they share one provider by
        # default too: falling back to the target's own name instead would make every ungrouped
        # target its own provider (harmless, since nothing else names it), but would make two
        # grouped targets that both omit `provider =` resolve to two different providers and trip
        # the "group mixes providers" check below on every config that relies on the default.
        provider=provider,
        provider_from_group=not raw.get("provider") and bool(raw.get("group")),
        daily_budget=daily_budget,
        monthly_budget=monthly_budget,
        profile=raw.get("profile", ""),
        namespace=raw.get("namespace", ""),
        starting_credit=float(raw.get("starting_credit", 0.0)),
        # A Modal username already says whose credit this is, which is all `owner` is for; asking
        # for a second, hand-written name only invites one that drifts out of date.
        owner=raw.get("owner") or raw.get("profile") or name,
        group=raw.get("group", ""),
        max_running=int(raw.get("max_running", 2)),
        timeout_factor=float(raw.get("timeout_factor", 1.5)),
        max_runtime=min(parse_duration(raw.get("max_runtime", "24h")), 86400),
        approval_ttl=parse_duration(raw.get("approval_ttl", "24h")),
        env_passthrough=list(raw.get("env_passthrough", [])),
        volumes=dict(raw.get("volumes", {})),
        bundle_max=parse_size(raw.get("bundle_max", "256MiB")),
        data_max=parse_size(raw.get("data_max", "4GiB")),
        base_image=raw.get("base_image", ""),
        rates={k: float(v) for k, v in (raw.get("rates") or {}).items()},
        probe_past_budget=bool(raw.get("probe_past_budget", False)),
        max_job_cost=max_job_cost,
        credits_only=credits_only,
        storage_limit=storage_limit,
        storage_per_job=storage_per_job,
    )


def _short_hostname() -> str:
    return socket.gethostname().split(".")[0].lower()


@dataclass
class ClusterConfig:
    """This machine's name and its peers' base URLs, in config order. No peers is a cluster of
    one, which is how pasard behaves with no `[cluster]` table."""
    name: str = field(default_factory=_short_hostname)
    peers: dict[str, str] = field(default_factory=dict)


_MACHINE_NAME = re.compile(r"[a-z0-9][a-z0-9-]*")


def _cluster(raw: dict) -> ClusterConfig:
    unknown = sorted(set(raw) - {"name", "peers"})
    if unknown:
        raise ValueError(f"unknown config keys in [cluster]: {', '.join(unknown)}")
    name = raw.get("name", _short_hostname())
    # Names appear in URL paths (/api/machines/<name>/...) and job labels like spark·12.
    if not isinstance(name, str) or not _MACHINE_NAME.fullmatch(name):
        raise ValueError(f"cluster.name must use lowercase letters, digits and hyphens, got {name!r}")
    peers = raw.get("peers", {})
    if not isinstance(peers, dict):
        raise ValueError("cluster.peers must be a table of name = URL")  # noqa: TRY004
    for peer, url in peers.items():
        if not _MACHINE_NAME.fullmatch(peer):
            raise ValueError(f"cluster peer name must use lowercase letters, digits and hyphens, got {peer!r}")
        if peer == name:
            raise ValueError(f"cluster peer {peer!r} has this machine's own name")
        parts = urlsplit(url) if isinstance(url, str) else None
        if parts is None or parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(f"cluster peer {peer!r} needs an http:// or https:// URL, got {url!r}")
    return ClusterConfig(name=name, peers=dict(peers))


@dataclass
class Config:
    bind: list[str] = field(default_factory=list)
    system_reserve: int = 16 * GiB
    mem_margin_min: int = 2 * GiB
    mem_margin_frac: float = 0.10
    default_bid: int = 1000
    default_grace: int = 120
    tick: float = 2.0
    pressure_some_avg10: float = 0.10
    pressure_mem_available_frac: float = 0.05
    pressure_sustain: int = 30
    prometheus_url: str | None = None
    grafana_url: str | None = None
    hot_temp_c: float = 85.0
    log_retention_days: int = 30
    log_retention_size: int = 20 * GiB
    mascot_dir: str = ""
    data_dir: str = ""
    pull_dir: str = ""
    # A finished cloud job's results are pulled here whole, however big, so the one guard is the
    # disk itself: an automatic pull that would leave less than this free on the destination
    # filesystem pulls nothing, since filling the disk pasard runs on would take it down too.
    pull_min_free: int = 20 * GiB
    # An optional ceiling on one automatic pull, for anyone who wants one; 0 means no limit.
    pull_max: int = 0
    # How long a finished cloud job's results are left on the provider's volume for a pull to
    # fetch: automatic pulls are retried for this long, and past it whatever nobody pulled is
    # deleted there, since a provider bills for storage by the day. Whole days, at least one.
    cloud_retention_days: int = 3
    allowed_hosts: list[str] = field(default_factory=list)
    clouds: dict[str, CloudTarget] = field(default_factory=dict)
    cluster: ClusterConfig = field(default_factory=ClusterConfig)

    def groups(self) -> dict[str, list[CloudTarget]]:
        """Targets that share a `group`, in config order. A group is what `--on` may name when
        any of its members will do; a target with no group is only reachable by its own name."""
        out: dict[str, list[CloudTarget]] = {}
        for target in self.clouds.values():
            if target.group:
                out.setdefault(target.group, []).append(target)
        return out

    def addresses(self) -> list[str]:
        """Return list of addresses with DEFAULT_ADDRESS first, then bind entries.
        Duplicates are removed while preserving order. The `PASAR_ADDRESS` env var, when set,
        replaces DEFAULT_ADDRESS as the first entry (lets a throwaway daemon run next to a real
        pasard on the default port)."""
        first = os.environ.get("PASAR_ADDRESS") or DEFAULT_ADDRESS
        result = [first]
        seen = {first}
        for addr in self.bind:
            if addr not in seen:
                result.append(addr)
                seen.add(addr)
        return result


def config_dir() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "pasar"


def default_data_dir() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "pasar"


def load_config(path: Path | None = None) -> Config:
    path = path or config_dir() / "config.toml"
    raw = tomllib.loads(path.read_text()) if path.exists() else {}
    clouds_raw = raw.pop("clouds", {})
    cluster_raw = raw.pop("cluster", {})
    known = {f.name for f in fields(Config)}
    unknown = sorted(set(raw) - known)
    if unknown:
        raise ValueError(f"unknown config keys in {path}: {', '.join(unknown)}")
    kwargs = {}
    for key, value in raw.items():
        if key in _SIZE_KEYS:
            value = parse_size(value)
        elif key in _DURATION_KEYS:
            value = parse_duration(value)
        elif key == "tick":
            value = float(parse_duration(value)) if isinstance(value, str) else float(value)
        kwargs[key] = value
    cfg = Config(**kwargs)
    days = cfg.cloud_retention_days
    if type(days) is not int or days <= 0:
        # Checked strictly: a 0 here would delete every finished job's results at the provider
        # before its pull had even been tried.
        raise ValueError(f"cloud_retention_days must be a whole number of days, at least 1, "
                         f"got {days!r}")
    cfg.mascot_dir = cfg.mascot_dir or str(config_dir() / "mascot")
    cfg.data_dir = cfg.data_dir or str(default_data_dir())
    cfg.pull_dir = cfg.pull_dir or str(Path(cfg.data_dir) / "pulls")
    cfg.clouds = {name: _cloud_target(name, t) for name, t in clouds_raw.items()}
    for group, members in cfg.groups().items():
        if group in cfg.clouds:
            raise ValueError(f"group {group!r} has the same name as a cloud target, so `--on "
                             f"{group}` would be ambiguous")
        if len({t.credits_only for t in members}) > 1:
            raise ValueError(f"all targets in group {group!r} must agree on credits_only")
        providers = {t.provider for t in members}
        if len(providers) > 1:
            raise ValueError(f"group {group!r} mixes providers ({', '.join(sorted(providers))}); "
                             "a group's members have to be interchangeable — set provider = on "
                             "each member, or use a group named after the provider they share")
    cfg.cluster = _cluster(cluster_raw)
    # Machines and cloud targets share the namespace `--on` resolves.
    for machine in (cfg.cluster.name, *cfg.cluster.peers):
        if machine in cfg.clouds or machine in cfg.groups():
            raise ValueError(f"machine {machine!r} has the same name as a cloud target or group, "
                             f"so `--on {machine}` would be ambiguous")
    return cfg
