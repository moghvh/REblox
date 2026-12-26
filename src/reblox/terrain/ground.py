"""Is there something to stand on? For each point: the first collidable part or terrain cell below it."""
from __future__ import annotations

import numpy as np

HULL = {"MeshPart", "UnionOperation", "IntersectOperation", "PartOperation"}  # only their box is known here
STAND = 50.0


def _characters(parts: list[dict]) -> set:
    """Ids of everything inside a character: nobody stands on his own legs."""
    up = {p.get("id"): p.get("parent") for p in parts}
    bodies = {p["parent"] for p in parts if p.get("name") == "HumanoidRootPart" and p.get("parent") is not None}
    out = set()
    for i in up if bodies else ():
        at, seen = up[i], set()
        while at is not None and at not in seen and at not in bodies:
            seen.add(at)
            at = up.get(at)
        if at in bodies:
            out.add(i)
    return out


def _arrays(parts: list[dict]) -> tuple[list[dict], np.ndarray, np.ndarray, np.ndarray]:
    own = _characters(parts)
    use = [p for p in parts if p.get("position") and p.get("size") and p.get("rotation")
           and p.get("class") != "NegateOperation" and p.get("id") not in own]
    return (use, np.array([p["position"] for p in use], float).reshape(-1, 3),
            np.array([p["rotation"] for p in use], float).reshape(-1, 3, 3),
            np.array([p["size"] for p in use], float).reshape(-1, 3) / 2)


def _hits(at: np.ndarray, pos: np.ndarray, rot: np.ndarray, half: np.ndarray, wedge: np.ndarray) -> np.ndarray:
    """Studs straight down from `at` to every part's box (wedges: to their slope); inf where it is missed."""
    o = np.einsum("nji,nj->ni", rot, at - pos)       # the point and the way down, seen from each part
    d = -rot[:, 1, :]
    with np.errstate(all="ignore"):
        a, b = (-half - o) / d, (half - o) / d
        inside = np.abs(o) <= half
        flat = np.abs(d) < 1e-9
        near = np.where(flat, np.where(inside, -np.inf, np.inf), np.minimum(a, b)).max(1)
        far = np.where(flat, np.where(inside, np.inf, -np.inf), np.maximum(a, b)).min(1)
        # a wedge is the half of its box under the plane y/hy = z/hz
        n = np.stack([np.zeros(len(half)), 1 / half[:, 1], -1 / half[:, 2]], 1)
        side, rate = (n * o).sum(1), (n * d).sum(1)
        cut = -side / rate
        near = np.where(wedge & (rate < 0), np.maximum(near, cut), near)
        far = np.where(wedge & (rate > 0), np.minimum(far, cut), far)
        far = np.where(wedge & (rate == 0) & (side > 0), -np.inf, far)
    return np.where((far >= np.maximum(near, 0)), np.maximum(near, 0), np.inf)


def under(points, parts: list[dict], voxels=None, depth: float = STAND) -> list[dict]:
    """One dict per point (x, y, z), in order.

    `parts`: rows as `worldmap.parts.extract` writes them; with `parent`, parts of characters are left out. A row may also carry `can_collide`; without it a part
    counts as collidable and the answer says `collide: "unknown"`. `voxels`: `terrain.voxels.Voxels` or None.
    Answer: point, ok, `on` (what is below: kind, id, name, class, studs, `shape` "exact" or "box", `collide`),
    `passed` (things in between that nothing can stand on) and `missing` (why ok is false, in words).
    A mesh or union is tested by its box, so its `on` is an upper bound of the surface and says so. A block around
    the point (a zone, 0 studs) carries nobody; a mesh whose box is around it counts only if nothing else is below."""
    use, pos, rot, half = _arrays(parts)
    wedge = np.array([p["class"] == "WedgePart" for p in use], bool)
    out = []
    for p in points:
        at = np.array([float(v) for v in p])
        down = _hits(at, pos, rot, half, wedge) if use else np.zeros(0)
        found, passed, around = None, [], None
        for i in np.argsort(down, kind="stable"):
            if not down[i] <= depth:
                break
            r = use[i]
            row = {"kind": "part", "id": r.get("id"), "name": r.get("name"), "class": r["class"],
                   "studs": round(float(down[i]), 3), "shape": "box" if r["class"] in HULL else "exact",
                   "collide": {True: "yes", False: "no"}.get(r.get("can_collide"), "unknown"),
                   "invisible": r.get("transparency", 0) >= 0.99}
            if row["collide"] == "no":
                passed.append(row)
                continue
            if down[i] == 0:        # the point is inside
                if row["shape"] == "box":
                    around = around or row
                else:
                    passed.append(row)
                continue
            found = row
            break
        soil = voxels.below(*at, depth) if voxels is not None else None
        if soil and (found is None or soil[0] < found["studs"]):
            found = {"kind": "terrain", "id": None, "name": soil[1], "class": "Terrain", "studs": round(soil[0], 3),
                     "shape": "cell", "collide": "yes", "invisible": False}
            passed = [r for r in passed if r["studs"] <= found["studs"]]
        found = found or around
        row = {"point": [float(v) for v in at], "ok": found is not None, "on": found, "passed": passed, "missing": None}
        if found is None:
            why = [f"nothing collidable within {depth:g} studs below"]
            if passed:
                why.append("only " + ", ".join(f"{r['class']} {r['name']}" for r in passed[:3])
                           + ", which does not collide or is around the point")
            if voxels is None:
                why.append("terrain was not read")
            row["missing"] = "; ".join(why)
        out.append(row)
    return out
