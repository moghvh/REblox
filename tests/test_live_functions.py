"""Live function reader against a synthetic heap with a permuted opcode byte."""
import struct
import types

import pytest

from reblox.bytecode import live
from reblox.bytecode.live import ENC, OP_ID, Rebuilder, Unsupported, derive_opcodes, find_functions
from reblox.proc.source import BytesSource

PERM = {o: (i * 37 + 11) & 255 for o, i in OP_ID.items()}


class Heap:
    def __init__(self, base=0x10000000, size=1 << 20):
        self.base, self.b, self.n, self.strs = base, bytearray(size), 0x100, {}

    def put(self, data):
        a = self.base + self.n
        self.b[self.n:self.n + len(data)] = data
        self.n += len(data) + 31 & ~15
        return a

    def string(self, s):
        if s not in self.strs:
            self.strs[s] = self.put(b"\5" + bytes(19) + struct.pack("<I", len(s)) + s + b"\0")
        return self.strs[s]

    def tv(self, v):
        if v is None:
            return bytes(16)
        if isinstance(v, bytes):
            return struct.pack("<QIB3x", self.string(v), 0, 5)
        if isinstance(v, float):
            return struct.pack("<dIB3x", v, 0, 3)
        if v[0] == 4:
            return struct.pack("<3fB3x", *v[1], 4)
        return struct.pack("<QIB3x", v[1], 0, v[0])

    def table(self, items):
        nodes = b"".join(self.tv(v) + struct.pack("<QIB3x", self.string(k), 0, 5) for k, v in items)
        nodes += bytes(32 * (4 - len(items)))
        na = self.put(nodes)
        return 6, self.put(bytes([6, 0, 0, 0, 2, 3]) + bytes(26) + struct.pack("<QQ", na, 0))

    def function(self, name, ins, k=(), kids=(), nups=0, nparams=1, line=5, source=b"=Players.Somebody.Mod"):
        code = b"".join(struct.pack("<I", PERM[o] | w << 8) + (b"" if x is None else struct.pack("<I", x))
                        for o, w, x in ins)
        ka = self.put(b"".join(map(self.tv, k))) if k else 0
        ca, pa = self.put(code), self.put(struct.pack(f"<{len(kids)}Q", *kids)) if kids else 0
        a = self.put(bytes(live.P_SIZE))
        o = a - self.base
        self.b[o:o + 8] = bytes([14, 0, 0, 0, 5, nups, 0, nparams])
        for off, v in ((live.P_CHILDREN, pa), (live.P_NAME, self.string(name) - (a + live.P_NAME) & (1 << 64) - 1),
                       (live.P_K, ka), (live.P_CODE, ca), (live.P_ENTRY, ca),
                       (live.P_SOURCE, self.string(source) ^ (a + live.P_SOURCE))):
            struct.pack_into("<Q", self.b, o + off, v)
        struct.pack_into("<ii", self.b, o + live.P_LINE, line, len(k))
        struct.pack_into("<ii", self.b, o + live.P_SIZECODE, len(code) // 4, len(kids))
        return a

    def source(self):
        return BytesSource({self.base: bytes(self.b)})


def abc(a=0, b=0, c=0):
    return a | b << 8 | c << 16


GET = [("GETTABLEKS", abc(1, 0, 77), 0), ("RETURN", abc(1, 2), None)]


def rebuild(h, addr, ops=None):
    src = h.source()
    fns = find_functions(src)
    rb = Rebuilder(src, fns, ops or {v: k for k, v in PERM.items()})
    return live.parse_serialized(rb.chunk(rb.by_addr[addr], wrap=False))


def test_finds_functions_including_those_without_constants():
    h = Heap()
    a = h.function(b"get", GET, [b"speed"])
    b = h.function(b"noop", [("RETURN", abc(0, 1), None)])
    fns = {f["addr"]: f for f in find_functions(h.source())}
    assert set(fns) == {a, b}
    assert (fns[a]["name"], fns[a]["line"], fns[a]["source"]) == ("get", 5, "=Players.Somebody.Mod")
    assert live.redact(fns[a]["source"]) == "=Players.LocalPlayer.Mod"


def test_a_players_character_in_workspace_carries_no_name():
    h = Heap()
    for src in (b"=Players.Somebody.Mod", b"=Workspace.Somebody.Animate", b"=Workspace.SomebodyElse.Door"):
        h.function(b"f", GET, [b"speed"], source=src)
    assert {f["source"] for f in find_functions(h.source())} == {
        "=Players.Somebody.Mod", "=Workspace.LocalPlayer.Animate", "=Workspace.SomebodyElse.Door"}


def test_rebuild_round_trip_with_child_and_import():
    h = Heap()
    kid = h.function(b"get", GET, [b"speed"])
    top = h.function(b"top", [("GETIMPORT", abc(0) | 1 << 8, 0x40000000), ("NEWCLOSURE", abc(1), None),
                              ("LOADK", abc(2) | 2 << 8, None), ("RETURN", abc(1, 2), None)],
                     [b"math", (7, 0x1234), 1.25], [kid])
    got = rebuild(h, top)
    assert [p["name"] for p in got] == [b"get", b"top"]
    assert got[0]["k"] == [("str", b"speed")]
    assert got[1]["k"] == [("str", b"math"), ("import", 0x40000000), ("num", struct.pack("<d", 1.25))]
    assert got[1]["children"] == [0]
    assert [o for _, o in live.serialized_ops(got[1]["code"])] == ["GETIMPORT", "NEWCLOSURE", "LOADK", "RETURN"]


def test_template_zero_is_placeholder_only_when_the_slot_is_filled():
    h = Heap()
    t = h.table([(b"a", 0.0), (b"b", 0.0)])
    f = h.function(b"mk", [("DUPTABLE", abc(1) | 3 << 8, None), ("SETTABLEKS", abc(0, 1), 0),
                           ("RETURN", abc(1, 2), None)], [b"a", b"b", 0.0, t])
    assert rebuild(h, f)[0]["k"][3] == ("table", ((0, -1), (1, 2)))


def test_unknown_opcode_and_missing_child_are_refused():
    h = Heap()
    f = h.function(b"get", GET, [b"speed"])
    with pytest.raises(Unsupported, match="unknown live opcode"):
        rebuild(h, f, {PERM["RETURN"]: "RETURN"})
    g = h.function(b"bad", [("RETURN", abc(0, 1), None)], kids=[0x10000008])
    with pytest.raises(Unsupported, match="nested"):
        rebuild(h, g)


def _corpus(h, n=30):
    ser = []
    for i in range(n):
        ins = [("LOADN", abc(1) | i << 8, None), ("GETTABLEKS", abc(1, 0, 9), 0), ("MOVE", abc(2, 1), None),
               ("RETURN", abc(1, 2), None)]
        h.function(b"f%d" % i, ins, [b"key%d" % i], line=i + 1)
        words = []
        for o, w, x in ins:
            w = w & ~0xFF0000 if o == "GETTABLEKS" else w  # C is a runtime cache
            words += [OP_ID[o] * ENC & 255 | w << 8] + ([] if x is None else [x])
        ser.append(dict(name=b"f%d" % i, line=i + 1, k=[("str", b"key%d" % i)], children=[], nups=0, nparams=1,
                        code=tuple(words)))
    return ser


def test_opcode_table_is_derived_and_checked_on_heldout_functions():
    h = Heap()
    ser = _corpus(h)
    h.function(b"game", [("NAMECALL", abc(0, 0), 0), ("CALLFB", abc(0, 2, 1), 0xFFFFFFFF),
                         ("RETURN", abc(0, 1), None)], [b"Go"])
    src = h.source()
    r = derive_opcodes(src, find_functions(src), ser)
    assert r["matched"] == 30
    assert r["opcodes"] == {PERM[o]: o for o in ("LOADN", "GETTABLEKS", "MOVE", "RETURN")}
    assert r["heldout"]["bad"] == r["heldout"]["unknown"] == 0
    assert r["inferred"] == {}  # NAMECALL itself is not mapped, so nothing may be concluded


def test_callfb_is_inferred_only_when_unambiguous():
    h = Heap()
    call = [("NAMECALL", abc(0, 0), 0), ("CALLFB", abc(0, 2, 1), 0), ("RETURN", abc(0, 1), None)]
    h.function(b"game", call, [b"Go"])
    table = {PERM["NAMECALL"]: "NAMECALL", PERM["RETURN"]: "RETURN"}
    src = h.source()
    assert live._infer_callfb(src, find_functions(src), table) == {PERM["CALLFB"]: "CALLFB"}
    h.function(b"odd", [call[0], ("BREAK", 0, None)], [b"Go"])
    src = h.source()
    assert live._infer_callfb(src, find_functions(src), table) == {}


def test_wrong_reference_chunks_do_not_match():
    h = Heap()
    ser = _corpus(h)
    for p in ser:
        p["k"] = [("str", b"other")]
    src = h.source()
    assert derive_opcodes(src, find_functions(src), ser)["matched"] == 0


def test_vector_constants_also_inside_templates():
    h = Heap()
    v = (4, (1.0, 2.0, 3.0))
    f = h.function(b"mk", [("DUPTABLE", abc(1) | 2 << 8, None), ("RETURN", abc(1, 2), None)],
                   [b"a", v, h.table([(b"a", v)])])
    k = rebuild(h, f)[0]["k"]
    assert k[1:] == [("vec", struct.pack("<3f", 1, 2, 3)), ("table", ((0, 1),))]


def test_module_filter_matches_the_first_path_component():
    args = types.SimpleNamespace(module="ReplicatedStorage", function=None)
    assert live._wanted({"source": "=ReplicatedStorage.Util", "name": "f"}, args)
