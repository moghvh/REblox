"""The client's own log says which world it is in. Only job, place, universe, time and event kind
are kept: the log also holds the user's id, addresses and tickets, so no line leaves this module."""
from __future__ import annotations

import os
import re
from calendar import timegm
from dataclasses import dataclass
from datetime import datetime

# A real log line starts with a timestamp; game print() text comes after the tag, never right at it.
_HEAD = r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z),[^\[]*"
_PATTERNS = [(kind, re.compile(_HEAD + body)) for kind, body in (
    ("join", r"\[FLog::Output\] ! Joining game '([0-9a-fA-F-]{36})' place (\d+) at "),
    ("universe", r"\[FLog::GameJoinLoadTime\] Report game_join_loadtime: placeid:(\d+),.*?\buniverseid:(\d+)"),
    ("teleported", r"\[FLog::SessionTransitionFSM\] Teleported\."),
    ("launch", r"\[FLog::SingleSurfaceApp\] launchUGCGameInternal"),
    ("leave", r"\[FLog::SingleSurfaceApp\] leaveUGCGameInternal"),
)]
_NAME = re.compile(r"^(\d+(?:\.\d+)+)_(\d{8}T\d{6})Z_Player_[0-9A-Za-z]+_last\.log$")


@dataclass
class Event:
    kind: str                       # join | universe | teleported | launch | leave
    time: float                     # unix seconds
    job: str | None = None
    place: int | None = None
    universe: int | None = None


@dataclass
class World:
    job: str
    place: int
    time: float
    arrived_by: str                 # join | teleport
    universe: int | None = None
    left: bool = False


def parse(lines) -> list[Event]:
    out = []
    for text in lines:
        for kind, pattern in _PATTERNS:
            m = pattern.match(text)
            if not m:
                continue
            try:
                e = Event(kind, datetime.fromisoformat(m[1].replace("Z", "+00:00")).timestamp())
            except ValueError:
                break
            if kind == "join":
                e.job, e.place = m[2], int(m[3])
            elif kind == "universe":
                e.place, e.universe = int(m[2]), int(m[3])
            out.append(e)
            break
    return out


def worlds(events) -> list[World]:
    """Every join in order. A universe line counts only for the join it follows, same place."""
    out: list[World] = []
    teleported = False
    for e in events:
        last = out[-1] if out else None
        if e.kind == "join":
            how = "teleport" if teleported or (last and not last.left) else "join"
            if last:
                last.left = True
            out.append(World(e.job, e.place, e.time, how))
            teleported = False
        elif e.kind == "universe":
            if last and last.universe is None and last.place == e.place:
                last.universe = e.universe
        elif e.kind == "teleported":
            teleported = True
        else:                       # launch or leave: the client is no longer known to be there
            if last and (e.kind == "leave" or not last.left):
                last.left = True
            if e.kind == "leave":
                teleported = False
    return out


def current(events) -> World | None:
    """The world the client is in, or None after it left."""
    w = worlds(events)
    return w[-1] if w and not w[-1].left else None


def client_version(path: str | None) -> str | None:
    m = _NAME.match(os.path.basename(path or ""))
    return m[1] if m else None


def find_log(process_start: float | None, log: str | None = None) -> str | None:
    """The player log started by the process that began at `process_start` (unix seconds)."""
    if log:
        return log
    base = os.environ.get("LOCALAPPDATA")
    if not base or process_start is None:
        return None
    folder = os.path.join(base, "Roblox", "logs")
    try:
        names = os.listdir(folder)
    except OSError:
        return None
    near = []
    for name in names:
        m = _NAME.match(name)
        if not m:
            continue
        late = timegm(datetime.strptime(m[2], "%Y%m%dT%H%M%S").timetuple()) - process_start
        if -10 <= late <= 120:
            near.append((abs(late), name))
    return os.path.join(folder, min(near)[1]) if near else None


def tail(path: str, pos: int = 0) -> tuple[list[str], int]:
    """Whole lines written after byte `pos`, and the position to pass next time."""
    try:
        with open(path, "rb") as f:
            if f.seek(0, os.SEEK_END) < pos:
                pos = 0                     # the file was replaced
            f.seek(pos)
            data = f.read()
    except OSError:
        return [], pos
    end = data.rfind(b"\n") + 1
    return data[:end].decode("utf-8", errors="replace").splitlines(), pos + end
