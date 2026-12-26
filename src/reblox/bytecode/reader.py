"""Serialized Luau bytecode as functions of decoded instructions."""
from __future__ import annotations

import struct
from dataclasses import dataclass, field

from .live import AUX, DEC, OPS, Unsupported, _rv

_SHORT = frozenset(i for i, o in enumerate(OPS) if o not in AUX)
_DECODE = [i * DEC & 255 for i in range(256)]


@dataclass(slots=True)
class Function:
    id: int
    maxstack: int
    params: int
    ups: int
    vararg: bool
    code: tuple[int, ...]           # words as stored
    k: list[tuple]                  # (kind, value): see `_constant`
    kids: list[int]
    line: int
    name: str
    locals: list[tuple] = field(default_factory=list)   # (name, first word, end word, register)
    upnames: list[str] = field(default_factory=list)
    ops: list[tuple] = field(default_factory=list)      # (word index, op name, word, aux or 0)
    types: bytes = b""              # one byte for each parameter, where the compiler kept them: see `_types`


@dataclass(slots=True)
class Chunk:
    functions: list[Function]
    main: int
    encoded: bool                   # opcode bytes as Roblox ships them, not as the public compiler writes them


def _constant(b: bytes, o: int, strings: list[bytes]) -> tuple[tuple, int]:
    t = b[o]
    o += 1
    if t == 0:
        return ("nil", None), o
    if t == 1:
        return ("bool", bool(b[o])), o + 1
    if t == 2:
        return ("num", struct.unpack_from("<d", b, o)[0]), o + 8
    if t == 3:
        i, o = _rv(b, o)
        return ("str", strings[i]), o
    if t == 4:
        return ("import", struct.unpack_from("<I", b, o)[0]), o + 4
    if t in (5, 8):
        n, o = _rv(b, o)
        keys = []
        for _ in range(n):
            i, o = _rv(b, o)
            v = -1
            if t == 8:
                v, = struct.unpack_from("<i", b, o)
                o += 4
            keys.append((i, v))
        return ("table", tuple(keys)), o
    if t == 6:
        i, o = _rv(b, o)
        return ("closure", i), o
    if t == 7:
        return ("vec", struct.unpack_from("<4f", b, o)), o + 16
    if t == 9:
        minus = b[o]
        i, o = _rv(b, o + 1)
        return ("int", -i if minus else i), o
    if t == 11:
        return ("vec", struct.unpack_from("<4d", b, o)), o + 32
    raise Unsupported(f"constant type {t}")


def _types(b: bytes, kind: int, params: int) -> bytes:
    """The types of a function's parameters out of its type information, which newer forms split in three parts."""
    if not b:
        return b""
    size, o = len(b), 0
    if kind > 1:
        size, o = _rv(b, 0)
        _, o = _rv(b, o)            # of the captured variables
        _, o = _rv(b, o)            # of the local variables
    own = bytes(b[o:o + size])
    return own[2:] if len(own) == params + 2 and own[0] == 5 else b""       # 5: a function, then how many it takes


def _walk(code, decode) -> list[tuple] | None:
    out, i, n = [], 0, len(code)
    while i < n:
        w = code[i]
        op = decode[w & 255]
        if op >= len(OPS):
            return None
        if op in _SHORT:
            out.append((i, OPS[op], w, 0))
            i += 1
        else:
            if i + 1 >= n:
                return None
            out.append((i, OPS[op], w, code[i + 1]))
            i += 2
    return out


def _starts_well(f: Function) -> bool:
    """Right decoding: the last instruction leaves the function or loops back, and jumps land on instructions."""
    # after a block that ends in `return` the compiler still closes the block's captured variables
    last = next((o for _, o, _, _ in reversed(f.ops or ()) if o != "CLOSEUPVALS"), "")
    if last not in ("RETURN", "JUMPBACK", "JUMP", "JUMPX"):
        return False
    at = {i for i, *_ in f.ops}
    return all(i + 1 + (w >> 16 ^ 0x8000) - 0x8000 in at for i, o, w, _ in f.ops
               if o.startswith(("JUMP", "FOR")) and o != "JUMPX")


def read(b: bytes, encoded: bool | None = None) -> Chunk:
    """`encoded` None: whichever of the two opcode encodings makes sense of every function."""
    version = b[0] if b else 0
    if not 3 <= version <= 14:                          # the versions Luau itself loads
        raise Unsupported(f"bytecode version {version or 'missing'}")
    kind, o = (b[1], 2) if version > 3 else (0, 1)      # which form the type information has
    n, o = _rv(b, o)
    strings = [b""]
    for _ in range(n):
        m, o = _rv(b, o)
        strings.append(bytes(b[o:o + m]))
        o += m
    if kind == 3:
        while b[o]:
            _, o = _rv(b, o + 1)
        o += 1
    text = [s.decode("utf-8", "replace") for s in strings]
    n, o = _rv(b, o)
    fs = []
    for j in range(n):
        end = 0
        if version > 11:
            size, o = _rv(b, o)
            end = o + size
        stack, params, ups, vararg = b[o:o + 4]
        o += 4
        types = b""
        if version > 3:                                 # flags, types
            m, o = _rv(b, o + 1)
            types = _types(b[o:o + m], kind, params)
            o += m
        m, o = _rv(b, o)
        code = struct.unpack_from(f"<{m}I", b, o)
        o += 4 * m
        m, o = _rv(b, o)
        k = []
        for _ in range(m):
            c, o = _constant(b, o, strings)
            k.append(c)
        m, o = _rv(b, o)
        kids = []
        for _ in range(m):
            i, o = _rv(b, o)
            kids.append(i)
        line, o = _rv(b, o)
        name, o = _rv(b, o)
        f = Function(j, stack, params, ups, bool(vararg), code, k, kids, line, text[name], types=types)
        if b[o]:                                        # line numbers: one byte a word, then a base every 2^gap words
            gap = b[o + 1]
            o += 2 + len(code) + 4 * (((len(code) - 1) >> gap) + 1)
        else:
            o += 1
        if b[o]:
            m, o = _rv(b, o + 1)
            for _ in range(m):
                i, o = _rv(b, o)
                lo, o = _rv(b, o)
                hi, o = _rv(b, o)
                f.locals.append((text[i], lo, hi, b[o]))
                o += 1
            m, o = _rv(b, o)
            for _ in range(m):
                i, o = _rv(b, o)
                f.upnames.append(text[i])
        else:
            o += 1
        if version == 11:                               # call targets the VM counts
            m, o = _rv(b, o)
            for _ in range(m):
                _, o = _rv(b, o + 1)
        fs.append(f)
        o = end or o
    main, o = _rv(b, o)
    if main >= len(fs):
        raise Unsupported("main function out of range")
    for enc in ((True, False) if encoded is None else (encoded,)):
        table = _DECODE if enc else range(256)
        for f in fs:
            f.ops = _walk(f.code, table)
        if all(map(_starts_well, fs)):
            return Chunk(fs, main, enc)
    raise Unsupported("instructions make no sense in either opcode encoding" if encoded is None else
                      "instructions make no sense in this opcode encoding")


