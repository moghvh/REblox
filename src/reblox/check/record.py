"""Record the live tables that specs ask for, and the values the recovered functions captured. Read-only."""
from __future__ import annotations

import collections
import json
import math
import os
import struct
import time

import numpy as np

from ..bytecode import live
from ..bytecode.dump import Values
from ..bytecode.live import T_FUN, T_NUM, T_STR, T_TAB, T_UPVAL, redact

T_BOOL, T_VEC, T_UD = 1, 4, 8
_MASK, _ARRAY_SIZE, _NODE, _ARRAY = 5, 8, 32, 40  # table header offsets
_WHOLE = 4096  # node arrays up to this size are read in one go

# A built-in function carries no name in memory. It is named by the live library table that holds it: the first keys
# identify the table, and the key whose value is the function is its name.
LIBRARIES = {
    "math": ("sqrt", "atan2", "clamp"), "string": ("gmatch", "gsub", "format"), "table": ("concat", "insert", "freeze"),
    "bit32": ("band", "bor", "extract"), "buffer": ("readu8", "writeu8", "create"), "os": ("clock", "time", "date"),
    "coroutine": ("wrap", "yield", "resume"), "task": ("spawn", "defer", "wait"), "vector": ("dot", "cross", "magnitude"),
    "CFrame": ("fromEulerAnglesYXZ", "lookAt", "fromAxisAngle"), "Vector3": ("new", "FromNormalId", "FromAxis"),
    "Color3": ("fromRGB", "fromHSV"), "UDim2": ("fromScale", "fromOffset"), "debug": ("traceback", "info", "profilebegin"),
    "": ("setmetatable", "rawget", "pairs", "typeof"),
}


def is_table(h: bytes | None) -> bool:
    """A table header says how many slots it has twice: as a power of two and as the low byte of a mask. Other data
    that happens to start like a table almost never agrees, and would claim megabytes of unrelated slots as its own."""
    return bool(h) and h[0] == T_TAB and h[4] <= 20 and h[_MASK] == (1 << h[4]) - 1 & 255


def find_tables(src, keysets: list[tuple[str, ...]]) -> list[list[int]]:
    """Addresses of live tables holding every key of each set. Two passes over memory however many sets there are."""
    want = {k.encode() for s in keysets for k in s}
    lengths = np.array(sorted({len(k) for k in want}), np.uint32)
    where, heads = collections.defaultdict(list), []
    for base, d in src.iter_readable(chunk=64 << 20):
        d = d[:len(d) & ~7]
        if len(d) < 48:
            continue
        q, u8 = np.frombuffer(d, np.uint64), np.frombuffer(d, np.uint8)
        n = len(q) - 5
        tag = u8[0:8 * n:8]
        i = np.nonzero(tag == T_STR)[0]
        ln = np.frombuffer(d, np.uint32)[i * 2 + 5]
        for j, size in zip(i[k := np.isin(ln, lengths)], ln[k]):
            a = int(j) * 8
            s = d[a + 24:a + 24 + int(size)]
            if s in want and d[a + 24 + int(size):a + 25 + int(size)] == b"\0":
                where[s.decode()].append(base + a)
        i = np.nonzero(tag == T_TAB)[0]
        lsz, ptr = u8[i * 8 + 4], q[i + _NODE // 8]
        mask = (1 << np.minimum(lsz, 20).astype(np.uint32)) - 1 & 255
        ok = ((lsz <= 20) & (u8[i * 8 + _MASK] == mask)
              & (ptr >= 0x10000) & (ptr < 1 << 47) & (ptr & np.uint64(7) == 0))
        heads.append(np.stack([np.uint64(base) + i[ok].astype(np.uint64) * np.uint64(8), ptr[ok],
                               lsz[ok].astype(np.uint64)]))
    if not heads or not where:
        return [[] for _ in keysets]
    heads = np.concatenate(heads, axis=1)
    heads = heads[:, np.argsort(heads[1], kind="stable")]
    ptrs = np.array(sorted(a for v in where.values() for a in v), np.uint64)
    owner = {a: k for k, v in where.items() for a in v}
    nodes = collections.defaultdict(list)
    for base, d in src.iter_readable(chunk=64 << 20):
        q = np.frombuffer(d[:len(d) & ~7], np.uint64)
        if len(q) < 2:
            continue
        i = np.nonzero((q[1:] >> np.uint64(32)) & np.uint64(15) == T_STR)[0]
        v = q[i]
        at = np.minimum(np.searchsorted(ptrs, v), len(ptrs) - 1)
        for j in i[ptrs[at] == v]:
            nodes[owner[int(q[j])]].append(base + int(j) * 8 - 16)
    reader, out = Reader(src), []
    for keys in keysets:
        found = set()
        if all(k in nodes for k in keys):
            for x in nodes[min(keys, key=lambda k: len(nodes[k]))]:
                j = int(np.searchsorted(heads[1], np.uint64(x), "right")) - 1
                for j in range(j, max(-1, j - 200), -1):
                    a, p, lsz = (int(y) for y in heads[:, j])
                    if x < p + (32 << lsz) and (x - p) % 32 == 0 and a not in found:
                        s = reader.slots(a)
                        if s and all(k in s and (b := src.read(s[k], 16)) and b[12] for k in keys):
                            found.add(a)
        out.append(sorted(found))
    return out


class Reader:
    def __init__(self, src):
        self.src, self.names = src, {}

    def name(self, p: int) -> str | None:
        if p not in self.names:
            s = live._raw_string(self.src, p)
            self.names[p] = s.decode("utf-8", "replace") if s is not None else None
        return self.names[p]

    def slots(self, table: int) -> dict | None:
        """{key: address of its 16-byte value}; string keys and the array part."""
        h = self.src.read(table, 48)
        if not is_table(h):
            return None
        count, = struct.unpack_from("<I", h, _ARRAY_SIZE)
        node, array = struct.unpack_from("<QQ", h, _NODE)
        d = self.src.read(node, 32 << h[4])
        if d is None and h[4]:
            return None
        d = d or b""  # a list has one shared empty slot inside the program itself, which a snapshot leaves out
        out = {}
        for i in range(0, len(d), 32):
            kp, = struct.unpack_from("<Q", d, i + 16)
            if d[i + 28] & 15 == T_STR and (k := self.name(kp)) is not None:
                out[k] = node + i
            elif d[i + 28] & 15 == T_NUM and d[i + 12]:
                k, = struct.unpack_from("<d", d, i + 16)
                if k == k and abs(k) < 2**53 and k == int(k):
                    out[int(k)] = node + i
        if 0 < count <= 1 << 20 and array:
            out.update({i + 1: array + 16 * i for i in range(count)})
        return out


def _bits(b: bytes) -> str:
    return "n" + b[:8][::-1].hex()


def cframe(src, p: int) -> list[float] | None:
    """[position, rotation] if the userdata at p is 48 bytes long and holds a rotation and a position."""
    b = src.read(p, 64)
    if not b or b[0] != T_UD or struct.unpack_from("<I", b, 4)[0] != 48:
        return None
    f = struct.unpack_from("<12f", b, 16)
    if not all(map(math.isfinite, f)):
        return None
    m = np.array(f[:9], np.float64).reshape(3, 3)
    return [*f[9:], *f[:9]] if np.abs(m @ m.T - np.eye(3)).max() < 1e-3 else None


def encode(src, raw: bytes):
    """A recorded value: exact number bits, or an identity for things a spec cannot look into."""
    t, v = raw[12], struct.unpack_from("<Q", raw)[0]
    if t == 0:
        return None
    if t == T_BOOL:
        return bool(raw[0])
    if t == T_NUM:
        return _bits(raw)
    if t == T_VEC:
        f = struct.unpack_from("<3f", raw)
        return {"v": list(f)} if all(map(math.isfinite, f)) else {"t": "vector with infinite or NaN part"}
    if t == T_STR:
        s = live._raw_string(src, v)
        return {"t": v} if s is None else "s" + s.decode("utf-8", "replace")
    if t == T_UD and (f := cframe(src, v)):
        return {"cf": f}
    return {"t": v}


class Watch:
    """One live table and the fields a spec wants from it."""

    def __init__(self, reader: Reader, table: int, fields: list[str], cells: dict[str, int]):
        self.reader, self.table, self.fields, self.cells = reader, table, fields, cells
        self.last = self.blocks = self.data = None
        self.seen = self.worst = self.verify = 0.0
        self.tries = 0
        self.id = f"{table:x}.{id(self):x}"  # a freed address can come back as another object

    def plan(self) -> bool:
        """Where every field lives now. False if the table no longer has them."""
        self.blocks, self.heads, self.at = [], [], []
        src, links = self.reader.src, {}

        def block(address: int, size: int) -> int:
            self.blocks.append((address, size, []))
            return len(self.blocks) - 1

        def child(table: int, key: str) -> tuple[int, int] | None:
            """(block, offset) of a value; a small table is read in one go"""
            if table not in links:
                h, s = src.read(table, 48), self.reader.slots(table)
                if not h or s is None:
                    return None
                self.heads.append((table, h[4:5] + h[8:12] + h[_NODE:48]))
                node, size = struct.unpack_from("<Q", h, _NODE)[0], 32 << h[4]
                links[table] = s, node, size, block(node, size) if size <= _WHOLE else None
            s, node, size, whole = links[table]
            k = key if key in s else int(key) if key.lstrip("-").isdigit() else key
            if k not in s:
                return None
            if not node <= s[k] < node + size:
                return block(s[k], 16), 0
            b, o = (whole, s[k] - node) if whole is not None else (block(s[k], 32), 0)
            kv = src.read(s[k] + 16, 13)
            if not kv:
                return None
            self.blocks[b][2].append((o + 16, kv[:8]))  # still the same key
            return b, o

        for f in self.fields:
            if f[0] == "@":
                name, *path = f[1:].split(".")
                c = src.read(self.cells[name], 16) if name in self.cells else None
                if not c or c[0] != T_UPVAL:
                    return False
                self.blocks[block(self.cells[name], 16)][2].append((8, c[8:]))
                where = block(struct.unpack_from("<Q", c, 8)[0], 16), 0
            else:
                key, *path = f.split(".")
                where = child(self.table, key)
            for key in path:
                b = src.read(self.blocks[where[0]][0] + where[1], 16) if where else None
                if not b or b[12] != T_TAB:
                    where = None
                    break
                self.blocks[where[0]][2].append((where[1], b[:8]))  # still the same inner table
                where = child(struct.unpack_from("<Q", b)[0], key)
            self.at.append(where)
        self.partial = None in self.at
        return all(w for w, f in zip(self.at, self.fields) if "." not in f and f[0] != "@")

    def read(self) -> list[bytes] | None:
        out = [self.reader.src.read(a, n) for a, n, _ in self.blocks]
        return None if None in out else out

    def owned(self) -> bool:
        """The tables still use the storage that was planned (it moves when a table grows)."""
        for t, want in self.heads:
            h = self.reader.src.read(t, 48)
            if not h or h[0] != T_TAB or h[4:5] + h[8:12] + h[_NODE:48] != want:
                return False
        return all(d[o:o + len(want)] == want for d, (_, _, checks) in zip(self.data, self.blocks)
                   for o, want in checks)

    def values(self) -> list[bytes | None]:
        """The 16 bytes of every field; bytes 8..11 mean something only for vectors."""
        out = []
        for w in self.at:
            r = self.data[w[0]][w[1]:w[1] + 16] if w else None
            out.append(r if r is None or r[12] == T_VEC else r[:8] + b"\0\0\0\0" + r[12:])
        return out


class Captured:
    """Live values behind the captured names of recovered scripts."""

    def __init__(self, src, dump_dir: str, log):
        log("reading loaded functions")
        fns = live.find_functions(src)
        self.src, self.values, self.reader = src, Values(src, fns), Reader(src)
        self.natives: dict[int, str] = {}
        self.rows, self.label = collections.defaultdict(list), {}
        with open(os.path.join(dump_dir, "functions.jsonl"), encoding="utf-8") as f:
            for line in f:
                r = json.loads(line)
                self.rows[r["file"]].append(r)
                self.label[r["script"], r["line"]] = r["label"]
        self.live = collections.defaultdict(list)
        for f in fns:
            self.live[redact(f["source"]), f["line"]].append(f)

    def name_natives(self, tables: dict[str, list[int]]) -> None:
        """Name every built-in the library tables hold, then every one reachable through the table of globals, which
        also covers types whose only entry is `new` and which no set of keys can tell apart."""
        def take(table: int, prefix: str) -> None:
            for k, a in (self.reader.slots(table) or {}).items():
                b = self.src.read(a, 16)
                if b and isinstance(k, str) and k.isidentifier():
                    p, = struct.unpack_from("<Q", b)
                    if b[12] == T_FUN and not self.values.function_at(p):
                        self.natives.setdefault(p, prefix + k)
                    elif b[12] == T_TAB and not prefix and k not in ("_G", "shared"):
                        inner.append((p, k + "."))

        inner: list[tuple[int, str]] = []
        for library, found in tables.items():
            for t in found:
                take(t, f"{library}." if library else "")
        for table, prefix in inner:
            take(table, prefix)

    def of(self, file: str) -> tuple[dict[str, tuple[int, int] | None], list[str]]:
        """{captured name: (tag, payload) or None if its value differs between copies}, functions not found live"""
        out, gone = {}, []
        for r in self.rows.get(file, ()):
            if not r["captured"]:
                continue
            f = [f for f in self.live.get((r["script"], r["line"]), ()) if f["nups"] == len(r["captured"])]
            caps = next((c for x in f if (c := self.values.captured(x))), None)
            if caps is None:
                gone.append(r["label"])
                continue
            for name, c in zip(r["captured"], caps):
                if out.get(name) is None:
                    out[name] = c
        return out, gone

    def now(self, c: tuple[int, int] | None) -> tuple[int, int] | None:
        return self.values.cell(c[1]) if c and c[0] == T_UPVAL else c

    def encode(self, tag: int, v: int, name: str, scripts: set[str], depth: int = 4, budget: list | None = None,
               inside: int = 0):
        budget = budget if budget is not None else [4000]
        budget[0] -= 1
        if tag == T_FUN:
            f = self.values.function_at(v)
            if not f:
                n = self.natives.get(v)
                return {"native": n} if n else {"missing": f"{name} (a built-in function that no library table names)"}
            script = redact(f["source"])
            scripts.add(script)
            label = self.label.get((script, f["line"]))
            return {"fn": label, "script": script} if label else {"missing": f"{name} (function {script}:{f['line']})"}
        if tag == T_TAB and v == inside:
            return {"self": True}  # Class.__index = Class
        if tag != T_TAB:
            b = self.src.read(v, 1) if tag not in (0, T_BOOL, T_NUM) else b"\0"
            if tag == T_VEC or b is None:
                return {"missing": name}
            return encode(self.src, struct.pack("<QIi", v, 0, tag))
        if s := self.values.script_of(v):
            scripts.add(s)
        slots = self.reader.slots(v)
        if slots is None or depth == 0 or budget[0] <= 0:
            return {"missing": f"{name} (table nested too deep or too large)"}
        out = {"table": {}, "array": {}}
        for k, a in slots.items():
            if budget[0] <= 0:
                return {"missing": f"{name} (table too large)"}
            b = self.src.read(a, 16)
            if not b or not b[12]:
                continue
            x = encode(self.src, b) if b[12] == T_VEC else \
                self.encode(b[12], struct.unpack_from("<Q", b)[0], f"{name}.{k}", scripts, depth - 1, budget, v)
            out["table" if isinstance(k, str) else "array"][str(k)] = x
        return out

    def supply(self, file: str, scripts: set[str]) -> dict:
        own = {r["label"] for r in self.rows.get(file, ())}
        out = {}
        for name, c in self.of(file)[0].items():
            if name in own:
                continue
            c = self.now(c)
            out[name] = self.encode(*c, name, scripts) if c else {"missing": f"{name} (differs between copies)"}
        return {k: v for k, v in out.items() if v is not None}


def record(src, jobs: list[tuple[str, str, dict]], dump_dir: str, seconds: float, hz: float, log=print) -> dict:
    """Record every job's states to <stem>.states.jsonl at the same time.
    -> {stem: {'captured', 'others', 'objects', 'states'} or {'error'}}"""
    cap = Captured(src, dump_dir, log)
    out: dict[str, dict] = {stem: {} for _, stem, _ in jobs}
    keyed = [(stem, s) for _, stem, s in jobs if s["keys"]]
    log("looking for the watched tables")
    libs = list(LIBRARIES)
    found = find_tables(src, [LIBRARIES[k] for k in libs] + [tuple(s["keys"]) for _, s in keyed])
    cap.name_natives(dict(zip(libs, found)))
    tables = {stem: t for (stem, _), t in zip(keyed, found[len(libs):])}
    watched, roots, files = [], {}, {}
    for _, stem, s in jobs:
        file = s["script"]
        names, gone = cap.of(file)
        if file not in cap.rows:
            out[stem]["error"] = f"{file} is not in the dump"
        elif lost := [f for f in s["functions"] if f in gone]:
            out[stem]["error"] = f"not loaded in the running client as dumped: {', '.join(lost)}"
        if "error" in out[stem]:
            continue
        cells = {n: c[1] for n, c in names.items() if c and c[0] == T_UPVAL}
        if lost := [f for f in s["fields"] if f[0] == "@" and f[1:].split(".")[0] not in cells]:
            out[stem]["error"] = f"not a shared variable of {file}: {', '.join(lost)}"
            continue
        if s.get("root"):
            name, *path = s["root"].split(".")
            if not names.get(name):
                out[stem]["error"] = f"captured variable {name} not found"
                continue
            roots[stem] = (names[name], path, s.get("each"), cells)
            tables[stem] = []
        files[stem] = open(stem + ".states.jsonl", "w", encoding="utf-8")
        watched += [(stem, Watch(cap.reader, t, s["fields"], cells)) for t in tables[stem]]
    # values first, so constants a long recording might replace are the ones in force at the start
    for _, stem, s in jobs:
        if "error" in out[stem]:
            continue
        scripts: set[str] = set()
        out[stem]["captured"] = cap.supply(s["script"], scripts)
        others, todo = {}, [f"{x.lstrip('=')}" for x in scripts]
        while todo and len(others) < 40:
            path = todo.pop().replace(".", "/") + ".luau"
            if path in others or path == s["script"] or path not in cap.rows:
                continue
            more: set[str] = set()
            others[path] = cap.supply(path, more)
            todo += [x.lstrip("=") for x in more]
        out[stem]["others"] = others

    def follow(c, path):
        c = cap.now(c)
        for k in path:
            s = cap.reader.slots(c[1]) if c and c[0] == T_TAB else None
            a = s and s.get(k, s.get(int(k)) if k.isdigit() else None)
            b = src.read(a, 16) if a else None
            c = (b[12], struct.unpack_from("<Q", b)[0]) if b else None
        return c[1] if c and c[0] == T_TAB else None

    have = {(stem, w.table) for stem, w in watched}
    fields = {stem: s["fields"] for _, stem, s in jobs}

    def refresh():
        for stem, (c, path, each, cells) in roots.items():
            t = follow(c, path)
            new = [t] if t else []
            if t and each:
                new = []
                for a in (cap.reader.slots(t) or {}).values():
                    if (b := src.read(a, 16)) and b[12] == T_TAB:
                        new.append(struct.unpack_from("<Q", b)[0])
            for t in new:
                if (stem, t) not in have:
                    have.add((stem, t))
                    watched.append((stem, Watch(cap.reader, t, fields[stem], cells)))

    refresh()
    log(f"recording {len(watched)} tables for {seconds:g} s")
    count, objects = collections.Counter(), collections.defaultdict(set)
    end = time.perf_counter() + seconds
    turn = time.perf_counter()
    look, passes = turn, 0
    while time.perf_counter() < end and (watched or roots):
        passes += 1
        if roots and time.perf_counter() > look:
            refresh()
            look = time.perf_counter() + 0.1
        keep = []
        for stem, w in watched:
            data = w.read() if w.blocks else None
            now = time.perf_counter()
            if data and data == w.data and now < w.verify:
                w.worst, w.seen = max(w.worst, now - w.seen), now
                keep.append((stem, w))
                continue
            changed, w.data = data != w.data, data
            if not data or not w.owned() or changed and w.partial:
                w.data = w.read() if w.plan() else None
                now = time.perf_counter()
                if not w.data or not w.owned():  # storage moving under us, or the table is gone
                    w.blocks, w.tries = None, w.tries + 1
                    if w.tries < 50:
                        keep.append((stem, w))
                    else:
                        have.discard((stem, w.table))
                    continue
            w.tries, w.verify = 0, now + 0.1
            keep.append((stem, w))
            raw = w.values()
            if raw == w.last:
                w.worst, w.seen = max(w.worst, now - w.seen), now
                continue
            if w.read() != w.data:  # caught in the middle of a write
                count[stem, "torn"] += 1
                w.data = None
                continue
            gap = max(w.worst, now - w.seen) if w.seen else 0.0
            w.last, w.seen, w.worst = raw, now, 0.0
            row = {k: encode(src, r) for k, r in zip(w.fields, raw) if r is not None and r[12]}
            files[stem].write(json.dumps({"id": w.id, "gap": gap, "f": row}) + "\n")
            count[stem, "states"] += 1
            objects[stem].add(w.id)
        watched = keep
        turn = max(turn + 1 / hz, time.perf_counter() - 1 / hz)
        time.sleep(max(0.0, turn - time.perf_counter()))
    for stem, f in files.items():
        f.close()
        out[stem].update(states=count[stem, "states"], torn=count[stem, "torn"], objects=len(objects[stem]))
        log(f"{os.path.basename(stem)}: {len(objects[stem])} tables, {count[stem, 'states']} states")
    log(f"{passes / seconds:.0f} passes a second")
    return out
