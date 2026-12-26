"""The SmoothGrid property: the bytes in which a place or model file keeps terrain cells.

Measured, not taken from a document: own places were filled with random cells, saved by Studio and compared with
what Terrain:ReadVoxelChannels says. Layout: 01, log2(side), then per cube 12 bytes of position (steps from the cube
before, big-endian int32 x, y, z with their bytes interleaved) and side^3 cells, y outermost, then z, then x.
Cell: a flag byte (bits 0-5 material number, 0x40: fill byte follows, 0x80: run byte follows). Fill is stored minus 1;
without the byte the cell is full. A run byte n stands for n+1 equal cells; n = 0 is followed by the water in a
cell that also holds ground."""
from __future__ import annotations

import numpy as np

from .voxels import AIR, Voxels

# number in the file -> Enum.Material name, measured on all materials that Studio lets terrain have
MATERIALS = dict(enumerate(
    "Air Water Grass Slate Concrete Brick Sand WoodPlanks Rock Glacier Snow Sandstone Mud Basalt Ground CrackedLava "
    "Asphalt Cobblestone Ice LeafyGrass Salt Limestone Pavement".split()))
FILL, RUN = 0x40, 0x80


def encode(vox: Voxels) -> bytes:
    side = vox.side
    if side & (side - 1) or not 0 < side < 256:
        raise ValueError(f"cubes of {side} cells cannot be written")
    out, last = bytearray((1, side.bit_length() - 1)), np.zeros(3, np.int64)
    for at in sorted(vox.cubes):
        m, f, w = (a.transpose(1, 2, 0).ravel().astype(np.uint32) for a in vox.cubes[at])
        if not m.any():
            continue
        step = (np.array(at) - last).astype(">i4")
        last = np.array(at)
        out += step.view(np.uint8).reshape(3, 4).T.tobytes()
        code = m | f << 8 | w << 16
        code[m == AIR] = 0
        cut = np.concatenate([[0], np.nonzero(np.diff(code.astype(np.int64)))[0] + 1, [len(code)]])
        for a, b in zip(cut[:-1].tolist(), cut[1:].tolist()):
            c, n = int(code[a]), b - a
            mat, fill, water = c & 0xFF, c >> 8 & 0xFF, c >> 16
            head = bytes([mat]) if mat == AIR or fill == 255 else bytes([mat | FILL, max(fill, 1) - 1])
            long = bytes([head[0] | RUN]) + head[1:]
            if water:
                out += (long + bytes([0, water])) * n
                continue
            while n:
                k = min(n, 256)
                out += head if k == 1 else long + bytes([k - 1])
                n -= k
    return bytes(out)


def decode(data: bytes) -> Voxels:
    """Raises ValueError on anything that is not laid out as above."""
    if len(data) < 2 or data[0] != 1 or not 0 < data[1] < 8:
        raise ValueError("not a SmoothGrid of the known version")
    side = 1 << data[1]
    vox, p, at, need = Voxels(side, MATERIALS), 2, np.zeros(3, np.int64), side ** 3
    try:
        while p < len(data):
            at = at + np.frombuffer(data[p:p + 12], np.uint8).reshape(4, 3).T.copy().view(">i4").ravel()
            p += 12
            got, n = np.zeros((3, need), np.uint8), 0
            while n < need:
                b = data[p]
                p += 1
                m = b & 63
                fill, run, water = 255 if m else 0, 1, 0
                if b & FILL:
                    fill = data[p] + 1
                    p += 1
                if b & RUN:
                    run = data[p] + 1
                    p += 1
                    if run == 1:
                        water = data[p]
                        p += 1
                if n + run > need:
                    raise ValueError("a run leaves its cube")
                got[:, n:n + run] = [[m], [fill], [water]]
                n += run
            vox.cubes[tuple(at.tolist())] = tuple(a.reshape(side, side, side).transpose(2, 0, 1) for a in got)
    except IndexError:
        raise ValueError("the data ends inside a cube") from None
    return vox
