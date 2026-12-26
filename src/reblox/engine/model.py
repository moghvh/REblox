"""Engine object-tree primitives: block reads, MSVC std::string / std::vector decoding, tree walk.

Nothing here knows an offset. Every offset is a parameter that `engine calibrate` derives from
invariants of the process's own memory. Read-only: only MemorySource.read is used.

ABI shapes that ARE assumed (MSVC x64) and validated by decoding, never derived:
  std::string, 32 bytes: +0 inline buffer (16 B) or heap pointer, +16 size, +24 capacity;
                         inline when capacity == 15, NUL terminated.
  std::vector: {begin, end, cap}, 24 bytes; elements here are 16-byte shared_ptr {obj, ctrl}.
"""
from __future__ import annotations

import re
import struct
from dataclasses import dataclass, field

PTR_MIN = 0x10000
PTR_MAX = 0x7FFFFFFFFFFF
BLOCK = 0x200            # bytes read per object while deriving / walking (offsets 0..0x1F8)
BIG_BLOCK = 0x400        # transform scan and sampling
ELEM = 16                # shared_ptr {obj, ctrl}
MAX_NAME = 4096
MAX_CHILDREN = 1 << 20
IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_Q = struct.Struct("<Q")


def is_ptr(v: int) -> bool:
    return PTR_MIN <= v <= PTR_MAX


def qat(b: bytes, off: int) -> int:
    return _Q.unpack_from(b, off)[0]


class Reader:
    """Cached block reads. A block that is only partly readable is zero padded (false negatives
    only); fully unreadable -> None."""

    def __init__(self, src, limit: int = 150000):
        self.src, self.limit = src, limit
        self._c: dict = {}

    def block(self, a: int, n: int = BLOCK) -> bytes | None:
        key = (a, n)
        if key in self._c:
            return self._c[key]
        if len(self._c) >= self.limit:
            self._c.clear()
        d = self.src.read(a, n)
        if d is None or len(d) != n:
            d = None
            m = n // 2
            while m >= 0x40:
                h = self.src.read(a, m)
                if h is not None and len(h) == m:
                    d = h + b"\0" * (n - m)
                    break
                m //= 2
        self._c[key] = d
        return d

    def q(self, a: int) -> int | None:
        d = self.src.read(a, 8)
        return None if d is None or len(d) != 8 else _Q.unpack(d)[0]


def read_msvc_string(src, p: int, maxlen: int = MAX_NAME, cache: dict | None = None) -> str | None:
    """Strictly validated MSVC std::string at address p (see module doc); None if anything is off.
    Control characters (< 0x20, 0x7f) are rejected; strict UTF-8."""
    if cache is not None and p in cache:
        return cache[p]
    r = _read_msvc_string(src, p, maxlen)
    if cache is not None:
        cache[p] = r
    return r


def _read_msvc_string(src, p: int, maxlen: int) -> str | None:
    if not is_ptr(p):
        return None
    h = src.read(p, 32)
    if h is None or len(h) != 32:
        return None
    size, cap = struct.unpack_from("<QQ", h, 16)
    if cap < 15 or size > cap or size > maxlen:
        return None
    if cap == 15:
        if h[size] != 0:
            return None
        raw = h[:size]
    else:
        ptr = qat(h, 0)
        if not is_ptr(ptr):
            return None
        d = src.read(ptr, size + 1)
        if d is None or len(d) != size + 1 or d[size] != 0:
            return None
        raw = d[:size]
    if any(c < 32 or c == 127 for c in raw):
        return None
    try:
        return raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return None


def vec_elems(src, vp: int) -> list[tuple[int, int]] | None:
    """Elements (obj, ctrl) of the std::vector whose header is at vp. [] for null/empty;
    None when the header is not a sane vector of 16-byte elements."""
    if vp == 0:
        return []
    if not is_ptr(vp):
        return None
    h = src.read(vp, 24)
    if h is None or len(h) != 24:
        return None
    b, e, c = struct.unpack("<QQQ", h)
    if b == 0 and e == 0:
        return []
    if not (is_ptr(b) and b <= e <= c) or (e - b) % ELEM:
        return None
    n = (e - b) // ELEM
    if n > MAX_CHILDREN:
        return None
    d = src.read(b, n * ELEM)
    if d is None or len(d) != n * ELEM:
        return None
    return [struct.unpack_from("<QQ", d, i * ELEM) for i in range(n)]


def is_instance_block(b: bytes | None, addr: int, S: int, lo: int, hi: int) -> bool:
    return b is not None and lo <= qat(b, 0) < hi and qat(b, S) == addr


@dataclass
class Walk:
    addrs: list = field(default_factory=list)    # addresses, pre-order
    parent: list = field(default_factory=list)   # index of parent (-1 root)
    depth: list = field(default_factory=list)
    nchild: list = field(default_factory=list)   # verified children
    links: int = 0                               # child entries listed by parent vectors
    ok_links: int = 0                            # child.P == parent and child is an instance
    bad_vectors: int = 0
    truncated: bool = False

    @property
    def ratio(self) -> float:
        return self.ok_links / self.links if self.links else 0.0


def walk(rd: Reader, root: int, S: int, P: int, C: int, lo: int, hi: int,
         max_nodes: int = 1_000_000) -> Walk:
    """Pre-order walk down the children vectors from root, descending only into children whose
    own parent field points back (the verified round trip)."""
    w = Walk()
    seen: set[int] = set()
    stack = [(root, -1, 0)]
    while stack:
        o, par, dep = stack.pop()
        if o in seen:
            continue
        if len(w.addrs) >= max_nodes:
            w.truncated = True
            break
        seen.add(o)
        idx = len(w.addrs)
        w.addrs.append(o)
        w.parent.append(par)
        w.depth.append(dep)
        w.nchild.append(0)
        b = rd.block(o)
        if b is None:
            continue
        els = vec_elems(rd.src, qat(b, C))
        if els is None:
            w.bad_vectors += 1
            continue
        good = []
        for k, _ctrl in els:
            w.links += 1
            kb = rd.block(k) if is_ptr(k) and k % 8 == 0 else None
            if is_instance_block(kb, k, S, lo, hi) and qat(kb, P) == o and k not in seen:
                w.ok_links += 1
                good.append(k)
        w.nchild[idx] = len(good)
        for k in reversed(good):
            stack.append((k, idx, dep + 1))
    return w
