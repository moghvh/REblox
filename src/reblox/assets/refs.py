"""List every asset id a game holds in memory: the table it sits in, sheet position, and scripts that use it."""
from __future__ import annotations

import json
import os
import re
import struct
from collections import Counter, defaultdict

import numpy as np

from ..bytecode.chunks import iter_windows
from ..bytecode.live import T_BOOL, T_NUM, T_STR, T_TAB, T_VEC, _raw_string

_ID = rb"(?:rbxassetid://|https?://(?:www\.|assetdelivery\.)?roblox\.com/(?:v1/)?asset/?\?id=)(\d+)"
REF = re.compile(_ID, re.I)
SHEET = re.compile(r"rect|offset|size|index|frame|crop|slice|tile|column|row|count", re.I)
_IN_SCRIPT = re.compile(r"(?:(\w+)\s*=\s*|(\w+)\()?[\"'`]" + _ID.decode(), re.I)
_MEMBER = re.compile(r"\b(\w+)(?=\.(\w+))")
_STR_DATA, _STR_LEN = 24, 20
_MAX_PLACES, _MAX_DEPTH, _MAX_PARENTS = 50, 4, 50
_U = np.uint64


class Heap:
    """Which live table owns a slot, and which tables hold a table."""

    def __init__(self, src, window: int = 64 << 20):
        self.src = src
        self.strings: dict[int, int] = {}  # Luau string that is exactly one reference -> asset id
        self.seen: Counter = Counter()  # asset id -> copies of its reference anywhere in memory
        nodes, arrays, slots = [], [], []
        for base, d, owned in iter_windows(src, window=window, overlap=4096):
            for m in REF.finditer(d):
                if m.start() >= owned:
                    break
                i = int(m[1])
                self.seen[i] += 1
                o = m.start() - _STR_DATA
                if o >= 0 and d[o] == T_STR and struct.unpack_from("<I", d, o + _STR_LEN)[0] == len(m[0]):
                    self.strings[base + o] = i
            q = np.frombuffer(d, _U, len(d) // 8)
            if len(q) < 6:
                continue
            at = _U(base) + np.arange(min(len(q) - 5, (owned + 7) // 8), dtype=_U) * _U(8)
            n = len(at)
            hi = q >> _U(32)
            tab = ((q[:n] & _U(255)) == T_TAB) & (hi[:n] & _U(255) < 25) & _pointer(q[4:n + 4])
            j = np.nonzero(tab)[0]
            nodes.append(np.stack([q[j + 4], _U(32) << (hi[j] & _U(255)), at[j]]))
            size = q[j + 1] & _U(0xFFFFFFFF)
            k = (size > 0) & (size < 1 << 26) & _pointer(q[j + 5])
            arrays.append(np.stack([q[j[k] + 5], size[k] * _U(16), at[j[k]]]))
            j = np.nonzero((hi[1:n + 1] == T_TAB) & _pointer(q[:n]))[0]
            slots.append(np.stack([q[j], at[j]]))
        self.nodes, self.arrays, self.slots = (_sorted(x) for x in (nodes, arrays, slots))

    def string_slots(self, window: int = 64 << 20):
        """Yield (slot address, asset id) for every value slot that holds a reference string."""
        t = np.array(sorted(self.strings), _U)
        if not len(t):
            return
        for base, d, owned in iter_windows(self.src, window=window, overlap=4096):
            q = np.frombuffer(d, _U, len(d) // 8)
            v = q[:min(len(q) - 1, (owned + 7) // 8)] if len(q) else q
            j = np.nonzero((v >= t[0]) & (v <= t[-1]))[0]
            j = j[(q[j + 1] >> _U(32)) == T_STR]
            for i in j[t[np.searchsorted(t, v[j])] == v[j]]:
                yield base + int(i) * 8, self.strings[int(v[i])]

    def owner(self, slot: int) -> tuple[int, str] | None:
        """(table, key) when `slot` is the value of a table entry."""
        for spans, stride in ((self.nodes, 32), (self.arrays, 16)):
            e = int(np.searchsorted(spans[0], _U(slot), "right"))
            for x in range(e - 1, max(-1, e - 400), -1):
                lo, size, table = (int(v) for v in spans[:, x])
                if slot >= lo + size or (slot - lo) % stride:
                    continue
                if stride == 16:
                    return table, f"[{(slot - lo) // 16 + 1}]"
                key = self._key(slot)
                return (table, key) if key is not None else None
        return None

    def _key(self, node: int) -> str | None:
        b = self.src.read(node + 16, 16)
        if not b:
            return None
        if b[12] & 15 == T_STR:
            s = _raw_string(self.src, struct.unpack_from("<Q", b)[0])
            return s.decode("utf-8", "replace") if s is not None else None
        return f"[{struct.unpack_from('<d', b)[0]:g}]" if b[12] & 15 == T_NUM else None

    def parents(self, table: int) -> list[tuple[int, str]]:
        a, b = np.searchsorted(self.slots[0], _U(table)), np.searchsorted(self.slots[0], _U(table), "right")
        got = (self.owner(int(s)) for s in self.slots[1, a:min(b, a + _MAX_PARENTS)])
        return [p for p in got if p and p[1] != "__index" and p[0] != table]

    def sheet_fields(self, table: int) -> dict:
        """Numbers, vectors and booleans beside the reference whose names describe a place on a sheet."""
        h = self.src.read(table, 48)
        b = self.src.read(struct.unpack_from("<Q", h, 32)[0], 32 << h[4]) if h and h[4] < 12 else None
        out = {}
        for o in range(0, len(b or b""), 32):
            tag = b[o + 12]
            if tag not in (T_BOOL, T_NUM, T_VEC) or b[o + 28] & 15 != T_STR:
                continue
            key = _raw_string(self.src, struct.unpack_from("<Q", b, o + 16)[0])
            key = key.decode("utf-8", "replace") if key else ""
            if SHEET.search(key):
                out[key] = (bool(b[o]) if tag == T_BOOL else struct.unpack_from("<d", b, o)[0] if tag == T_NUM
                            else [round(x, 4) for x in struct.unpack_from("<3f", b, o)])
        return dict(sorted(out.items()))


def _pointer(q):
    return (q > 0x10000) & (q < 1 << 47) & (q % _U(8) == 0)


def _sorted(parts):
    a = np.concatenate(parts, 1) if parts else np.zeros((3, 0), _U)
    return a[:, np.argsort(a[0], kind="stable")]


class Names:
    """Path to a table from the nearest table known to belong to a script."""

    def __init__(self, heap: Heap, script_of):
        self.heap, self.script_of, self.memo = heap, script_of, {}

    def path(self, table: int) -> tuple[str | None, list[str]]:
        if table not in self.memo:
            self.memo[table] = self._search(table)
        return self.memo[table]

    def _search(self, table):
        level, seen, first = [(table, [])], {table}, []
        for _ in range(_MAX_DEPTH + 1):
            above = []
            for t, keys in level:
                script = self.script_of(t)
                if script:
                    return script, keys
                for p, k in self.heap.parents(t) if len(above) < 200 else ():
                    if p not in seen:
                        seen.add(p)
                        above.append((p, [k, *keys]))
            if above and not first:
                first = above[0][1]
            level = above
        return None, first


def script_uses(scripts_dir: str, members: set[tuple[str, str]]) -> tuple[dict, dict]:
    """({id: [use]}, {(table, key): [use]}) from decompiled source; a use is file, line and property or call."""
    ids, keys = defaultdict(list), defaultdict(list)
    spelled = {(t[:1].lower() + t[1:], k): (t, k) for t, k in members}  # the decompiler may lower a table's first letter
    for root, _, files in os.walk(scripts_dir):
        for n in sorted(files):
            if not n.endswith(".luau"):
                continue
            path = os.path.join(root, n)
            rel = os.path.relpath(path, scripts_dir).replace("\\", "/")
            with open(path, encoding="utf-8", errors="replace") as f:
                for line, text in enumerate(f, 1):
                    if text.startswith("--"):
                        continue
                    for m in _IN_SCRIPT.finditer(text):
                        ids[int(m[3])].append(dict(file=rel, line=line, set_as=m[1] or m[2]))
                    for m in {(t[:1].lower() + t[1:], k) for t, k in _MEMBER.findall(text)} & spelled.keys():
                        keys[spelled[m]].append(dict(file=rel, line=line))
    return ids, keys


def list_assets(src, script_of=lambda t: None, scripts_dir: str | None = None) -> list[dict]:
    """One record per asset id. `script_of(table address)` names the script a table belongs to, or None."""
    heap = Heap(src)
    names = Names(heap, script_of)
    places: dict[int, Counter] = defaultdict(Counter)
    for slot, i in heap.string_slots():
        own = heap.owner(slot)
        if own:
            script, keys = names.path(own[0])
            places[i][script, (*keys, own[1]), json.dumps(heap.sheet_fields(own[0]))] += 1
    members = {k[-2:] for c in places.values() for _, k, _ in c if len(k) > 1}
    ids, uses = script_uses(scripts_dir, members) if scripts_dir else ({}, {})
    out = []
    for i in sorted(set(heap.seen) | set(ids)):
        found = places.get(i, Counter())
        by_key = {k[-2:]: uses[k[-2:]] for _, k, _ in found if k[-2:] in uses}
        out.append(dict(
            id=i, copies=heap.seen[i],
            tables=[dict(script=s, path=".".join(k).replace(".[", "["), sheet=json.loads(f), count=n)
                    for (s, k, f), n in found.most_common(_MAX_PLACES)],
            tables_not_listed=max(0, len(found) - _MAX_PLACES),
            scripts=ids.get(i, []) + [dict(u, via=".".join(k)) for k, v in sorted(by_key.items()) for u in v]))
    return out


def summary(assets: list[dict]) -> dict:
    return dict(asset_ids=len(assets), in_tables=sum(bool(a["tables"]) for a in assets),
                in_scripts=sum(bool(a["scripts"]) for a in assets),
                owner_unknown=sum(not a["tables"] and not a["scripts"] for a in assets))


def write_list(path: str, assets: list[dict]) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.writelines(json.dumps(a) + "\n" for a in assets)
