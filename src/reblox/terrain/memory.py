"""The cells of a Terrain object as the engine holds them.

Measured in a Studio of our own (random cells written, memory compared with ReadVoxelChannels). The Terrain object
points to a grid object with one std::unordered_map from cube position to cube:

    map node   next, prev, int32 x, y, z, then two pointers (index, rows), int32 side, int32 number of rows
    index      side^2 uint16, z innermost, then y: 0x8000 + number of the row of cells, or the number of
               the one material that fills the whole row (0: air)
    row        side cells along x, 4 bytes each: material number, fill - 1 (255: full), water in a cell that also
               holds ground, flags

Where the pointer lies in the Terrain object is not assumed: it is the one field that leads to such a map."""
from __future__ import annotations

import struct
from collections import Counter

import numpy as np

from ..engine.model import is_ptr, qat
from .smoothgrid import MATERIALS
from .voxels import AIR, Voxels

SPAN, HEAD = 0x600, 0x100       # bytes searched in the Terrain object and in what it points to
MAX_CUBES = 1 << 20
NODE = struct.Struct("<QQ3i4xQQii")
HELD = 0x8000


def _map_at(src, b: bytes, o: int) -> dict | None:
    """An MSVC unordered_map whose load factor is at `o`: every count in it has to agree."""
    if struct.unpack_from("<f", b, o)[0] != 1.0:
        return None
    head, size, first, end, _cap, mask, buckets = struct.unpack_from("<7Q", b, o + 8)
    if not (is_ptr(head) and is_ptr(first) and buckets and buckets & (buckets - 1) == 0 and mask == buckets - 1
            and end - first == buckets * 16 and size <= MAX_CUBES):
        return None
    ends = src.read(head, 16)
    if not ends or size == 0 and ends != struct.pack("<QQ", head, head):
        return None
    return {"head": head, "size": size, "first": qat(ends, 0)}


def find_maps(src, terrain: int) -> list[dict]:
    """Every hash map one pointer away from the object: field `at`, load factor at `inner`, `size`, `head`."""
    n = SPAN
    while n > 0x100 and not (ob := src.read(terrain, n)):
        n //= 2
    out, seen = [], set()
    for at in range(0, len(ob or b"") - 7, 8):
        p = qat(ob, at)
        if not is_ptr(p) or p % 8 or p in seen:
            continue
        seen.add(p)
        b = src.read(p, HEAD) or src.read(p, 0x70)
        for o in range(8, len(b or b"") - 0x3F, 8):
            m = _map_at(src, b, o)
            if m and m["head"] not in seen:     # the same map is also reached through its shared_ptr's counter
                seen.add(m["head"])
                out.append({"at": at, "inner": o, "object": p, **m})
    return out


def _cubes(src, m: dict) -> tuple[list[tuple], str]:
    """([(position, index address, rows address, side, rows)], what is wrong with the list or "")."""
    out, a, back = [], m["first"], m["head"]
    while a != m["head"]:
        b = src.read(a, NODE.size)
        if not b or len(out) >= m["size"]:
            return out, f"the list of cubes breaks off after {len(out)} of {m['size']}"
        nxt, prev, x, y, z, index, cells, side, rows = NODE.unpack(b)
        if prev != back or not 4 <= side <= 128 or side & (side - 1) or not 0 <= rows <= side * side:
            return out, "the nodes do not hold cubes"
        out.append(((x, y, z), index, cells, side, rows))
        back, a = a, nxt
    if len(out) != m["size"] or len({c[0] for c in out}) != len(out) or len({c[3] for c in out}) > 1:
        return out, f"{len(out)} cubes listed, {m['size']} counted"
    return out, ""


def _cells(src, index: int, cells: int, side: int, rows: int) -> tuple | str:
    """(material, fill, water) of one cube, or why it cannot be read."""
    raw = src.read(index, side * side * 2)
    data = src.read(cells, rows * side * 4) if rows else b""
    if not raw or data is None or len(data) != rows * side * 4:
        return "not in the capture"
    ix = np.frombuffer(raw, "<u2")
    held = ix >= HELD
    if len(ix) != side * side or ix[~held].max(initial=0) > max(MATERIALS):
        return "row codes of an unknown kind"
    if sorted((ix[held] - HELD).tolist()) != list(range(rows)):
        return "index and rows do not agree"
    c = np.zeros((side * side, side, 4), np.uint8)
    c[held] = np.frombuffer(data, np.uint8).reshape(rows, side, 4)[ix[held] - HELD]
    c[~held, :, 0] = ix[~held, None]
    c[~held, :, 1] = np.where(ix[~held, None] == AIR, 0, 254)
    c = c.reshape(side, side, side, 4).transpose(2, 0, 1, 3)
    m, f, w = c[..., 0], c[..., 1], c[..., 2]
    air = m == AIR
    if m.max() > max(MATERIALS) or c[air][:, 1:3].any():
        return "not laid out as cells"
    return m.copy(), np.where(air, 0, np.minimum(f.astype(np.uint16) + 1, 255)).astype(np.uint8), w.copy()


def read(src, terrain: int) -> tuple[Voxels | None, dict]:
    """(voxels, report). `voxels` is None when the grid was not found; an empty grid gives 0 cells."""
    maps = find_maps(src, terrain)
    good, why = [], []
    for m in maps:
        cubes, bad = _cubes(src, m)
        if bad:
            why.append(bad)
        else:
            good.append((m, cubes))
    filled = [g for g in good if g[1]]
    good = filled or good
    rep = {"ok": False, "maps": len(maps), "reason": ""}
    if len(good) != 1:
        rep["reason"] = f"{len(good)} fields of the Terrain object could be the grid" if good else (
            "no field of the Terrain object leads to a grid" + (f" ({why[0]})" if why else ""))
        return None, rep
    m, cubes = good[0]
    side = cubes[0][3] if cubes else 32
    vox, lost = Voxels(side, MATERIALS), Counter()
    for at, *where in cubes:
        got = _cells(src, *where)
        if isinstance(got, str):
            lost[got] += 1
        else:
            vox.cubes[at] = got
    rep.update(ok=not lost, field=hex(m["at"]), cubes=len(cubes), side=side, unread_cubes=dict(lost), cells=vox.cells())
    if lost:
        rep["reason"] = f"{sum(lost.values())} of {len(cubes)} cubes not read"
    return vox, rep
