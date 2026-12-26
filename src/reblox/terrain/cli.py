"""Commands of this package: terrain."""
from __future__ import annotations

import json
import os
import time


def register(sub) -> None:
    """Add the commands to the main parser. Heavy imports belong inside the handlers."""
    p = sub.add_parser("terrain", help="read the terrain cells of a captured place and write them for Studio",
                       description="Writes places/<id>/terrain/: terrain.rbxmx (a Terrain with its cells, water and "
                       "colours, taken up by `rebuild`) and SmoothGrid.bin (the cells alone). A place without "
                       "terrain leaves no files there and says so.")
    p.add_argument("--project", required=True, help="project folder")
    p.add_argument("--place", type=int, help="place id (default: the main place)")
    p.add_argument("--json", action="store_true", help="summary for machines")
    p.set_defaults(func=run)


def run(args) -> int:
    from ..project.model import Project
    from .export import build
    t = time.time()
    place = None
    try:
        place = Project(args.project).place(args.place)
        capture = place.started("terrain")
        doc = build(place)
    except (LookupError, OSError, ValueError) as e:
        if place:
            place.failed("terrain", e)
        print(json.dumps({"ok": False, "reason": str(e)}) if args.json else f"error: {e}")
        return 1
    place.record("terrain", **doc, capture=capture, seconds=round(time.time() - t, 1))
    if args.json:
        print(json.dumps(doc))
        return 0 if doc["ok"] else 1
    n, c = doc["counts"], doc["checks"]
    if not doc["ok"] and doc["files"]:
        print(f"terrain: partial, {c.get('reason', 'unknown reason')}: {n['cells']} cells written")
    elif not doc["ok"]:
        print(f"terrain: not read: {c.get('reason', 'unknown reason')}")
    elif not n["objects"]:
        print("terrain: the place has no Terrain object")
    elif not n["cells"]:
        print(f"terrain: none, 0 cells hold anything ({n['cubes']} cubes in the grid of the Terrain object)")
    else:
        print(f"terrain: {n['cells']} cells in {n['cubes']} cubes, from {c['bounds'][0]} to {c['bounds'][1]}")
        print("  " + ", ".join(f"{k} {v}" for k, v in sorted(n["materials"].items(), key=lambda kv: -kv[1])))
    for s in doc["limits"]:
        print(f"  {s}")
    for f in doc["files"]:
        print(f"  -> {os.path.basename(f)}")
    return 0 if doc["ok"] else 1
