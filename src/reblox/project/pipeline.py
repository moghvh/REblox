"""`capture`: from a running client, or a snapshot file, to a filled project folder. The snapshot is written
first; every later stage reads only that file, so the client can leave. A stage that is done for the capture in
use is skipped, and one that fails is recorded with its reason without stopping the stages that do not need it."""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
from functools import cached_property

from ..proc.source import MEM_PRIVATE, DumpFile
from .model import Place, Project

STAGES = ("snapshot", "scripts", "objects", "held", "map", "assets")
SPARE = 1 << 30                 # bytes to leave free beside a new snapshot
_SERVICE = re.compile(r':GetService\("(\w+)"\)')


class Refused(Exception):
    """The snapshot cannot be taken or used; the message says why."""


def _gib(n: int) -> str:
    return f"{n / 2**30:.2f} GiB"


def _write_json(path: str, value) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".part", "w", encoding="utf-8") as f:
        json.dump(value, f, indent=1)
    os.replace(path + ".part", path)


def _fresh(path: str) -> str:
    """An empty stage folder: nothing of an earlier capture stays behind."""
    shutil.rmtree(path, ignore_errors=True)
    os.makedirs(path, exist_ok=True)
    return path


# ---------------------------------------------------------------- snapshot
def stamped_place(snapshot: str) -> int:
    """The place a whole snapshot of one world was taken in; Refused otherwise."""
    from ..places import stamp
    s = stamp.read_beside(snapshot)
    if s is None:
        raise Refused(f"no {stamp.SUFFIX} beside {snapshot}: which place it holds is unknown")
    if s.get("mixed"):
        raise Refused("the capture spans two worlds (the client moved while it was read); take it again")
    if not s.get("complete"):
        c = s.get("coverage") or {}
        raise Refused(f"the capture is partial ({_gib(c.get('bytes_read', 0))} of {_gib(c.get('bytes_wanted', 0))} "
                      "read); take it again and stay in the world until it ends")
    pid = (s.get("place_id") or {}).get("value")
    if not pid:
        raise Refused(f"the stamp names no place ({(s.get('place_id') or {}).get('unread', 'unread')})")
    return int(pid)


def _record_snapshot(place: Place, seconds: float, how: str) -> None:
    from ..places import stamp
    s = stamp.read_beside(place.capture)
    cov = s.get("coverage") or {}
    src = DumpFile(place.capture)
    regions, module = len(src.regions()), src.main_module()
    src.close()
    limits = ["a client holds only what the server has sent it: server scripts and unloaded areas are not there"]
    if not module:
        limits.append("older snapshot format without the client's module pages: class names cannot be derived from it")
    place.record("snapshot", ok=True, seconds=seconds, files=[place.capture, stamp.beside(place.capture)],
                 counts={"bytes": os.path.getsize(place.capture), "regions": regions},
                 checks={"bytes_read": cov.get("bytes_read"), "bytes_wanted": cov.get("bytes_wanted"),
                         "place_id_from": s["place_id"].get("source"), "client_version": s.get("client_version"),
                         "registered": how},
                 limits=limits)


def in_place(place: Place, say, seconds: float = 0.0) -> Place:
    """The capture already lying in the place folder: checked, and recorded if no record says so yet."""
    if stamped_place(place.capture) != place.id:
        raise Refused(f"the capture in {place.dir} is of another place ({stamped_place(place.capture)})")
    place.project.add(place.id)
    if not place.done("snapshot"):
        _record_snapshot(place, seconds, "already in place")
        say(f"snapshot: already in place, registered for place {place.id}")
    else:
        say(f"snapshot: already in place for place {place.id}")
    return place


def from_file(project: Project, source: str, again: bool, say) -> Place:
    """Register a snapshot file: already in place, or hard-linked (else copied on the same disk) into it."""
    from ..places import stamp
    t0 = time.monotonic()
    if not os.path.isfile(source):
        raise Refused(f"no file {source}")
    pid = stamped_place(source)
    place = Place(project, pid)
    if os.path.exists(place.capture) and os.path.samefile(source, place.capture):
        return in_place(place, say, round(time.monotonic() - t0, 1))
    if os.path.exists(place.capture) and not again:
        raise Refused(f"place {pid} already has a capture; --again replaces it")
    os.makedirs(place.dir, exist_ok=True)
    new = place.capture + ".new"
    if os.path.exists(new):
        os.remove(new)
    try:
        os.link(source, new)
        how = "hard link"
    except OSError:
        size, free = os.path.getsize(source), shutil.disk_usage(place.dir).free
        if os.stat(source).st_dev != os.stat(place.dir).st_dev:
            raise Refused(f"{source} is on another disk than the project; put the project on that disk "
                          "(nothing was copied)")
        if free < size + SPARE:
            raise Refused(f"cannot hard-link, and a copy needs {_gib(size)} plus {_gib(SPARE)} spare; "
                          f"{_gib(free)} free")
        shutil.copy2(source, new)
        how = "copy"
    os.replace(new, place.capture)
    shutil.copyfile(stamp.beside(source), stamp.beside(place.capture))
    project.add(pid)
    _record_snapshot(place, round(time.monotonic() - t0, 1), how)
    say(f"snapshot: {how} of {source} for place {pid}")
    return place


def client_place(src, log: str | None) -> int | None:
    """The place the running client's log says it is in now."""
    from ..places import logfile
    path = logfile.find_log(src.started(), log)
    if not path:
        return None
    world = logfile.current(logfile.parse(logfile.tail(path)[0]))
    return world.place if world else None


def from_client(project: Project, src, again: bool, log: str | None, say, expect: int | None = None) -> Place:
    """Snapshot the running client into the project, unless that place already has one and `again` is off."""
    from ..places import stamp
    from ..proc.source import capture
    now = client_place(src, log)
    if expect and now != expect:
        raise Refused(f"the client is in place {now or 'unknown'}, not {expect}; nothing was read")
    if now and not again:
        place = Place(project, now)
        if os.path.exists(place.capture):
            say(f"place {now} already has a capture, using it (--again takes a new one)")
            return in_place(place, say)
    os.makedirs(project.dir, exist_ok=True)
    tmp = os.path.join(project.dir, "incoming.readump")
    if os.path.exists(tmp):
        os.remove(tmp)
    module = src.main_module()
    need = sum(r[1] for r in src.regions()
               if r[3] == MEM_PRIVATE or module and module[0] <= r[0] < module[1])
    free = shutil.disk_usage(project.dir).free
    if free < need + SPARE:
        raise Refused(f"a snapshot needs about {_gib(need)} plus {_gib(SPARE)} spare; {_gib(free)} free on the "
                      "project's disk")
    say(f"snapshot: reading about {_gib(need)} from the client, stay in the world")
    r = capture(src, tmp, [MEM_PRIVATE], log)
    try:
        pid = stamped_place(tmp)
    except Refused as e:
        raise Refused(f"{e} (kept at {tmp}; the next capture removes it)")
    place = project.add(pid)
    if os.path.exists(place.capture) and not again:     # the place was unknown until the snapshot was read
        raise Refused(f"place {pid} already has a capture, which stays as it is (--again replaces it); the new one is "
                      f"at {tmp} until the next capture")
    os.makedirs(place.dir, exist_ok=True)
    os.replace(tmp, place.capture)
    os.replace(stamp.beside(tmp), stamp.beside(place.capture))
    _record_snapshot(place, r["seconds"], "read from the client")
    say(f"snapshot: {_gib(r['bytes'])} in {r['seconds']} s, place {pid}; the client is no longer needed")
    return place


# ---------------------------------------------------------------- stages on the file
class Context:
    """What the stages of one run share: the open capture and what was derived from it once."""

    def __init__(self, place: Place):
        self.place, self.text = place, None
        self._layout = None

    @cached_property
    def src(self) -> DumpFile:
        return self.place.open()

    @cached_property
    def scanned(self):
        from ..bytecode import containers
        return containers.scan(self.src)

    @cached_property
    def truth(self) -> set[str]:
        """Every string constant of the client's scripts: names the engine's tables must show up among."""
        from ..bytecode.live import parse_serialized
        out: set[bytes] = set()
        for d in set(self.scanned[0].values()):
            try:
                out.update(k[1] for p in parse_serialized(d) for k in p["k"] if k[0] == "str")
            except (ValueError, IndexError):
                pass
        return {s.decode("utf-8", "replace") for s in out}

    def services(self) -> set[str]:
        """Service names the decompiled scripts ask for, from this run or from the scripts folder."""
        if self.text is not None:
            return {s for t in self.text.values() for s in _SERVICE.findall(t)}
        out: set[str] = set()
        if self.place.done("scripts"):
            for root, _, files in os.walk(self.place.path("scripts", "whole")):
                for n in files:
                    with open(os.path.join(root, n), encoding="utf-8", errors="replace") as f:
                        out.update(_SERVICE.findall(f.read()))
        return out

    def layout(self) -> dict:
        """engine/layout.json of this capture, derived if the one on disk is not; ValueError when it fails."""
        lay = self._layout = self._layout or self._calibrate()
        if not (lay["ok"] and lay["truth_checked"]):
            raise ValueError(f"engine layout did not pass its checks: {lay['reason'] or 'not checked'}")
        return lay

    def _calibrate(self) -> dict:
        from ..engine.calibrate import calibrate
        from ..graph.layout import identity_mismatch, source_identity
        try:
            with open(self.place.layout, encoding="utf-8") as f:
                doc = json.load(f)
        except (OSError, ValueError):
            doc = {}
        if doc.get("ok") and doc.get("truth_checked") and not identity_mismatch(doc.get("source"),
                                                                                source_identity(self.src)):
            return doc
        services = self.services()
        doc = calibrate(self.src, services=services) if len(services) >= 5 else calibrate(self.src, self.truth)
        _write_json(self.place.layout, doc)
        return doc


def _scripts(c: Context) -> dict:
    from ..bytecode import containers
    blobs, count = c.scanned
    if not blobs:
        raise ValueError("no script containers in this capture")
    out = c.place.path("scripts")
    c.text = containers.decompile(blobs.values())
    limits = ["only scripts the client was sent; server scripts never reach it"]
    named, unnamed, way = [], sorted(set(blobs.values())), {}
    try:
        lay = c.layout()
        args = argparse.Namespace(calibration=None, out=c.place.dir)
        named, unnamed, way = containers.name_or_not(c.src, args, blobs, c.text, lay=lay)
    except ValueError as e:
        limits.append(f"scripts are unnamed: {e}")
    _fresh(out)
    r = containers.write(out, named, unnamed, c.text)
    with open(os.path.join(out, "chunks.jsonl"), encoding="utf-8") as f:
        listed = sum(1 for _ in f)
    if listed < r["distinct"]:
        limits.append(f"scripts/chunks lists {listed} of {r['distinct']} distinct bytecodes (the chunk carver "
                      "rejects the rest); containers.jsonl and whole/ are not affected")
    if r["scripts"] > r["scripts_with_code"]:
        limits.append(f"{r['scripts'] - r['scripts_with_code']} script objects lead to no code")
    if r["decompiled"] < r["distinct"]:
        limits.append(f"{r['distinct'] - r['decompiled']} bytecodes did not decompile")
    if r["overwritten"]:
        limits.append(f"{r['overwritten']} containers without a script look like partly overwritten copies of a readable "
                      "one (overwritten_copy_of in containers.jsonl) and are not counted")
    counts = {k: r[k] for k in ("scripts", "scripts_with_code", "functions", "distinct", "unnamed", "decompiled")}
    return dict(ok=True, counts=counts, limits=limits,
                checks={"containers_unpacked_to_stated_size": count["whole"], "rejected": count["rejected"],
                        "unreadable": count["unreadable"], "routes": way},
                files=[os.path.join(out, "containers.jsonl"), os.path.join(out, "whole"), c.place.layout])


def _objects(c: Context) -> dict:
    """layout.json (where objects keep their fields), reflect.json (classes and properties), index.json."""
    from ..engine import reflect
    from ..worldmap.instances import Index
    lay = c.layout()
    counts, limits, files, ok = {"tree_nodes": lay["checks"].get("nodes")}, [], [c.place.layout], True
    checks = {"layout": lay["checks"].get("pass")}
    idx = Index.scan(c.src, lay["offsets"])
    classes = [v[0] for v in idx.obj.values() if v[0]]
    counts.update(objects=len(idx.obj), objects_with_class=len(classes), classes_seen=len(set(classes)))
    if classes:
        path = c.place.path("engine", "index.json")
        idx.save(path + ".part")
        os.replace(path + ".part", path)
        files.append(path)
        limits.append("index.json is every object in memory, dropped ones too, with its real names "
                      "(player names included): commands redact them on output")
    else:
        ok = False
        limits.append("no index: class names are not in this snapshot; it needs a new one with the module pages")
    descs = reflect.tree_descriptors(c.src, lay)
    if descs is None:
        ok = False
        limits.append("no reflection: no object tree found")
    else:
        doc = reflect.reflect(reflect.Meta(c.src, lay["offsets"]["class_name_in_desc"]), descs, c.truth)
        path = c.place.path("engine", "reflect.json")
        _write_json(path, doc)
        files.append(path)
        counts.update(doc.get("counts") or {})
        if "truth" in doc:
            checks["property_names_in_script_constants"] = doc["truth"]["property_names_in_constants"]
        if not doc["ok"]:
            ok = False
            limits.append(f"reflect.json did not pass its checks: {doc.get('reason')}")
        limits.append("reflect.json covers the classes that have an instance in the tree; where a property is "
                      "stored is not in it (`engine ruler`)")
    return dict(ok=ok, counts=counts, checks=checks, limits=limits, files=files)


def _held(c: Context) -> dict:
    from ..bytecode.dump import dump
    out = _fresh(c.place.path("held"))
    r = dump(c.place.capture, out, log=lambda m: print("  " + m, file=sys.stderr, flush=True))
    lost = r["top_level_functions"] - r["recovered"]
    limits = ["only scripts that had run and still held functions; Roblox's own scripts are left out"]
    if lost:
        limits.append(f"{lost} functions not recovered: {r['not_recovered']}")
    return dict(ok=r["recovered"] > 0, limits=limits,
                counts={k: r[k] for k in ("scripts", "top_level_functions", "recovered", "whole_scripts",
                                          "loaded_functions", "shared_variables")},
                checks={"opcode_heldout_accuracy": round(r["opcode_accuracy"], 5),
                        "matched_functions": r["matched_functions"]},
                files=[os.path.join(out, n) for n in ("report.json", "opcodes.json", "assets.jsonl")] + [r["out"]])


def _map(c: Context) -> dict:
    from ..worldmap.cli import _bounds, _jsonl
    from ..worldmap.parts import extract, model_xml
    rows, rep = extract(c.src, c.layout())
    if not rep["ok"]:
        raise ValueError(rep.get("reason") or f"parts not read: {json.dumps(rep)[:300]}")
    out = _fresh(c.place.path("map"))
    _jsonl(os.path.join(out, "parts.jsonl"), rows)
    with open(os.path.join(out, "map.rbxmx"), "w", encoding="utf-8") as f:
        f.write(model_xml(rows))
    rep["bounds"] = _bounds(rows)
    _write_json(os.path.join(out, "map.json"), rep)
    limits = ["only what the client had loaded: areas the server had not sent are absent",
              "terrain cells are not in here: see the `terrain` command; shapes of meshes are asset ids only"]
    if rep.get("unknown"):
        limits.append(f"part properties no layout was proven for: {', '.join(rep['unknown'])}")
    return dict(ok=True, counts={"rows": len(rows), "read": rep["read"], "unread": rep["unread"]},
                checks={"bounds": rep["bounds"], "terrain": rep.get("terrain")}, limits=limits,
                files=[os.path.join(out, n) for n in ("parts.jsonl", "map.rbxmx", "map.json")])


def _assets(c: Context) -> dict:
    from ..assets.refs import list_assets, summary, write_list
    from ..bytecode.dump import Values
    from ..bytecode.live import find_functions
    whole = c.place.path("scripts", "whole")
    scripts = whole if c.place.done("scripts") and os.path.isdir(whole) else None
    assets = list_assets(c.src, Values(c.src, find_functions(c.src)).script_of, scripts)
    out = _fresh(c.place.path("assets"))
    write_list(os.path.join(out, "assets.jsonl"), assets)
    limits = ["ids are references only: whether Roblox serves an asset to you is not checked here (`engine assets`)"]
    if not scripts:
        limits.append("made without scripts/: which script uses an id is not listed")
    return dict(ok=bool(assets), counts=summary(assets), limits=limits, files=[os.path.join(out, "assets.jsonl")])


RUN = {"scripts": _scripts, "objects": _objects, "held": _held, "map": _map, "assets": _assets}


def stages(place: Place, wanted: list[str], force: bool, say) -> list[dict]:
    """Run the wanted stages on the place's capture; one result per stage, skipped ones included."""
    ctx, out = Context(place), []
    for name in STAGES[1:]:
        if name not in wanted:
            continue
        if not force and place.done(name):
            out.append({"stage": name, "status": "skipped"})
            say(f"{name}: already done")
            continue
        t0, capture = time.monotonic(), place.capture_id()
        # said before the stage touches its folder: a run that is killed must not leave an older "ok" standing
        place.record(name, ok=False, checks={"reason": "started, not finished"}, capture=capture)
        try:
            r = RUN[name](ctx)
        except Exception as e:                       # recorded: the other stages must still run
            r = dict(ok=False, limits=[f"failed: {type(e).__name__}: {e}"])
        rec = place.record(name, seconds=round(time.monotonic() - t0, 1), capture=capture, **r)
        out.append({"stage": name, "status": "ok" if rec["ok"] else "failed", "seconds": rec["seconds"],
                    "counts": rec["counts"], "limits": rec["limits"]})
        line = ", ".join(f"{k} {v}" for k, v in rec["counts"].items())
        say(f"{name}: {'ok' if rec['ok'] else 'FAILED'} in {rec['seconds']} s  {line}")
        if not rec["ok"]:
            for x in rec["limits"]:
                say(f"    {x}")
    return out
