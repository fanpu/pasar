"""Modal spend per account and project, from a usage tracker's cache file (PASAR_SPEND_FILE).

Pasar never calls a billing API. It reads the file again only when it changes.
PASAR_SPEND_LINK is the tracker page the dashboard links to.
"""

from __future__ import annotations

import calendar
import json
import math
import os
import time
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path

STALE_AFTER_S = 1800


def _money(value) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _projects(accounts: list[dict], month: str, as_of: float) -> list[dict]:
    """Sum optional project_daily[project][YYYY-MM-DD] metered USD across workspaces.

    The report omits days without charges. Fill those gaps through the snapshot's
    UTC date, leaving future days and charges without a project off the chart.
    """
    try:
        start = date.fromisoformat(f"{month}-01")
    except ValueError:
        return []
    today = datetime.fromtimestamp(as_of, UTC).date()
    days = min((today - start).days + 1, calendar.monthrange(start.year, start.month)[1])
    if days <= 0:
        return []
    totals: dict[str, list[float]] = {}
    for account in accounts:
        projects = account.get("project_daily")
        if account.get("error") or not isinstance(projects, dict):
            continue
        for name, daily in projects.items():
            if not name or not isinstance(daily, dict):
                continue
            for day, amount in daily.items():
                try:
                    i = (date.fromisoformat(day) - start).days
                except (TypeError, ValueError):
                    continue
                cost = _money(amount)
                if 0 <= i < days and cost is not None and math.isfinite(cost) and cost > 0:
                    totals.setdefault(name, [0.0] * days)[i] += cost
    return [
        {"name": name, "daily": [round(cost, 6) for cost in series]}
        for name, series in sorted(totals.items(), key=lambda x: (-sum(x[1]), x[0]))
    ]


def parse(payload: dict) -> dict:
    """Accounts by workspace, so profiles of one workspace are counted once. A tracker error
    text is not passed on, only that the account could not be read."""
    groups: dict[str, dict] = {}
    workspaces = []
    for account in payload["accounts"]:
        name = str(account["name"])
        key = str(account.get("workspace") or name)
        if key in groups:
            groups[key]["aliases"].append(name)
            continue
        workspaces.append(account)
        groups[key] = {"name": name, "aliases": [], "error": bool(account.get("error")),
                       **{field: _money(account.get(field))
                          for field in ("metered", "billed", "credits_used", "credits_spend_limit")}}
    month = str(payload["month"])
    as_of = datetime.fromisoformat(payload["fetched_at"]).timestamp()
    return {"month": month, "as_of": as_of, "accounts": list(groups.values()),
            "projects": _projects(workspaces, month, as_of)}


class Spend:
    def __init__(self, clock: Callable[[], float] = time.time):
        self._clock = clock
        self._key: tuple | None = None
        self._last: dict | None = None

    def view(self) -> dict | None:
        """The file's accounts with "fresh", "stale" or "unknown"; None when not configured."""
        path = os.environ.get("PASAR_SPEND_FILE")
        if not path:
            return None
        link = os.environ.get("PASAR_SPEND_LINK") or None
        try:
            stat = os.stat(path)
            if (key := (path, stat.st_mtime_ns, stat.st_size)) != self._key:
                self._last, self._key = parse(json.loads(Path(path).read_text())), key
            readable = True
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            readable = False
        if self._last is None:
            return {"status": "unknown", "link": link, "month": None, "as_of": None, "accounts": [], "projects": []}
        stale = not readable or self._clock() - self._last["as_of"] > STALE_AFTER_S
        return {**self._last, "status": "stale" if stale else "fresh", "link": link}
