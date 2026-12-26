"""Terrain of one captured place: from the snapshot to files that Studio and `rebuild` take."""
from __future__ import annotations

import base64
import json
import os

from .memory import read
from .smoothgrid import MATERIALS, decode, encode
from .voxels import GRID, Voxels

LOOKS = ("WaterColor", "WaterReflectance", "WaterTransparency", "WaterWaveSize", "WaterWaveSpeed", "Decoration",
         "GrassLength")


def item(vox: Voxels, tags: list[str] = (), colours: dict[str, tuple] | None = None) -> str:
    """The Terrain object as an <Item> of a model or place file. `colours`: {material: (r, g, b)}."""
    def data(name, b):
        return f'<BinaryString name="{name}"><![CDATA[{base64.b64encode(b).decode()}]]></BinaryString>'
    tags = [*tags, data("SmoothGrid", encode(vox))]
    if colours:
        tags.append(data("MaterialColors", b"".join(bytes(colours.get(m, (0, 0, 0))) for m in MATERIALS.values())))
    return ('<Item class="Terrain" referent="terrain"><Properties><string name="Name">Terrain</string>'
            + "".join(tags) + "</Properties></Item>")


def terrain_objects(src, lay: dict) -> list[int]:
    """The Terrain objects right under the Workspace of the running game."""
    from ..engine.tree import acquire, describe
    got = acquire(src, lay)
    if got is None:
        raise LookupError("no game tree found with the calibrated offsets")
    rd, w, _root = got
    classes, _names = describe(rd, w, lay)
    return [w.addrs[i] for i, c in enumerate(classes)
            if c == "Terrain" and w.parent[i] >= 0 and classes[w.parent[i]] == "Workspace"]


def looks(src, addr: int, place) -> tuple[list[str], dict | None, list[str]]:
    """(property tags, material colours, what is missing), read with the places that `properties` measured."""
    from ..layouts.proof import terrain_colors
    from ..worldmap.instances import Exporter, Index
    def unread(why):
        return [], None, [f"water and material colours not read: {why}; Studio's defaults apply"]
    path = place.path("properties", "layout.json")
    if not os.path.isfile(path):
        path = os.path.join(place.project.dir, "properties", "layout.json")
    if not os.path.isfile(path):
        return unread("run `properties` first")
    if why := place.unusable("properties"):
        return unread(f"the property places cannot be used, {why}; run `properties` again")
    with open(path, encoding="utf-8") as f:
        layout = json.load(f)
    # places proven on another capture may belong to another client build
    if layout.get("capture") != place.capture_id():
        return unread("the property places were not made from this capture; run `properties` again")
    tags = []
    if "Terrain" in layout["classes"]:
        ex = Exporter(src, Index({addr: ("Terrain", "Terrain", 0)}), layout)
        tags = [t for k, v in ex.values(addr, "Terrain").items() if k in LOOKS and (t := ex._tag("Terrain", k, v, set()))]
    colours = terrain_colors(src, addr, layout)
    missing = [k for k in LOOKS if not any(f' name="{k}"' in t for t in tags)]
    missing += [] if colours else ["material colours"]
    return tags, colours, [f"not read, Studio's defaults apply: {', '.join(missing)}"] if missing else []


def build(place) -> dict:
    """{ok, counts, checks, limits, files} as `Place.record` takes it. Writes nothing for a place without terrain."""
    if not os.path.isfile(place.layout):
        raise LookupError(f"no engine layout in {place.dir}; run the engine stage first")
    with open(place.layout, encoding="utf-8") as f:
        lay = json.load(f)
    src = place.open()
    out = [place.path("terrain", n) for n in (GRID, "terrain.rbxmx")]

    def clear():        # what an older capture left, once this one is known to have nothing
        for p in out:
            if os.path.isfile(p):
                os.remove(p)

    ads = terrain_objects(src, lay)
    doc = {"ok": True, "counts": {"objects": len(ads), "cubes": 0, "cells": 0, "materials": {}}, "checks": {},
           "limits": [], "files": []}
    if not ads:
        clear()
        return doc
    if len(ads) > 1:
        raise LookupError(f"{len(ads)} Terrain objects under the Workspace")
    vox, rep = read(src, ads[0])
    doc["checks"] = {k: rep[k] for k in ("reason", "field", "unread_cubes") if rep.get(k)}
    if vox is None:
        doc["ok"] = False
        return doc
    doc["ok"] = rep["ok"]
    doc["counts"].update(cubes=rep["cubes"], cells=rep["cells"], materials=vox.materials())
    if not rep["ok"]:
        doc["limits"].append(rep["reason"])
    elif not rep["cells"]:
        clear()
    if not rep["cells"]:
        return doc
    grid = encode(vox)
    back = decode(grid)
    if any((a != b).any() for at, cube in back.cubes.items() for a, b in zip(cube, vox.cubes[at])) \
            or back.cells() != vox.cells():
        raise ValueError("the written cells do not read back as they were")
    tags, colours, gone = looks(src, ads[0], place)
    if not rep["ok"]:
        doc["checks"]["partial"] = True
    doc["checks"].update(bounds=vox.bounds(), read_back_cells=back.cells())
    doc["limits"] += [*gone, "only the terrain the server had sent when the capture was taken"]
    os.makedirs(place.path("terrain"), exist_ok=True)
    with open(out[0], "wb") as f:
        f.write(grid)
    with open(out[1], "w", encoding="utf-8", newline="\n") as f:
        f.write(f'<roblox version="4">\n{item(vox, tags, colours)}\n</roblox>\n')
    doc["files"] = out
    return doc
