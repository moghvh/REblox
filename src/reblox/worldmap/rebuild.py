"""Recovered scripts and what they held, written as one runnable tree for Studio.

Each recovered module becomes a ModuleScript in its own place with its recovered body unchanged, apart from
methods that share a name with one of Luau's own globals (`BUILT_IN`), which get another name. Lines before the body hand it the values it captured, a line after it hands its functions back; held.luau does the rest at run time. Modules
that hold no code become their recorded table. Values the recording cannot give (a counter that must start at zero, an
enum) come from a file of overrides, which the caller writes and marks as their own.
"""
from __future__ import annotations

import collections
import glob
import json
import os
import re
import shutil

from ..bytecode.source import quote as literal
from ..playtest import quote
from .instances import SCRIPTS, Exporter, Index, below, player_names, redactor

PART = 150_000       # characters of recorded values per ModuleScript; Studio refuses a source over 200,000
HEAD = re.compile(r"-- (\w+) = (shared variable, now )?(.*)")
NAME = re.compile(r"[A-Za-z_]\w*\Z")
# Recovered methods are written as globals, so a method called `tick` would hide Luau's own `tick` from the whole module.
BUILT_IN = frozenset("""assert bit32 buffer collectgarbage coroutine debug delay elapsedTime error game gcinfo getfenv
    getmetatable ipairs loadstring math newproxy next os pairs pcall print rawequal rawget rawlen rawset require script select
    setfenv setmetatable settings shared spawn stats string table task tick time tonumber tostring type typeof unpack utf8
    vector version wait warn workspace xpcall""".split())
RESERVED = re.compile(r"(con|prn|aux|nul|com\d|lpt\d)(\.|$)", re.I)      # names Windows keeps for devices
RUNTIME = 'require(game:GetService("ReplicatedFirst"):WaitForChild("Held"))'


def file_name(name: str, taken: set[str]) -> str:
    """The game's name as a file name in the folder whose lowercase names `taken` holds. Games choose their names freely,
    so one can hold `../` or repeat another."""
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")[:100].rstrip(" .") or "_"
    if RESERVED.match(stem):
        stem += "_"
    out, n = stem, 1
    while out.lower() in taken:
        n += 1
        out = f"{stem}_{n}"
    taken.add(out.lower())
    return out


def text_of(name: str) -> str:
    """The game's name as a Luau string that cannot end early."""
    return literal(name.encode("utf-8", "surrogatepass"))


def header(body: str) -> list[tuple[str, bool]]:
    """What a recovered file says it captured: the name, and whether other functions change it."""
    out = []
    for line in body.split("\n")[1:]:
        if not line.startswith("--"):
            break
        if m := HEAD.match(line):
            out.append((m[1], bool(m[2])))
    return out


def wrap(module: str, body: str, held: dict, labels: list[str], shared: tuple[str, list[str]] | None = None) -> str:
    """The body with its captured values in front and its functions handed back behind. `shared` is given for one of
    several modules of one name: that name, and the labels of functions this one alone has."""
    names = header(body)
    body = re.sub(r"\b\w+:IsStudio\(\)", "__held.studio", body)
    first = [f"__held.need({text_of(held[n][1])})" for n, changes in names
             if not changes and isinstance(held.get(n), list) and held[n][0] == "m"
             and held[n][1] not in (module, shared and shared[0])]
    lines = [f"__held = {RUNTIME}", f"__got = __held.captured({text_of(module)})", *dict.fromkeys(first)]
    lines += [f"{n} = __got.{n}" for n, _ in names if n in held]
    hides = {n for n in labels if n in BUILT_IN and re.search(rf"^function {n}\(", body, re.M)}
    for n in hides:
        body = re.sub(rf"^function {n}\(", f"function method_{n}(", body, flags=re.M)
    made = ", ".join(f"{n} = method_{n}" if n in hides else f"{n} = {n}" for n in labels if NAME.match(n))
    also = f", {text_of(shared[0])}, {{ {', '.join(map(text_of, shared[1]))} }}" if shared else ""
    done = f"return __held.done({text_of(module)}, {{ {made} }}{also})"
    return "\n".join(["--!nocheck", *lines, "", body.rstrip(), "", done, ""])


def walk(v):
    """Every encoded value inside a value."""
    if isinstance(v, list):
        yield v
        for x in v[1:]:
            yield from walk(x)


def reachable(files: dict, tables: dict, modules: dict, extra=(), links: bool = True) -> tuple[set[str], set[int], collections.defaultdict, collections.Counter]:
    """Tables, ownerless objects and function labels that the modules can get to, and counts of the gaps on the way."""
    seen: set[str] = set()
    loose: set[int] = set()
    labels = collections.defaultdict(set)
    gaps: collections.Counter = collections.Counter()
    todo = [v for f in files.values() for v in f.values()] + ([["m", m] for m in modules] if links else []) + list(extra)
    while todo:
        for v in walk(todo.pop()):
            tag = v[0] if v else None
            if tag == "f":
                labels[v[1]].add(v[2])
            elif tag == "?":
                gaps[v[1]] += 1
            elif tag == "i" and v[1] == "loose":
                loose.add(v[2])
            a = str(v[1]) if tag == "t" else str(modules.get(v[1])) if tag == "m" else None
            if a in tables and a not in seen:
                seen.add(a)
                t = tables[a]
                todo += [x for row in t.get("rows", []) for x in row]
                if "meta" in t:
                    todo.append(t["meta"])
    return seen, loose, labels, gaps


def merge_equal(tables: dict, among: set[str]) -> dict[str, str]:
    """{table: the first table with the same contents}, for content that games copy many times and never change.
    Works from the inside out; tables that contain themselves, or hold a table outside `among`, stay as they are."""
    same: dict[str, str] = {}
    first: dict[str, str] = {}

    def swap(v):
        if isinstance(v, list):
            return ["t", same.get(str(v[1]), v[1])] if v and v[0] == "t" else [swap(x) for x in v]
        return v

    for root in sorted(among):
        todo, open_ = [(root, False)], set()
        while todo:
            a, done = todo.pop()
            if done:
                t = tables[a]
                key = json.dumps([sorted(([swap(k), swap(v)] for k, v in t.get("rows", [])), key=repr), swap(t.get("meta")), t.get("gap")])
                same[a] = first.setdefault(key, a)
            elif a not in same and a not in open_:
                open_.add(a)
                todo.append((a, True))
                t = tables[a]
                cells = [x for row in t.get("rows", []) for x in row] + [t.get("meta")]
                inner = {str(v[1]) for x in cells for v in walk(x) if v and v[0] == "t"}
                todo += [(x, False) for x in inner if x in among and x not in same and x not in open_]
    return same


def content(held: dict, game: set[str]) -> tuple[dict, dict]:
    """What scripts outside the registry returned, and its tables that no recovered module reaches: equal ones
    written once and numbered shortly, since a game's item lists are most of its data."""
    returned, tables = held.get("returned", {}), held["tables"]
    among = reachable({}, tables, held["modules"], returned.values(), links=False)[0] - game
    same = merge_equal(tables, among)
    short = {a: i + 1 for i, a in enumerate(sorted(set(same.values())))}

    def swap(v):
        if isinstance(v, list):
            return ["t", short.get(same.get(str(v[1])), v[1])] if v and v[0] == "t" else [swap(x) for x in v]
        return v

    out = {}
    for a, i in short.items():
        t = tables[a]
        out[str(i)] = {"rows": [[swap(k), swap(v)] for k, v in t.get("rows", [])]} | ({"meta": swap(t["meta"])} if "meta" in t else {})
    return {a: swap(v) for a, v in returned.items()}, out


def write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def rebuild(held: dict, scripts: str, out: str, ours: dict, children: dict[str, list[str]] | None = None) -> dict:
    """Write the tree. `scripts` is the dump's folder of one container, for example scripts/ReplicatedFirst."""
    top = os.path.basename(os.path.normpath(scripts))
    found = sorted(glob.glob(os.path.join(scripts, "**", "*.luau"), recursive=True))
    # Games name many modules alike. Such a module goes by its path, or all but one of them would be lost.
    count = collections.Counter(os.path.basename(p)[:-5] for p in found)

    def ident(rel: str) -> str:
        rel = rel.replace("\\", "/")[:-5]
        name = rel.rsplit("/", 1)[-1]
        return rel if count[name] > 1 else name

    paths = {ident(os.path.relpath(p, scripts)): p for p in found}
    shared: dict[str, list[str]] = {}
    for m, p in paths.items():
        if count[name := os.path.basename(p)[:-5]] > 1:
            shared.setdefault(name, []).append(m)
    files = {ident(f.replace("\\", "/")[len(top) + 1:]): dict(v) for f, v in held["files"].items()
             if f.replace("\\", "/").startswith(top + "/")}
    if unclear := sorted(set(ours.get("files", {})) & set(shared)):
        raise ValueError(f"several modules are called {', '.join(unclear)}: give their values by path, as in "
                         f"{shared[unclear[0]][0]}")
    for m, v in ours.get("files", {}).items():
        files.setdefault(m, {}).update(v)
    modules = {m: a for m, a in held["modules"].items() if m in held["scripts"]}
    # Lists of things that only existed while the recorded game ran: same table, shared by whoever held it, but empty.
    gone = {str(a) for a in ours.get("empty", ())}
    if unknown := gone - held["tables"].keys():
        raise ValueError(f"to be emptied but not recorded: {sorted(unknown)}")
    held = {**held, "tables": {a: {**t, "rows": []} if a in gone else t for a, t in held["tables"].items()}}
    kept, loose, labels, gaps = reachable(files, held["tables"], held["modules"], [["t", a] for a in (*ours.get("tables", ()), *ours.get("empty", ()))])
    returned, more = content(held, kept)
    for m, r in held["returns"].items():
        labels[m].add(r[2])
    data = {"files": {m: [[n, v] for n, v in f.items()] for m, f in files.items()},
            "tables": {a: {k: v for k, v in held["tables"][a].items() if k in ("rows", "meta")} for a in kept} | more,
            "modules": held["modules"], "returns": held["returns"],
            "returned": {**returned, **{str(a): ["m", m] for m, a in held["scripts"].items() if m in held["modules"]}}}
    text = json.dumps(data, separators=(",", ":"))
    where = os.path.join(out, "Held")
    for i in range(0, len(text), PART):
        write(os.path.join(where, "Data", f"Part{i // PART + 1}.luau"), f"return {quote(text[i:i + PART], 4)}\n")
    shutil.copyfile(os.path.join(os.path.dirname(__file__), "held.luau"), os.path.join(where, "init.luau"))
    lost, bodies, haves = {}, {}, {}
    for m, p in paths.items():
        with open(p, encoding="utf-8") as f:
            body = bodies[m] = f.read()
        haves[m] = {n for n in labels.get(os.path.basename(p)[:-5], ())
                    if re.search(rf"^(local )?function {re.escape(n)}\(|^{re.escape(n)} = ", body, re.M)}
    for m, p in paths.items():
        body, have, name = bodies[m], set(haves[m]), os.path.basename(p)[:-5]
        alike = shared.get(name, [m])
        if gone := sorted(labels.get(name, set()).difference(*(haves[x] for x in alike))):
            lost[name] = gone
        only = sorted(n for n in have if sum(n in haves[x] for x in alike) == 1)
        # Also those nothing refers to: code at the top of a module, which is not recovered, handed them to the engine.
        have |= set(re.findall(r"^(?:local )?function (anonymous_\w+)\(", body, re.M))
        rel = os.path.relpath(p, scripts)
        if (children or {}).get(m) or any(q.startswith(p[:-5] + os.sep) for q in paths.values()):
            rel = os.path.join(rel[:-5], "init.luau")
        write(os.path.join(out, rel), wrap(m, body, files.get(m, {}), sorted(have), (name, only) if name in shared else None))
        for c in (children or {}).get(m, []):
            shutil.copyfile(c, os.path.join(out, os.path.dirname(rel), os.path.basename(c)))
    bare = sorted(set(held["scripts"]) - set(paths) - set(shared))
    code = {held["modules"][m]: m for m in paths if m in held["modules"]}
    taken = {"init"}  # a file of that name would become the folder itself
    for m in bare:  # a module that only passed another's table on loads that one first
        behind = code.get(held["modules"].get(m, 0))
        write(os.path.join(out, "Recorded", file_name(m, taken) + ".luau"),
              f"return {RUNTIME}.data({text_of(m)}" + (f", {text_of(behind)}" if behind else "") + ")\n")
    return {"modules": len(paths), "data_only": len(bare), "not_loaded": [m for m in bare if m not in modules and m not in held["returns"]],
            "tables": len(kept) + len(more), "returned": len(returned), "characters": len(text), "loose": sorted(loose), "functions_missing": lost, "gaps": dict(gaps),
            "shared_names": shared}


def cli_engine_rebuild(args) -> int:
    from ..proc.source import open_source
    with open(args.held, encoding="utf-8") as f:
        held = json.load(f)
    ours = {}
    if args.ours:
        with open(args.ours, encoding="utf-8") as f:
            ours = json.load(f)
    src = open_source(dump=args.source)
    idx = Index.load(args.index, src)
    with open(args.layout, encoding="utf-8") as f:
        layout = json.load(f)
    ex = Exporter(src, idx, layout, redactor(player_names(src, idx)), False, below(idx, []))
    children: dict[str, list[str]] = {}
    folders: set[str] = set()
    for m, a in held["scripts"].items():
        folder, taken = file_name(m, folders), set()
        for k in idx.children_of(a):
            if idx.obj[k][0] not in SCRIPTS:
                p = os.path.join(args.out + "_children", folder, file_name(idx.obj[k][1], taken) + ".rbxmx")
                write(p, ex.model(k))
                children.setdefault(m, []).append(p)
    r = rebuild(held, args.scripts, args.out, ours, children)
    for a in r["loose"]:
        if a in idx.obj and idx.obj[a][0] not in SCRIPTS:
            write(os.path.join(args.out, "Held", "Loose", str(a), "Item.rbxmx"), ex.model(a))
    print(f"{r['modules']} modules with code, {r['data_only']} with data only ({len(r['not_loaded'])} never loaded in the recording), "
          f"{r['tables']} tables, {r['characters']:,} characters")
    for m, n in r["functions_missing"].items():
        print(f"  not in the recovered code of {m}: {', '.join(n)}")
    for name, alike in sorted(r["shared_names"].items()):
        print(f"  {len(alike)} modules are called {name} ({', '.join(alike)}): each has its own file, but a reference by "
              "name reaches only a function one alone has, and what the recorded one returned is not known"
              + ("; its children are not placed" if name in children else ""))
    for why, n in sorted(r["gaps"].items(), key=lambda x: -x[1]):
        print(f"  gap {n:6} {why}")
    return 0
