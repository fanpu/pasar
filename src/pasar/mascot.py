"""Mascot images: which file to show for each machine state, custom images first."""

import json
import re
from pathlib import Path

STATES = ("idle", "happy", "start", "busy", "waiting", "sweat", "hot", "oom",
          "failed", "preempted", "done", "thinking", "hmm", "confused")
# "peek" isn't a machine state — it's the optional corner-peek image — but it shares the same
# `name.ext` / `name-2.ext` variant naming, so it resolves through the same filename regex and
# the same `/mascot/{filename}` route as the state art.
PEEK = "peek"
BUILTIN_DIR = Path(__file__).parent / "mascot"
_NAME = re.compile(rf"^({'|'.join((*STATES, PEEK))})(?:-([0-9]{{1,3}}))?\.(png|svg|webp|gif)$")

# Per-job sprites: never built-in, and named `<kind>-<state>[-N].ext` rather than `<state>.ext`,
# so they live in their own filename shape and their own `jobs/` subfolder of the mascot dir.
JOB_KINDS = ("local", "cloud")
JOB_STATES = ("running", "starting", "queued", "awaiting", "over", "stopping", "preempted",
              "paused", "completed", "failed", "cancelled", "idle")
_JOB_NAME = re.compile(
    rf"^({'|'.join(JOB_KINDS)})-({'|'.join(JOB_STATES)})(?:-([0-9]{{1,3}}))?\.(png|svg|webp|gif)$"
)
_SHEET_NAME = re.compile(r"sheet-[0-9]{1,3}\.(?:png|webp)")
_SHEET_STATES = set(STATES) | {f"{k}-{s}" for k in JOB_KINDS for s in JOB_STATES}


def _sheets(custom_dir: Path) -> tuple[dict[str, list[str]], set[str]]:
    """Return ordered frame URLs and the sheet files that may be served."""
    frames: dict[str, list[str]] = {}
    files: set[str] = set()
    try:
        sheets = json.loads((custom_dir / "sheets.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return frames, files
    if not isinstance(sheets, list):
        return frames, files
    for sheet in sheets:
        if not isinstance(sheet, dict):
            continue
        name, states = sheet.get("file"), sheet.get("states")
        cols, rows = sheet.get("cols"), sheet.get("rows")
        if not isinstance(name, str) or not _SHEET_NAME.fullmatch(name):
            continue
        if not isinstance(states, dict) or not all(type(n) is int and n > 0 for n in (cols, rows)):
            continue
        path = custom_dir / name
        try:
            if path.is_symlink() or not path.is_file():
                continue
        except OSError:
            continue
        for state, indices in states.items():
            if state not in _SHEET_STATES or not isinstance(indices, list):
                continue
            for index in indices:
                if type(index) is int and 0 <= index < cols * rows:
                    frames.setdefault(state, []).append(f"/mascot/{name}#grid={cols},{rows},{index}")
                    files.add(name)
    return frames, files


def _files(d: Path) -> list[str]:
    try:
        return [p.name for p in d.iterdir() if p.is_file()]
    except OSError:
        return []


def _scan(d: Path) -> dict[str, list[str]]:
    """Image names in `d` per state, variants in order (`done.png`, `done-2.png`, …)."""
    found: dict[str, list[tuple[int, str]]] = {}
    for name in _files(d):
        m = _NAME.match(name)
        if m:
            found.setdefault(m.group(1), []).append((int(m.group(2) or 1), name))
    return {state: [n for _, n in sorted(names)] for state, names in found.items()}


def manifest(custom_dir: Path) -> dict[str, list[str]]:
    custom = _scan(custom_dir)
    frames, _ = _sheets(custom_dir)
    builtin = _scan(BUILTIN_DIR)
    out = {}
    for state in STATES:
        if state in custom:
            out[state] = [f"/mascot/{n}" for n in custom[state]]
        elif state in frames:
            out[state] = frames[state]
        else:
            out[state] = [f"/mascot/builtin/{n}" for n in builtin.get(state, [])]
    # The peek image is only ever the user's own file — there is no built-in fallback, so unlike
    # the states above `builtin` is never consulted. When variants exist (`peek.png`,
    # `peek-2.png`, …) only the first is shown.
    peek = custom.get(PEEK, [])
    out[PEEK] = [f"/mascot/{peek[0]}"] if peek else []
    out["jobs"] = _job_manifest(custom_dir, frames)
    return out


def _scan_jobs(d: Path) -> dict[str, dict[str, list[str]]]:
    """Image names in `d` (a mascot dir's `jobs/` subfolder) per kind and state, variants in
    order, e.g. `{"local": {"running": ["local-running.png", "local-running-2.png"]}}`."""
    found: dict[tuple[str, str], list[tuple[int, str]]] = {}
    for name in _files(d):
        m = _JOB_NAME.match(name)
        if m:
            kind, state, variant, _ext = m.groups()
            found.setdefault((kind, state), []).append((int(variant or 1), name))
    out: dict[str, dict[str, list[str]]] = {kind: {} for kind in JOB_KINDS}
    for (kind, state), names in found.items():
        out[kind][state] = [n for _, n in sorted(names)]
    return out


def job_manifest(custom_dir: Path) -> dict[str, dict[str, list[str]]]:
    """Per-job sprites: custom only (there is no built-in art), empty when the user has none."""
    frames, _ = _sheets(custom_dir)
    return _job_manifest(custom_dir, frames)


def _job_manifest(custom_dir: Path, frames: dict[str, list[str]]) -> dict[str, dict[str, list[str]]]:
    scanned = _scan_jobs(custom_dir / "jobs")
    out = {
        kind: {state: [f"/mascot/jobs/{n}" for n in names] for state, names in states.items()}
        for kind, states in scanned.items()
    }
    for kind in JOB_KINDS:
        for state in JOB_STATES:
            if urls := frames.get(f"{kind}-{state}"):
                out[kind].setdefault(state, urls)
    return out


def _resolve(d: Path, filename: str) -> Path | None:
    if not _NAME.match(filename):
        return None
    path = d / filename
    return path if path.is_file() else None


def resolve(custom_dir: Path, filename: str) -> Path | None:
    if _SHEET_NAME.fullmatch(filename):
        _, files = _sheets(custom_dir)
        return custom_dir / filename if filename in files else None
    return _resolve(custom_dir, filename)


def resolve_builtin(filename: str) -> Path | None:
    return _resolve(BUILTIN_DIR, filename)


def resolve_job(custom_dir: Path, filename: str) -> Path | None:
    if not _JOB_NAME.match(filename):
        return None
    path = custom_dir / "jobs" / filename
    return path if path.is_file() else None
