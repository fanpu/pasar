"""Modal spend per account, from a usage tracker's cache file (PASAR_SPEND_FILE).

Pasar never calls a billing API. It reads the file again only when it changes.
PASAR_SPEND_LINK is the tracker page the dashboard links to.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

STALE_AFTER_S = 1800


def _money(value) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def parse(payload: dict) -> dict:
    """Accounts by workspace, so profiles of one workspace are counted once. A tracker error
    text is not passed on, only that the account could not be read."""
    groups: dict[str, dict] = {}
    for account in payload["accounts"]:
        name = str(account["name"])
        key = str(account.get("workspace") or name)
        if key in groups:
            groups[key]["aliases"].append(name)
            continue
        groups[key] = {"name": name, "aliases": [], "error": bool(account.get("error")),
                       **{field: _money(account.get(field))
                          for field in ("metered", "billed", "credits_used", "credits_spend_limit")}}
    return {"month": str(payload["month"]),
            "as_of": datetime.fromisoformat(payload["fetched_at"]).timestamp(),
            "accounts": list(groups.values())}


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
            return {"status": "unknown", "link": link, "month": None, "as_of": None, "accounts": []}
        stale = not readable or self._clock() - self._last["as_of"] > STALE_AFTER_S
        return {**self._last, "status": "stale" if stale else "fresh", "link": link}
