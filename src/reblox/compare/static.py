"""Checks made from files alone. Each gives a block of counts: what was captured, what was rebuilt, how much of
the captured side is right or wrong, and how much could not be compared (`unknown`, never counted as right)."""
from __future__ import annotations

import collections
import math
import re

from .load import JOINTS, ROOTS, SCRIPTS, Node

SHOWN = 12
# how bad a gap is: what stops the game or what a player sees first comes first
SEVERITY = {"ground": 100, "terrain": 95, "running": 90, "scripts": 85, "joints": 80, "animations": 75,
            "parts_missing": 70, "objects": 60, "parts_position": 55, "parts_size": 50, "sounds": 45,
            "assets": 40, "parts_transparency": 38, "parts_collide": 36, "properties": 30, "parts_material": 25,
            "parts_colour": 20, "parts_rotation": 18}


def block(captured=0, rebuilt=0, right=0, wrong=0, unknown=0, examples=(), **more) -> dict:
    return {"captured": captured, "rebuilt": rebuilt, "right": right, "wrong": wrong, "unknown": unknown,
            "examples": list(examples)[:SHOWN], **more}


def unknown(reason: str, captured=0, rebuilt=0) -> dict:
    return block(captured, rebuilt, unknown=captured, reason=reason)


def gap(kind: str, count: int, of: int, text: str, examples=()) -> dict:
    return {"kind": kind, "count": count, "of": of, "text": text, "examples": list(examples)[:5]}


def order(gaps: list[dict]) -> list[dict]:
    """Worst first: by what is affected, then by the share of it, then by number."""
    return sorted(gaps, key=lambda g: (-SEVERITY.get(g["kind"], 10), -g["count"] / max(g["of"], 1), -g["count"]))


def match(captured: list[Node], rebuilt: list[Node], keys) -> list[tuple[Node, Node | None, int]]:
    """Pairs each captured object with one rebuilt one, trying the keys from strictest to loosest; an object is
    used once. (captured, rebuilt or None, which key matched)."""
    found: dict[int, tuple[Node, int]] = {}
    used: set[int] = set()
    for level, key in enumerate(keys):
        have = collections.defaultdict(collections.deque)
        for n in rebuilt:
            if id(n) not in used:
                have[key(n)].append(n)
        for i, c in enumerate(captured):
            if i not in found and (there := have.get(key(c))):
                n = there.popleft()
                used.add(id(n))
                found[i] = n, level
    return [(c, *found.get(i, (None, -1))) for i, c in enumerate(captured)]


LOOSE = (lambda n: (n.cls, n.path), lambda n: (n.cls, n.path[-2:]), lambda n: (n.cls, n.name))


def objects(captured: list[Node], rebuilt: list[Node]) -> tuple[dict, list[dict]]:
    pairs = match(captured, [n for n in rebuilt if len(n.path) > 1], LOOSE)
    zero = lambda: {"captured": 0, "rebuilt": 0, "same_path": 0, "moved": 0, "missing": 0}
    by_class, by_root = collections.defaultdict(zero), collections.defaultdict(zero)
    missing = collections.defaultdict(list)
    for c, n, level in pairs:
        how = "missing" if n is None else "same_path" if level == 0 else "moved"
        for table, key in ((by_class, c.cls), (by_root, c.path[0])):
            table[key]["captured"] += 1
            table[key][how] += 1
        if n is None:
            missing[c.path[0], c.cls].append(c.dotted)
    for n in rebuilt:
        if len(n.path) > 1 and n.path[0] in ROOTS:
            by_class[n.cls]["rebuilt"] += 1
            by_root[n.path[0]]["rebuilt"] += 1
    lost = sum(map(len, missing.values()))
    astray = [f"{c.dotted} (rebuilt as {n.dotted})" for c, n, _level in pairs
              if n is not None and c.path[0] in ROOTS and c.path[0] != n.path[0]]
    out = block(len(pairs), sum(v["rebuilt"] for v in by_root.values()), len(pairs) - lost, lost,
                examples=[p for v in missing.values() for p in v[:2]],
                moved=sum(v["moved"] for v in by_root.values()), elsewhere=len(astray), by_class=dict(by_class),
                by_root=dict(by_root))
    gaps = [gap("objects", len(v), by_class[cls]["captured"], f"{len(v)} of {by_class[cls]['captured']} {cls} "
                f"missing under {root}", v) for (root, cls), v in missing.items()]
    if astray:
        gaps.append(gap("objects", len(astray), len(pairs), f"{len(astray)} of {len(pairs)} objects are found only "
                        "under another service than captured", astray))
    return out, gaps


_RENAMED = re.compile(r"\bfunction method_")


def _lines(text: str) -> collections.Counter:
    text = _RENAMED.sub("function ", text)
    return collections.Counter(s for x in text.splitlines() if len(s := x.strip()) > 3 and not s.startswith("--"))


def _script_path(dotted: str) -> tuple[str, ...]:
    p = tuple(dotted.split("."))
    if len(p) > 3 and p[0] == "Players":
        to = {"PlayerScripts": ("StarterPlayer", "StarterPlayerScripts"), "PlayerGui": ("StarterGui",),
              "Backpack": ("StarterPack",)}.get(p[2])
        return to + p[3:] if to else p
    return p


def _originals(captured: list[dict], players: set) -> list[dict]:
    """Without the copies a running client made (under a player or their character) of a script that is also listed
    where it starts from: the rebuild holds it once."""
    def copy(path):
        p = path.split(".")
        return len(p) > 2 and (p[0] == "Players" and len(p) > 3 or p[0] == "Workspace" and p[1] in players)

    seen = {(c["path"].split(".")[-1], c["text"]) for c in captured if not copy(c["path"])}
    out = []
    for c in captured:
        if copy(c["path"]):
            key = c["path"].split(".")[-1], c["text"]
            if key in seen:
                continue
            seen.add(key)
        out.append(c)
    return out


def scripts(captured: list[dict], rebuilt: list[Node], players: set = frozenset(),
            unnamed: int = 0) -> tuple[dict, list[dict]]:
    """Each rebuilt script answers for one captured script only. `unnamed`: recovered scripts with no name to look
    for, counted as unknown. Whole: the rebuilt script holds at least nine tenths of the recovered lines. Stubbed: under a tenth.
    Changed: in between. Missing: no script of that name and none with those lines."""
    have = [(n, _lines(n.props.get("source", ""))) for n in rebuilt if n.cls in SCRIPTS]
    by_name, by_line = collections.defaultdict(list), collections.defaultdict(list)
    by_path = collections.defaultdict(list)
    for k, (n, lines) in enumerate(have):
        by_path[n.path].append(k)
        by_name[n.name].append(k)
        for line in lines:
            by_line[line].append(k)
    got: dict[str, list] = {"whole": [], "changed": [], "stubbed": [], "missing": [], "unknown": []}
    captured = _originals(captured, players)
    wants = [_lines(c["text"]) if c["text"] is not None else None for c in captured]
    paths = [_script_path(c["path"]) for c in captured]
    used: set[int] = set()
    taken: dict[int, int] = {}

    def cover(i, k):
        total = sum(wants[i].values()) if wants[i] else 0
        return sum((wants[i] & have[k][1]).values()) / total if total else 1.0

    # first those that are whole where they belong, so that no look-alike elsewhere takes their script
    for i, want in enumerate(wants):
        if want:
            k = next((k for k in by_path.get(paths[i], ()) if k not in used and cover(i, k) >= .9), None)
            if k is not None:
                taken[i] = k
                used.add(k)
    # then the rest, those with text before those without
    for i in sorted((i for i in range(len(captured)) if i not in taken), key=lambda i: not wants[i]):
        want, path = wants[i], paths[i]
        named = [k for k in by_name.get(path[-1], []) if k not in used]
        near = named
        if want and not any(cover(i, k) >= .9 for k in near):
            # a rebuild may have renamed it: look where its rarest line is
            rare = min(want, key=lambda x: len(by_line.get(x, ())) or 10 ** 9)
            near = near + [k for k in by_line.get(rare, []) if k not in used][:50]
        best = max(near, key=lambda k: (cover(i, k), have[k][0].path == path), default=None)
        if best is not None and (best in named or cover(i, best) >= .9):
            taken[i] = best
            used.add(best)

    for i, c in enumerate(captured):
        want, best = wants[i], taken.get(i)
        total = sum(want.values()) if want else 0
        if best is None:
            state = "missing"
        elif want is None or not total:
            state = "unknown"
        else:
            share = cover(i, best)
            state = "whole" if share >= .9 else "stubbed" if share < .1 else "changed"
        got[state].append(c["path"])
    n = {k: len(v) for k, v in got.items()}
    bad = n["missing"] + n["stubbed"] + n["changed"]
    out = block(len(captured) + unnamed, len(have), n["whole"], bad, n["unknown"] + unnamed,
                got["missing"] + got["stubbed"] + got["changed"], unnamed=unnamed,
                **{k: v for k, v in n.items() if k != "unknown"})
    gaps = [gap("scripts", n[k], len(captured), f"{n[k]} of {len(captured)} scripts {k}", got[k])
            for k in ("missing", "stubbed", "changed") if n[k]]
    return out, gaps


def _cell(p) -> tuple:
    return tuple(math.floor(v) for v in p)


def _nearest(c: Node, pool: list[int], parts: list[Node], used: set) -> int | None:
    free = [k for k in pool if k not in used]
    at = c.props["cf"][:3]
    return min(free, key=lambda k: (math.dist(at, parts[k].props["cf"][:3]),
                                    math.dist(c.props["size"], parts[k].props["size"])), default=None)


def pair_parts(captured: list[Node], rebuilt: list[Node]) -> list[tuple[Node, Node | None]]:
    """By place first (same name, then any name of the same size), then what is left by name and folder, so a part
    that was moved is told apart from one that is gone."""
    used: set[int] = set()
    found: dict[int, int] = {}
    cells = collections.defaultdict(list)
    for k, n in enumerate(rebuilt):
        cells[_cell(n.props["cf"][:3])].append(k)

    def near(c):
        x, y, z = _cell(c.props["cf"][:3])
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for dz in (-1, 0, 1):
                    yield from cells.get((x + dx, y + dy, z + dz), ())

    def take(i, k):
        if k is not None:
            found[i] = k
            used.add(k)

    for same in (lambda c, n: c.name == n.name, lambda c, n: math.dist(c.props["size"], n.props["size"]) < .05):
        for i, c in enumerate(captured):
            if i not in found:
                at = c.props["cf"][:3]
                take(i, _nearest(c, [k for k in near(c) if same(c, rebuilt[k])
                                     and math.dist(at, rebuilt[k].props["cf"][:3]) < .05], rebuilt, used))
    size = lambda n: tuple(round(v, 1) for v in n.props["size"])
    for key in (lambda n: (n.path[-2:], size(n)), lambda n: n.path[-2:], lambda n: (n.name, size(n))):
        pool = collections.defaultdict(list)
        for k, n in enumerate(rebuilt):
            if k not in used:
                pool[key(n)].append(k)
        for i, c in enumerate(captured):
            if i not in found and (there := pool.get(key(c))):
                if len(there) > 200:  # hundreds of alike parts: any one of them will do
                    k = next((k for k in there if k not in used), None)
                else:
                    k = _nearest(c, there, rebuilt, used)
                take(i, k)
    return [(c, rebuilt[found[i]] if i in found else None) for i, c in enumerate(captured)]


def _differs(attr: str, a, b) -> bool:
    if attr == "position":
        return math.dist(a, b) > .05
    if attr == "rotation":
        return max(abs(x - y) for x, y in zip(a, b)) > .01
    if attr == "size":
        return any(abs(x - y) > max(.02, .005 * abs(x)) for x, y in zip(a, b))
    if attr == "colour":
        return any(abs(x - y) > 2 for x, y in zip(a, b))
    if attr == "transparency":
        return abs(a - b) > .02
    return a != b


def _attr(n: Node, attr: str):
    if attr in ("position", "rotation"):
        cf = n.props.get("cf")
        return None if cf is None else cf[:3] if attr == "position" else cf[3:]
    return n.props.get(attr)


ATTRS = ("position", "rotation", "size", "colour", "material", "transparency", "collide")


def parts(captured: list[Node], rebuilt: list[Node], reader: str) -> tuple[dict, list[dict]]:
    cap = [n for n in captured if "cf" in n.props and "size" in n.props and n.path[:2] != ("Workspace", "Camera")]
    reb = [n for n in rebuilt if "cf" in n.props and "size" in n.props]
    if not cap:
        return unknown("no captured part placements (map/parts.jsonl or exported models)", 0, len(reb)), []
    pairs = pair_parts(cap, reb)
    attrs = {a: {"compared": 0, "wrong": 0, "unknown": 0, "examples": []} for a in ATTRS}
    lost, wrong, unsure, hidden = [], 0, 0, []
    for c, n in pairs:
        if n is None:
            lost.append(c.dotted)
            continue
        bad = blind = False
        for a in ATTRS:
            x, y, t = _attr(c, a), _attr(n, a), attrs[a]
            if x is None or y is None:
                t["unknown"] += 1
                blind = blind or a in ("position", "size")
                continue
            t["compared"] += 1
            if _differs(a, x, y):
                bad = True
                t["wrong"] += 1
                if len(t["examples"]) < SHOWN:
                    t["examples"].append(f"{c.dotted}: {_short(x)} captured, {_short(y)} rebuilt")
                if a == "transparency" and x < 1 <= y:
                    hidden.append(c.dotted)
        wrong += bad
        unsure += blind and not bad
    right = len(pairs) - len(lost) - wrong - unsure
    out = block(len(cap), len(reb), right, wrong + len(lost), unsure, lost, missing=len(lost), attributes=attrs,
                not_drawn=len(hidden), reader=reader)
    gaps = []
    if lost:
        gaps.append(gap("parts_missing", len(lost), len(cap), f"{len(lost)} of {len(cap)} captured parts missing", lost))
    if hidden:
        gaps.append(gap("ground", len(hidden), len(cap), f"{len(hidden)} visible parts are fully transparent in "
                        "the rebuild", hidden))
    for a, t in attrs.items():
        if t["wrong"]:
            gaps.append(gap(f"parts_{a}", t["wrong"], t["compared"], f"{t['wrong']} of {t['compared']} parts have "
                            f"another {a}", t["examples"]))
    return out, gaps


def _short(v) -> str:
    return str([round(x, 2) for x in v]) if isinstance(v, (list, tuple)) else \
        str(round(v, 3)) if isinstance(v, float) else str(v)


def joints(captured: list[Node], rebuilt: list[Node], names: dict) -> tuple[dict, list[dict]]:
    """A joint is right when the rebuild has it with both ends set, and to parts of the captured names where
    those are known. `names` maps a node id of either side to its name."""
    cap = [n for n in captured if n.cls in JOINTS]
    reb = [n for n in rebuilt if n.cls in JOINTS]
    lost, loose, other, right, unsure = [], [], [], 0, 0
    def ends_of(side):
        return lambda n: tuple(names.get((side, n.props[k])) for k in ("part0", "part1") if n.props.get(k))

    # many joints share one path: those with the same parts on both ends are paired first
    a, b = ends_of("c"), ends_of("r")
    of = lambda n: a(n) if id(n) in mine else b(n)
    mine = {id(n) for n in cap}
    for c, n, _level in match(cap, reb, [lambda n, k=k: (k(n), of(n)) for k in LOOSE] + list(LOOSE)):
        if n is None:
            lost.append(c.dotted)
        elif not (n.props.get("part0") and n.props.get("part1")):
            loose.append(n.dotted)
        else:
            ends = [(c.props.get(k), n.props.get(k)) for k in ("part0", "part1")]
            want = [(names.get(("c", a)), names.get(("r", b))) for a, b in ends if a]
            if not want or any(a is None for a, _ in want):
                unsure += 1
            elif any(a != b for a, b in want):
                other.append(n.dotted)
            else:
                right += 1
    bad = len(lost) + len(loose) + len(other)
    open_there = sum(1 for c in cap if "part0" in c.props and not (c.props["part0"] and c.props["part1"]))
    out = block(len(cap), len(reb), right, bad, unsure, loose + other + lost, missing=len(lost), unlinked=len(loose),
                other_parts=len(other), ends_not_compared=unsure, without_ends_in_captured_files=open_there)
    out["note"] = "ends_not_compared joints are present and linked, but their parts are unchecked: they count as unknown"
    gaps = [gap("joints", len(v), len(cap) or 1, f"{len(v)} of {len(cap)} joints {what}", v) for v, what in
            ((loose, "have no Part0 or Part1"), (other, "join other parts"), (lost, "are missing")) if v]
    if loose and open_there:
        gaps[0]["text"] += f" ({open_there} joints have none in the captured files either)"
    return out, gaps


def asset_ids(nodes: list[Node]) -> dict[str, set[str]]:
    """{kind: ids} named by properties."""
    from ..worldmap.parts import ASSET
    out = collections.defaultdict(set)
    for n in nodes:
        for prop, text in n.props.get("assets", ()):
            if m := ASSET.search(text) or re.search(r"rbxasset\w*://(\d+)", text):
                kind = ("sound" if prop == "SoundId" or n.cls == "Sound" else "mesh" if prop == "MeshId"
                        else "other" if prop == "AnimationId" or n.cls == "Animation" else "image")
                out[kind].add(m[1])
    return dict(out)


def assets(captured: set[str], rebuilt: list[Node]) -> tuple[dict, list[dict]]:
    have = set().union(*asset_ids(rebuilt).values(), set())
    for n in rebuilt:
        have.update(re.findall(r"rbxassetid://(\d+)", n.props.get("source", "")))
    if not captured:
        return unknown("the captured files name no assets", 0, len(have)), []
    lost = sorted(captured - have, key=int)
    out = block(len(captured), len(have), len(captured) - len(lost), len(lost), examples=lost)
    return out, [gap("assets", len(lost), len(captured), f"{len(lost)} of {len(captured)} captured asset ids are "
                     "referenced nowhere in the rebuild", lost)] if lost else []


def terrain(has_terrain: bool | None, captured_files: int, rebuilt: list[Node],
            empty: bool = False, was=None, now=None, unread: int = 0) -> tuple[dict, list[dict]]:
    """`empty`: the `terrain` command read the grid of this place and no cell held anything.
    `was`, `now`: the captured and the rebuilt `terrain.voxels.Voxels`, compared cell by cell when both are there.
    `unread`: cubes of the captured grid that could not be read, so extra cells of the rebuild prove nothing."""
    grid = max((n.props.get("grid", 0) for n in rebuilt if n.cls == "Terrain"), default=0)
    if empty and not captured_files:
        if grid > 2:
            return block(1, 1, wrong=1), [gap("terrain", 1, 1, "terrain in the rebuild, none in the captured place")]
        return block(1, 1, right=1, reason="the captured place has no terrain cells"), []
    if not captured_files:
        why = "terrain was not captured" if has_terrain is not False else "the captured place has no Terrain object"
        return unknown(why, int(bool(has_terrain)), int(grid > 2)), []
    if was is not None and now is not None and was.side == now.side:
        right, held, built = 0, was.cells(), now.cells()
        for at, cube in was.cubes.items():
            if at in now.cubes:
                same = cube[0] != 0
                for a, b in zip(cube, now.cubes[at]):
                    same &= a == b
                right += int(same.sum())
        inside = built
        if unread:
            inside = sum(int((now.cubes[at][0] != 0).sum()) for at in was.cubes if at in now.cubes)
        wrong = max(held, inside) - right
        return block(held, built, right=right, wrong=wrong, unknown=built - inside, unread_cubes=unread), (
            [gap("terrain", wrong, held, "terrain cells differ from the captured ones")] if wrong else [])
    if grid > 2:  # an empty grid is two bytes of header
        return block(1, 1, unknown=1, reason="the rebuild holds voxels; their cells are not compared here",
                     bytes=grid), []
    return block(1, 0, wrong=1), [gap("terrain", 1, 1, "captured terrain, none in the rebuild")]
