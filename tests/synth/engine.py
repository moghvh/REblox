"""Synthetic engine heap: fake exe image, MSVC-style strings/vectors, an Instance tree and part
primitives, all at NON-default offsets so tests prove derivation, not constants."""
from __future__ import annotations

import math
import random
import struct

from reblox.proc.source import MEM_IMAGE, MEM_PRIVATE, MemorySource

IMG, IMG_SIZE = 0x7FF612340000, 0x20000
HEAP = 0x1DA00200000

# offsets the tests expect calibrate to DERIVE (the code never sees these)
OFF = dict(self=0x10, class_desc=0x28, parent=0x48, children=0x78, name=0x90)
INNER = 0x10          # class name pointer inside the descriptor
XP = 0x1B0            # part -> primitive pointer
K1, K2 = 0x90, 0xD8   # two copies of the 12 floats in the primitive
CNT, FLT = 0x2A0, 0x2B0
OBJ_SIZE = 0x440
PRIM_SIZE = 0x400
DM_PLACE, DM_JOB = 0x200, 0x220      # DataModel members: int64 place id, std::string job id


class HeapSource(MemorySource):
    """Mutable synthetic memory: one private heap region + one image region."""

    def __init__(self, main_module: bool = False):
        self.heap = bytearray()
        self.img = bytearray(random.Random(7).randbytes(IMG_SIZE))
        self._mm = main_module

    def main_module(self):
        return (IMG, IMG + IMG_SIZE, "fake.exe") if self._mm else None

    def regions(self):
        return [(IMG, len(self.img), 0x20, MEM_IMAGE), (HEAP, len(self.heap) + 0x1000, 4, MEM_PRIVATE)]

    def read(self, addr, n):
        if n == 0:
            return b""
        for base, buf in ((HEAP, self.heap), (IMG, self.img)):
            o = addr - base
            if 0 <= o and o + n <= len(buf) + (0x1000 if buf is self.heap else 0):
                d = bytes(buf[o:o + n])
                return d + b"\0" * (n - len(d))
        return None


class Builder:
    def __init__(self, src: HeapSource, seed: int = 3):
        self.s, self.rng = src, random.Random(seed)
        self.vt = {}
        self.desc = {}
        self.kids: dict[int, list[int]] = {}
        self.prims: dict[int, int] = {}
        self.desc_size = 0x40

    def alloc(self, n, align=16):
        h = self.s.heap
        h += b"\0" * ((-(HEAP + len(h))) % align)
        a = HEAP + len(h)
        h += b"\0" * n
        return a

    def put(self, a, d):
        o = a - HEAP
        self.s.heap[o:o + len(d)] = d

    def q(self, a, v):
        self.put(a, struct.pack("<Q", v))

    def string(self, s: str) -> int:
        raw = s.encode()
        a = self.alloc(32)
        if len(raw) <= 15:
            self.put(a, raw.ljust(16, b"\0") + struct.pack("<QQ", len(raw), 15))
        else:
            buf = self.alloc(len(raw) + 1)
            self.put(buf, raw + b"\0")
            self.put(a, struct.pack("<Q", buf) + b"\0" * 8 + struct.pack("<QQ", len(raw), len(raw)))
        return a

    def descriptor(self, cls: str) -> int:
        if cls not in self.desc:
            d = self.alloc(self.desc_size)
            self.q(d, IMG + 0x8000 + len(self.desc) * 8)
            self.q(d + INNER, self.string(cls))
            self.desc[cls] = d
        return self.desc[cls]

    def ids(self, root: int, place: int, job: str):
        """Write the place id and job id into a DataModel's own object memory."""
        self.q(root + DM_PLACE, place)
        self.put(root + DM_JOB, bytes(self.s.heap[self.string(job) - HEAP:][:32]))

    def vtable(self, cls: str) -> int:
        return self.vt.setdefault(cls, IMG + 0x100 + 0x40 * len(self.vt))

    def obj(self, cls: str, name: str, parent: int = 0) -> int:
        a = self.alloc(OBJ_SIZE)
        self.q(a, self.vtable(cls))
        self.q(a + OFF["self"], a)
        self.q(a + 0x18, self.alloc(0x340))         # unrelated pointer (zero-filled block)
        self.q(a + OFF["class_desc"], self.descriptor(cls))
        self.q(a + OFF["parent"], parent)
        self.q(a + OFF["name"], self.string(name))
        self.kids[a] = []
        if parent:
            self.kids[parent].append(a)
        return a

    def part(self, cls: str, name: str, parent: int, pos) -> int:
        a = self.obj(cls, name, parent)
        prim = self.alloc(PRIM_SIZE)
        noise = struct.pack("<%df" % (PRIM_SIZE // 4),
                            *[self.rng.uniform(-50, 50) for _ in range(PRIM_SIZE // 4)])
        self.put(prim, noise)
        self.set_tf(prim, pos)
        self.q(a + XP, prim)
        self.prims[a] = prim
        return a

    def set_tf(self, prim, pos, rot=None):
        if rot is None:
            ax = [self.rng.uniform(-1, 1) for _ in range(3)]
            n = math.sqrt(sum(x * x for x in ax)) or 1.0
            x, y, z = (v / n for v in ax)
            th = self.rng.uniform(0, 6.28)
            c, s, C = math.cos(th), math.sin(th), 1 - math.cos(th)
            rot = (c + x * x * C, x * y * C - z * s, x * z * C + y * s,
                   y * x * C + z * s, c + y * y * C, y * z * C - x * s,
                   z * x * C - y * s, z * y * C + x * s, c + z * z * C)
            self.last_rot = rot
        for k in (K1, K2):
            self.put(prim + k, struct.pack("<12f", *rot, *pos))

    def finish(self):
        for o, ks in self.kids.items():
            if ks:
                buf = self.alloc(16 * len(ks))
                for i, k in enumerate(ks):
                    self.put(buf + 16 * i, struct.pack("<QQ", k, self.alloc(16)))
                vec = self.alloc(24)
                self.put(vec, struct.pack("<QQQ", buf, buf + 16 * len(ks), buf + 16 * len(ks)))
                self.q(o + OFF["children"], vec)
        for _ in range(8):
            self.alloc(0x100)


def build_world(folders: int = 24, per_folder: int = 50, decoys: int = 300, main_module: bool = False,
                break_parents: int = 0, reflection: bool = False, break_owner: int = 0,
                place: int = 0, job: str = "", stale: int = 0):
    """DataModel root + 6 services + Workspace (character model named like a Player, folders of
    Parts, MeshParts) + 2 Players. Returns (source, builder, info)."""
    src = HeapSource(main_module)
    b = Builder(src)
    if reflection:
        b.desc_size = R_DESC_SIZE
    root = b.obj("DataModel", "Game")
    ws = b.obj("Workspace", "Workspace", root)
    pl = b.obj("Players", "Players", root)
    lt = b.obj("Lighting", "Lighting", root)
    for svc in ("ReplicatedStorage", "ServerStorage", "Teams"):
        b.obj(svc, svc, root)
    b.obj("Player", "alice_acct", pl)
    b.obj("Player", "bob_acct", pl)
    ch = b.obj("Model", "alice_acct", ws)
    b.part("Part", "HumanoidRootPart", ch, (1.0, 2.0, 3.0))
    b.part("Part", "Head", ch, (1.0, 3.0, 3.0))
    parts = []
    for i in range(folders):
        f = b.obj("Folder", f"F{i}", ws)
        for j in range(per_folder):
            nm = f"Part_with_a_long_name_{i}_{j}" if j % 2 else f"P{i}_{j}"
            parts.append(b.part("Part", nm, f, (float(i), float(j), 0.0)))
    for j in range(10):
        parts.append(b.part("MeshPart", f"M{j}", ws, (0.0, 0.0, float(j))))
    for k in range(3):
        b.obj("Atmosphere", f"Atm{k}", lt)
    old = 0
    if stale:       # a left-over, larger DataModel of an earlier world
        b.alloc(0x2000)
        old = b.obj("DataModel", "Game")
        ows = b.obj("Workspace", "Workspace", old)
        for j in range(stale):
            b.part("Part", f"Old{j}", ows, (0.0, 0.0, float(j)))
        b.ids(old, place + 1, "0" * 8 + job[8:])
    if place:
        b.ids(root, place, job)
    b.finish()
    # decoys: other shared-from-this objects whose self pointer sits at a different offset
    for _ in range(decoys):
        a = b.alloc(0x80)
        b.q(a, b.vtable("Decoy"))
        b.q(a + 0x28, a)
    for i in range(break_parents):
        b.q(parts[i] + OFF["parent"], 0x1234500)
    if reflection:
        add_reflection(b, break_owner)
    for _ in range(4):
        b.alloc(0x1000)
    return src, b, {"root": root, "ws": ws, "parts": parts, "stale": old}


# ---------------------------------------------------------------- reflection metadata
# Class hierarchy + property tables at NON-default offsets (the live client differs).
R_DESC_SIZE = 0x300
R_TABLE, R_BASE, R_DERIVED = 0x58, 0x128, 0x150     # in the class descriptor
R_NAME, R_OWNER, R_TYPE = 0x10, 0x38, 0x58          # in a property descriptor
R_DECOY_BASE, R_DECOY_TABLE = 0x200, 0x1A0          # always-Instance pointer; a neighbour's table
R_FUNC = 0x90      # function table: same entry shape, every class declares one, no value type
HIER = {"Object": None, "Instance": "Object", "PVInstance": "Instance", "BasePart": "PVInstance",
        "FormFactorPart": "BasePart", "Part": "FormFactorPart", "WedgePart": "FormFactorPart",
        "MeshPart": "BasePart", "Model": "PVInstance", "WorldRoot": "Model", "Workspace": "WorldRoot",
        "DataModel": "Instance", "Players": "Instance", "Player": "Instance", "Lighting": "Instance",
        "Folder": "Instance", "ReplicatedStorage": "Instance", "ServerStorage": "Instance",
        "Teams": "Instance", "Atmosphere": "Instance"}
PROPS = {"Object": [("ClassName", "string")],
         "Instance": [("Name", "string"), ("Parent", "Instance"), ("Archivable", "bool")],
         "PVInstance": [("Origin", "CoordinateFrame")],
         "BasePart": [("Anchored", "bool"), ("Position", "Vector3"), ("Transparency", "float"),
                      ("CFrame", "CoordinateFrame")],
         "FormFactorPart": [("FormFactor", "FormFactor")], "Part": [("Shape", "PartType")],
         "MeshPart": [("MeshId", "Content")], "Model": [("PrimaryPart", "BasePart")],
         "Workspace": [("Gravity", "float"), ("DistributedGameTime", "double")],
         "Lighting": [("Brightness", "float"), ("ClockTime", "float")],
         "Players": [("MaxPlayers", "int")], "Player": [("UserId", "int64"), ("DisplayName", "string")],
         "Atmosphere": [("Density", "float")],
         "DataModel": [("PlaceId", "int64"), ("JobId", "string")]}


def all_props(c):
    out = []
    while c:
        out += [(c, pn, tn) for pn, tn in PROPS.get(c, [])]
        c = HIER[c]
    return out


def add_reflection(b: Builder, break_owner: int = 0) -> dict:
    """Give every class in HIER a descriptor with base pointer, derived-class vector and a
    {pointer, count, capacity} table of 16-byte entries; property descriptors carry name, owner and
    value-type pointers. Returns {(class, prop): member address}."""
    for c in HIER:
        b.descriptor(c)
    tdesc, mem = {}, {}
    for c, props in PROPS.items():
        for pn, tn in props:
            if tn not in tdesc:
                t = b.alloc(0x40)
                b.q(t + INNER, b.string(tn))
                tdesc[tn] = t
            m = b.alloc(0x100)
            b.q(m, IMG + 0x9000)
            b.q(m + R_NAME, b.string(pn))
            b.q(m + R_OWNER, b.desc[c])
            b.q(m + R_TYPE, tdesc[tn])
            mem[(c, pn)] = m
    tables = {}
    for c in HIER:
        ms = [mem[(o, pn)] for o, pn, _t in sorted(all_props(c), key=lambda x: x[1])]
        arr = b.alloc(16 * len(ms))
        for i, m in enumerate(ms):
            b.put(arr + 16 * i, struct.pack("<QQ", m, 0))
        tables[c] = struct.pack("<QQQ", arr, len(ms), len(ms))
        d = b.desc[c]
        b.put(d + R_TABLE, tables[c])
        b.q(d + R_BASE, b.desc[HIER[c]] if HIER[c] else 0)
        b.q(d + R_DECOY_BASE, b.desc["Instance"])
    names = list(HIER)
    for i, c in enumerate(names):
        d = b.desc[c]
        b.put(d + R_DECOY_TABLE, tables[names[(i + 1) % len(names)]])
        kids = [b.desc[k] for k in names if HIER[k] == c]
        if kids:
            buf = b.alloc(8 * len(kids))
            b.put(buf, struct.pack("<%dQ" % len(kids), *kids))
            b.put(d + R_DERIVED, struct.pack("<QQQ", buf, buf + 8 * len(kids), buf + 8 * len(kids)))
    fmem = {}
    for c in HIER:
        f = b.alloc(0x100)
        b.q(f, IMG + 0x9100)
        b.q(f + R_NAME, b.string("Fn" + c))
        b.q(f + R_OWNER, b.desc[c])
        fmem[c] = f
    for c in HIER:
        fs, x = [], c
        while x:
            fs.append(fmem[x])
            x = HIER[x]
        arr = b.alloc(16 * len(fs))
        for i, f in enumerate(fs):
            b.put(arr + 16 * i, struct.pack("<QQ", f, 0))
        b.put(b.desc[c] + R_FUNC, struct.pack("<QQQ", arr, len(fs), len(fs)))
    for m in list(mem.values())[:break_owner]:
        b.q(m + R_OWNER, 0)
    return mem


def write_chunks(path, strings):
    import json

    from reblox.bytecode.chunks import ChunkInfo
    with open(path, "w", encoding="utf-8") as f:
        f.write(json.dumps(ChunkInfo(addr=0x1000, version=6, n_strings=len(strings),
                                     strings=list(strings)).to_json()) + "\n")
