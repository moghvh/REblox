import json
import struct

import pytest

from reblox.engine import ruler
from reblox.layouts import build, measure, proof
from reblox.proc.source import BytesSource

BASE, SHIFT = 0x10000000, -32


def test_same_compares_studio_values_with_decoded_ones():
    assert ruler.same({"as": "rgb8"}, (10 / 255, 1.0, 0.0), ["Color3", 10 / 255, 1.0, 0.0], {})
    assert ruler.same({"as": "ref"}, 77, ["Instance", "rea_Part_1"], {"rea_Part_1": 77})
    assert ruler.same({"as": "seq3"}, [(0.0, .5, 0.0, 0.0), (1.0, .25, 0.0, 0.0)],
                      ["NumberSequence", 0, .5, 0, 1, .25, 0], {})
    assert not ruler.same({"as": "f32"}, 2.0, 2.5, {})
    assert not ruler.same({"as": "bool"}, None, True, {})


def test_rotation_must_be_a_rotation():
    p = {"as": "f32x12", "type": "CFrame"}
    assert ruler.sane(p, (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 5.0, 6.0, 7.0))
    assert not ruler.sane(p, (1.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 5.0, 6.0, 7.0))


def _world(shift):
    """Ten objects with a number and a flag, stored `shift` bytes from where Studio had them."""
    blocks = {}
    for i in range(10):
        b = bytearray(0x200)
        struct.pack_into("<f", b, 0x80 + shift, 1.5 + i)
        b[0x90 + shift] = i & 1
        b[0x70 + shift] = 9                      # not a flag
        struct.pack_into("<i", b, 0xA0 + shift, 3 + 2 * (i & 1))
        struct.pack_into("<i", b, 0xB0 + shift, 7 + (i & 1))
        blocks[BASE + i * 0x1000] = bytes(b)
    return BytesSource(blocks), {a: ("Thing", "x", BASE) for a in blocks}


def test_prove_keeps_what_makes_sense_and_drops_the_rest():
    src, objects = _world(SHIFT)
    studio = {"classes": {"Thing": {"Size": {"via": None, "at": 0x80, "as": "f32", "type": "float"},
                                    "On": {"via": None, "at": 0x90, "as": "bool", "type": "bool"},
                                    "Kind": {"via": None, "at": 0xA0, "as": "i32", "type": "EnumItem", "enum": [3, 5]},
                                    "Sort": {"via": None, "at": 0xB0, "as": "i32", "type": "EnumItem", "enum": [7, 8]},
                                    "Wrong": {"via": None, "at": 0x70, "as": "bool", "type": "bool"}}},
              "unread": {}, "check": {"Thing": {"Size": [8, 0], "On": [8, 0]}}, "terrain": None}
    doc = proof.prove(src, studio, objects)
    assert doc["shift"] == SHIFT
    assert set(doc["classes"]["Thing"]) == {"Size", "On", "Kind", "Sort"} and "Wrong" in doc["unread"]["Thing"]
    p = doc["proof"]["Thing"]
    assert (p["status"], p["checked"], p["sane"], p["values"], p["held_right"]) == ("proven", 10, 40, 50, 16)


def test_a_class_with_another_distance_gets_its_own_offsets():
    layout = {"A": {"X": {"via": None, "at": 0x80, "as": "f32", "others": [[None, 0x90, "f32"], [0x40, 8, "f32"]]}},
              "B": {"Y": {"via": 0x40, "at": 8, "as": "f32"}}}
    one = {"best": -96, "decides": True, "score": 1.0, "objects": 50}
    shift = {"shift": -32, "classes": {"A": dict(one), "B": dict(one)}}
    proof.bake(layout, shift)
    assert layout["A"]["X"]["at"] == 0x80 - 64 and layout["A"]["X"]["others"] == [[None, 0x90 - 64, "f32"], [0, 8, "f32"]]
    assert layout["B"]["Y"] == {"via": 0, "at": 8, "as": "f32", "others": []}


def test_copies_keep_each_time_of_an_object():
    mem = bytearray(ruler.OBJECT)
    struct.pack_into("<Q", mem, 24, BASE + 0x9000)
    behind = bytearray(ruler.BEHIND)
    behind[0] = 1
    live = BytesSource({BASE: mem, BASE + 0x9000: behind})
    copies = measure.Copies(live)
    first = copies.take(BASE, set())
    live.blocks = None
    behind[0] = 2
    second = measure.Copies(BytesSource({BASE: mem, BASE + 0x9000: behind})).take(BASE, set())
    at = struct.unpack("<Q", copies.read(first + 24, 8))[0]
    assert at >= measure.FAKE and copies.read(at, 1) == b"\1" and second


def test_terrain_colours_are_found_and_read_back():
    colors, blocks, ads = [], {}, []
    for i in range(6):
        c = {"Grass": [10 + i, 20 + i, 30], "Sand": [200 - i, 100, 50 + i]}
        b = bytearray(ruler.OBJECT)
        b[0x100:0x103], b[0x103:0x106] = bytes(c["Grass"]), bytes(c["Sand"])
        colors.append(c)
        ads.append(BASE + i * 0x2000)
        blocks[ads[-1]] = bytes(b)
    src = BytesSource(blocks)
    got, why = measure.terrain_colors(src, ads, colors, 4)
    assert not why and got["materials"] == {"Grass": 0x100, "Sand": 0x103} and got["held_wrong"] == 0
    assert proof.terrain_colors(src, ads[0], {"terrain": got, "shift": 0})["Sand"] == (200, 100, 50)


def test_seed_place_holds_markers_only_for_mesh_classes(tmp_path):
    path = tmp_path / "p.rbxlx"
    measure.seed_place(str(path), "000007", ["Part", "MeshPart"], count=3)
    text = path.read_text()
    assert text.count('class="MeshPart"') == 3 and "rea000007_MeshPart_3" in text and 'class="Part"' not in text
    measure.seed_place(str(path), "000007", ["Part"], count=3)
    assert "<Item" not in path.read_text()


def test_kept_measurements_merge_by_class(tmp_path, monkeypatch):
    monkeypatch.setattr(build, "CACHE", str(tmp_path))
    old = build.merge({"schema": build.SCHEMA}, {"classes": {"A": {}}, "unread": {"A": {"x": "no"}}, "check": {}}, ["A"])
    new = build.merge(old, {"classes": {"B": {}}, "unread": {}, "check": {}}, ["B"])
    assert new["tried"] == ["A", "B"] and set(new["classes"]) == {"A", "B"} and new["unread"] == {"A": {"x": "no"}}
    build._store(build.cache_file("1", "2"), {**new, "studio": "1", "client": "2"})
    assert [d["client"] for d in build.cached()] == ["2"]
    assert json.load(open(build.cache_file("1", "2")))["tried"] == ["A", "B"]


def test_loosened_rules_still_refuse_wrong_offsets():
    """Real values that look odd pass; what a field a few bytes off would give does not."""
    turn = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)
    cf = {"as": "f32x12", "type": "CFrame"}
    assert ruler.sane(cf, (*turn, 1e-7, 0.25, 7.6e-40))
    assert not ruler.sane(cf, (0.0, *turn, 0.25, 0.5))                        # one float early
    vec = {"as": "f32x3", "type": "Vector3"}
    assert ruler.sane(vec, (1e-7, -0.2, 7.6e-20))
    assert not ruler.sane(vec, (7.6e-20, 0.0, 0.0))                           # nothing of ordinary size beside it
    assert not ruler.sane(vec, (1.0, 2.0, struct.unpack("<f", struct.pack("<I", 0x255))[0]))     # half a pointer
    size = {"as": "f32x2", "type": "Vector2"}
    assert ruler.sane(size, (float("inf"), float("inf")))
    assert not ruler.sane(size, (float("nan"), 1.0)) and not ruler.sane(size, (3e28, 1.0))
    colour = {"as": "f32x3", "type": "Color3"}
    assert ruler.sane(colour, (2.7, 1.0, 1.0))
    assert not ruler.sane(colour, (250.0, 1.0, 1.0)) and not ruler.sane(colour, (-0.5, 1.0, 1.0))


def test_a_round_float_is_not_an_integer():
    p = {"as": "i32", "type": "int"}
    assert ruler.sane(p, -2**31) and ruler.sane(p, 1) and ruler.sane(p, -7) and ruler.sane(p, 999999999) and ruler.sane(p, 2**31 - 1)
    assert not ruler.sane(p, struct.unpack("<i", struct.pack("<f", 1.0))[0])
    assert not ruler.sane(p, struct.unpack("<i", struct.pack("<f", -0.5))[0])
    assert not ruler.sane({"as": "f32", "type": "float"}, struct.unpack("<f", struct.pack("<i", 3))[0])


def test_no_markers_for_classes_studio_would_upload_for(monkeypatch):
    made = []

    class Studio:
        def run(self, code):
            made.append(code)
            return False, "ok"

    classes = {c: {"base": "Instance", "properties": [["Value", "int"]]} for c in ruler.UPLOADS}
    monkeypatch.setattr(ruler, "find", lambda src, tag: {})
    got = measure.measure(Studio(), None, classes, sorted(classes), "1", say=lambda s: None)
    assert not any(c in code for code in made for c in ruler.UPLOADS)
    decal = {"Decal": {"base": "Instance", "properties": [["NormalMap", "ContentId"], ["Texture", "ContentId"]]}}
    code = ruler.marker_code(decal, "Decal", "Decal", "1")
    assert '"Texture"' in code and '"NormalMap"' not in code
    assert set(got["unread"]) == ruler.UPLOADS


def _objects(blocks, cls="Thing"):
    return BytesSource(blocks), {BASE: ("Root", "r", 0), **{a: (cls, "x", BASE) for a in blocks}}


def test_settle_never_moves_to_a_place_that_stays_the_same():
    """A value that is usual on most objects, beside a dead copy: the copy disagrees everywhere and proves nothing."""
    blocks = {}
    for i in range(20):
        b = bytearray(0x200)
        struct.pack_into("<f", b, 0x80, 0.5 if i == 7 else 0.0)
        struct.pack_into("<f", b, 0x90, 1.0)
        blocks[BASE + 0x1000 * (i + 1)] = bytes(b)
    lay = {"Thing": {"Fade": {"via": None, "at": 0x80, "as": "f32", "type": "float", "others": [[None, 0x90, "f32"]]}}}
    assert ruler.settle(BytesSource(blocks), {"classes": lay, "shift": 0}, {"Thing": sorted(blocks)}) == []
    assert lay["Thing"]["Fade"]["at"] == 0x80


def test_a_few_objects_at_another_distance_are_not_read_at_the_common_one():
    spec = {"Size": {"via": None, "at": 0x80, "as": "f32", "type": "float"},
            "On": {"via": None, "at": 0x90, "as": "bool", "type": "bool"},
            "Kind": {"via": None, "at": 0xA0, "as": "i32", "type": "EnumItem", "enum": [3]}}
    blocks, objects, classes = {}, {BASE: ("Root", "r", 0)}, {}
    for k, (cls, shift) in enumerate([(f"C{i}", SHIFT) for i in range(6)] + [("Odd", -72)], 1):
        classes[cls] = spec
        for i in range(10):
            b = bytearray(0x200)
            struct.pack_into("<f", b, 0x80 + shift, 1.5 + i)
            b[0x90 + shift] = i & 1
            struct.pack_into("<i", b, 0xA0 + shift, 3)
            if cls == "Odd":
                struct.pack_into("<f", b, 0x80 + SHIFT, 100.0 + i)      # something else lies at the common distance
            a = BASE + 0x100000 * k + 0x1000 * i
            blocks[a], objects[a] = bytes(b), (cls, "x", BASE)
    doc = proof.prove(BytesSource(blocks), {"classes": classes, "unread": {}, "check": {}, "terrain": None}, objects)
    assert doc["shift"] == SHIFT and "C0" in doc["classes"] and "Odd" not in doc["classes"]
    assert "another distance (-72)" in doc["unread"]["Odd"]["Size"] and doc["proof"]["Odd"]["status"] == "unproven"


def test_a_class_nothing_tells_apart_is_unproven():
    src, objects = _objects({BASE + 0x1000 * (i + 1): bytes(0x200) for i in range(10)})
    studio = {"classes": {"Thing": {"X": {"via": None, "at": 0x80, "as": "f32", "type": "float"},
                                    "Y": {"via": None, "at": 0x90, "as": "bit3", "type": "bool"}}},
              "unread": {}, "check": {}, "terrain": None}
    doc = proof.prove(src, studio, objects)
    p = doc["proof"]["Thing"]
    assert p["status"] == "unproven" and "tells one distance" in p["why"]
    assert set(doc["classes"]["Thing"]) == {"X", "Y"}       # not proven is not thrown away
    assert (build.summary(doc)["proven"], build.summary(doc)["unproven"]) == (0, 1)


def test_a_class_with_nothing_left_is_not_counted_as_having_a_layout():
    doc = {"shift": 0, "unread": {"Thing": {"X": "no"}},
           "proof": {"Thing": {"objects": 9, "status": "unproven", "properties": 0, "held_right": 0,
                               "held_wrong": 0, "values": 9, "sane": 0}}}
    n = build.summary(doc)
    assert (n["classes_in_capture"], n["classes_with_layout"], n["unproven"], n["values_sane"]) == (1, 0, 0, 0)


class _Marked:
    """A Studio that answers the marker code of one class."""

    def run(self, code):
        return False, 'MARKThing {"rows": [], "wrote": {}, "enums": {}}' if "MARK" in code else "ok"


THING = {"Thing": {"base": "Instance", "properties": [["Good", "int"], ["Unseen", "int"]]}}


def test_markers_memory_did_not_show_are_measured_again(monkeypatch):
    monkeypatch.setattr(ruler, "find", lambda src, tag: {})
    got = measure.measure(_Marked(), None, THING, ["Thing"], "1", say=lambda s: None)
    assert got["unanswered"] == ["Thing"]


def test_a_place_no_held_out_marker_read_is_not_kept(monkeypatch):
    place = {"via": None, "at": 8, "as": "i32", "type": "int"}
    monkeypatch.setattr(ruler, "find", lambda src, tag: {f"rea_Thing_{i + 1}": i for i in range(measure.MARKERS)})
    monkeypatch.setattr(ruler, "solve", lambda src, marks, where, train: {
        "classes": {"Thing": {"Good": dict(place), "Unseen": dict(place)}} if marks else {}, "unread": {}})
    monkeypatch.setattr(ruler, "check", lambda src, lay, marks, where, train:
                        {"Thing": {"Good": [8, 0]}} if marks else {})
    got = measure.measure(_Marked(), BytesSource({}), THING, ["Thing"], "1", say=lambda s: None)
    assert set(got["classes"]["Thing"]) == {"Good"}
    assert got["unread"]["Thing"]["Unseen"] == "not checked on held-out markers" and got["unanswered"] == []


def test_terrain_colours_need_held_out_copies_that_agree():
    colors, blocks, ads = [], {}, []
    for i in range(6):
        c = {"Grass": [10 + i, 20 + i, 30]}
        b = bytearray(ruler.OBJECT)
        if i < 4:                               # the held-out copies hold something else
            b[0x100:0x103] = bytes(c["Grass"])
        colors.append(c)
        ads.append(BASE + i * 0x2000)
        blocks[ads[-1]] = bytes(b)
    got, why = measure.terrain_colors(BytesSource(blocks), ads, colors, 4)
    assert got is None and "read wrong (2 of 2)" in why
    got, why = measure.terrain_colors(BytesSource(blocks), ads[:4], colors[:4], 4)
    assert got is None and "none left to check" in why


class _Place:
    id, capture = 1, "none"

    def __init__(self, folder, stale=False):
        self.dir, self.stale, self.layout = str(folder), stale, str(folder / "engine" / "layout.json")
        self.project = type("P", (), {"data": {"main": 1}, "dir": str(folder)})()

    def path(self, *parts):
        return str(__import__("pathlib").Path(self.dir, *parts))

    def capture_id(self):
        return "c"

    def evidence(self):
        return {"objects": {"stale": True}} if self.stale else {}


def test_files_of_another_capture_are_not_used(tmp_path):
    (tmp_path / "engine").mkdir()
    (tmp_path / "engine" / "reflect.json").write_text('{"classes": {}}')
    (tmp_path / "engine" / "index.json").write_text('{"objects": [], "children": {}}')
    assert build.inputs(_Place(tmp_path), say=lambda s: None)[0] == {}
    with pytest.raises(RuntimeError, match="no calibrated"):
        build.inputs(_Place(tmp_path, stale=True), say=lambda s: None)


def test_classes_of_other_captures_are_not_reported(tmp_path, monkeypatch):
    from reblox.layouts import studio
    from reblox.proc import source
    kept = {"schema": build.SCHEMA, "studio": "s", "client": "c", "classes": {}, "check": {}, "terrain": None,
            "unread": {"Part": {"X": "no"}, "Elsewhere": {"*": "no"}}, "tried": ["Part", "Elsewhere"]}
    monkeypatch.setattr(build, "client_version", lambda place: "c")
    objects = {BASE: ("Root", "r", 0), BASE + 8: ("Part", "p", BASE)}
    monkeypatch.setattr(build, "inputs", lambda place, say: ({}, objects))
    monkeypatch.setattr(build, "cached", lambda: [kept])
    monkeypatch.setattr(studio, "studio_exe", lambda: "x")
    monkeypatch.setattr(studio, "file_version", lambda path: "s")
    monkeypatch.setattr(source, "DumpFile", lambda path: type("S", (), {"close": lambda self: None})())
    monkeypatch.setattr(build, "prove", lambda src, kept, objects: {
        "classes": {}, "unread": dict(kept["unread"]), "proof": {}, "shift": 0, "terrain": None,
        "shift_check": {"failed": ""}})
    assert set(build.build(_Place(tmp_path), say=lambda s: None)["unread"]) == {"Part"}
