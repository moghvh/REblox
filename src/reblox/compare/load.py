"""Both sides of a comparison as the same thing: a list of objects with their path and what is known of them.

The rebuilt place is read with lune's Roblox library. The captured side comes from the engine's object index
(every object, no properties), the part reader's rows (parts.jsonl) and model files the export wrote."""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = {"Script", "LocalScript", "ModuleScript"}
JOINTS = {"Motor6D", "Weld", "WeldConstraint", "Motor", "ManualWeld", "Snap"}
PARTS = {"Part", "WedgePart", "CornerWedgePart", "TrussPart", "MeshPart", "SpawnLocation", "Seat", "VehicleSeat",
         "UnionOperation", "NegateOperation", "IntersectOperation", "PartOperation", "SkateboardPlatform"}
# services a place file holds; the engine's own trees (CoreGui and the like) are not part of the game
ROOTS = {"Workspace", "Lighting", "ReplicatedFirst", "ReplicatedStorage", "ServerScriptService", "ServerStorage",
         "StarterGui", "StarterPack", "StarterPlayer", "SoundService", "Teams", "MaterialService", "TextChatService"}
# what the engine or a running client makes by itself: nothing a rebuild should hold
RUNTIME = {"Player", "Camera", "TouchTransmitter", "PlayerMouse", "PlayerGui", "PlayerScripts", "Backpack", "Status",
           "StarterGear", "TextSource", "StatsItem"}


class Node:
    __slots__ = ("id", "cls", "name", "path", "props", "root", "parent")

    def __init__(self, id, cls, name, path, props=None, root=None, parent=None):
        self.id, self.cls, self.name, self.path, self.props, self.root = id, cls, name, path, props or {}, root
        self.parent = parent

    @property
    def dotted(self) -> str:
        return ".".join(self.path)


def _tree(rows, top_is_service: bool) -> list[Node]:
    """rows: (id, parent id, class, name, props), parents first or not."""
    by = {r[0]: r for r in rows}
    paths: dict = {}
    roots: dict = {}

    def path(i):
        chain = []
        while i not in paths and i in by and len(chain) < 64:
            chain.append(i)
            i = by[i][1]
        base = paths.get(i, ())
        root = roots.get(i)
        for k in reversed(chain):
            _id, parent, cls, name, _p = by[k]
            base = base + ((cls if top_is_service and parent not in by else name) or cls or "?",)
            root = k if root is None else root
            paths[k], roots[k] = base, root
        return base

    return [Node(r[0], r[2] or "?", r[3] or r[2] or "?", path(r[0]), r[4], roots.get(r[0]), r[1]) for r in rows]


def lune() -> str:
    found = glob.glob(os.path.expanduser("~/.rokit/tool-storage/lune-org/lune/*/lune.exe"))
    found.sort(key=lambda p: [int(x) for x in re.findall(r"\d+", os.path.basename(os.path.dirname(p)))])
    exe = found[-1] if found else shutil.which("lune")
    if not exe:
        raise RuntimeError("lune is not installed; it reads the built place (rokit add lune-org/lune)")
    return exe


def read_place(path: str, spec: dict | None = None) -> list[Node]:
    """Every instance of a .rbxl/.rbxlx/.rbxm/.rbxmx file. `spec` {class: [property]} adds more into props["x"]."""
    with tempfile.TemporaryDirectory(prefix="rea_cmp_") as tmp:
        out = os.path.join(tmp, "rows.json")
        cmd = [lune(), "run", os.path.join(HERE, "read.luau"), os.path.abspath(path), out]
        if spec:
            with open(os.path.join(tmp, "spec.json"), "w", encoding="utf-8") as f:
                json.dump(spec, f)
            cmd.append(os.path.join(tmp, "spec.json"))
        r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=300)
        if r.returncode or not os.path.isfile(out):
            raise RuntimeError(f"cannot read {os.path.basename(path)}: {(r.stderr or r.stdout)[-400:]}")
        with open(out, encoding="utf-8") as f:
            rows = json.load(f)
    for row in rows:
        if isinstance(row[4], list):  # an empty table comes out as a list
            row[4] = {}
    return _tree(rows, not path.lower().endswith((".rbxm", ".rbxmx")))


def built_place(folder: str, tmp: str) -> str:
    """The newest built place file in a rebuild folder; without one, its rojo project built into `tmp`."""
    built = [p for e in ("rbxl", "rbxlx") for p in glob.glob(os.path.join(folder, "**", f"*.{e}"), recursive=True)]
    if built:
        return max(built, key=os.path.getmtime)
    projects = sorted(glob.glob(os.path.join(folder, "*.project.json")))
    if not projects:
        raise LookupError(f"no built place (.rbxl/.rbxlx) and no rojo project in {folder}")
    project = next((p for p in projects if os.path.basename(p) == "default.project.json"), projects[0])
    rojo = shutil.which("rojo")
    if not rojo:
        raise RuntimeError("rojo is not on PATH; build the place first")
    out = os.path.join(tmp, "built.rbxl")
    r = subprocess.run([rojo, "build", project, "-o", out], capture_output=True, text=True, errors="replace",
                       timeout=300, cwd=folder)
    if r.returncode:
        raise RuntimeError(f"rojo build failed: {r.stderr[-400:]}")
    return out


def players_in(nodes: list[Node]) -> set[str]:
    return {n.name for n in nodes if n.cls in ("Player", "TextSource") and len(n.name) >= 3}


def index_nodes(path: str) -> list[Node]:
    """engine/index.json: {"objects": [[address, class, name, parent], ...]}."""
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    return _tree([(r[0], r[3], r[1], r[2], {}) for r in d["objects"]], True)


def _game_model(nodes: list[Node]):
    """The DataModel with the most under its Workspace: the game's. None when the objects have no DataModel."""
    size: dict = {}
    for n in nodes:
        if n.path[:1] == ("DataModel",):
            size.setdefault(n.root, 0)
            size[n.root] += n.path[1:2] == ("Workspace",)
    return max(size, key=size.get) if size else None


def game_objects(nodes: list[Node]) -> tuple[list[Node], int]:
    """The index cut down to what a place file should hold, with a player's own copies moved to where they
    start from and characters left out. (objects, how many of the index are not part of the comparison)"""
    players = players_in(nodes)
    starter = {"PlayerGui": ("StarterGui",), "Backpack": ("StarterPack",),
               "PlayerScripts": ("StarterPlayer", "StarterPlayerScripts")}
    plain, copies = [], []
    game = _game_model(nodes)
    for n in nodes:
        p = n.path
        if game is not None:  # the client app has a tree of its own beside the game's, and freed objects hang loose
            if p[:1] != ("DataModel",) or n.root != game:
                continue
            p = p[1:]
        if not p:
            continue
        copy = False
        if p[0] == "Players":
            if len(p) < 4 or p[2] not in starter:
                continue
            p, copy = starter[p[2]] + p[3:], True
        if p[0] not in ROOTS or n.cls in RUNTIME or len(p) < 2 or p[:2] == ("Workspace", "Camera"):
            continue
        if p[0] == "Workspace" and p[1] in players:
            continue
        (copies if copy else plain).append(Node(n.id, n.cls, n.name, p, n.props, parent=n.parent))
    have: dict = {}
    for n in plain:
        have[n.cls, n.path] = have.get((n.cls, n.path), 0) + 1
    for n in copies:  # a screen is in StarterGui and again in PlayerGui: count it once
        if have.get((n.cls, n.path), 0) > 0:
            have[n.cls, n.path] -= 1
        else:
            plain.append(n)
    return plain, len(nodes) - len(plain)


def parts_rows(path: str) -> list[Node]:
    """map/parts.jsonl of the shape-derived part reader; its rows start below Workspace."""
    with open(path, encoding="utf-8") as f:
        rows = [json.loads(line) for line in f if line.strip()]
    out = []
    for r in rows:
        props = {}
        if "position" in r:
            props = {"cf": [*r["position"], *r["rotation"]], "size": list(r["size"])}
            props.update({k: r[k] for k in ("colour", "material", "transparency") if k in r})
        if r.get("assets"):
            props["assets"] = [[k, v] for k, v in r["assets"].items()]
        parent = -1 if r["parent"] is None else r["parent"]
        out.append((r["id"], parent, r["class"], r["name"], props))
    return [Node(n.id, n.cls, n.name, ("Workspace",) + n.path, n.props, parent=n.parent) for n in _tree(out, False)]


def model_files(folder_or_files, spec: dict | None = None) -> list[Node]:
    """Model files written by the export: captured, but by the same reader the rebuild is made with."""
    files = []
    for given in [folder_or_files] if isinstance(folder_or_files, str) else folder_or_files:
        found = glob.glob(os.path.join(given, "**", "*.rbxm*"), recursive=True)
        files += sorted(found) if os.path.isdir(given) else [given]
    out = []
    for k, path in enumerate(files):
        for n in read_place(path, spec):
            n.id = (k, n.id)
            for p in ("part0", "part1"):
                if n.props.get(p):
                    n.props[p] = (k, n.props[p])
            out.append(n)
    return out


def unnamed_scripts(folder: str) -> int:
    """Recovered bytecodes no script object's name was found for: `script_rows` cannot list them."""
    listing = os.path.join(folder, "containers.jsonl")
    if not os.path.isfile(listing):
        return 0
    with open(listing, encoding="utf-8") as f:
        rows = [json.loads(line) for line in f]
    return len({r.get("bytecode") or r["script"] for r in rows
                if r["script"].startswith("unnamed.") and not r.get("overwritten_copy_of")})


def script_rows(folder: str) -> list[dict]:
    """[{path, cls, text}] of the captured scripts; text None where no source was recovered."""
    listing = os.path.join(folder, "containers.jsonl")
    if not os.path.isfile(listing):
        out = []
        for p in glob.glob(os.path.join(folder, "**", "*.lua*"), recursive=True):
            name = os.path.basename(p).split(".")[0]
            if name == "init":
                name = os.path.basename(os.path.dirname(p))
            with open(p, encoding="utf-8", errors="replace") as f:
                out.append({"path": name, "cls": None, "text": f.read()})
        return out
    out, seen = [], set()
    with open(listing, encoding="utf-8") as f:
        for line in f:
            r = json.loads(line)
            if r["script"].startswith("unnamed."):
                continue
            key = (r["script"], r.get("bytecode"))
            if key in seen:
                continue
            seen.add(key)
            text = None
            if r.get("file"):
                with open(os.path.join(folder, r["file"]), encoding="utf-8", errors="replace") as g:
                    text = g.read().split("\n", 1)[-1]  # the first line names the script
            out.append({"path": r["script"], "cls": r.get("class"), "text": text})
    return out
