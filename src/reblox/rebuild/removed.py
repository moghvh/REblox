"""Objects a game's own code reads once and then destroys, put back so the code can read them again.

A capture is taken after the start, so `local T = Hotbar.Template ... T:Destroy()` finds no Template in the rebuilt
place and the script stops there. What memory still proves is put back and tagged: a destroyed object some variable still
holds, its children by the names the code filed them under, or a copy the code made of it. The rest is only listed."""
from __future__ import annotations

import re
from collections import Counter, defaultdict

from ..graph.strings import find_strings
from ..graph.tables import find_tables_with_keys
from ..worldmap.tables import Heap
from .messages import ASSIGN

RESTORED = "RebuildRestored"
STEP = re.compile(r"""\.([A-Za-z_]\w*)|\["([^"]+)"\]|:(WaitForChild|FindFirstChild|FindFirstAncestor|GetService)\("([^"]+)"[^()]*\)""")
HEAD = re.compile(r"[A-Za-z_]\w*")
MIN_KEYS = 3        # so many names must agree before a table is taken for the one the code filled


class Paths:
    """Which object an expression in a script means."""

    def __init__(self, idx, game: int, me: int | None):
        self.idx, self.game, self.me = idx, game, me

    def child(self, a: int, name: str) -> int | None:
        kids = self.idx.children_of(a)
        return next((k for k in kids if self.idx.obj[k][1] == name), None)

    def walk(self, expr: str, script: int, assigned: dict, depth: int = 0) -> tuple[int | None, list[str]]:
        """(the object reached, the names after it that lead nowhere); (None, []) for what is no plain path."""
        head = HEAD.match(expr)
        if not head or depth > 6:
            return None, []
        word, at = head[0], head.end()
        if word in assigned:
            if len(assigned[word]) != 1:
                return None, []
            a, rest = self.walk(next(iter(assigned[word])), script, assigned, depth + 1)
        else:
            a, rest = {"game": self.game, "script": script, "workspace": self.child(self.game, "Workspace")}.get(word), []
        if a is None:
            return None, []
        while at < len(expr):
            m = STEP.match(expr, at)
            if not m:
                return None, []
            at, name = m.end(), m[1] or m[2] or m[4]
            if rest:
                rest = [*rest, name]
            elif m[3] == "FindFirstAncestor":
                while a in self.idx.obj and self.idx.obj[a][1] != name:
                    a = self.idx.obj[a][2]
                if a not in self.idx.obj:
                    return None, []
            elif m[1] == "Parent":
                a = self.idx.obj[a][2]
                if a not in self.idx.obj:
                    return None, []
            elif m[1] == "LocalPlayer" and self.me is not None:
                a = self.me
            elif m[3] == "GetService":
                a = next((k for k in self.idx.children_of(self.game) if self.idx.obj[k][0] == name), None)
                if a is None:
                    return None, []
            elif (k := self.child(a, name)) is not None:
                a = k
            else:
                rest = [name]
        return a, rest


def wanted(paths: Paths, sources: dict[int, str]) -> list[dict]:
    """What scripts name by a plain path, destroy themselves, and the tree no longer has."""
    out, seen = [], set()
    for script, text in sources.items():
        assigned = defaultdict(set)
        for m in ASSIGN.finditer(text):
            assigned[m[1]].add(m[2].strip())
        for var, exprs in assigned.items():
            v = re.escape(var)
            if len(exprs) != 1 or not re.search(rf"^\s*{v}(?::Destroy\(\)|:Remove\(\)|\.Parent = nil\b)", text, re.M):
                continue
            a, rest = paths.walk(next(iter(exprs)), script, assigned)
            if a is None or len(rest) != 1 or (a, rest[0]) in seen:
                continue
            seen.add((a, rest[0]))
            want = {"script": script, "parent": a, "name": rest[0], "copies_in": set(), "reads": set(), "filed": False}
            for m in re.finditer(rf"^\s*(?:local )?(\w+) = {v}:Clone\(\)", text, re.M):
                for p in re.finditer(rf"^\s*{m[1]}\.Parent = ([^\n]+)$", text, re.M):
                    to, more = paths.walk(p[1].strip(), script, assigned)
                    if to is not None and not more:
                        want["copies_in"].add(to)
            for m in re.finditer(rf"^([ \t]*)for [^\n]*?(\w+) in (?:i?pairs\()?{v}:GetChildren\(\)\)? do\n(.*?)^\1end", text, re.M | re.S):
                keys = [rf"{m[2]}\.Name", *re.findall(rf"^\s*local (\w+) = {m[2]}\.Name$", m[3], re.M)]      # or a local that holds it
                want["filed"] |= bool(re.search(rf"\[(?:{'|'.join(keys)})\] = ", m[3]))
                want["reads"] |= set(re.findall(rf"\b{m[2]}\.([A-Z]\w*)\b(?!\()", m[3])) - {"Name", "Parent"}
            out.append(want)
    return out


def _shape(idx, a: int) -> Counter:
    """Classes and names of everything below an object."""
    out, todo = Counter(), list(idx.children_of(a))
    while todo:
        k = todo.pop()
        out[idx.obj[k][:2]] += 1
        todo += idx.children_of(k)
    return out


def filed(src, idx, want: dict, loose: list[int], classes: dict) -> tuple[list[int], str]:
    """The children of a destroyed container, by the keys of the table the code filed them under."""
    if not want["filed"] or not want["reads"]:
        return [], "the code keeps no table of its children by name"
    fit = {c for c, props in classes.items() if want["reads"] <= props.keys()}
    by = defaultdict(list)
    for a in loose:
        cls, name, _ = idx.obj[a]
        if cls in fit and name and name != cls:
            by[name].append(a)
    at = {a for found in (find_strings(src, sorted(by)) if len(by) >= MIN_KEYS else {}).values() for a in found}
    heap, sets = Heap(src), {}
    for t, names in find_tables_with_keys(src, at).items():
        keys = set(heap.table(t) or ()) if len(names) >= MIN_KEYS else set()
        if len(keys) >= MIN_KEYS and keys <= by.keys():
            sets[frozenset(keys)] = t
    if len(sets) != 1:
        return [], f"{len(sets)} tables could be the one its children were filed in"
    keys = next(iter(sets))
    one = [by[k][0] for k in sorted(keys) if len(by[k]) == 1]
    many = sorted(k for k in keys if len(by[k]) > 1)
    return one, f"{len(one)} of {len(keys)} children by the names in the table the code filled" + (
        f"; several destroyed objects are called {', '.join(many)}: left out" if many else "")


def restore(src, idx, game: int, me: int | None, sources: dict[int, str], classes: dict, held=None) -> dict:
    """Changes `idx` so that what can be proven is back in the tree. `held` is the index of every object in memory: the
    game's tree alone has none of the destroyed ones.
    {objects: every address put back, removed: copies taken out, restored: [...], missing: [...]} (paths by address)"""
    out = {"objects": set(), "removed": set(), "restored": [], "missing": []}
    wants = wanted(Paths(idx, game, me), sources)
    held = held or idx
    loose = [a for a, (_c, _n, p) in held.obj.items() if p not in held.obj and a != game] if wants else []
    for w in wants:
        row = {k: w[k] for k in ("script", "parent", "name")}
        same = [a for a in loose if held.obj[a][1] == w["name"]]
        kinds = {held.obj[a][0] for a in same}
        copies = [k for to in w["copies_in"] for k in idx.children_of(to) if idx.obj[k][0] in kinds]
        if copies:
            shapes = [_shape(idx, k) for k in copies]
            if len({idx.obj[k][0] for k in copies}) > 1 or any(s != shapes[0] for s in shapes):
                out["missing"].append(row | {"why": "the objects where its copies went are not all alike"})
                continue
            first, *others = copies
            _put(idx, first, w["parent"], w["name"])
            for k in others:
                _put(idx, k, 0, idx.obj[k][1])
            out["objects"].add(first)
            out["removed"] |= set(others)
            out["restored"].append(row | {"object": first, "how": f"one of {len(copies)} copies the code made of it, with the values "
                                          "that copy had; the code makes the others again"})
        elif len(same) == 1:
            a, kids, how = same[0], [], ""
            if not held.children_of(a) and (w["reads"] or w["filed"]):
                kids, how = filed(src, held, w, [k for k in loose if k != a], classes)
            if (w["reads"] or w["filed"]) and not kids and not held.children_of(a):
                out["missing"].append(row | {"why": f"found without its children: {how}"})
                continue
            back = [b for k in (a, *kids) for b in _bring(idx, held, k)]
            _put(idx, a, w["parent"], w["name"])
            for k in kids:
                _put(idx, k, a, idx.obj[k][1])
            out["objects"] |= set(back)
            out["restored"].append(row | {"object": a, "how": "the destroyed object itself, still held" + (f"; {how}" if how else "")})
        else:
            out["missing"].append(row | {"why": f"{len(same)} destroyed objects have this name" if same else "no trace of it is left"})
    return out


def _bring(idx, held, a: int) -> list[int]:
    """An object and everything below it, entered in the tree's index as memory holds it."""
    out, todo = [], [a]
    while todo:
        k = todo.pop()
        out.append(k)
        kids = held.children_of(k)
        if k not in idx.obj:
            idx.obj[k] = held.obj[k]
            idx.kids[k] = list(kids)
        todo += kids
    return out


def _put(idx, a: int, parent: int, name: str) -> None:
    cls, _, old = idx.obj[a]
    idx.obj[a] = (cls, name, parent)
    if a in idx.kids.get(old, ()):
        idx.kids[old].remove(a)
    idx.kids.setdefault(parent, []).append(a)
