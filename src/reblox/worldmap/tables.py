"""Worlds that scripts keep in Luau tables: placed objects, lists of placements and tile grids.

Nothing here knows a game. Objects are tables with a metatable, their class is the script that defined
it, and placements and grids are recognised by the shape of the values.
"""
from __future__ import annotations

import math
import re
import struct
from collections import Counter, defaultdict

import numpy as np

from ..bytecode.dump import _CLOSURE_PROTO
from ..bytecode.live import P_SOURCE, T_BOOL, T_FUN, T_NIL, T_NUM, T_STR, T_TAB, T_VEC, redact
from ..graph.layout import DEFAULT_PROFILE, read_string

ENGINE = ("CorePackages", "CoreGui", "RobloxGui", "RobloxReplicatedStorage", "BuiltInPlugins")
SAMPLE, DEPTH, BUDGET = 12, 4, 3000
FIELDS, FIELD_DEPTH = 600, 2
MIN_GRID, MAX_PER_CLASS = 64, 20000
MANY = 16  # a table with more string keys than this holding only tables is a collection, not a record
_PERSON = re.compile(r"user_?id|player_?id|account_?id", re.I)  # numbers that identify people are never written
_POSITION = re.compile(r"(^|[._])\w*pos(ition)?$", re.I)
_ASSET = re.compile(r"(?:rbxassetid://|roblox\.com/asset/?\?id=)\d+")


class Ref(tuple):
    """(type tag, address) of a value that is not a scalar."""
    __slots__ = ()


class Heap:
    """Decoded tables of one memory source."""

    def __init__(self, src):
        self.src, self._text, self._names = src, {}, {}

    def text(self, a: int) -> str | None:
        if a not in self._text:
            s = read_string(self.src, a, DEFAULT_PROFILE, maxlen=4096, printable=False)
            self._text[a] = s.decode("utf-8", "replace") if isinstance(s, bytes) else s
        return self._text[a]

    def _value(self, b, o):
        t = b[o + 12]
        if t == T_NIL:
            return None
        if t == T_NUM:
            return struct.unpack_from("<d", b, o)[0]
        if t == T_VEC:
            return struct.unpack_from("<3f", b, o)
        v = struct.unpack_from("<Q", b, o)[0]
        if t == T_BOOL:
            return bool(v & 1)
        return self.text(v) if t == T_STR else Ref((t, v))

    def table(self, a: int, limit: int = 1 << 20, every: bool = False) -> dict | None:
        """Its entries. Keys other than numbers and texts are left out unless `every` is set."""
        h = self.src.read(a, 48)
        if not h or h[0] != T_TAB or h[4] > 25:
            return None
        n, size = 1 << h[4], struct.unpack_from("<i", h, 8)[0]
        nodes, arr = struct.unpack_from("<QQ", h, 32)
        if size < 0 or size > limit or n > limit:
            return None
        d = {}
        ab = self.src.read(arr, 16 * size) if size else None
        for i in range(size if ab else 0):
            if (v := self._value(ab, 16 * i)) is not None:
                d[i + 1] = v
        nb = self.src.read(nodes, 32 * n)
        for o in range(0, 32 * n if nb else 0, 32):
            kt = nb[o + 28] & 15
            if (kt not in (T_NUM, T_STR) and not every) or (v := self._value(nb, o)) is None:
                continue
            if kt not in (T_NUM, T_STR):
                k = self._value(nb[o + 16:o + 28] + bytes([kt]), 0)
            elif kt == T_STR:
                k = self.text(struct.unpack_from("<Q", nb, o + 16)[0])
            else:
                k = struct.unpack_from("<d", nb, o + 16)[0]
                k = int(k) if math.isfinite(k) and k == int(k) else k
            if k is not None:
                d[k] = v
        return d

    def meta(self, a: int) -> int:
        h = self.src.read(a, 24)
        return struct.unpack_from("<Q", h, 16)[0] if h and h[0] == T_TAB else 0

    def _script(self, closure: int) -> str | None:
        b = self.src.read(closure + _CLOSURE_PROTO, 8)
        at = struct.unpack("<Q", b)[0] + P_SOURCE if b else 0
        b = self.src.read(at, 8) if 0x10000 < at < 1 << 47 else None
        s = self.text(struct.unpack("<Q", b)[0] ^ at) if b else None
        return redact(s).lstrip("=@") if s and "." in s and s.isprintable() else None

    def class_name(self, metatable: int) -> str | None:
        """Path of the script that defined the metatable: its `new`, else the script most methods share."""
        if metatable not in self._names:
            mt = self.table(metatable, 1 << 14) or {}
            idx = mt.get("__index")
            if isinstance(idx, Ref) and idx[0] == T_TAB and idx[1] != metatable:
                mt = {**(self.table(idx[1], 1 << 14) or {}), **mt}
            fns = {k: v[1] for k, v in mt.items() if isinstance(v, Ref) and v[0] == T_FUN}
            name = self._script(fns["new"]) if "new" in fns else None
            if name is None:
                c = Counter(filter(None, (self._script(f) for f in list(fns.values())[:12])))
                name = c.most_common(1)[0][0] if c else None
            self._names[metatable] = name
        return self._names[metatable]


def find_objects(src, chunk: int = 64 << 20) -> dict[int, np.ndarray]:
    """{metatable: table addresses} for every table header whose metatable is itself a table."""
    u = np.uint64
    metas, addrs = [], []
    for base, d in src.iter_readable(chunk=chunk):
        q = np.frombuffer(d, u, len(d) // 8)
        if len(q) < 6 or base % 8:
            continue
        w = q[:-5]
        j = np.nonzero((w & u(255)) == u(T_TAB))[0]
        w = w[j]
        m, n = q[j + 2], q[j + 4]
        ok = ((w >> u(32)) & u(255)) < u(26)
        for p in (m, n):
            ok &= (p > u(0x10000)) & (p < u(1 << 47)) & (p % u(8) == 0)
        metas.append(m[ok])
        addrs.append(u(base) + j[ok].astype(u) * u(8))
    if not metas:
        return {}
    m, a = np.concatenate(metas), np.concatenate(addrs)
    order = np.lexsort((a, m))
    m, a = m[order], a[order]
    cut = np.nonzero(np.diff(m))[0] + 1
    out = {}
    for g, mt in zip(np.split(a, cut), m[np.concatenate(([0], cut))] if len(m) else ()):
        h = src.read(int(mt), 8)
        if h and h[0] == T_TAB:
            out[int(mt)] = np.unique(g)
    return out


def _collection(t: dict) -> bool:
    return len(t) > MANY and all(isinstance(v, Ref) and v[0] == T_TAB for v in t.values())


def _is_int(v) -> bool:
    return isinstance(v, float) and v == v and abs(v) < 1 << 53 and v == int(v)


def _grid_like(t: dict) -> bool:
    return len(t) >= MIN_GRID and all(type(k) is int and 0 <= k < 1 << 24 for k in t) and all(
        _is_int(v) for v in t.values())


class Extractor:
    def __init__(self, src, strings: bool = False):
        self.h, self.strings = Heap(src), strings
        self.ids: dict[int, int] = {}
        self.shared: set[int] = set()

    # -- walking one object
    def walk(self, root: int):
        """Tables owned by an object: (pattern, path, table). Stops at objects of another named class."""
        todo, seen, n = [((), (), root)], {root}, 0
        while todo and n < BUDGET:
            nxt = []
            for pat, path, a in todo:
                t = self.h.table(a)
                n += 1
                if t is None:
                    continue
                yield pat, path, t
                if len(path) >= DEPTH or n >= BUDGET:
                    continue
                star = _collection(t)
                for k, v in t.items():
                    if isinstance(v, Ref) and v[0] == T_TAB and v[1] not in seen and v[1] not in self.shared \
                            and v[1] not in self.ids:
                        seen.add(v[1])
                        nxt.append((pat + ("*" if star or not isinstance(k, str) else k,), path + (k,), v[1]))
            todo = nxt

    def fields(self, t: dict) -> dict:
        """Scalars of a table and of the tables it holds, two levels down, as {dotted path: value}."""
        out, todo, seen = {}, [("", t)], set()
        for depth in range(FIELD_DEPTH + 1):
            nxt = []
            for pre, d in todo:
                if len(d) > FIELDS:
                    continue
                for k, v in d.items():
                    if len(out) >= FIELDS:
                        return out
                    p = f"{pre}{k}"
                    if _PERSON.search(p):
                        continue
                    if isinstance(v, Ref):
                        if v[0] != T_TAB:
                            continue
                        if v[1] in self.ids:
                            out[p] = {"ref": self.ids[v[1]]}
                            if depth:  # another object: its own row has the rest
                                continue
                        if depth < FIELD_DEPTH and v[1] not in seen and v[1] not in self.shared:
                            seen.add(v[1])
                            nxt.append((p + ".", v[1]))
                    elif isinstance(v, str):
                        if self.strings or _ASSET.search(v):
                            out[p] = v
                    elif isinstance(v, bool) or all(map(math.isfinite, v if isinstance(v, tuple) else (v,))):
                        out[p] = v
            todo = [(p, d) for p, a in nxt if (d := self.h.table(a, 1 << 12))]
        return out

    # -- recognising
    @staticmethod
    def placement(samples: list[dict]) -> str | None:
        """Field path of the position: a vector named like a position, or an x, y pair, held by most samples."""
        have, values = Counter(), defaultdict(set)
        for f in samples:
            for p, v in f.items():
                if isinstance(v, tuple):
                    have[p] += 1
                    values[p].add(v)
                elif p.rpartition(".")[2] in ("x", "X") and type(v) is float:
                    y = f.get(p[:-1] + ("y" if p[-1] == "x" else "Y"))
                    if type(y) is float:
                        have[p] += 1
                        values[p].add((v, y))
        best = None
        for p, n in have.items():
            pair = p.rpartition(".")[2] in ("x", "X")
            leaf = p.rpartition(".")[0] if pair else p
            named = bool(_POSITION.search(leaf))
            exact = leaf.lower().rpartition(".")[2] in ("position", "pos", "worldposition")
            if n < (.5 if exact else .8) * len(samples) or not any(any(v) for v in values[p]) or not named and (
                    not pair or len(values[p]) < 2 or re.search(r"size|scale|anchor|offset", leaf, re.I)):
                continue
            score = (exact, named, len(values[p]), -p.count("."), -len(p))
            if best is None or score > best[0]:
                best = (score, p)
        return best[1] if best else None

    @staticmethod
    def at(f: dict, p: str):
        v = f.get(p)
        if isinstance(v, tuple) or v is None:
            return v
        y = f.get(p[:-1] + ("y" if p[-1] == "x" else "Y"))
        return None if y is None else (v, y)

    def survey(self, addrs) -> dict:
        """What a class holds, judged on a sample: {"place", "records": {pattern: place}, "grids"}."""
        pick = [int(addrs[i]) for i in np.unique(np.linspace(0, len(addrs) - 1, min(SAMPLE, len(addrs))).astype(int))]
        groups, grids, own = defaultdict(list), set(), []
        for a in pick:
            for pat, _path, t in self.walk(a):
                if not pat:
                    own.append(self.fields(t))
                elif _grid_like(t):
                    grids.add(pat)
                elif pat[-1] == "*" and len(groups[pat]) < 60:
                    groups[pat].append(self.fields(t))
        records = {p: place for p, g in groups.items() if len(g) >= 2 and (place := self.placement(g))}
        return {"place": self.placement(own) if own else None, "records": records, "grids": grids}

    def _shared(self, groups) -> set[int]:
        """Tables many objects of one class point at: common settings or the scene, not part of any one."""
        out = set()
        for addrs in groups:
            if len(addrs) < 4:
                continue
            c = Counter()
            pick = addrs[:: max(1, len(addrs) // SAMPLE)][:SAMPLE]
            for a in pick:
                c.update({v[1] for v in (self.h.table(int(a), 1 << 12) or {}).values()
                          if isinstance(v, Ref) and v[0] == T_TAB})
            out |= {t for t, n in c.items() if n > len(pick) / 2}
        return out

    def run(self, say=lambda m: None):
        """(objects, grids, report)."""
        by: dict[str, list] = defaultdict(list)
        for mt, a in find_objects(self.h.src).items():
            name = self.h.class_name(mt)
            if name and not any(e in name for e in ENGINE):
                by[name].append(a)
        classes = {k: np.unique(np.concatenate(v)) for k, v in sorted(by.items())}
        say(f"{len(classes)} script classes, {sum(map(len, classes.values()))} objects")
        self.ids = {int(a): i for i, a in enumerate(np.unique(np.concatenate(list(classes.values()))))} if classes else {}
        self.shared = self._shared(classes.values())
        objects, grids, report = [], [], {}
        for name, addrs in classes.items():
            s = self.survey(addrs)
            if not (s["place"] or s["records"] or s["grids"]):
                continue
            c = Counter()
            for a in map(int, addrs[:MAX_PER_CLASS]):
                me = self.ids[a]
                walk = self.walk(a) if s["records"] or s["grids"] else ((((), (), t),) if (t := self.h.table(a)) else ())
                for pat, path, t in walk:
                    where = ".".join(map(str, path))
                    if not pat or pat in s["records"]:
                        place = s["records"][pat] if pat else s["place"]
                        f = self.fields(t)
                        row = {"class": name if not pat else f"{name}:{'.'.join(pat)}", "id": me}
                        if pat:
                            row = {"class": row["class"], "owner": me, "path": where}
                        pos = self.at(f, place) if place else None
                        if pat and pos is None:
                            continue
                        c["records" if pat else "objects"] += 1
                        objects.append({**row, "position": pos, "fields": f})
                    elif pat in s["grids"] and t and all(type(k) is int for k in t) and all(map(_is_int, t.values())):
                        keys = sorted(t)
                        g = {"class": name, "owner": me, "path": where, "first": keys[0], "values": [int(t[k]) for k in keys]}
                        if keys[-1] - keys[0] + 1 != len(keys):
                            g["keys"] = keys
                        grids.append(g)
                        c["grids"] += 1
            if len(addrs) > MAX_PER_CLASS:
                c["not_written"] = len(addrs) - MAX_PER_CLASS
            report[name] = {**c, "found": len(addrs), "position_field": s["place"],
                            "record_position_fields": {".".join(p): v for p, v in s["records"].items()}}
        self._link(objects, grids)
        return objects, grids, report

    @staticmethod
    def _link(objects, grids):
        """Give each grid the objects that hold its owner: a tile layer knows its tiles, its chunk knows where."""
        need, held = {g["owner"] for g in grids}, defaultdict(list)
        for o in objects:
            f = o["fields"]
            for p, v in f.items() if "id" in o and o["position"] else ():
                if isinstance(v, dict) and v["ref"] in need and v["ref"] != o["id"] and len(held[v["ref"]]) < 8 \
                        and not isinstance(f.get(p.split(".")[0]) if "." in p else None, dict):  # not through a third object
                    held[v["ref"]].append({"class": o["class"], "id": o["id"], "path": p, "position": o["position"]})
        for g in grids:
            if g["owner"] in held:
                g["held_by"] = held[g["owner"]]
