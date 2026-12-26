"""Put the checks together. `compare` takes plain paths, so any capture and any built place can be held
against each other; the command fills them from a project folder."""
from __future__ import annotations

import collections
import glob
import json
import os
import re
import tempfile

from . import load, static
from .static import block, gap, unknown

SAMPLE = 400          # objects whose properties are read again from the capture
EXACT = ("bool", "int", "EnumItem", "str", "Instance")
SHAPED = ("Vector3", "Vector2", "Color3", "UDim", "UDim2", "CFrame")


def newest_layout(project: str) -> str | None:
    for path in sorted(glob.glob(os.path.join(project, "properties", "*.json")), key=os.path.getmtime, reverse=True):
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and "Part" in (d.get("classes") or {}):
            return path
    return None


class Capture:
    """What is read from the snapshot itself, at the addresses of the object index."""

    def __init__(self, capture: str, index: str):
        from ..proc.source import DumpFile
        from ..worldmap.instances import Index
        self.src = DumpFile(capture)
        self.idx = Index.load(index, self.src)

    def names(self) -> set[str]:
        from ..worldmap.instances import player_names
        return player_names(self.src, self.idx)

    def characters(self) -> list[tuple[str, tuple]]:
        """(path, position) of every HumanoidRootPart beside a Humanoid, read with the shape-derived part reader."""
        from ..engine.model import Reader
        from ..worldmap.parts import PART_CLASSES, derive, read_part
        obj = self.idx.obj
        bodies = {p for c, _n, p in obj.values() if c == "Humanoid"}
        roots = [a for a, (c, n, p) in obj.items() if n == "HumanoidRootPart" and p in bodies and c in PART_CLASSES]
        if not roots:
            return []
        rd = Reader(self.src)
        lay = derive(rd, [a for a, v in obj.items() if v[0] in PART_CLASSES])
        if not lay["ok"]:
            return []
        out = []
        for a in roots:
            path = self.idx.path(a)
            if ".Workspace." in f".{path}." and (r := read_part(rd, a, lay)):
                out.append((path, tuple(r["position"])))
        return out

    def sample(self, layout_path: str, objects: list[load.Node], count: int = SAMPLE) -> list[tuple]:
        """[(node, {property: value})] of an even spread of the game's objects, read with the export's reader."""
        from ..engine.ruler import client_shift, settle
        from ..worldmap.instances import Exporter
        with open(layout_path, encoding="utf-8") as f:
            layout = json.load(f)
        have = [n for n in objects if n.cls in layout["classes"] and n.id in self.idx.obj]
        if "shift" not in layout:
            by = collections.defaultdict(list)
            for n in have:
                by[n.cls].append(n.id)
            layout["shift"] = client_shift(self.src, layout, by)["shift"]
            settle(self.src, layout, by)
        ex = Exporter(self.src, self.idx, layout)
        out = []
        for n in have[::max(1, len(have) // count)][:count]:
            values = {}
            for k, v in ex.values(n.id, n.cls).items():
                kind = (ex.lay[n.cls].get(k) or {"type": "CFrame"})["type"]
                if kind == "Instance":
                    v = self.idx.obj[v][1] if v in self.idx.obj else None
                elif kind == "CFrame":
                    v = [*v[9:], *v[:9]]
                elif kind in SHAPED:
                    v = list(v)
                if v is not None and kind in (*EXACT, *SHAPED, "float"):
                    values[k] = v
            out.append((n, values))
        return out


def _plain(x):
    """JSON holds no infinity: the reader sends a word, and the engine stores a huge number for it."""
    if isinstance(x, float) and (x != x or abs(x) >= 1e30):
        return "nan" if x != x else "inf" if x > 0 else "-inf"
    return x


def _same(a, b) -> bool:
    if isinstance(a, (list, tuple)):
        return isinstance(b, (list, tuple)) and len(a) == len(b) and all(map(_same, a, b))
    a, b = _plain(a), _plain(b)
    if isinstance(a, str) or isinstance(b, str):
        return a == b
    if isinstance(a, float) or isinstance(b, float):
        return isinstance(a, (int, float)) and isinstance(b, (int, float)) and abs(a - b) <= max(.01, 1e-4 * abs(a))
    return a == b


def properties(sample: list[tuple], rebuilt: list[load.Node], clean=lambda s: s) -> tuple[dict, list[dict]]:
    """Of several rebuilt objects with one path, the one agreeing in most values is taken: a value counts as
    wrong only when none of them holds it."""
    by = collections.defaultdict(list)
    for n in rebuilt:
        by[n.cls, n.path].append(n)
        by[n.cls, n.path[-2:]].append(n)
    used: set[int] = set()
    right = wrong = missed = 0
    by_prop, examples = collections.Counter(), []

    def equal(v, got) -> bool:
        return _same(clean(v) if isinstance(v, str) else v, clean(got) if isinstance(got, str) else got)

    for c, values in sample:
        near = [n for n in by.get((c.cls, c.path)) or by.get((c.cls, c.path[-2:]), []) if id(n) not in used]
        n = max(near[:500], key=lambda n: sum(equal(v, n.props.get("x", {}).get(k)) for k, v in values.items()),
                default=None)
        used.add(id(n))
        for k, v in values.items():
            got = None if n is None else n.props.get("x", {}).get(k)
            if got is None:
                missed += 1
            elif equal(v, got):
                right += 1
            else:
                wrong += 1
                by_prop[f"{c.cls}.{k}"] += 1
                examples.append(f"{c.dotted}.{k}: {str(v)[:60]} captured, {str(got)[:60]} rebuilt")
    out = block(right + wrong + missed, right + wrong, right, wrong, missed, examples,
                sampled_objects=len(sample), by_property=dict(by_prop.most_common(20)),
                reader="the export's own property reader: not independent of a rebuild made with it")
    return out, [gap("properties", wrong, right + wrong, f"{wrong} of {right + wrong} sampled property values differ",
                     examples)] if wrong else []


def _row(n: load.Node) -> dict:
    p = n.props
    return {"id": str(n.id), "parent": None if n.parent is None else str(n.parent), "class": n.cls, "name": n.name, "position": p["cf"][:3], "rotation": p["cf"][3:],
            "size": p["size"], "transparency": p.get("transparency") or 0, "can_collide": p.get("collide")}


def _solid(nodes: list[load.Node]) -> list[dict]:
    return [_row(n) for n in nodes if n.path[0] == "Workspace" and "cf" in n.props and "size" in n.props]


def _voxels(folder: str):
    """The captured terrain cells, when the terrain package left something it can load again."""
    try:
        from ..terrain import voxels
        load_cells = getattr(voxels, "load", None)
        return load_cells(folder) if load_cells and os.path.isdir(folder) else None
    except (ImportError, OSError, ValueError, KeyError):
        return None


def _built_voxels(rebuilt: list[load.Node]):
    """The terrain cells of the built place, or None."""
    held = next((n.props["cells"] for n in rebuilt if n.cls == "Terrain" and n.props.get("cells")), None)
    if held is None:
        return None
    from ..terrain.smoothgrid import decode
    try:
        return decode(bytes.fromhex(held))
    except (ValueError, IndexError, KeyError):
        return None


def ground(points: list[tuple], captured: list[load.Node], rebuilt: list[load.Node], voxels=None,
           under=None, built=None) -> tuple[dict, list[dict]]:
    """Is there visible ground under each captured spawn and character position, in the file of the rebuild?"""
    if not points:
        return unknown("no captured spawn or character position"), []
    if under is None:
        try:
            from ..terrain.ground import under
        except ImportError:
            return unknown("the terrain package (terrain.ground.under) is not there", len(points)), []
    at = [p for _name, p in points]
    was = under(at, _solid(captured), voxels) if captured else [None] * len(at)
    now = under(at, _solid(rebuilt), built)
    terrain = built is None and any(n.cls == "Terrain" and n.props.get("grid", 0) > 2 for n in rebuilt)
    right, bad, unsure = 0, [], 0
    for (name, _p), before, after in zip(points, was, now):
        seen = after["ok"] and not after["on"]["invisible"]
        hidden_before = before and before["ok"] and before["on"]["invisible"]
        if seen or after["ok"] and hidden_before:
            right += 1
        elif terrain or before is not None and not before["ok"]:
            unsure += 1  # the rebuild's voxels could not be read, or the capture shows no ground either
        else:
            bad.append(f"{name}: " + (after["missing"] if not after["ok"] else "only invisible ground"))
    out = block(len(points), len(points) - len(bad) - unsure, right, len(bad), unsure, bad)
    return out, [gap("ground", len(bad), len(points), f"{len(bad)} of {len(points)} spawn and character positions "
                     "have no visible ground in the rebuilt file", bad)] if bad else []


def rig_data(nodes: list[load.Node]) -> dict:
    """Rebuilt objects as the plain data `motion.rigs.check` takes."""
    objects, values, ids, by = {}, {}, {}, {n.path: n.id for n in nodes}
    for n in nodes:
        ids[n.id] = n.id
        objects[n.id] = (n.cls, n.name, by.get(n.path[:-1], 0))
    for n in nodes:
        x = n.props.get("x", {})
        v = {k: [*x[k][3:], *x[k][:3]] for k in ("C0", "C1") if x.get(k)}
        if "cf" in n.props:
            v["CFrame"] = [*n.props["cf"][3:], *n.props["cf"][:3]]
        for k, key in (("Part0", "part0"), ("Part1", "part1")):
            if key in n.props:
                v[k] = n.props[key]
        if n.cls == "Animation":
            v["AnimationId"] = next((t for p, t in n.props.get("assets", ()) if p == "AnimationId"), None)
        values[n.id] = v
    return {"objects": objects, "values": values}


def rigs(rebuilt: list[load.Node], captured_problems: list[dict] | None) -> tuple[dict, list[dict]]:
    """Joint faults the rebuild has and the capture did not."""
    try:
        from ..motion import rigs as motion
    except ImportError:
        return unknown("the motion package (motion.rigs.check) is not there"), []
    # joint_unread is left out: a kind of joint or an end this reader does not ask for is not a fault of the place
    found = [r for r in motion.check(rig_data(rebuilt)) if r["problem"] != "joint_unread"]
    key = lambda r: (r["problem"], r["class"], r["name"])
    known = collections.Counter(map(key, captured_problems or []))
    new = []
    for r in found:
        if known[key(r)]:
            known[key(r)] -= 1
        else:
            new.append(f"{r['problem']}: {r['path']}")
    if captured_problems is None:  # without the capture's own faults there is nothing to hold these against
        return block(0, len(found), unknown=len(found), examples=new,
                     reason="no rig check of the capture (run motion)"), []
    kinds = dict(collections.Counter(x.split(":")[0] for x in new))
    out = block(len(captured_problems), len(found), len(found) - len(new), len(new), 0, new, by_problem=kinds,
                note="faults motion.rigs.check finds in the rebuild that it did not find in the capture")
    what = ", ".join(f"{v} {k}" for k, v in kinds.items())
    text = f"{len(new)} rig faults in the rebuild that the capture check did not report ({what})"
    return out, [gap("joints", len(new), len(found), text, new)] if new else []


def _json(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _redacted(value, clean):
    if isinstance(value, str):
        return clean(value)
    if isinstance(value, dict):
        return {clean(k) if isinstance(k, str) else k: _redacted(v, clean) for k, v in value.items()}
    if isinstance(value, list):
        return [_redacted(v, clean) for v in value]
    return value


def cleaner(names: set[str]):
    from ..worldmap.instances import redactor
    swap = redactor(names)
    return lambda s: re.sub(r"\bPlayers\.(?!(?:LocalPlayer|X)\b)\w+", "Players.X", swap(s))


def compare(built: str, *, index: str | None = None, scripts: str | None = None, parts: str | None = None,
            models=None, capture: str | None = None, layout: str | None = None, terrain: str | None = None,
            motion: str | None = None, studio: bool = False, wait: float = 20.0, under=None,
            no_terrain: bool = False, terrain_unread: int = 0,
            say=lambda m: None) -> dict:
    """{"checks": {name: block}, "gaps": [worst first], "limits": [...]}. Every path is optional but `built`;
    what cannot be compared without it says `unknown`. `no_terrain`: the captured grid was read and is empty."""
    checks, gaps, limits, names = {}, [], [], set()

    def add(name, result):
        checks[name], found = result
        gaps.extend(found)

    objects = load.index_nodes(index) if index and os.path.isfile(index) else []
    names |= load.players_in(objects)
    game, outside = load.game_objects(objects)
    reader = sample = None
    points: list = []
    if capture and objects and os.path.isfile(capture):
        say("reading the capture")
        try:
            reader = Capture(capture, index)
            names |= reader.names()
            points = [("character " + p, at) for p, at in reader.characters()]
            if layout:
                sample = reader.sample(layout, game)
        except (ValueError, OSError, KeyError) as e:
            limits.append(f"the capture could not be read again: {e}")

    say("reading the captured files")
    from_models = load.model_files(models) if models else []
    rows = load.parts_rows(parts) if parts and os.path.isfile(parts) else []
    placed = rows or from_models
    say("reading the built place")
    spec = collections.defaultdict(set)
    for n, values in sample or ():
        spec[n.cls].update(values)
    for c in load.JOINTS:
        spec[c].update(("C0", "C1"))
    rebuilt = load.read_place(built, {c: sorted(v) for c, v in spec.items()})
    names |= load.players_in(rebuilt)
    everything = game or from_models

    say("comparing files")
    if everything:
        add("objects", static.objects(everything, rebuilt))
    else:
        add("objects", (unknown("no object index and no exported models"), []))
    listed = load.script_rows(scripts) if scripts and os.path.isdir(scripts) else []
    unnamed = load.unnamed_scripts(scripts) if scripts and os.path.isdir(scripts) else 0
    if unnamed:
        limits.append(f"{unnamed} recovered scripts have no name: they are not looked for and count as unknown")
    if listed:
        add("scripts", static.scripts(listed, rebuilt, load.players_in(objects), unnamed))
    else:
        add("scripts", (unknown("no named captured script" if unnamed else "no captured scripts folder", unnamed), []))
    add("parts", static.parts(placed, rebuilt, "map/parts.jsonl: a part reader of its own, apart from the export's"
                              if rows else "exported model files: the export's own reader"))
    if sample:
        add("properties", properties(sample, rebuilt, cleaner(names)))
    else:
        add("properties", (unknown("needs the capture, the object index and a property layout"), []))
    points += [("spawn " + n.dotted, (n.props["cf"][0], n.props["cf"][1] + n.props["size"][1] / 2 + .5,
                                       n.props["cf"][2])) for n in placed if n.cls == "SpawnLocation" and "cf" in n.props]
    was, now = _voxels(terrain or ""), _built_voxels(rebuilt)
    add("ground", ground(points, placed, rebuilt, was, under, now))
    ids = {("c", n.id): n.name for n in from_models}
    ids.update({("r", n.id): n.name for n in rebuilt})
    joined = from_models if any(n.cls in load.JOINTS for n in from_models) else game
    if any(n.cls in load.JOINTS for n in joined):
        add("joints", static.joints(joined, rebuilt, ids))
    else:
        add("joints", (unknown("the captured files hold no joint"), []))
    found = _json(os.path.join(motion, "rigs.json")) if motion else None
    add("rigs", rigs(rebuilt, found and found.get("problems")))

    wanted = static.asset_ids(rows + from_models)
    for path in [p for p in ([models] if isinstance(models, str) else models or []) if os.path.isdir(p)]:
        for f in glob.glob(os.path.join(path, "**", "export.json"), recursive=True):
            listed_assets = [load.Node(0, "?", "?", ("?",), {"assets": (_json(f) or {}).get("assets", [])})]
            for kind, v in static.asset_ids(listed_assets).items():
                wanted.setdefault(kind, set()).update(v)
    add("assets", static.assets(set().union(*wanted.values(), set()), rebuilt))
    grids = glob.glob(os.path.join(terrain, "*")) if terrain and os.path.isdir(terrain) else []
    add("terrain", static.terrain(any(n.cls == "Terrain" for n in game) if game else None, len(grids), rebuilt,
                                   no_terrain, was, now, terrain_unread))

    animations = _json(os.path.join(motion, "animations.json")) if motion else None
    if animations and animations.get("missing"):
        lost = animations["missing"]
        served = sum(v.get("studio") == "Success" for v in animations["animations"].values())
        add("animation_assets", (block(len(animations["animations"]), 0, served, len(lost),
                                       len(animations["animations"]) - served - len(lost), lost),
                                 [gap("animations", len(lost), len(animations["animations"]), f"{len(lost)} animation "
                                      "ids of the captured place are not served to you by Roblox", lost)]))

    if studio:
        from . import live
        ask = {k: v for k, v in static.asset_ids(rebuilt).items() if k != "other"}
        try:
            with tempfile.TemporaryDirectory(prefix="rea_cmp_live_", ignore_cleanup_errors=True) as tmp:
                got = live.run(built, [list(p) for _n, p in points], tmp, wait, ask, say)
            names |= set(got["names"])
            found, more = live.judge(got, [n for n, _ in points])
            checks.update(found)
            gaps.extend(more)
            if own := found["run_log"]["roblox_own"]:
                limits.append(f"{own} errors and warnings of Roblox's own scripts (CorePackages, CoreGui) are listed "
                              "under run_log and not counted against the rebuild")
        except Exception as e:      # whatever broke the run, the file checks above still count
            checks["run"] = unknown(f"the place was not run: {type(e).__name__}: {e}", 1)
    else:
        checks["run"] = unknown("Studio was not asked for (--no-studio)", 1)
    if outside:
        limits.append(f"{outside} objects of the index are engine, player or runtime objects and were not compared")
    if not rows and from_models:
        limits.append("parts come from exported models: a value the export itself got wrong is not noticed")
    if studio:
        limits.append("SurfaceAppearance, MaterialVariant and TerrainDetail objects and the map properties of decals and "
                      "textures are taken out of the copy that runs (Studio would upload texture packs for them), so "
                      "their looks are not part of the running check")
    limits += ["objects are matched by path, then by name: two alike objects can stand in for one another"]
    if not no_terrain and (was is None or now is None):
        limits.append("terrain cells were not compared one by one: the cells of one side could not be read")
    clean = cleaner(names)
    return _redacted({"built": os.path.basename(built), "checks": checks, "gaps": static.order(gaps),
                      "limits": limits}, clean)


def summary(report: dict) -> str:
    out = [f"{'check':16}{'captured':>9}{'rebuilt':>9}{'right':>9}{'wrong':>9}{'unknown':>9}"]
    for name, c in report["checks"].items():
        out.append(f"{name:16}" + "".join(f"{c[k]:9}" for k in ("captured", "rebuilt", "right", "wrong", "unknown"))
                   + (f"  ({c['reason']})" if c.get("reason") else ""))
    gaps = report["gaps"]
    out.append(f"{len(gaps)} gaps, worst first:" if gaps else "no gap found in what could be compared")
    for g in gaps[:25]:
        out.append(f"  [{g['kind']}] {g['text']}" + (f", e.g. {g['examples'][0]}" if g["examples"] else ""))
    return "\n".join(out)
