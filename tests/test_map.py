"""`map`: part worlds and script-table worlds on synthetic memory, checked against the planted values."""
import argparse
import json
import os
import random
import struct
import subprocess
import xml.etree.ElementTree as ET

import pytest

from reblox import worldmap
from reblox.check import find_lune
from reblox.cli import main
from reblox.engine import scan
from reblox.engine.calibrate import calibrate
from reblox.engine.scan import main_module_range
from reblox.proc.source import MEM_IMAGE, DumpFile
from reblox.worldmap.cli import _scripts
from reblox.worldmap.instances import Exporter, Index, cli_engine_export
from reblox.worldmap.parts import MATERIAL_NAMES, extract, model_xml, read_part
from reblox.worldmap.rebuild import rebuild
from reblox.worldmap.tables import Extractor
from synth.engine import HEAP, IMG, IMG_SIZE, OFF, Builder, HeapSource, build_world
from test_live_functions import Heap as Functions

SIZE, HALF, COLOUR, MATERIAL = 0x1C0, 0x200, 0x2A4, 0x150  # planted places; the reader is never told


# ---------------------------------------------------------------- worlds of parts
def paint(src, b, parts, seed=5):
    """Give every part a size, half extents, colour, transparency and material. Returns what was planted."""
    rng, truth, mats = random.Random(seed), {}, sorted(MATERIAL_NAMES)
    for a in b.prims:
        size = [rng.uniform(1, 40) for _ in range(3)]
        col, tr, mat = [rng.randrange(256) for _ in range(3)], rng.choice([0.0, .25, .5, 1.0]), rng.choice(mats)
        b.put(b.prims[a] + SIZE, struct.pack("<3f", *size))
        b.put(b.prims[a] + HALF, struct.pack("<3f", *(x / 2 for x in size)))
        b.put(b.prims[a] + MATERIAL, struct.pack("<H", mat))
        b.put(a + COLOUR - 4, struct.pack("<f4B", tr, *col, 0))
        o = b.prims[a] + 0xD8 - HEAP
        at = struct.unpack("<12f", src.heap[o:o + 48])
        truth[a] = {"position": at[9:], "rotation": at[:9], "size": struct.unpack("<3f", struct.pack("<3f", *size)),
                    "colour": tuple(col), "transparency": tr, "material": MATERIAL_NAMES[mat]}
    return truth


@pytest.fixture(scope="module")
def painted():
    src, b, info = build_world()
    truth = paint(src, b, info["parts"])
    lay = calibrate(src, None)
    assert lay["ok"], lay["reason"]
    rows, rep = extract(src, lay)
    return info, truth, rows, rep


def test_parts_match_what_was_planted(painted):
    info, truth, rows, rep = painted
    assert rep["ok"] and rep["unread"] == 0, rep
    got = [r for r in rows if "position" in r]
    assert len(got) == len(info["parts"])  # the two avatar parts are left out
    left = sorted((truth[a] for a in info["parts"]), key=lambda t: t["size"])
    for r, t in zip(sorted(got, key=lambda r: r["size"]), left):
        assert {k: r[k] for k in t} == t


def test_no_avatar_or_player_name_is_written(painted):
    text = json.dumps(painted[2])
    assert "alice" not in text and "HumanoidRootPart" not in text


def test_model_file_keeps_parents_and_values(painted):
    rows = painted[2]
    root = ET.fromstring(model_xml(rows))
    items = {i.get("referent"): i for i in root.iter("Item")}
    assert len(items) == len(rows) + 1
    r = next(r for r in rows if "position" in r and r["parent"] is not None)
    it = items[f"r{r['id']}"]
    assert it in list(items[f"r{r['parent']}"])
    p = it.find("Properties")
    assert [float(p.find("CoordinateFrame")[i].text) for i in range(3)] == pytest.approx(r["position"])
    assert [float(x.text) for x in p.find("Vector3[@name='size']")] == pytest.approx(r["size"])


def test_model_file_survives_a_parent_freed_during_the_run():
    rows = [{"id": 1, "parent": None, "class": None, "name": None},
            {"id": 2, "parent": 1, "class": "Part", "name": "P", "position": (1.0, 2.0, 3.0),
             "rotation": (1.0, 0, 0, 0, 1.0, 0, 0, 0, 1.0), "size": (1.0, 1.0, 1.0)}]
    items = {i.get("referent"): i for i in ET.fromstring(model_xml(rows)).iter("Item")}
    assert items["r1"].get("class") == "Model" and items["r2"] in list(items["r1"])


def test_parts_without_a_confirmed_size_are_refused():
    src, b, _info = build_world()
    lay = calibrate(src, None)
    rows, rep = extract(src, lay)  # noise only: no triple is backed by a radius or a half
    assert rows == [] and not rep["ok"] and rep["reason"]


def _world_with_radius(wrong=0.0):
    """Sizes with no half extents anywhere; thin sides count as 0.05 in the stored radius, as in the live client."""
    src, b, info = build_world()
    paint(src, b, info["parts"])
    rng = random.Random(11)
    for a in b.prims:
        size = [rng.uniform(1, 40), rng.uniform(1, 40), rng.choice([.01, 2.0, 3.0, 4.0])]
        r = sum(max(x, .05) ** 2 for x in size) ** .5 / 2
        if rng.random() < wrong:
            r *= .5
        b.put(b.prims[a] + HALF, struct.pack("<3f", *(rng.uniform(100, 200) for _ in range(3))))
        b.put(b.prims[a] + SIZE, struct.pack("<4f", *size, r))
    return src


def test_size_is_proved_by_its_radius_when_no_half_is_stored():
    src = _world_with_radius()
    rows, rep = extract(src, calibrate(src, None))
    assert rep["ok"] and rep["size"] == SIZE and rep["size_proof"] == "radius", rep


def test_a_number_that_is_not_the_radius_proves_nothing():
    src = _world_with_radius(wrong=.1)
    rows, rep = extract(src, calibrate(src, None))
    assert rows == [] and not rep["ok"]


def test_look_is_found_although_some_parts_were_freed():
    src, b, info = build_world()
    paint(src, b, info["parts"])
    lay = calibrate(src, None)
    for a in info["parts"][100:105]:
        b.put(b.prims[a], bytes(0x400))
        b.put(a + COLOUR - 4, b"\xee" * 8)
    rows, rep = extract(src, lay)
    assert rep["ok"] and rep["colour"] == COLOUR and rep["material"] == ("via", MATERIAL), rep
    assert rep["unread"] == 5


def test_the_game_is_chosen_over_a_larger_tree():
    """Studio keeps trees without a parent that are larger than the open place."""
    src = HeapSource(True)
    b = Builder(src)
    big = b.obj("Folder", "Patch")
    for i in range(3000):
        b.obj("Folder", f"p{i}", big)
    root = b.obj("DataModel", "Game")
    ws = b.obj("Workspace", "Workspace", root)
    f = b.obj("Folder", "F", ws)
    parts = [b.part("Part", f"P{i}", f, (float(i), 0.0, 0.0)) for i in range(300)]
    b.finish()
    b.alloc(0x4000)
    paint(src, b, parts)
    lay = {"offsets": {**OFF, "class_name_in_desc": 0x10}, "module": None}
    lay = {**calibrate(src, None), "offsets": lay["offsets"]}
    rows, rep = extract(src, lay)
    assert rep["ok"] and sum("position" in r for r in rows) == 300


def test_module_range_from_objects(monkeypatch):
    """A snapshot of private memory has no module list and no image regions."""
    src, b, _info = build_world()
    monkeypatch.setattr(src, "regions", lambda f=src.regions: [r for r in f() if r[3] != MEM_IMAGE])
    lo, hi, _name, how = main_module_range(src)
    assert how == "objects" and IMG <= lo < hi <= IMG + IMG_SIZE
    assert all(lo <= v < hi for v in b.vt.values() if v != b.vt.get("Decoy"))


def test_module_range_fails_without_objects():
    src = HeapSource()
    src.heap += bytes(1 << 16)
    src.regions = lambda: [(HEAP, len(src.heap), 4, scan.MEM_PRIVATE)]
    with pytest.raises(ValueError, match="no main module range"):
        main_module_range(src)


# ---------------------------------------------------------------- worlds kept by scripts
class Tables(Functions):
    """Heap whose tables may have an array part and a metatable."""

    def table(self, items=None, array=(), meta=0):
        items = items or {}
        n = max(1, len(items))
        log = (n - 1).bit_length()
        nodes = b"".join(self.tv(v) + struct.pack("<QIB3x", self.string(k), 0, 5) for k, v in items.items())
        na = self.put(nodes + bytes(32 * ((1 << log) - len(items))))
        aa = self.put(b"".join(map(self.tv, array))) if array else 0
        return 6, self.put(struct.pack("<4xB3xiiQ8xQQ", log, len(array), 0, meta, na, aa).replace(b"\0", b"\6", 1))

    def tv(self, v):
        return struct.pack("<QIB3x", int(v), 0, 1) if isinstance(v, bool) else super().tv(v)

    def script(self, path):
        """Metatable of a class whose `new` was compiled from `path`."""
        proto = self.function(b"new", [("RETURN", 0, None)], source=b"=" + path)
        closure = self.put(bytes(0x18) + struct.pack("<Q", proto) + bytes(16))
        return self.table({b"new": (7, closure)})[1]


def game(size=1 << 21):
    h = Tables(size=size)
    chunk, layer, thing = (h.script(b"Players.Somebody.PlayerScripts.Game." + n) for n in (b"Chunk", b"Layer", b"Thing"))
    tiles = {}
    for i in range(6):
        cells = [float((i * 7 + k) % 50 or 3) for k in range(100)]
        lay = h.table({b"_tiles": h.table(array=cells)}, meta=layer)
        at = (float(i * 20), 40.0, 0.0)
        tiles[at] = [int(c) for c in cells]
        h.table({b"_position": (4, at), b"_layer": lay}, meta=chunk)
    for i in range(8):
        h.table({b"body": h.table({b"position": (4, (i + 1.0, 2.0, 3.0)), b"size": (4, (9.0, 9.0, 9.0))}),
                 b"userId": 123456789.0, b"title": b"private words", b"solid": i % 2 == 0,
                 b"image": b"rbxassetid://4242"}, meta=thing)
    engine = h.script(b"CorePackages.Something")
    for i in range(8):
        h.table({b"position": (4, (i + 1.0, 0.0, 0.0))}, meta=engine)
    return h, tiles


def test_objects_and_grids_match_what_was_planted():
    h, tiles = game()
    objects, grids, _report = Extractor(h.source()).run()
    things = [o for o in objects if o["class"].endswith("Thing")]
    assert sorted(o["position"] for o in things) == [(i + 1.0, 2.0, 3.0) for i in range(8)]
    assert {o["fields"]["solid"] for o in things} == {True, False}
    assert all(o["fields"]["image"] == "rbxassetid://4242" for o in things)
    assert len(grids) == 6
    for g in grids:  # each layer is found through the chunk that knows where it lies
        (holder,) = g["held_by"]
        assert holder["class"].endswith("Chunk") and g["first"] == 1
        assert g["values"] == tiles[holder["position"]]
    assert not any("CorePackages" in o["class"] for o in objects)


def test_personal_values_stay_out():
    h, _ = game()
    objects, _g, _r = Extractor(h.source()).run()
    text = json.dumps(objects)
    assert "123456789" not in text and "private words" not in text and "Somebody" not in text
    text = json.dumps(Extractor(h.source(), strings=True).run()[0])
    assert "private words" in text and "123456789" not in text and "Somebody" not in text


def test_a_size_is_never_taken_for_a_position():
    f = [{"body.size": (float(i), 2.0, 3.0), "anchorX": 1.0} for i in range(9)]
    assert Extractor.placement(f) is None
    assert Extractor.placement([{**d, "body.position": (1.0, i, 0.0)} for i, d in enumerate(f)]) == "body.position"
    assert Extractor.placement([{"at.x": float(i), "at.y": 2.0} for i in range(9)]) == "at.x"


# ---------------------------------------------------------------- the command
def test_command_writes_files_and_limits(tmp_path, capsys):
    h, _ = game()
    d, out = str(tmp_path / "s.dump"), tmp_path / "o"
    DumpFile.write(d, h.source())
    assert main(["map", "--source", d, "--out", str(out), "--json"]) == 0
    r = json.loads(capsys.readouterr().out)
    assert r["ok"] and r["scripts"]["grids"] == 6 and r["limits"]
    assert not r["parts"]["ok"] and r["parts"]["reason"]  # no engine objects here: said, not hidden
    assert r["no_result"] == ["parts"]
    assert len((out / "grids.jsonl").read_text().splitlines()) == 6
    assert len((out / "objects.jsonl").read_text().splitlines()) == r["scripts"]["objects"]
    assert json.loads((out / "map.json").read_text())["ok"]
    assert main(["map", "--source", d, "--out", str(out)]) == 0
    assert "PARTIAL, no result from parts" in capsys.readouterr().out


def test_command_usage_and_empty(tmp_path, capsys):
    assert main(["map", "--source", "x"]) == 2
    assert main(["map", "--source", "x", "--out", str(tmp_path / "o"), "--no-parts", "--no-scripts"]) == 2
    assert main(["map", "--source", str(tmp_path / "missing"), "--out", str(tmp_path / "o")]) == 1
    h = Tables()
    h.table({b"a": 1.0})
    d = str(tmp_path / "e.dump")
    DumpFile.write(d, h.source())
    assert main(["map", "--source", d, "--out", str(tmp_path / "e"), "--no-parts", "--json"]) == 1
    capsys.readouterr()


def test_scripts_report_counts(tmp_path):
    h, _ = game()
    rep = _scripts(argparse.Namespace(json=True, strings=False), h.source(), str(tmp_path))
    assert rep["ok"] and rep["grid_cells"] == 600


def test_mcp_tool_passes_paths_and_switches(monkeypatch, tmp_path):
    pytest.importorskip("mcp")
    from reblox import mcp_server
    monkeypatch.setenv("REBLOX_WORKSPACE", str(tmp_path))
    seen = []
    monkeypatch.setattr(mcp_server, "_run", lambda argv, *a, **k: seen.append(argv) or "{}")
    mcp_server.map_world("o", snapshot="s.dump", parts=False)
    assert seen[0][:2] == ["map", "--json"] and "--no-parts" in seen[0] and "--no-scripts" not in seen[0]
    assert "outside" in mcp_server.map_world("../../x", snapshot="s.dump").lower() and len(seen) == 1


# ---------------------------------------------------------------- what must not be lost or left unsaid
def put(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_modules_of_one_name_each_get_a_file_and_their_own_values(tmp_path):
    for part in ("A", "B"):
        put(tmp_path / "scripts" / "RF" / part / "Config.luau",
            f"-- recovered\n-- size = x\nfunction from{part}()\n\treturn size\nend\nfunction both()\nend\n")
    held_by_name = {n: ["f", "Config", n] for n in ("fromA", "fromB", "both")}     # recorded tables name functions so
    held = {"files": {"RF/A/Config.luau": {"size": 1, **held_by_name}, "RF/B/Config.luau": {"size": 2}},
            "tables": {}, "modules": {},
            "scripts": {"Config": 5},
            "returns": {}, "returned": {}}
    r = rebuild(held, str(tmp_path / "scripts" / "RF"), str(tmp_path / "out"), {})
    assert r["modules"] == 2 and r["shared_names"] == {"Config": ["A/Config", "B/Config"]} and r["data_only"] == 0
    a = (tmp_path / "out" / "A" / "Config.luau").read_text()
    assert '__held.captured("A/Config")' in a and '"Config", { "fromA" })' in a
    assert '"Config", { "fromB" })' in (tmp_path / "out" / "B" / "Config.luau").read_text()
    data = (tmp_path / "out" / "Held" / "Data" / "Part1.luau").read_text()
    data = json.loads(data[data.index("[====[") + 6:data.rindex("]====]")])
    assert data["files"]["A/Config"][0] == ["size", 1] and data["files"]["B/Config"] == [["size", 2]]
    with pytest.raises(ValueError, match="by path"):
        rebuild(held, str(tmp_path / "scripts" / "RF"), str(tmp_path / "out2"), {"files": {"Config": {"size": 3}}})


@pytest.mark.skipif(not find_lune(), reason="needs lune")
def test_a_function_only_one_of_two_like_named_modules_has_reaches_the_tables_that_held_it(tmp_path):
    rows = [[n, ["f", "Config", n]] for n in ("fromA", "fromB", "both")]
    data = {"tables": {"1": {"rows": rows}}, "modules": {}, "returned": {}, "returns": {"Config": ["f", "Config", "fromA"]},
            "files": {"A/Config": [["size", 1]], "B/Config": [["size", 2]]}}
    (tmp_path / "data.json").write_text(json.dumps(data))
    run = tmp_path / "run.luau"
    run.write_text('''
local text = require("@lune/fs").readFile(require("@lune/process").args[1])
local serde = require("@lune/serde")
local game = { GetService = function() return { JSONDecode = function(_, t) return serde.decode("json", t) end } end }
local script = { Data = { Part1 = text, GetChildren = function() return { 1 } end }, FindFirstChild = function() end }
local require = function(x) return x end
local shared = { require = function(m) error("asked for " .. m) end }
local H = (function()
''' + open(os.path.join(os.path.dirname(worldmap.__file__), "held.luau"), encoding="utf-8").read() + '''
end)()
local at = H.tables["1"]
local a, b, both = function() return "a" end, function() return "b" end, function() end
print(H.captured("A/Config").size, H.captured("B/Config").size)
print(H.done("A/Config", { fromA = a, both = both }, "Config", { "fromA" }) == a)
print(H.done("B/Config", { fromB = b, both = both }, "Config", { "fromB" }))
print(at.fromA(), at.fromB(), at.both ~= both, pcall(at.both))
''', encoding="utf-8")
    r = subprocess.run([find_lune(), "run", str(run), str(tmp_path / "data.json")], capture_output=True, text=True)
    out = r.stdout.split("\n")
    assert out[:3] == ["1 2", "true", "nil"], r.stdout + r.stderr
    assert out[3].startswith("a b true false") and "asked for Config" in out[3]


def test_every_kind_of_part_is_exported_as_a_part():
    kinds = ("VehicleSeat", "IntersectOperation", "PartOperation", "NegateOperation")
    lay = {"classes": {c: {"Size": {"type": "Vector3", "as": "v3"}, "Color": {"type": "Color3", "as": "v3"}}
                       for c in kinds}, "shift": 0}

    class Nothing:
        def read(self, a, n):
            return None
    ex = Exporter(Nothing(), Index({i + 1: (c, c, 0) for i, c in enumerate(kinds)}), lay)
    ex.values = lambda a, c: {"Size": (5.0, 6.0, 7.0), "Color": (1.0, 0.0, 0.0)}
    for i, c in enumerate(kinds):
        text = "".join(ex.items(i + 1, lambda a: [], {i + 1}))
        assert 'name="size"' in text and "Color3uint8" in text and 'name="Size"' not in text, c


def test_export_keeps_roots_apart_and_names_the_missing_one(tmp_path, monkeypatch, capsys):
    objects = {10: ("Folder", "A", 0), 11: ("Folder", "B", 0), 12: ("Folder", "Effects", 10),
               13: ("Folder", "effects", 11)}
    Index(objects).save(str(tmp_path / "index.json"))
    put(tmp_path / "layout.json", json.dumps({"classes": {"Folder": {}}, "shift": 0}))
    monkeypatch.setattr("reblox.proc.source.open_source", lambda **k: argparse.Namespace(read=lambda a, n: None))
    args = argparse.Namespace(pid=None, name=None, source="x", layout=str(tmp_path / "layout.json"),
                              index=str(tmp_path / "index.json"), offsets=None, names=None, anchor=False, blank=[],
                              held=None, out=str(tmp_path / "out"), roots=["A.Effects", "B.effects", "No.Thing"])
    assert cli_engine_export(args) == 1
    assert "not found: No.Thing" in capsys.readouterr().out
    assert sorted(p.name for p in (tmp_path / "out").glob("*.rbxmx")) == ["Effects.rbxmx", "effects_2.rbxmx"]
    assert json.loads((tmp_path / "out" / "export.json").read_text())["roots_not_found"] == ["No.Thing"]


def test_a_failed_half_leaves_no_file_of_an_earlier_run(tmp_path, capsys):
    h, _ = game()
    d, out = str(tmp_path / "s.dump"), tmp_path / "o"
    DumpFile.write(d, h.source())
    put(out / "map.rbxmx", "an earlier game")
    put(out / "parts.jsonl", "an earlier game")
    assert main(["map", "--source", d, "--out", str(out), "--json"]) == 0
    assert not (out / "map.rbxmx").exists() and not (out / "parts.jsonl").exists()
    r = json.loads(capsys.readouterr().out)
    assert any("table keys" in x for x in r["limits"])


def test_objects_over_the_cap_are_counted_and_said(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("reblox.worldmap.tables.MAX_PER_CLASS", 3)
    h, _ = game()
    d = str(tmp_path / "s.dump")
    DumpFile.write(d, h.source())
    assert main(["map", "--source", d, "--out", str(tmp_path / "o"), "--no-parts", "--json"]) == 0
    r = json.loads(capsys.readouterr().out)
    assert r["scripts"]["not_written"] >= 5 and any("not written" in x for x in r["limits"])


def test_a_part_of_finite_rubbish_is_unread():
    ob = bytearray(0x800)
    struct.pack_into("<12f", ob, 0x100, *[7.0] * 12)
    struct.pack_into("<3f", ob, 0x200, 3, 3, 3)

    class One:
        def block(self, a, n):
            return bytes(ob[:n])
    lay = {"via": None, "frame": 0x100, "size": 0x200, "colour": None, "transparency": None, "material": None}
    assert read_part(One(), 1, lay) is None
