"""Read live Luau functions (Proto objects) from memory and turn them back into bytecode.

A game script's serialized bytecode is usually freed after loading, but the loaded functions stay.
The VM keeps operands as compiled and permutes only the opcode byte, so the permutation is derived
per client by matching live functions to serialized chunks carved from the same client; nothing is
hardcoded. `functions calibrate` refuses a table that does not hold on held-out functions.
"""
from __future__ import annotations

import glob
import json
import os
import re
import struct
import sys
import zlib
from collections import Counter, defaultdict

import numpy as np

from ..graph.layout import DEFAULT_PROFILE, read_string

OPS = ("NOP BREAK LOADNIL LOADB LOADN LOADK MOVE GETGLOBAL SETGLOBAL GETUPVAL SETUPVAL CLOSEUPVALS "
       "GETIMPORT GETTABLE SETTABLE GETTABLEKS SETTABLEKS GETTABLEN SETTABLEN NEWCLOSURE NAMECALL CALL "
       "RETURN JUMP JUMPBACK JUMPIF JUMPIFNOT JUMPIFEQ JUMPIFLE JUMPIFLT JUMPIFNOTEQ JUMPIFNOTLE "
       "JUMPIFNOTLT ADD SUB MUL DIV MOD POW ADDK SUBK MULK DIVK MODK POWK AND OR ANDK ORK CONCAT NOT "
       "MINUS LENGTH NEWTABLE DUPTABLE SETLIST FORNPREP FORNLOOP FORGLOOP FORGPREP_INEXT FASTCALL3 "
       "FORGPREP_NEXT NATIVECALL GETVARARGS DUPCLOSURE PREPVARARGS LOADKX JUMPX FASTCALL COVERAGE "
       "CAPTURE SUBRK DIVRK FASTCALL1 FASTCALL2 FASTCALL2K FORGPREP JUMPXEQKNIL JUMPXEQKB JUMPXEQKN "
       "JUMPXEQKS IDIV IDIVK GETUDATAKS SETUDATAKS NAMECALLUDATA NEWCLASSMEMBER CALLFB CMPPROTO "
       "FASTPCALL").split()
OP_ID = {o: i for i, o in enumerate(OPS)}
AUX = frozenset(("GETGLOBAL SETGLOBAL GETIMPORT GETTABLEKS SETTABLEKS NAMECALL JUMPIFEQ JUMPIFLE JUMPIFLT "
                 "JUMPIFNOTEQ JUMPIFNOTLE JUMPIFNOTLT NEWTABLE SETLIST FORGLOOP LOADKX FASTCALL2 FASTCALL2K "
                 "FASTCALL3 JUMPXEQKNIL JUMPXEQKB JUMPXEQKN JUMPXEQKS GETUDATAKS SETUDATAKS NAMECALLUDATA "
                 "NEWCLASSMEMBER CALLFB CMPPROTO").split())
KEYED = frozenset("GETTABLEKS SETTABLEKS NAMECALL GETGLOBAL SETGLOBAL".split())  # aux = string constant
ENC, DEC = 227, 203  # serialized opcode byte = op * ENC (mod 256)

# Field offsets inside a live Proto.
P_VARARG, P_MAXSTACK, P_NUPS, P_FLAGS, P_NPARAMS = 0x03, 0x04, 0x05, 0x06, 0x07
P_CHILDREN, P_NAME, P_K, P_CODE, P_ENTRY, P_SOURCE = 0x18, 0x40, 0x48, 0x50, 0x58, 0x68
P_LINE, P_SIZEK, P_SIZECODE, P_SIZEP = 0xA0, 0xA4, 0xB0, 0xB4
P_SIZE = 0xC0
PROTO_TAG = 0x0E
T_NIL, T_BOOL, T_NUM, T_VEC, T_STR, T_TAB, T_FUN = 0, 1, 3, 4, 5, 6, 7
T_UPVAL = 15  # a variable that is assigned after capture: closures share one cell
MAX_PINNED = 180  # locals of a rebuilt main; Luau allows 200
MIN_HELDOUT = 0.999
_M64 = (1 << 64) - 1


class Unsupported(ValueError):
    """The function holds something the rebuilder cannot represent faithfully."""


def _uv(n: int) -> bytes:
    out = bytearray()
    while True:
        out.append(n & 127 | (128 if n > 127 else 0))
        n >>= 7
        if not n:
            return bytes(out)


def _rv(b: bytes, o: int) -> tuple[int, int]:
    r = s = 0
    while True:
        x = b[o]
        o += 1
        r |= (x & 127) << s
        s += 7
        if not x & 128:
            return r, o


def parse_serialized(b: bytes) -> list[dict]:
    """Functions of a serialized v12+ chunk: code words, constants, children, line, name."""
    if b[0] < 12:
        raise Unsupported(f"bytecode version {b[0]}")
    tv, o = b[1], 2
    n, o = _rv(b, o)
    strs = [b""]
    for _ in range(n):
        m, o = _rv(b, o)
        strs.append(bytes(b[o:o + m]))
        o += m
    if tv == 3:
        while b[o]:
            _, o = _rv(b, o + 1)
        o += 1
    count, o = _rv(b, o)
    out = []
    for _ in range(count):
        size, o = _rv(b, o)
        end = o + size
        p = dict(maxstack=b[o], nparams=b[o + 1], nups=b[o + 2], vararg=b[o + 3])
        m, o = _rv(b, o + 5)
        m, o = _rv(b, o + m)
        p["code"] = struct.unpack_from(f"<{m}I", b, o)
        o += 4 * m
        m, o = _rv(b, o)
        k = []
        for _ in range(m):
            t = b[o]
            o += 1
            if t == 0:
                k.append(("nil",))
            elif t == 1:
                k.append(("bool", b[o]))
                o += 1
            elif t == 2:
                k.append(("num", bytes(b[o:o + 8])))
                o += 8
            elif t == 3:
                i, o = _rv(b, o)
                k.append(("str", strs[i]))
            elif t == 4:
                k.append(("import", struct.unpack_from("<I", b, o)[0]))
                o += 4
            elif t in (5, 8):
                c, o = _rv(b, o)
                keys = []
                for _ in range(c):
                    i, o = _rv(b, o)
                    v = -1
                    if t == 8:
                        v, = struct.unpack_from("<i", b, o)
                        o += 4
                    keys.append((i, v))
                k.append(("table", tuple(keys)))
            elif t == 6:
                i, o = _rv(b, o)
                k.append(("closure", i))
            elif t == 7:
                k.append(("vec", bytes(b[o:o + 12])))
                o += 16
            elif t == 9:
                i, o = _rv(b, o + 1)
                k.append(("int", i))
            elif t == 11:
                k.append(("vecd", bytes(b[o:o + 32])))
                o += 32
            else:
                raise Unsupported(f"constant type {t}")
        p["k"] = k
        m, o = _rv(b, o)
        kids = []
        for _ in range(m):
            i, o = _rv(b, o)
            kids.append(i)
        p["children"] = kids
        p["line"], o = _rv(b, o)
        i, o = _rv(b, o)
        p["name"] = strs[i]
        out.append(p)
        o = end
    return out


def serialized_ops(code) -> list[tuple[int, str]]:
    """[(word index, op)] of serialized code; raises on an opcode this module does not know."""
    out, i = [], 0
    while i < len(code):
        n = (code[i] & 255) * DEC & 255
        if n >= len(OPS):
            raise Unsupported(f"serialized opcode {n}")
        out.append((i, OPS[n]))
        i += 2 if OPS[n] in AUX else 1
    return out


def redact(source: str) -> str:
    """Script paths under Players contain the local player's name."""
    return re.sub(r"^=Players\.[^.]+", "=Players.LocalPlayer", source)


def find_functions(src, layout=DEFAULT_PROFILE, chunk: int = 64 << 20) -> list[dict]:
    """Every live function, found by structure alone (code pointer stored twice, then checked)."""
    regs = src.regions()
    lo = np.array([r[0] for r in regs], np.uint64)
    hi = lo + np.array([r[1] for r in regs], np.uint64)

    def mapped(a):
        i = np.searchsorted(lo, a, "right") - 1
        return (i >= 0) & (a < hi[np.maximum(i, 0)]) & (a % np.uint64(8) == 0)

    names: dict[int, str | None] = {}

    def text(x):
        if x not in names:
            ok = x % 8 == 0 and 0x10000 < x < 1 << 47
            names[x] = read_string(src, x, layout, maxlen=1 << 16, printable=False) if ok else None
        return names[x]

    out = []
    for base, d in src.iter_readable(chunk=chunk):
        q = np.frombuffer(d[:len(d) & ~7], np.uint64)
        if len(q) < 3:
            continue
        ix = np.nonzero((q[1:-1] == q[2:]) & (q[1:-1] > 0x10000))[0]
        k, code = q[ix], q[ix + 1]
        ix = ix[(k != code) & mapped(code) & ((k == 0) | mapped(k))]
        for i in ix:
            a = base + int(i) * 8 - P_K
            b = src.read(a, P_SIZE)
            if not b or b[0] != PROTO_TAG:
                continue
            kp, cp = struct.unpack_from("<QQ", b, P_K)
            line, sizek = struct.unpack_from("<ii", b, P_LINE)
            sizecode, sizep = struct.unpack_from("<ii", b, P_SIZECODE)
            if not (0 < sizecode < 1 << 22 and 0 <= sizek < 1 << 22 and 0 <= sizep < 1 << 16
                    and line >= 0 and (kp == 0) == (sizek == 0)):
                continue
            source = text(struct.unpack_from("<Q", b, P_SOURCE)[0] ^ (a + P_SOURCE))
            if source is None:
                continue
            out.append(dict(addr=a, k=kp, code=cp, sizek=sizek, sizecode=sizecode, sizep=sizep, line=line,
                            children=struct.unpack_from("<Q", b, P_CHILDREN)[0], source=source,
                            name=text((struct.unpack_from("<Q", b, P_NAME)[0] + a + P_NAME) & _M64),
                            maxstack=b[P_MAXSTACK], nups=b[P_NUPS], nparams=b[P_NPARAMS],
                            vararg=b[P_VARARG]))
    # a character in Workspace carries its player's name, as the paths under Players do
    players = {m[1] for f in out if (m := re.match(r"=Players\.([^.]+)", f["source"]))}
    for f in out:
        m = re.match(r"=Workspace\.([^.]+)(?=\.|$)", f["source"])
        if m and m[1] in players:
            f["source"] = "=Workspace.LocalPlayer" + f["source"][m.end():]
    return out


def _code(src, f) -> tuple | None:
    b = src.read(f["code"], 4 * f["sizecode"])
    return struct.unpack(f"<{f['sizecode']}I", b) if b else None


def _shape(name, line, sizek, sizep, nups, nparams, code) -> tuple:
    """Identity of a function without using any opcode or any operand the VM caches into."""
    return name, line, sizek, sizep, nups, nparams, len(code), code[0] >> 8 & 0xFFFF


def derive_opcodes(src, functions: list[dict], serialized: list[dict], folds: int = 5) -> dict:
    """Match live functions to serialized ones and read off {live opcode byte: op}.

    A pair counts only if shape, every A/B operand and every string constant agree. Accuracy is
    measured on functions held out by content hash, so copies never straddle the split.
    """
    index = defaultdict(list)
    for p in serialized:
        index[_shape(p["name"], p["line"], len(p["k"]), len(p["children"]), p["nups"], p["nparams"],
                     p["code"])].append(p)
    fold = [defaultdict(Counter) for _ in range(folds)]
    matched = 0
    for f in functions:
        w = _code(src, f)
        if not w:
            continue
        key = _shape((f["name"] or "").encode("utf-8", "replace"), f["line"], f["sizek"], f["sizep"],
                     f["nups"], f["nparams"], w)
        for p in index.get(key, ()):
            try:
                ops = serialized_ops(p["code"])
            except Unsupported:
                continue
            if all((w[i] ^ p["code"][i]) & 0xFFFF00 == 0 for i, _ in ops) and _strings_match(src, f, p):
                matched += 1
                t = fold[zlib.crc32(struct.pack(f"<{len(w)}I", *p["code"])) % folds]
                for i, o in ops:
                    t[w[i] & 255][o] += 1
                break

    def merge(ts):
        m = defaultdict(Counter)
        for t in ts:
            for l, c in t.items():
                m[l].update(c)
        return m

    ok = bad = unknown = 0
    for n, t in enumerate(fold):
        rest = merge(x for j, x in enumerate(fold) if j != n)
        for l, c in t.items():
            for o, cnt in c.items():
                if not rest.get(l):
                    unknown += cnt
                elif rest[l].most_common(1)[0][0] == o:
                    ok += cnt
                else:
                    bad += cnt
    table = {l: c.most_common(1)[0][0] for l, c in merge(fold).items()}
    inferred = _infer_callfb(src, functions, table)
    return dict(opcodes=table, inferred=inferred, matched=matched,
                heldout=dict(ok=ok, bad=bad, unknown=unknown))


def _strings_match(src, f, p) -> bool:
    kb = src.read(f["k"], 16 * f["sizek"]) if f["sizek"] else b""
    if kb is None:
        return False
    for j, c in enumerate(p["k"]):
        if c[0] == "str":
            v, = struct.unpack_from("<Q", kb, 16 * j)
            if kb[16 * j + 12] != T_STR or _raw_string(src, v) != c[1]:
                return False
    return True


def _infer_callfb(src, functions, table) -> dict:
    """Name CALLFB when no matched chunk contains it (observed: game scripts use it, CoreScripts do not).

    Luau requires a call directly after every NAMECALL, so a single unmapped opcode in that slot
    can only be CALLFB. Several different ones would be contradictory: then nothing is inferred.
    """
    if "CALLFB" in table.values():
        return {}
    seen = Counter()
    for f in functions:
        w = _code(src, f) or ()
        i = 0
        while i < len(w):
            o = table.get(w[i] & 255)
            if o is None:
                break
            i += 2 if o in AUX else 1
            if o == "NAMECALL" and i < len(w) and w[i] & 255 not in table:
                seen[w[i] & 255] += 1
    return {l: "CALLFB" for l in seen} if len(seen) == 1 else {}


def _raw_string(src, a: int, layout=DEFAULT_PROFILE) -> bytes | None:
    h = src.read(a, layout.string_data_off)
    if not h or h[0] != T_STR:
        return None
    n, = struct.unpack_from("<I", h, layout.string_len_off)
    return src.read(a + layout.string_data_off, n) if n < 1 << 24 else None


def _ins(op: str, a: int = 0, b: int = 0) -> bytes:
    """One serialized instruction; b fills the upper 16 bits (B, or D for AD-form ops)."""
    return struct.pack("<I", OP_ID[op] * ENC & 255 | a << 8 | b << 16)


class Rebuilder:
    """Serialize live functions again (bytecode v14) so an ordinary decompiler can read them."""

    def __init__(self, src, functions: list[dict], opcodes: dict[int, str]):
        self.src, self.ops = src, opcodes
        self.by_addr = {f["addr"]: f for f in functions}

    def children(self, f) -> list[dict]:
        if not f["sizep"]:
            return []
        b = self.src.read(f["children"], 8 * f["sizep"])
        kids = [self.by_addr.get(a) for a in struct.unpack(f"<{f['sizep']}Q", b)] if b else [None]
        if None in kids:
            raise Unsupported("a nested function is not readable")
        return kids

    def instructions(self, f) -> list[tuple]:
        """[(op, word, aux or None)]"""
        w = _code(self.src, f)
        if w is None:
            raise Unsupported("code not readable")
        out, i = [], 0
        while i < len(w):
            o = self.ops.get(w[i] & 255)
            if o is None:
                raise Unsupported(f"unknown live opcode {w[i] & 255}")
            x = None
            if o in AUX:
                if i + 1 >= len(w):
                    raise Unsupported("truncated code")
                x = w[i + 1]
                if o in KEYED and x >= f["sizek"]:
                    x &= 0xFFFF  # upper half is a runtime cache
            out.append((o, w[i], x))
            i += 2 if o in AUX else 1
        return out

    def chunk(self, root, wrap: bool = True, shared: dict[str, str | None] | None = None) -> bytes:
        """Serialize one function, or a list of (name, function, captured names) as one script.

        For one function `wrap` adds a main that returns it; upvalues become globals UPVAL_n.
        shared: {captured name of an assignable variable: name of the root it holds, or None}.
        """
        strings: dict[bytes, int] = {}
        protos: list[bytes] = []

        def sid(s: bytes) -> int:
            return strings.setdefault(s, len(strings) + 1)

        def add(f) -> int:
            kids = self.children(f)
            ids = [add(c) for c in kids]
            ins = self.instructions(f)
            ks = self._constants(f, ins, kids, ids, sid)
            code = b"".join(struct.pack("<I", w & ~255 | OP_ID[o] * ENC & 255)
                            + (b"" if x is None else struct.pack("<I", x)) for o, w, x in ins)
            name = sid(f["name"].encode()) if f["name"] else 0
            body = (bytes([f["maxstack"], f["nparams"], f["nups"], f["vararg"], 0]) + _uv(0)
                    + _uv(f["sizecode"]) + code + _uv(len(ks)) + b"".join(ks)
                    + _uv(len(ids)) + b"".join(map(_uv, ids)) + _uv(f["line"]) + _uv(name) + b"\0\0" + _uv(0))
            protos.append(_uv(len(body)) + body)
            return len(protos) - 1

        if not isinstance(root, dict):
            main = self._bundle(root, add, sid, protos, shared or {})
        else:
            main = add(root)
            if wrap and (root["nups"] or not root["vararg"]):
                main = self._bundle([(None, root, [f"UPVAL_{n}" for n in range(root["nups"])])],
                                    lambda _: main, sid, protos, {})
        return (b"\x0e\x03" + _uv(len(strings)) + b"".join(_uv(len(s)) + s for s in strings) + b"\0"
                + _uv(len(protos)) + b"".join(protos) + _uv(main))

    @staticmethod
    def pinned(roots, shared) -> dict[str, int]:
        """{captured name: register} for the whole script; assignable variables come first."""
        names = dict.fromkeys(c for _, _, captured in roots for c in captured)
        room = min(MAX_PINNED, 250 - max(f["nups"] for _, f, _ in roots))
        return {c: r for r, c in enumerate(sorted(names, key=lambda c: c not in shared)[:room])}

    @classmethod
    def _bundle(cls, roots, add, sid, protos, shared) -> int:
        """Main function creating every root. Each captured name is one local, loaded once from a global
        of that name and captured by every root that uses it, by reference if it is in `shared`.

        roots: [(global name to store it in, function, [captured names])]; name None returns it.
        """
        code, ks, ids = [_ins("PREPVARARGS")], [], []
        reg = cls.pinned(roots, shared)
        base = top = len(reg)
        loaded = set()

        def const(name: str) -> bytes:
            e = b"\3" + _uv(sid(name.encode()))
            if e not in ks:
                ks.append(e)
            return struct.pack("<I", ks.index(e))

        for name, f, captured in roots:
            spill = {}
            itself = name in captured and name not in shared  # `local function` calling itself: captured by value
            for c in captured:
                if itself and c == name:
                    continue
                r = reg.get(c)
                if r is None:
                    r = spill.setdefault(c, base + len(spill))
                elif c in loaded:
                    continue
                loaded.add(c)
                # A variable that holds a function of this script gets it where that function is created.
                code.append(_ins("LOADNIL", r) if shared.get(c) and c in reg else _ins("GETGLOBAL", r) + const(c))
            n = base + len(spill)
            top = max(top, n)
            own = (itself or name in shared) and name in reg
            if own:
                n = reg[name]
                loaded.add(name)
            code.append(_ins("NEWCLOSURE", n, len(ids)))
            ids.append(add(f))
            code += [_ins("CAPTURE", int(c in shared), n if itself and c == name else reg.get(c, spill.get(c)))
                     for c in captured]
            if name is None:
                code.append(_ins("RETURN", n, 2))
                continue
            for c, held in shared.items():
                if held == name and c in reg and c != name:
                    code.append(_ins("MOVE", reg[c], n))
                    loaded.add(c)
            if not own:
                code.append(_ins("SETGLOBAL", n) + const(name))
        if roots[-1][0] is not None:
            if shared:
                code.append(_ins("CLOSEUPVALS", 0))
            code.append(_ins("RETURN", 0, 1))
        blob = b"".join(code)
        body = (bytes([top + 2, 0, 0, 1, 0]) + _uv(0) + _uv(len(blob) // 4) + blob + _uv(len(ks)) + b"".join(ks)
                + _uv(len(ids)) + b"".join(map(_uv, ids)) + _uv(0) + _uv(0) + b"\0\1" + _uv(len(reg))
                + b"".join(_uv(sid(c.encode())) + _uv(0) + _uv(len(blob) // 4) + bytes([r]) for c, r in reg.items())
                + _uv(0) + _uv(0))
        protos.append(_uv(len(body)) + body)
        return len(protos) - 1

    def _constants(self, f, ins, kids, ids, sid) -> list[bytes]:
        src = self.src
        kb = src.read(f["k"], 16 * f["sizek"]) if f["sizek"] else b""
        if kb is None:
            raise Unsupported("constants not readable")
        imports = {w >> 16: x for o, w, x in ins if o == "GETIMPORT"}
        closures = {w >> 16 for o, w, _ in ins if o == "DUPCLOSURE"}
        out: list[bytes] = []

        def scalar(t, v, raw=b""):
            if t == T_BOOL:
                return b"\1" + bytes([v & 1])
            if t == T_NUM:
                return b"\2" + struct.pack("<Q", v)
            if t == T_STR:
                s = _raw_string(src, v)
                if s is None:
                    raise Unsupported("string constant not readable")
                return b"\3" + _uv(sid(s))
            if t == T_VEC and raw:
                return b"\7" + raw[:12] + b"\0" * 4
            raise Unsupported(f"constant tag {t}")

        for j in range(f["sizek"]):
            v, t = struct.unpack_from("<Q", kb, 16 * j)[0], kb[16 * j + 12]
            if j in imports:
                out.append(b"\4" + struct.pack("<I", imports[j]))
            elif t == T_NIL:
                out.append(b"\0")
            elif t == T_FUN and j in closures:
                q = src.read(v, 0x20)
                p = struct.unpack_from("<Q", q, 0x18)[0] if q else 0
                hit = [i for i, c in zip(ids, kids) if c["addr"] == p]
                if len(hit) != 1:
                    raise Unsupported("closure constant is not a nested function")
                out.append(b"\6" + _uv(hit[0]))
            elif t == T_TAB:
                out.append(self._template(j, v, out, ins, scalar))
            else:
                out.append(scalar(t, v, kb[16 * j:16 * j + 12]))
        return out

    def _template(self, j, addr, out, ins, scalar) -> bytes:
        h = self.src.read(addr, 48)
        if not h or h[0] != T_TAB:
            raise Unsupported("table constant not readable")
        n = 1 << h[4]
        nodes = self.src.read(struct.unpack_from("<Q", h, 32)[0], 32 * n)
        if nodes is None:
            if h[4]:
                raise Unsupported("table constant not readable")
            n = 0  # shared empty node lives in the executable image
        pairs = []
        for i in range(n):
            kt = nodes[32 * i + 28] & 15
            v, vt = struct.unpack_from("<Q", nodes, 32 * i)[0], nodes[32 * i + 12]
            if kt != T_STR or vt == T_NIL:
                continue
            key = scalar(T_STR, struct.unpack_from("<Q", nodes, 32 * i + 16)[0])
            if key not in out:
                raise Unsupported("template key is not an earlier constant")
            a, c = out.index(key), -1
            # The loader stores 0 in slots the code fills in later; keep a real 0 only if nothing does.
            if not (vt == T_NUM and v == 0 and self._filled(j, a, ins)):
                val = scalar(vt, v, nodes[32 * i:32 * i + 12])
                if val in out:
                    c = out.index(val)
                elif not (vt == T_NUM and v == 0):
                    raise Unsupported("template value is not an earlier constant")
            pairs.append((a, c))
        return b"\x08" + _uv(len(pairs)) + b"".join(_uv(a) + struct.pack("<i", c) for a, c in sorted(pairs))

    @staticmethod
    def _filled(j, key, ins) -> bool:
        reg = None
        for o, w, x in ins:
            if o == "DUPTABLE":
                if w >> 16 == j:
                    reg = w >> 8 & 255
                elif w >> 8 & 255 == reg:
                    reg = None
            elif o == "SETTABLEKS" and w >> 16 & 255 == reg and x == key:
                return True
        return False


def _load_chunks(files: list[str]) -> list[dict]:
    out = []
    for p in files:
        try:
            with open(p, "rb") as f:
                out += parse_serialized(f.read())
        except (Unsupported, IndexError, struct.error):
            pass  # truncated carve
    return out


def load_serialized(chunks_dir: str, workers: int | None = None) -> list[dict]:
    files = sorted(glob.glob(os.path.join(chunks_dir, "*.luac")))
    n = min(workers or max(1, (os.cpu_count() or 2) // 2), 8)
    if n == 1 or len(files) < 500:
        return _load_chunks(files)
    from concurrent.futures import ProcessPoolExecutor
    with ProcessPoolExecutor(n) as ex:
        return [p for part in ex.map(_load_chunks, [files[i::n * 4] for i in range(n * 4)]) for p in part]


def _open(args):
    from ..proc.source import open_source
    return open_source(pid=args.pid, name=args.name, dump=args.source)


def cli_functions_calibrate(args) -> int:
    if not args.out:
        print("error: --out DIR is required", file=sys.stderr)
        return 2
    try:
        src = _open(args)
    except (LookupError, OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    ser = load_serialized(args.chunks)
    if not ser:
        print(f"error: no readable .luac chunks in {args.chunks} (run `scan chunks` and `carve`)", file=sys.stderr)
        return 1
    fns = find_functions(src)
    r = derive_opcodes(src, fns, ser)
    h = r["heldout"]
    acc = h["ok"] / max(1, h["ok"] + h["bad"] + h["unknown"])
    r.update(functions=len(fns), heldout_accuracy=acc)
    line = (f"{len(fns)} live functions, {r['matched']} matched; {len(r['opcodes'])} opcodes, "
            f"{len(r['inferred'])} inferred; held-out {h['ok']} ok, {h['bad']} wrong, {h['unknown']} unknown")
    if not r["matched"] or acc < MIN_HELDOUT:
        print(f"error: opcode table rejected: {line}", file=sys.stderr)
        return 1
    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "opcodes.json"), "w", encoding="utf-8") as f:
        json.dump(r, f, indent=1)
    print(json.dumps(r) if args.json else line)
    return 0


def cli_functions_list(args) -> int:
    try:
        src = _open(args)
    except (LookupError, OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    rows = [f for f in find_functions(src) if _wanted(f, args)]
    for f in sorted(rows, key=lambda f: (f["source"], f["line"])):
        r = dict(addr=hex(f["addr"]), source=redact(f["source"]), name=f["name"], line=f["line"])
        print(json.dumps(r) if args.json else f"{r['addr']} {r['source']}:{r['line']} {r['name'] or '(anonymous)'}")
    return 0


def _wanted(f, args) -> bool:
    return ((not args.module or args.module in f["source"].lstrip("=@").split("."))
            and (not args.function or f["name"] == args.function))


def cli_functions_decompile(args) -> int:
    from .decompile import decompile_one
    from .source import comment
    if not args.out:
        print("error: --out DIR is required", file=sys.stderr)
        return 2
    if not (args.module or args.function):
        print("error: pass --module and/or --function", file=sys.stderr)
        return 2
    try:
        with open(args.opcodes, encoding="utf-8") as f:
            cal = json.load(f)
        src = _open(args)
    except (LookupError, OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    fns = find_functions(src)
    rb = Rebuilder(src, fns, {int(k): v for k, v in {**cal["opcodes"], **cal["inferred"]}.items()})
    os.makedirs(args.out, exist_ok=True)
    done, failed, seen = 0, Counter(), set()
    for f in fns:
        if not _wanted(f, args):
            continue
        try:
            blob = rb.chunk(f)
        except Unsupported as e:
            failed[str(e)] += 1
            continue
        key = (f["source"], f["name"], f["line"], blob)
        if key in seen:
            continue
        seen.add(key)
        stem = re.sub(r"[^\w.-]", "_", f"{redact(f['source']).lstrip('=@')}.{f['name'] or 'anonymous'}_{f['line']}")[-150:]
        path = os.path.join(args.out, f"{stem}_{zlib.crc32(blob):08x}")
        with open(path + ".luac", "wb") as h:
            h.write(blob)
        ok, text = decompile_one(blob, "encoded")
        if not ok:
            failed["decompiler: " + text.strip()[:80]] += 1
            continue
        with open(path + ".luau", "w", encoding="utf-8") as h:
            h.write(f"-- {comment(redact(f['source']))}:{f['line']}\n{text}")
        done += 1
    r = dict(decompiled=done, failed=dict(failed), out=args.out)
    print(json.dumps(r) if args.json else f"{done} decompiled, {sum(failed.values())} failed {dict(failed) or ''}")
    return 0 if done else 1
