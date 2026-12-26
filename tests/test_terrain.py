"""Terrain on planted data: the file format, the engine's grid, unions' own data, the ground check, the command."""
import argparse
import json
import re
import struct
import xml.etree.ElementTree as ET

import numpy as np
import pytest

from reblox.engine.calibrate import calibrate
from reblox.proc.source import DumpFile
from reblox.project.model import Project
from reblox.terrain import cli, export, memory, smoothgrid, unions
from reblox.terrain.ground import under
from reblox.terrain.voxels import GRID, Voxels, load
from reblox.worldmap.parts import model_xml
from synth.engine import Builder, HeapSource, build_world

GRASS, SAND, FIELD = 2, 6, 0x198


def random_cells(seed=1, cubes=((0, 0, 0), (-1, 2, -3), (4, 0, 0)), side=32):
    rng, v = np.random.default_rng(seed), Voxels(side, smoothgrid.MATERIALS)
    for at in cubes:
        m = rng.integers(0, 23, (side,) * 3).astype(np.uint8)
        f = np.where(m > 0, rng.integers(1, 256, m.shape), 0).astype(np.uint8)
        w = np.where((m > 1) & (f < 255) & (rng.random(m.shape) < .1), rng.integers(1, 256, m.shape), 0).astype(np.uint8)
        for a, value in ((m, SAND), (f, 255), (w, 0)):
            a[:, 3:9, 4:20] = value                 # long runs, and rows of one material
            a[:, 20:, :] = 0
        v.cubes[at] = m, f, w
    return v


def same(a, b):
    return a.side == b.side and a.cubes.keys() == b.cubes.keys() and all(
        (x == y).all() for k in a.cubes for x, y in zip(a.cubes[k], b.cubes[k]))


# ---------------------------------------------------------------- the file format
def test_cells_survive_the_file_format():
    v = random_cells()
    data = smoothgrid.encode(v)
    assert data[:2] == b"\x01\x05" and same(smoothgrid.decode(data), v)


@pytest.mark.parametrize("data", [b"", b"\x02\x05", smoothgrid.encode(random_cells())[:-1]], ids=["empty", "kind", "short"])
def test_damaged_cells_are_refused(data):
    with pytest.raises(ValueError):
        smoothgrid.decode(data)


# ---------------------------------------------------------------- the engine's memory
def plant(b: Builder, terrain: int, v: Voxels) -> list[int]:
    """The grid as the engine keeps it. Returns the address of each cube's index."""
    head = b.alloc(0x40)
    nodes, idx = [b.alloc(0x40) for _ in v.cubes], []
    ring = [head, *nodes, head]
    for i, (at, (m, f, w)) in enumerate(v.cubes.items()):
        s, codes, rows = v.side, [], []
        for y in range(s):
            for z in range(s):
                mm, ff, ww = m[:, y, z], f[:, y, z], w[:, y, z]
                if (mm == mm[0]).all() and not ww.any() and (ff == (255 if mm[0] else 0)).all():
                    codes.append(int(mm[0]))
                else:
                    codes.append(0x8000 + len(rows))
                    rows.append(b"".join(bytes((a, max(int(c), 1) - 1 if a else 0, d, 0)) for a, c, d in zip(mm, ff, ww)))
        idx.append(b.alloc(2 * s * s))
        b.put(idx[-1], struct.pack(f"<{s * s}H", *codes))
        data = b.alloc(max(len(rows), 1) * s * 4)
        b.put(data, b"".join(rows))
        b.put(nodes[i], memory.NODE.pack(ring[i + 2], ring[i], *at, idx[-1], data, s, len(rows)))
    b.put(head, struct.pack("<QQ", ring[1], ring[-2]))
    table, grid = b.alloc(16 * 8), b.alloc(0x100)
    b.put(grid + 0x28, struct.pack("<f4x7Q", 1.0, head, len(nodes), table, table + 128, table + 128, 7, 8))
    b.q(terrain + FIELD, grid)
    b.q(terrain + FIELD + 8, grid)      # a second way to the same grid
    return idx


def grid_of(v):
    src = HeapSource()
    b = Builder(src)
    t = b.obj("Terrain", "Terrain")
    return src, b, t, plant(b, t, v)


def test_grid_is_found_and_read():
    v = random_cells()
    src, _b, t, _idx = grid_of(v)
    got, rep = memory.read(src, t)
    assert rep["ok"] and rep["field"] == hex(FIELD) and rep["cubes"] == 3 and rep["cells"] == v.cells()
    assert same(got, v)


def test_empty_grid_is_no_terrain_and_a_missing_grid_is_unread():
    src, b, t, _idx = grid_of(Voxels(32, smoothgrid.MATERIALS))
    got, rep = memory.read(src, t)
    assert rep["ok"] and got.cells() == 0
    b.put(t + FIELD, bytes(16))
    got, rep = memory.read(src, t)
    assert got is None and not rep["ok"] and rep["reason"]


def test_unknown_row_codes_are_reported_not_filled_in():
    src, b, t, idx = grid_of(random_cells())
    b.put(idx[1], struct.pack("<H", 0x4001))
    got, rep = memory.read(src, t)
    assert not rep["ok"] and rep["unread_cubes"] == {"row codes of an unknown kind": 1} and len(got.cubes) == 2


# ---------------------------------------------------------------- the ground check
def block(i, y, size=(20, 2, 20), **more):
    return {"id": i, "parent": None, "class": "Part", "name": f"P{i}", "position": (0, y, 0),
            "rotation": (1, 0, 0, 0, 1, 0, 0, 0, 1), "size": size, **more}


def test_ground_under_points():
    v = Voxels(32, smoothgrid.MATERIALS)
    m, f, w = (np.zeros((32,) * 3, np.uint8) for _ in range(3))
    m[10, 5, 10], f[10, 5, 10] = GRASS, 255
    m[10, 7, 10], f[10, 7, 10] = 1, 255         # water carries nobody
    v.cubes[0, 0, 0] = m, f, w
    parts = [block(1, 0), block(2, 5, can_collide=False), block(3, -40, can_collide=True)]
    on, off, soil = under([(0, 10, 0), (100, 10, 0), (42, 34, 42)], parts, v)
    assert on["ok"] and on["on"]["id"] == 1 and on["on"]["studs"] == 9 and on["on"]["collide"] == "unknown"
    assert [p["id"] for p in on["passed"]] == [2]
    assert not off["ok"] and off["on"] is None and "nothing collidable" in off["missing"]
    assert soil["on"]["kind"] == "terrain" and soil["on"]["name"] == "Grass" and soil["on"]["studs"] == 10
    assert "terrain was not read" in under([(100, 10, 0)], parts)[0]["missing"]
    assert not under([(0, 10, 0)], parts, depth=5)[0]["ok"]
    assert not under([(0, 0, 0)], [])[0]["ok"]


def test_a_character_does_not_stand_on_itself():
    body = [{"id": 9, "parent": None, "class": "Model", "name": "Someone"},
            {**block(1, 10, (2, 2, 1)), "parent": 9, "name": "HumanoidRootPart"}, {**block(2, 8, (1, 2, 1)), "parent": 9}]
    assert not under([(0, 10, 0)], body)[0]["ok"]
    assert under([(0, 10, 0)], [*body, block(3, 0)])[0]["on"]["id"] == 3


def test_a_zone_around_the_point_is_no_ground():
    zone, mesh = block(1, 0, (50, 50, 50)), {**block(2, 0, (50, 50, 50)), "class": "MeshPart"}
    got = under([(0, 0, 0)], [zone, block(3, -10)])[0]
    assert got["on"]["id"] == 3 and [p["id"] for p in got["passed"]] == [1]
    assert not under([(0, 0, 0)], [zone])[0]["ok"]
    assert under([(0, 0, 0)], [zone, mesh])[0]["on"]["shape"] == "box"


def test_ground_of_a_wedge_is_its_slope():
    parts = [{**block(1, 0, (10, 10, 10)), "class": "WedgePart"}]
    low, high = under([(0, 20, -4), (0, 20, 4)], parts)
    assert (low["on"]["studs"], high["on"]["studs"]) == (24, 16)


# ---------------------------------------------------------------- unions
def test_union_data_is_written_back_and_a_lost_union_leaves_a_marked_block():
    src = HeapSource()
    b = Builder(src)
    whole, lost = b.obj("UnionOperation", "U"), b.obj("UnionOperation", "V")
    data = bytes(x ^ k for x, k in zip(b"CSGMDL\x05\0\0\0", unions.KEY)) + bytes(range(200))
    at, s = b.alloc(len(data)), b.alloc(0x40)
    b.put(at, data)
    b.put(s, bytes(range(16)))
    b.q(s + 0x18, at)
    b.q(s + 0x28, len(data))
    b.q(whole + 0x208, s)
    sh, size = unions.Shapes(src), '<Vector3 name="size"></Vector3>'
    cls, tags = sh.fill(whole, "UnionOperation", [size])
    key = re.search(r'name="MeshData2">(.*?)<', tags[-1])[1]
    assert cls == "UnionOperation" and sh.data == {key: data} and key in sh.section()
    assert sh.fill(lost, "UnionOperation", [size, '<token name="CollisionFidelity">0</token>']) == ("Part", [size, unions.TAG])
    asset = ['<Content name="AssetId"><url>rbxassetid://1</url></Content>']
    assert sh.fill(whole, "UnionOperation", asset) == ("UnionOperation", asset)
    assert sh.fill(lost, "Part", [size]) == ("Part", [size])
    assert sh.count == {"by_asset": 1, "own_data": 1, "stand_in": 1} and sh.lost == {lost}


def test_blocks_in_place_of_meshes_are_marked_in_the_map():
    rows = [block(1, 0), {**block(2, 0), "class": "MeshPart"}]
    assert [unions.TAG in x for x in model_xml(rows).split("</Item>")[:2]] == [False, True]


# ---------------------------------------------------------------- the command
def project(tmp_path, v):
    src, b, _info = build_world()
    ws = next(a for a in b.kids if a and any(k in b.prims for k in b.kids[a]) and len(b.kids[a]) > 30)
    if v is not None:
        plant(b, b.obj("Terrain", "Terrain", ws), v)
        b.finish()
    lay = calibrate(src, None)
    assert lay["ok"], lay["reason"]
    place = Project(str(tmp_path)).add(7)
    (tmp_path / "places" / "7" / "engine").mkdir(parents=True)
    with open(place.layout, "w") as f:
        json.dump(lay, f)
    DumpFile.write(place.capture, src)
    return place


def command(tmp_path, **more):
    return cli.run(argparse.Namespace(**{"project": str(tmp_path), "place": None, "json": False, **more}))


def test_command_writes_what_load_reads(tmp_path, capsys):
    v = random_cells()
    place = project(tmp_path, v)
    assert command(tmp_path) == 0
    assert f"{v.cells()} cells in 3 cubes" in capsys.readouterr().out
    assert same(load(place.path("terrain")), v)
    top = ET.parse(place.path("terrain", "terrain.rbxmx")).getroot().find("Item")
    assert top.get("class") == "Terrain" and top.find("Properties/BinaryString[@name='SmoothGrid']") is not None
    r = place.evidence()["terrain"]
    assert r["ok"] and r["counts"]["cells"] == v.cells() and r["files"] == [f"terrain/{GRID}", "terrain/terrain.rbxmx"]


@pytest.mark.parametrize("v, said", [(Voxels(32, smoothgrid.MATERIALS), "0 cells hold anything"), (None, "no Terrain object")])
def test_place_without_terrain_says_so(tmp_path, capsys, v, said):
    place = project(tmp_path, v)
    assert command(tmp_path) == 0 and said in capsys.readouterr().out
    with pytest.raises(OSError):
        load(place.path("terrain"))
    assert command(tmp_path, json=True) == 0 and json.loads(capsys.readouterr().out)["counts"]["cells"] == 0


def test_command_without_engine_layout_fails(tmp_path, capsys):
    Project(str(tmp_path)).add(7)
    assert command(tmp_path) == 1 and "engine" in capsys.readouterr().out


def test_partial_terrain_is_not_called_unread(tmp_path, monkeypatch, capsys):
    Project(str(tmp_path)).add(7)
    monkeypatch.setattr("reblox.terrain.export.build", lambda place: {
        "ok": False, "counts": {"objects": 1, "cubes": 10, "cells": 500, "materials": {}},
        "checks": {"reason": "3 of 10 cubes not read", "partial": True, "bounds": [[0, 0, 0], [4, 4, 4]]},
        "limits": [], "files": [str(tmp_path / "terrain.rbxmx")]})
    assert command(tmp_path) == 1
    out = capsys.readouterr().out
    assert "partial, 3 of 10 cubes not read: 500 cells written" in out and "not read:" not in out.split("partial")[0]


@pytest.mark.parametrize("capture, record, said", [
    ("another", None, "not made from this capture"), (None, False, "its last run failed")])
def test_an_old_property_layout_gives_no_colours(tmp_path, capture, record, said):
    place = Project(str(tmp_path)).add(7)
    (tmp_path / "places" / "7").mkdir(parents=True, exist_ok=True)
    with open(place.capture, "wb") as f:
        f.write(b"x")
    (tmp_path / "properties").mkdir()
    (tmp_path / "properties" / "layout.json").write_text(json.dumps(
        {"capture": capture or place.capture_id(), "classes": {}, "shift": 0}))
    if record is not None:
        place.record("properties", ok=record)
    tags, colours, limits = export.looks(None, 0, place)
    assert tags == [] and colours is None and said in limits[0]
