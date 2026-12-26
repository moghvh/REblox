"""Everything recovered scripts hold from outside their own code, written so another place can hold it too.

A recovered function names the values it captured, and the memory it was read from still has them: objects of the
game's tree, colours, settings, other modules, tables several modules share. This walks from those values and from
the table of every loaded module, and writes the graph once: equal addresses stay one shared table. What cannot be
carried over is written as a gap with a reason and is never filled in.
"""
from __future__ import annotations

import collections
import json
import math
import os
import re
import struct

from ..bytecode.live import T_FUN, T_TAB, T_VEC, redact
from ..engine.model import read_msvc_string
from .enums import Enums, enum_items
from .instances import Index
from .tables import _PERSON, Heap, Ref

T_UD = 8
KIND, SIZE, PAYLOAD = 3, 4, 16  # userdata: a byte naming the engine type, the payload's size, the payload
MANY_KEYS = 16
BIG = 1 << 16


def number(x: float):
    if math.isfinite(x):
        return int(x) if x == int(x) and abs(x) < 1 << 53 else x
    return ["num", "nan" if x != x else "inf" if x > 0 else "-inf"]


class Held:
    def __init__(self, src, captured, index: Index, clean=lambda s: s, constructors: dict[tuple, bool] | None = None,
                 enums: Enums | None = None):
        self.src, self.c, self.idx, self.clean = src, captured, index, clean
        self.heap = Heap(src)
        self.enums = enums or Enums({})
        self.no_argument = constructors or {}   # (module, function): it takes no argument
        self._listeners: dict[int, list] = {}
        self.makers: dict[int, list | None] = {}
        self.modules: dict[int, str] = {}       # address of what a module returned: module name
        self.alias: dict[str, int] = {}         # second name of a module that only passed another's table on
        self.scripts: dict[str, int] = {}       # module name: its script object
        self.classes: dict[int, str | None] = {}
        self.pool: dict[int, dict] = {}
        self.todo: list[tuple[int, str]] = []
        self.gaps: collections.Counter = collections.Counter()
        self.where: dict[str, str] = {}
        self.kinds: collections.Counter = collections.Counter()
        self.example: dict = {}
        self.loose: set[int] = set()
        self._nth: dict[int, tuple] = {}
        self.fresh: set[int] = set()            # objects that will be made afresh
        self.returned: dict[int, list] = {}     # script object: what requiring it gave, for scripts outside the registry
        self.functions: dict[str, list] = {}    # module that returned one function instead of a table: that function
        orphans = collections.Counter(p for _c, _n, p in index.obj.values() if p and p not in index.obj)
        self.game = orphans.most_common(1)[0][0] if orphans else 0  # the DataModel, which a scan does not list
        players = [a for a, (c, _n, _p) in index.obj.items() if c == "Player"]
        self.player = next((a for a in players if any(index.obj[k][0] == "PlayerGui" for k in index.kids.get(a, []))), None)

    # -- modules
    def registry(self, addresses) -> int:
        """Learn module names from a game's own table of loaded modules, recognised by shape: many entries, each a
        table that holds a ModuleScript and what it returned."""
        found = 0
        for a in addresses:
            t = self.heap.table(a, BIG)
            if not t or len(t) < MANY_KEYS or not all(isinstance(v, Ref) and v[0] == T_TAB for v in t.values()):
                continue
            rows = []
            for name, v in t.items():
                row = self.heap.table(v[1], 64) or {}
                script = next((o for x in row.values() if isinstance(x, Ref) and x[0] == T_UD
                               and (o := self.instance(x[1])) and self.idx.obj[o][0] == "ModuleScript"), None)
                if script and isinstance(name, str):
                    rows.append((name, script, [x for x in row.values() if isinstance(x, Ref) and x[0] in (T_TAB, T_FUN)]))
            if len(rows) < len(t) / 2:
                continue
            for name, script, got in rows:
                self.scripts[name] = script
                if len(got) == 1:
                    found += 1
                    if got[0][0] == T_FUN:
                        self.functions[name] = got[0][1]
                    else:
                        if self.modules.setdefault(got[0][1], name) != name:
                            self.alias[name] = got[0][1]
        return found

    def owner(self, table: int) -> str | None:
        """The module whose table this is: its registry name, else the script most of its functions come from."""
        if table not in self.modules and table not in self.classes:
            s = self.c.values.script_of(table)
            self.classes[table] = s.lstrip("=").split(".")[-1] if s else None
        return self.modules.get(table) or self.classes.get(table)

    # -- engine values
    def instance(self, userdata: int) -> int | None:
        b = self.src.read(userdata, 24)
        if not b or b[0] != T_UD or struct.unpack_from("<I", b, SIZE)[0] < 8:
            return None
        p, = struct.unpack_from("<Q", b, PAYLOAD)
        return p if p in self.idx.obj else None

    def place(self, a: int) -> list:
        """[class of the service at the top, [name, which of its equally named siblings], ...]; an object whose top
        has no owner starts with "loose" and that top object's own number. The player whose client this is becomes
        "LocalPlayer"; nothing of the other players is kept."""
        path, top = [], a
        while (p := self.idx.obj[top][2]) in self.idx.obj and self.idx.obj[top][0] != "DataModel":
            if top == self.player:
                return ["i", "LocalPlayer", *reversed(path)]
            if self.idx.obj[top][0] == "Player":
                return self.gap("belongs to another player", "")
            if top not in self._nth:
                seen: collections.Counter = collections.Counter()
                for k in self.idx.children_of(p):
                    n = self.idx.obj[k][1]
                    seen[n] += 1
                    self._nth[k] = (self.clean(n), seen[n])
            path.append(list(self._nth[top]))
            top = p
        if self.idx.obj[top][0] == "DataModel":
            return ["i", "DataModel"]
        if self.idx.obj[top][2] == self.game:
            return ["i", self.idx.obj[top][0], *reversed(path)]
        self.loose.add(top)
        return ["i", "loose", top, *reversed(path)]

    def userdata(self, v: int, at: str):
        if (o := self.instance(v)) is not None:
            return self.place(o)
        b = self.src.read(v, 16)
        if not b or b[0] != T_UD:
            return self.gap("unreadable userdata", at)
        kind, size = b[KIND], struct.unpack_from("<I", b, SIZE)[0]
        p = self.src.read(v + PAYLOAD, min(size, 256)) or b""
        self.kinds[kind, size] += 1
        self.example.setdefault((kind, size), []).append((at, p[:48].hex()))
        known = self.typed(kind, size, p)
        if known is not None:
            return known
        if kind == 8 and size == 24:
            return self.gap("connection made while the game ran", at)
        if kind == 1 and size == 8:
            item = struct.unpack("<Q", p)[0]
            if named := self.enums.name(item):
                return named
            self.gap("item of an enum no code names, kept as its address", at)
            return ["?", "enum", item]
        return self.gap(f"engine value of kind {kind}, {size} bytes", at)

    def typed(self, kind: int, size: int, p: bytes):
        """Kinds told apart by their shape and by what the code holding them does with them."""
        if kind == 4 and size == 48:
            f = struct.unpack("<12f", p)
            return ["cf", *map(number, f[9:] + f[:9])]
        if kind == 16 and size == 12:
            return ["c3", *map(number, struct.unpack("<3f", p))]
        if kind == 9 and size == 8:
            return ["v2", *map(number, struct.unpack("<2f", p))]
        if kind == 7 and size == 16:
            return ["ud2", *map(number, struct.unpack("<fifi", p))]
        if kind == 34 and size == 4:
            return ["bc", *struct.unpack("<i", p)]
        if kind == 42 and size == 8:
            return ["rng"]
        if (kind, size) in ((37, 56), (36, 64)):
            return self.keypoints(kind, p)
        if kind == 57 and size == 40:
            _source, event, cls = struct.unpack_from("<3Q", p)
            names = [read_msvc_string(self.src, x) for x in (cls, event)]
            return ["sig", *names] if all(names) else None
        if kind == 14 and size == 48:
            return self.ray_filter(p)
        return None

    def ray_filter(self, p: bytes):
        """RaycastParams: whether the list is left out or kept, and the list, owned through shared pointers."""
        listed = self.src.read(struct.unpack_from("<Q", p, 16)[0] + 40, 16)
        first, last = struct.unpack("<2Q", listed) if listed else (0, 0)
        if not 0 <= last - first <= 16 * 256 or (last - first) % 16:
            return None
        b = self.src.read(first, last - first) if last > first else b""
        found = [struct.unpack_from("<Q", b or b"", i)[0] for i in range(0, last - first, 16)]
        if any(x not in self.idx.obj for x in found):
            return None
        return ["rp", struct.unpack_from("<i", p)[0], [self.place(x) for x in found]]

    def method_name(self, closure: int) -> str | None:
        """The name a built-in function carries, for methods the code took off an engine value."""
        b = self.src.read(closure + 24, 8)
        name = self.heap.text(struct.unpack("<Q", b)[0]) if b else None
        return name if name and name != "new" and re.fullmatch(r"[A-Za-z]{2,40}", name) else None

    def keypoints(self, kind: int, p: bytes):
        """A sequence: pointer, count, room, and the points themselves in place while they are few."""
        at, n, room = struct.unpack_from("<Qii", p)
        width = 20 if kind == 37 else 12
        if not 2 <= n <= room or n > 64:
            return None
        b = p[16:16 + n * width] if 16 + n * width <= len(p) else self.src.read(at, n * width)
        if not b or len(b) < n * width:
            return None
        points = [list(map(number, struct.unpack_from(f"<{width // 4}f", b, i * width))) for i in range(n)]
        if points[0][0] != 0 or points[-1][0] != 1:
            return None
        return ["cs" if kind == 37 else "ns", *([q[:4] for q in points] if kind == 37 else points)]

    # -- values
    def gap(self, why: str, at: str):
        self.gaps[why] += 1
        self.where.setdefault(why, at)
        return ["?", why]

    def value(self, v, at: str):
        if v is None or isinstance(v, bool):
            return v
        if isinstance(v, str):
            return self.clean(v)
        if isinstance(v, tuple) and not isinstance(v, Ref):
            return ["v", *map(number, v)]
        if not isinstance(v, Ref):
            return number(v)
        tag, a = v
        if tag == T_FUN:
            f = self.c.values.function_at(a)
            if not f:
                n = self.c.natives.get(a)
                if n:
                    return ["n", n]
                n = self.method_name(a)
                return ["me", n] if n else self.gap("built-in function no library table names", at)
            script = redact(f["source"])
            label = self.c.label.get((script, f["line"]))
            return ["f", script.lstrip("=").split(".")[-1], label] if label else self.gap("function made inside another", at)
        if tag == T_UD:
            return self.userdata(a, at)
        if tag == T_TAB:
            return self.table(a, at)
        return self.gap(f"value of type {tag}", at)

    def raw(self, cell, at: str):
        """The same, from the (tag, payload) pair a function's captured value is read as."""
        if cell is None:
            return self.gap("differs between copies of the function", at)
        b = struct.pack("<QIi", cell[1], 0, cell[0])
        if cell[0] == T_VEC:
            return self.gap("vector captured by value", at)
        return self.value(self.heap._value(b, 0), at)

    def table(self, a: int, at: str):
        if a in self.modules:
            self._queue(a, self.modules[a])
            return ["m", self.modules[a]]
        if (meta := self.heap.meta(a)) and (made := self.constructor(meta)):
            self.fresh.add(a)
            return ["new", made, a, self.listeners(a, meta)]
        self._queue(a, at)
        return ["t", a]

    def listeners(self, a: int, meta: int, depth: int = 4) -> list:
        """Named functions stored inside an object that will be made afresh, such as those connected to an event by
        module code that is not recovered. A new object has lost them; whoever rebuilds it can connect them again."""
        if a not in self._listeners:
            out, seen, todo = [], {a, meta}, [(a, depth)]
            while todo:
                x, left = todo.pop(0)
                for v in (self.heap.table(x, 1 << 12) or {}).values():
                    if not isinstance(v, Ref) or v[1] in seen:
                        continue
                    seen.add(v[1])
                    if v[0] == T_TAB and left > 1 and v[1] not in self.modules:
                        todo.append((v[1], left - 1))
                    elif v[0] == T_FUN and (f := self.c.values.function_at(v[1])):
                        script = redact(f["source"])
                        if label := self.c.label.get((script, f["line"])):
                            out.append(["f", script.lstrip("=").split(".")[-1], label])
            self._listeners[a] = out
        return self._listeners[a]

    def find_returned(self, pairs: dict[str, str], depth: int = 6) -> None:
        """Games that load content themselves often keep the ModuleScript and what it returned side by side in one
        table. `pairs` names those two keys; every table with both is taken, also inside objects made afresh."""
        seen, todo = set(), collections.deque((a, depth) for a in [*self.fresh, *self.pool])
        while todo:
            a, left = todo.popleft()
            if a in seen:
                continue
            seen.add(a)
            t = self.heap.table(a, BIG) or {}
            for script, value in pairs.items():
                s, v = t.get(script), t.get(value)
                if isinstance(s, Ref) and s[0] == T_UD and v is not None and (o := self.instance(s[1])):
                    self.returned[o] = self.value(v, f"{self.idx.obj[o][1]}.{value}")
            if left > 1:
                todo += [(v[1], left - 1) for v in t.values() if isinstance(v, Ref) and v[0] == T_TAB]

    def find_named(self, least: int = 3) -> int:
        """Games also load a folder of ModuleScripts into one table, under each script's own name. Take such a table
        when every key names a script of one folder; a script that two tables answer differently is left alone."""
        folders: dict[str, set[int]] = {}
        known = {*self.returned, *self.scripts.values()}
        for folder, kids in self.idx.kids.items():
            scripts = [k for k in kids if self.idx.obj[k][0] == "ModuleScript" and k not in known]
            if len(scripts) >= least:
                for k in scripts:
                    folders.setdefault(self.idx.obj[k][1], set()).add(folder)
        got: dict[int, set] = {}
        for a in list(self.pool):
            t = self.heap.table(a, BIG) or {}
            if len(t) < least or not all(k in folders and isinstance(v, Ref) and v[0] in (T_TAB, T_FUN)
                                         for k, v in t.items()):
                continue
            homes = set.intersection(*(folders[k] for k in t))
            if len(homes) != 1:
                continue
            by_name = {self.idx.obj[k][1]: k for k in self.idx.kids[homes.pop()] if self.idx.obj[k][0] == "ModuleScript"}
            for k, v in t.items():
                got.setdefault(by_name[k], set()).add(v)
        agreed = {k: next(iter(v)) for k, v in got.items() if len(v) == 1}
        for script, v in agreed.items():
            self.returned[script] = self.value(v, self.idx.obj[script][1])
        return len(agreed)

    def constructor(self, meta: int) -> list | None:
        """The function that makes objects of this class, if it needs no argument to make a fresh one."""
        if meta not in self.makers:
            t = self.heap.table(meta, 1 << 14) or {}
            if "new" not in t and isinstance(t.get("__index"), Ref):
                t = self.heap.table(t["__index"][1], 1 << 14) or {}
            new, found = t.get("new"), None
            if isinstance(new, Ref) and new[0] == T_FUN and (f := self.c.values.function_at(new[1])):
                script = redact(f["source"])
                label = self.c.label.get((script, f["line"]))
                found = ["f", script.lstrip("=").split(".")[-1], label] if label else None
            self.makers[meta] = found if found and self.no_argument.get((found[1], found[2])) else None
        return self.makers[meta]

    def _queue(self, a: int, at: str):
        if a not in self.pool:
            self.pool[a] = {}
            self.todo.append((a, at))

    def walk(self, limit: int = 1000000) -> None:
        while self.todo:
            a, at = self.todo.pop()
            t = self.heap.table(a, BIG, every=True)
            if t is None or len(self.pool) > limit:
                self.pool[a] = {"gap": self.gap("table unreadable or past the limit", at)[1]}
                continue
            rows = []
            for k, v in t.items():
                if isinstance(k, str) and _PERSON.search(k) and not isinstance(v, (Ref, bool)):
                    self.gap("number or text that identifies a person", at)
                    continue
                key = self.clean(k) if isinstance(k, str) else k if isinstance(k, bool) else self.value(k, f"{at}<key>")
                if isinstance(key, list) and key[0] == "?":  # counted by value() already
                    self.gap("entry left out because its key could not be read", at)
                    continue
                rows.append([key, self.value(v, f"{at}.{k}")])
            row = {"at": at, "rows": rows}
            if meta := self.heap.meta(a):
                row["meta"] = self.table(meta, at + "<meta>") if meta != a else ["t", a]
            self.pool[a] = row


def constructors(scripts: str) -> dict[tuple, bool]:
    """{(module, function that makes objects): whether it takes no argument}"""
    out = {}
    for d, _s, files in os.walk(scripts):
        for f in files:
            if f.endswith(".luau"):
                with open(os.path.join(d, f), encoding="utf-8") as h:
                    for name, args in re.findall(r"^(?:local )?function (_?new(?:_?\d+)?)\(([^)]*)\)", h.read(), re.M):
                        out[f[:-5], name] = not args.strip()
    return out


def cli_engine_held(args) -> int:
    from ..check.record import LIBRARIES, Captured, find_tables
    from ..proc.source import open_source
    from .instances import player_names, redactor
    src = open_source(dump=args.source) if args.source else open_source(pid=args.pid, name=args.name)
    idx = Index.load(args.index, src)
    cap = Captured(src, args.dump, print)
    cap.name_natives(dict(zip(LIBRARIES, find_tables(src, list(LIBRARIES.values())))))
    h = Held(src, cap, idx, redactor(player_names(src, idx)), constructors(os.path.join(args.dump, "scripts")),
             Enums(enum_items(src, [f for fns in cap.live.values() for f in fns])))
    print(f"{len(h.enums.items)} enum items named by code that uses them")
    files = [f for f in cap.rows if any(s in f for s in args.files)] if args.files else list(cap.rows)
    cells = {f: {n: cap.now(x) for n, x in cap.of(f)[0].items()} for f in files}
    tables = {x[1] for c in cells.values() for x in c.values() if x and x[0] == T_TAB}
    inner = {v[1] for t in tables for v in (h.heap.table(t, 256) or {}).values() if isinstance(v, Ref) and v[0] == T_TAB}
    print(f"{h.registry(tables | inner)} modules named by the game's own registry")
    returns = {n: h.value(Ref((T_FUN, a)), n) for n, a in h.functions.items()}
    out = {f: {n: h.raw(x, f"{os.path.basename(f)}:{n}") for n, x in c.items()} for f, c in cells.items()}
    if not args.files:
        for a, name in list(h.modules.items()):
            h.table(a, name)
    h.walk()
    if args.returned:
        h.find_returned(dict(x.split("=", 1) for x in args.returned))
        h.walk()
        print(f"{len(h.returned)} scripts outside the registry whose returned value was kept beside them")
    if not args.files:
        print(f"{h.find_named()} more kept in a table under the script's own name")
        h.walk()
    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "held.json"), "w", encoding="utf-8") as f:
        json.dump({"files": out, "tables": {str(a): v for a, v in h.pool.items()}, "loose": sorted(h.loose),
                   "modules": {**h.alias, **{n: a for a, n in h.modules.items()}}, "scripts": h.scripts, "returns": returns,
                   "returned": {str(a): v for a, v in h.returned.items()}}, f)
    print(f"{len(files)} scripts, {sum(map(len, out.values()))} captured values, {len(h.pool)} tables, "
          f"{len(h.loose)} objects without an owner")
    for why, n in h.gaps.most_common():
        print(f"  gap {n:6} {why}, first at {h.where[why]}")
    with open(os.path.join(args.out, "kinds.json"), "w", encoding="utf-8") as f:
        json.dump([[k, s, n, h.example[k, s][:12]] for (k, s), n in h.kinds.most_common()], f, indent=1)
    return 0
