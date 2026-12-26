"""The project folder every command shares.

    PROJECT/project.json                      places, and which place is the main one
    PROJECT/places/<place id>/capture.readump  + .world.json: the memory, and which world it was
    PROJECT/places/<place id>/engine/         layout.json (object layout), reflect.json, index.json
    PROJECT/places/<place id>/scripts/        every script the client was sent, whole
    PROJECT/places/<place id>/held/           what running scripts held (`dump`)
    PROJECT/places/<place id>/<stage>/        output of any other stage
    PROJECT/places/<place id>/evidence.jsonl  one record per finished stage
    PROJECT/properties/                       where the engine keeps each property (per client version)
    PROJECT/jobs/<id>/                        long commands started through the MCP server
    PROJECT/rebuild/<place id>/               the Studio project made from that place

A stage is done only when its record says so and names the capture it used: a new capture makes every older
result stale instead of silently mixing two visits."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import time

FORMAT = 1


def _load(path: str, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except ValueError as e:
        raise ValueError(f"{path} is damaged: {e}") from None


def part_of(path: str, key: str):
    """What a JSON file holds under a key; ValueError when it is another kind of file."""
    with open(path, encoding="utf-8"):      # a missing file is told as one
        d = _load(path, None)
    if not isinstance(d, dict) or key not in d:
        raise ValueError(f"{path} has no {key!r}: not the file this needs")
    return d[key]


def _store(path: str, value) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".part", "w", encoding="utf-8") as f:
        json.dump(value, f, indent=1)
    os.replace(path + ".part", path)


def emptied(path: str) -> str:
    """The folder with nothing of an earlier run in it. OSError if a file stays, which would pass for a new one."""
    for wait in (0, 0.2, 0.5, 1):       # a virus scanner or a closing program holds a file for a moment
        time.sleep(wait)
        shutil.rmtree(path, ignore_errors=True)
        # an empty folder may stay: a program that watches it keeps it open. One that cannot be read may hold anything
        hidden: list[str] = []
        left = next((os.path.join(d, f) for d, _, files in os.walk(path, onerror=lambda e: hidden.append(e.filename)) for f in files),
                    None) or next((d for d in hidden if os.path.lexists(d)), None)
        if not left:
            os.makedirs(path, exist_ok=True)
            return path
    raise OSError(f"{left} is from an earlier run and could not be deleted; close the program that uses it and run this again")


class Place:
    def __init__(self, project: "Project", place_id: int):
        self.project, self.id = project, int(place_id)
        self.dir = os.path.join(project.dir, "places", str(self.id))

    def path(self, *parts: str) -> str:
        return os.path.join(self.dir, *parts)

    @property
    def capture(self) -> str:
        return self.path("capture.readump")

    @property
    def layout(self) -> str:
        return self.path("engine", "layout.json")

    @property
    def rebuild(self) -> str:
        return os.path.join(self.project.dir, "rebuild", str(self.id))

    def capture_id(self) -> str | None:
        """Short name of the capture in use: changes with every new capture, costs no full read."""
        try:
            st = os.stat(self.capture)
        except FileNotFoundError:
            return None
        return hashlib.sha256(f"{st.st_size}:{st.st_mtime_ns}".encode()).hexdigest()[:16]

    def open(self):
        """The capture as a memory source."""
        from ..proc.source import DumpFile
        return DumpFile(self.capture)

    def record(self, stage: str, *, ok: bool, counts: dict | None = None, files: list[str] | None = None,
               limits: list[str] | None = None, checks: dict | None = None, seconds: float | None = None,
               capture: str | None = None) -> dict:
        """Append one evidence record. `counts`: what was read. `checks`: what was compared with what, and how
        it came out. `limits`: what this result does not show. Files are stored relative to the place.
        `capture`: the id of the capture the stage read, when it was taken before a long run."""
        r = {"stage": stage, "ok": bool(ok), "capture": capture or self.capture_id(),
             "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "seconds": seconds,
             "counts": counts or {}, "checks": checks or {}, "limits": limits or [],
             "files": [os.path.relpath(f, self.dir).replace(os.sep, "/") for f in files or []]}
        os.makedirs(self.dir, exist_ok=True)
        with open(self.path("evidence.jsonl"), "a+b") as f:
            # a cut-off write left half a line: this record must not be joined to it
            if f.seek(0, os.SEEK_END):
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b"\n":
                    f.write(b"\n")
            f.write((json.dumps(r) + "\n").encode())
        return r

    def evidence(self) -> dict[str, dict]:
        """The latest record of each stage, with `stale` true when it used another capture."""
        out: dict[str, dict] = {}
        try:
            with open(self.path("evidence.jsonl"), encoding="utf-8") as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except ValueError:      # a write that was cut off
                        continue
                    out[r["stage"]] = r
        except FileNotFoundError:
            return {}
        now = self.capture_id()
        for r in out.values():
            r["stale"] = r["capture"] != now
        return out

    def done(self, stage: str) -> bool:
        r = self.evidence().get(stage)
        return bool(r and r["ok"] and not r["stale"])

    def failed(self, stage: str, why) -> None:
        """Record a run that ended in an error: files an earlier run left are then no longer used."""
        try:
            self.record(stage, ok=False, checks={"reason": str(why)})
        except OSError:         # no capture yet: nothing to record it for
            pass

    def started(self, stage: str) -> str | None:
        """Call before a stage touches its files: a run that is cut off must not leave an older "ok" standing. Gives
        the id of the capture the run reads, for its `record`."""
        self.failed(stage, "started, not finished")
        return self.capture_id()

    def unusable(self, stage: str) -> str | None:
        """Why the files of a stage must not be used; None when they may be, also when nothing was recorded."""
        r = self.evidence().get(stage)
        if r is None:
            return None
        if r["stale"]:
            return "made from another capture"
        return None if r["ok"] or r["checks"].get("partial") else "its last run failed"


class Project:
    def __init__(self, path: str):
        self.dir = os.path.abspath(path)
        self.file = os.path.join(self.dir, "project.json")
        self.data = _load(self.file, {"format": FORMAT, "main": None, "places": {}})
        if not isinstance(self.data, dict):
            raise ValueError(f"{self.file} is damaged: no project in it")
        if self.data.get("format") != FORMAT:
            raise ValueError(f"{self.file}: made by another version of this tool")

    def add(self, place_id: int, **facts) -> Place:
        """Register a place; the first one becomes the main one until `main` is set otherwise."""
        self.data["places"].setdefault(str(int(place_id)), {}).update(facts)
        self.data["main"] = self.data["main"] or int(place_id)
        _store(self.file, self.data)
        return Place(self, place_id)

    def place(self, place_id: int | None = None) -> Place:
        """A registered place; without an id the main one. LookupError if there is none."""
        pid = place_id or self.data["main"]
        if not pid or str(pid) not in self.data["places"]:
            known = ", ".join(self.data["places"]) or "none"
            raise LookupError(f"no place{f' {pid}' if pid else ''} in {self.dir} (known: {known}); run `capture` first")
        return Place(self, pid)

    def places(self) -> list[Place]:
        return [Place(self, p) for p in self.data["places"]]
