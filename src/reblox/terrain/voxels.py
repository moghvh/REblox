"""Terrain cells: a material and how full each 4-stud cell is, kept in cubes of cells."""
from __future__ import annotations

import math
import os

import numpy as np

CELL = 4.0  # studs
AIR, WATER = 0, 1
GRID = "SmoothGrid.bin"  # what `terrain` writes: the bytes of the property of that name


class Voxels:
    """`cubes` maps a cube position (x, y, z) to (material, fill, water), uint8 arrays indexed [x, y, z].

    Cell (i, j, k) covers i*4..(i+1)*4 studs on each axis. `names` are the material names by number.
    `fill` is 0..255 for 0..1, of the material in the cell. `water` is the water in a cell that also holds ground;
    a cell of water alone has the material Water and its fill."""

    def __init__(self, side: int, names: dict[int, str]):
        self.side, self.names, self.cubes = side, names, {}

    def cells(self) -> int:
        """Cells that hold anything."""
        return sum(int((m != AIR).sum()) for m, _f, _w in self.cubes.values())

    def materials(self) -> dict[str, int]:
        n = np.zeros(256, np.int64)
        for m, _f, _w in self.cubes.values():
            n += np.bincount(m.ravel(), minlength=256)
        return {self.names.get(i, f"#{i}"): int(n[i]) for i in np.nonzero(n)[0] if i != AIR}

    def bounds(self) -> list | None:
        """[lowest, highest] corner in studs of the cells that hold anything."""
        lo, hi = [], []
        for at, (m, _f, _w) in self.cubes.items():
            w = np.argwhere(m != AIR)
            if len(w):
                lo.append(w.min(0) + np.array(at) * self.side)
                hi.append(w.max(0) + 1 + np.array(at) * self.side)
        return [(np.min(lo, 0) * CELL).tolist(), (np.max(hi, 0) * CELL).tolist()] if lo else None

    def at(self, i: int, j: int, k: int) -> tuple[int, int]:
        s = self.side
        c = self.cubes.get((i // s, j // s, k // s))
        return (int(c[0][i % s, j % s, k % s]), int(c[1][i % s, j % s, k % s])) if c else (AIR, 0)

    def below(self, x: float, y: float, z: float, depth: float) -> tuple[float, str] | None:
        """(studs down, material) of the first solid cell under a point. The surface inside a cell is taken from
        how full the cell is, so it is exact to a cell and not to a stud."""
        i, k = math.floor(x / CELL), math.floor(z / CELL)
        for j in range(math.floor(y / CELL), math.floor((y - depth) / CELL) - 1, -1):
            m, f = self.at(i, j, k)
            if m not in (AIR, WATER) and f:
                down = max(0.0, y - (j + f / 255) * CELL)
                return (down, self.names.get(m, f"#{m}")) if down <= depth else None
        return None


def load(folder: str) -> Voxels:
    """The cells that `terrain` wrote into this folder. OSError if there are none, ValueError if they are damaged."""
    from .smoothgrid import decode
    with open(os.path.join(folder, GRID), "rb") as f:
        return decode(f.read())
