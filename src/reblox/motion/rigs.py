"""Rigs: which parts hang together through joints, and what would keep a rig from moving in a rebuild.

`check` works on plain data, so a capture and an exported model file go through the same test:
    {"objects": {id: (class, name, parent id)}, "values": {id: {property: value}}}
A reference is an id of the same data, None/0 when empty. A property that was not read is absent, which is
reported as unread and never taken for empty. CFrames are 9 rotation numbers by rows, then x, y, z."""
from __future__ import annotations

import math
import xml.etree.ElementTree as ET
from collections import Counter

import numpy as np

PAIR = {"Motor6D": ("Part0", "Part1"), "Motor": ("Part0", "Part1"), "Weld": ("Part0", "Part1"),
        "ManualWeld": ("Part0", "Part1"), "WeldConstraint": ("Part0", "Part1"), "Snap": ("Part0", "Part1"),
        "AnimationConstraint": ("Attachment0", "Attachment1"), "RigidConstraint": ("Attachment0", "Attachment1")}
MOVING = {"Motor6D", "Motor", "AnimationConstraint", "Bone"}      # what an animation or a script can turn
PARTS = {"Part", "MeshPart", "UnionOperation", "WedgePart", "CornerWedgePart", "TrussPart", "Seat"}
FRAMES = ("C0", "C1")
OWNERS = {"Humanoid", "AnimationController"}
NEAR = (1e-3, 1e-3)      # studs and radians: below this a joint is at rest


def _matrix(v) -> np.ndarray:
    m = np.eye(4)
    m[:3, :3], m[:3, 3] = np.reshape(v[:9], (3, 3)), v[9:12]
    return m


def turned(part0, part1, c0, c1) -> tuple[float, float]:
    """(studs, radians) a joint is away from its rest pose, from where its two parts stand."""
    m = np.linalg.inv(_matrix(part0) @ _matrix(c0)) @ _matrix(part1) @ _matrix(c1)
    skew = math.dist((m[2, 1], m[0, 2], m[1, 0]), (m[1, 2], m[2, 0], m[0, 1])) / 2
    return float(np.linalg.norm(m[:3, 3])), math.atan2(skew, (np.trace(m[:3, :3]) - 1) / 2)


def _rig_of(objects: dict, owners: set, a) -> object:
    """The nearest object above that has a Humanoid or AnimationController, else the nearest Model, else the parent."""
    model, at, seen = None, objects[a][2], 0
    while at in objects and seen < 64:
        if at in owners:
            return at
        if model is None and objects[at][0] == "Model":
            model = at
        at, seen = objects[at][2], seen + 1
    return model if model is not None else objects[a][2]


def _path(objects: dict, a) -> str:
    out = []
    while a in objects and len(out) < 64:
        out.append(objects[a][1] or objects[a][0] or "?")
        a = objects[a][2]
    return ".".join(reversed(out))


def check(data: dict) -> list[dict]:
    """One row per problem: {"problem", "rig", "path", "class", "name", ...}; an empty list means none was found.

    joint_unread       an end, C0 or C1 of the joint (`end`) was not read or not written; Studio takes a missing
                       C0 or C1 as zero, so the parts jump together
    joint_unconnected  an end is empty
    joint_outside      an end is an object that is not in this data (left out of an export, or destroyed)
    not_at_rest        the parts stand in a moved pose (`studs`, `radians`); Studio puts them at rest on load
    no_joints          a Humanoid or AnimationController whose rig has several parts and nothing to turn
    no_animator        a rig with joints and an owner but no Animator yet; LoadAnimation makes one
    animation_no_id    an Animation without a readable id: it can play nothing"""
    objects, values, out = data["objects"], data["values"], []
    owners = {p for c, _n, p in objects.values() if c in OWNERS}
    inside: dict = {}
    for a, (c, _n, _p) in objects.items():
        if c in PARTS or c in MOVING or c == "Animator":
            inside.setdefault(_rig_of(objects, owners, a), Counter())["part" if c in PARTS else "joint" if c in MOVING
                                                                      else "animator"] += 1

    def row(problem: str, a, rig, **more):
        c, n, _ = objects[a]
        out.append({"problem": problem, "rig": _path(objects, rig), "path": _path(objects, a), "class": c, "name": n,
                    **more})

    for a, (c, _n, _p) in objects.items():
        v = values.get(a) or {}
        if c == "Animation" and not v.get("AnimationId"):
            row("animation_no_id", a, objects[a][2])
        if c not in PAIR:
            continue
        rig, ends, whole = _rig_of(objects, owners, a), [], True
        for k in PAIR[c]:
            if k not in v or v[k] and v[k] not in objects or not v[k]:
                problem = "joint_unread" if k not in v else "joint_outside" if v[k] else "joint_unconnected"
                row(problem, a, rig, end=k)
                whole = False
            else:
                ends.append(v[k])
        for k in FRAMES if "Part0" in PAIR[c] and c != "WeldConstraint" else ():
            if k not in v:
                row("joint_unread", a, rig, end=k)
        if whole and c in ("Motor6D", "Motor") and v.get("C0") and v.get("C1"):
            frames = [(values.get(e) or {}).get("CFrame") for e in ends]
            if all(frames):
                studs, radians = turned(*frames, v["C0"], v["C1"])
                if studs > NEAR[0] or radians > NEAR[1]:
                    row("not_at_rest", a, rig, studs=round(studs, 4), radians=round(radians, 4))
    for rig in owners:
        n = inside.get(rig, Counter())
        if rig not in objects:
            continue
        if n["part"] > 1 and not n["joint"]:
            row("no_joints", rig, rig, parts=n["part"])
        if n["joint"] and not n["animator"]:
            row("no_animator", rig, rig, joints=n["joint"])
    return out


def from_model(path: str) -> dict:
    """The data `check` takes, from a .rbxmx file."""
    objects, values = {}, {}

    def value(e):
        if e.tag == "CoordinateFrame":
            n = {x.tag: float(x.text) for x in e}
            return tuple(n[k] for k in ("R00", "R01", "R02", "R10", "R11", "R12", "R20", "R21", "R22", "X", "Y", "Z"))
        if e.tag == "Content":
            return e.findtext("url") or None
        if e.tag == "Ref":
            return None if e.text in (None, "null") else e.text
        return e.text

    def visit(item, parent):
        a = item.get("referent") or f"item{len(objects)}"
        props = {e.get("name"): value(e) for e in item.iterfind("./Properties/*")}
        objects[a] = (item.get("class"), props.pop("Name", None), parent)
        values[a] = props
        for child in item.findall("Item"):
            visit(child, a)

    for item in ET.parse(path).getroot().findall("Item"):
        visit(item, None)
    return {"objects": objects, "values": values}


def _animation_ids(src, ads: list[int]) -> tuple[int | None, dict[int, str]]:
    """(offset, ids) of Animation objects without a measured layout: the first place that holds an asset
    reference in at least 95% of them. Later places are the neighbour objects' own."""
    from ..engine.model import Reader
    from ..worldmap.parts import assets_by_object
    got = assets_by_object(Reader(src), [(a, "Animation") for a in ads])
    n = Counter(o for v in got.values() for o in v)
    at = min((int(o, 16) for o, k in n.items() if k >= 0.95 * len(ads)), default=None)
    return at, {a: v[hex(at)] for a, v in got.items() if at is not None and hex(at) in v}


def game_only(idx):
    """The index without the client's own app: the DataModel with the most objects under its Workspace, and below."""
    from ..worldmap.instances import Index, below
    best, most = None, 0
    for a, (c, _n, p) in idx.obj.items():
        if c == "Workspace" and (idx.obj.get(p) or ("",))[0] == "DataModel" and (n := len(below(idx, [a]))) > most:
            best, most = p, n
    if best is None:
        raise LookupError("no DataModel with a Workspace in this index")
    keep = below(idx, [best])
    return Index({a: v for a, v in idx.obj.items() if a in keep}, idx.src, idx.children, idx.names)


def from_capture(src, idx, layout: dict, clean=lambda s: s) -> tuple[dict, dict]:
    """(data for `check`, facts about the reading) from a capture, its instance index and a property layout.

    ManualWeld is read like Weld when it was not measured itself: both have only the properties of JointInstance.
    That is kept only if the ends it gives are objects of this capture."""
    from ..engine.ruler import Properties, client_shift, sane, settle
    classes = dict(layout["classes"])
    borrowed = "ManualWeld" not in classes and "Weld" in classes
    if borrowed:
        classes["ManualWeld"] = classes["Weld"]
    use = {c: {k: dict(p) for k, p in classes[c].items()} for c in classes
           if c in PAIR or c in PARTS or c in ("Animation", "Attachment")}
    by: dict[str, list[int]] = {}
    for a, v in idx.obj.items():
        if v[0] in use:
            by.setdefault(v[0], []).append(a)
    lay = {"classes": use}
    lay["shift"] = layout["shift"] if "shift" in layout else client_shift(src, lay, by)["shift"]
    if "shift" not in layout:
        settle(src, lay, by)
    props, values = Properties(src, lay, lay["shift"]), {}
    keep = {"Part0", "Part1", "Attachment0", "Attachment1", "C0", "C1", "CFrame", "AnimationId"}
    for c, ads in by.items():
        for a in ads:
            got = props.read(a, c) or {}
            values[a] = {k: v for k, v in got.items() if k in keep
                         and (v is not None or use[c][k]["as"] == "ref") and (v is None or sane(use[c][k], v))}
    facts = {"shift": lay["shift"], "unmeasured": sorted({v[0] for v in idx.obj.values()} & (set(PAIR) | {"Animation"})
                                                       - set(use))}
    if ads := [a for a, v in idx.obj.items() if v[0] == "Animation"] if "Animation" not in use else []:
        facts["animation_id_at"], ids = _animation_ids(src, ads)
        values.update({a: {"AnimationId": i} for a, i in ids.items()})
        if ids:
            facts["unmeasured"].remove("Animation")
    if borrowed and by.get("ManualWeld"):
        ends = [values[a].get(k) for a in by["ManualWeld"] for k in ("Part0", "Part1")]
        good = sum(e in idx.obj and idx.obj[e][0] in PARTS for e in ends)
        facts["manual_weld_ends"] = [good, len(ends)]
        if good < 0.95 * len(ends):
            for a in by["ManualWeld"]:
                values[a] = {}
            facts["unmeasured"].append("ManualWeld")
    return {"objects": {a: (c, clean(n) if n else n, p) for a, (c, n, p) in idx.obj.items()}, "values": values}, facts
