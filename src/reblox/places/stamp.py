"""world.json: which world a snapshot was taken in, and how much of it was read. A value that was
not seen is written as unread, never guessed or carried over."""
from __future__ import annotations

import json

from . import logfile

FORMAT = 1
SUFFIX = ".world.json"
MIN_READ = 0.95          # share of wanted bytes below which a capture is partial


def _id(value, name: str, confirmed, why: str) -> dict:
    if value is None:
        return {"value": None, "unread": why}
    return {"value": value, "source": "log+memory" if name in confirmed else "log"}


def _complete(cov: dict | None) -> bool:
    if not cov or cov.get("stopped_early") or not cov.get("bytes_wanted"):
        return False
    return cov.get("bytes_read", 0) >= MIN_READ * cov["bytes_wanted"]


def from_world(world, *, client_version=None, coverage=None, mixed=False, confirmed=()) -> dict:
    """Stamp for a logfile.World (None: no world seen)."""
    why = "no join seen in the log"
    return {
        "format": FORMAT,
        "client_version": client_version,
        "place_id": _id(world and world.place, "place_id", confirmed, why),
        "universe_id": _id(world and world.universe, "universe_id", confirmed,
                           "no universe line for this join" if world else why),
        "job_id": _id(world and world.job, "job_id", confirmed, why),
        "place_version": _id(None, "place_version", confirmed, "not in the log"),
        "arrived_by": world.arrived_by if world else None,
        "complete": _complete(coverage),
        "mixed": bool(mixed),
        "coverage": coverage,
    }


def from_events(events, **kw) -> dict:
    return from_world(logfile.current(events), **kw)


def beside(snapshot: str) -> str:
    return snapshot + SUFFIX


def write(path: str, stamp: dict) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(stamp, f, indent=1)


def read(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) and d.get("format") == FORMAT else None


def read_beside(snapshot: str) -> dict | None:
    """The stamp of a snapshot, only from its own sidecar file."""
    return read(beside(snapshot))
