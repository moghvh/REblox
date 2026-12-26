"""Dumps of several places put together: function fingerprints, the world stamp, and `combine`."""
import json
import os
import sys
import types

import pytest
from test_live_functions import PERM, Heap, _corpus, abc

from reblox.bytecode import dump as D
from reblox.bytecode import live
from reblox.bytecode.live import find_functions
from reblox.cli import main
from reblox.proc.source import DumpFile

OPS = {v: k for k, v in PERM.items()}


def fingerprint(heap, addr):
    src = heap.source()
    fns = find_functions(src)
    by = {f["addr"]: f for f in fns}
    return D.fingerprint(src, fns, OPS, by[addr])


def walker(h, const=b"speed", number=16.0, slot=0, hi=0, kid=b"jump"):
    """A function with inline caches (`slot` in C, `hi` above the key index) and one nested function."""
    child = h.function(b"inner", [("NAMECALL", abc(0, 0, slot), 0 | hi << 16), ("CALL", abc(0, 2, 1), None),
                                  ("RETURN", abc(0, 1), None)], [kid])
    ins = [("GETTABLEKS", abc(1, 0, slot), 0 | hi << 16), ("LOADK", abc(2) | 1 << 8, None),
           ("SETTABLEKS", abc(2, 0, slot), 0 | hi << 16), ("NEWCLOSURE", abc(3), None), ("RETURN", abc(1, 2), None)]
    return h.function(b"walk", ins, [const, number], [child])


def test_same_code_at_other_addresses_and_cache_slots_has_one_fingerprint():
    a, b = Heap(), Heap(base=0x7FF000000)
    b.put(bytes(4096))
    assert fingerprint(a, walker(a)) == fingerprint(b, walker(b, slot=93, hi=7))


@pytest.mark.parametrize("change", [dict(number=17.0), dict(const=b"health"), dict(kid=b"fall")])
def test_a_changed_constant_changes_the_fingerprint(change):
    a, b = Heap(), Heap()
    assert fingerprint(a, walker(a)) != fingerprint(b, walker(b, **change))


def test_recorded_numbers_keep_every_digit():
    h = Heap()
    v = D.Values(h.source(), [])
    import struct
    bits = lambda x: struct.unpack("<Q", struct.pack("<d", x))[0]
    assert v.describe(live.T_NUM, bits(8000000001.0))[1] == "8000000001"
    assert v.describe(live.T_NUM, bits(0.5))[1] == "0.5"
    assert v.describe(live.T_NUM, bits(float("inf")))[1] == "inf"


@pytest.fixture
def fake(tmp_path, monkeypatch):
    h = Heap()
    ser = _corpus(h)
    snap = str(tmp_path / "s.readump")
    DumpFile.write(snap, h.source())
    monkeypatch.setattr(live, "load_serialized", lambda d: ser)
    monkeypatch.setattr(D, "decompile_blobs", lambda blobs: {k: "-- body\n" for k in blobs})
    return snap, tmp_path / "out"


def stamped(monkeypatch, value):
    seen = []
    mod = types.ModuleType("reblox.places.stamp")
    mod.read_beside = lambda path: seen.append(path) or value
    monkeypatch.setitem(sys.modules, "reblox.places.stamp", mod)
    return seen


def test_dump_keeps_the_stamp_and_fingerprints_each_function(fake, monkeypatch, capsys):
    snap, out = fake
    stamp = {"format": 1, "place_id": {"value": 5, "source": "log"}}
    seen = stamped(monkeypatch, stamp)
    assert main(["dump", "--source", snap, "--chunks", "x", "--out", str(out)]) == 0
    assert seen == [snap]
    assert json.loads((out / "world.json").read_text()) == stamp
    rows = [json.loads(x) for x in (out / "functions.jsonl").read_text().splitlines()]
    assert len({r["hash"] for r in rows}) == len(rows) == 30


def test_dump_without_a_stamp_still_works(fake, monkeypatch, capsys):
    snap, out = fake
    stamped(monkeypatch, None)
    assert main(["dump", "--source", snap, "--chunks", "x", "--out", str(out)]) == 0
    assert not os.path.exists(out / "world.json")


def test_a_dropped_call_feedback_slot_does_not_change_the_fingerprint():
    """Seen between two snapshots of one client: CALLFB's aux word went from a slot number to all ones."""
    def make(h, slot):
        ins = [("CALLFB", abc(0, 1, 1), slot), ("RETURN", abc(0, 1), None)]
        return h.function(b"log", ins, [])
    a, b = Heap(), Heap()
    assert fingerprint(a, make(a, 1)) == fingerprint(b, make(b, 0xFFFFFFFF))


# combine

def world(tmp_path, name, scripts, place=None, version=None, mixed=False, hashes=None):
    """A dump folder: scripts {path: (header notes, body)}, hashes {path: [function hashes]}."""
    d = tmp_path / name
    (d / "scripts").mkdir(parents=True)
    for path, (notes, body) in scripts.items():
        p = d / "scripts" / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n".join([f"-- ={path[:-5]}", *notes, "", body]), encoding="utf-8")
    (d / "functions.jsonl").write_text("".join(
        json.dumps(dict(file=path, hash=h)) + "\n" for path, hs in (hashes or {}).items() for h in hs))
    if place or version:
        ident = lambda v: {"value": v, "source": "log"} if v else {"value": None, "unread": "not seen"}
        (d / "world.json").write_text(json.dumps(
            {"format": 1, "place_id": ident(place), "place_version": ident(version), "mixed": mixed}))
    return str(d)


def put(tmp_path, *dirs):
    from reblox.places.combine import combine
    out = tmp_path / "out"
    r = combine(list(dirs), str(out))
    assert r == json.loads((out / "combined.json").read_text(encoding="utf-8"))
    return r, out


def texts(out, variants):
    return [(out / v["text"]).read_text(encoding="utf-8") for v in variants]


def test_every_variant_is_kept_and_nothing_is_overwritten(tmp_path):
    a = world(tmp_path, "a", {"RS/M.luau": ([], "return 1"), "RS/Same.luau": ([], "return 0")}, place=100001)
    b = world(tmp_path, "b", {"RS/M.luau": ([], "return 2"), "RS/Same.luau": ([], "return 0")}, place=100002)
    r, out = put(tmp_path, a, b)
    m = r["scripts"]["RS/M.luau"]
    assert [v["worlds"] for v in m] == [["w0"], ["w1"]]
    assert [t.splitlines()[-1] for t in texts(out, m)] == ["return 1", "return 2"]
    assert [v["worlds"] for v in r["scripts"]["RS/Same.luau"]] == [["w0", "w1"]]
    assert len(os.listdir(out / "combined" / "code")) == 3
    assert [(d["path"], d["worlds"]) for d in r["differences"]] == [("RS/M.luau", ["w0", "w1"])]
    assert not r["conflicts"]
    with pytest.raises(FileExistsError):
        put(tmp_path, a, b)


@pytest.mark.parametrize("kw, kind", [
    (dict(place=100001, version=7), "conflicts"),
    (dict(place=100001), "differences"),          # version unread
    (dict(version=7), "differences"),             # place unread
    (dict(), "differences"),                      # no stamp at all
    (dict(place=100001, version=7, mixed=True), "differences"),
])
def test_conflict_only_for_one_known_place_and_version(tmp_path, kw, kind):
    a = world(tmp_path, "a", {"M.luau": ([], "return 1")}, **kw)
    b = world(tmp_path, "b", {"M.luau": ([], "return 2")}, **kw)
    r, _ = put(tmp_path, a, b)
    assert len(r[kind]) == 1 and len(r["conflicts"]) + len(r["differences"]) == 1


def test_unread_worlds_stay_apart(tmp_path):
    a = world(tmp_path, "a", {"M.luau": ([], "return 1")})
    r, _ = put(tmp_path, a, world(tmp_path, "b", {"M.luau": ([], "return 1")}))
    assert [w["name"] for w in r["worlds"]] == ["w0", "w1"]
    assert all(w["place_id"]["value"] is None and w["place_id"]["unread"] for w in r["worlds"])


def test_recorded_values_do_not_make_equal_code_differ_and_are_kept(tmp_path):
    lost = "-- NOT RECOVERED: f, line 3"
    a = world(tmp_path, "a", {"M.luau": (["-- captured_1_0 = 5", lost], "return 1")}, place=100001, version=1)
    b = world(tmp_path, "b", {"M.luau": (["-- captured_1_0 = 6", lost], "return 1")}, place=100001, version=1)
    r, out = put(tmp_path, a, b)
    (v,) = r["scripts"]["M.luau"]
    assert v["worlds"] == ["w0", "w1"] and not r["conflicts"]
    assert v["notes"] == {"w0": ["-- captured_1_0 = 5"], "w1": ["-- captured_1_0 = 6"]}
    assert lost in texts(out, [v])[0] and "captured_1_0" not in texts(out, [v])[0]


def test_equal_functions_under_other_variable_names_are_not_a_conflict(tmp_path):
    kw = dict(place=100001, version=1)
    a = world(tmp_path, "a", {"M.luau": ([], "return x")}, hashes={"M.luau": ["f1", "f2"]}, **kw)
    b = world(tmp_path, "b", {"M.luau": ([], "return y")}, hashes={"M.luau": ["f2", "f1"]}, **kw)
    r, out = put(tmp_path, a, b)
    v = r["scripts"]["M.luau"]
    assert len(v) == 2 and v[0]["code"] == v[1]["code"] and not r["conflicts"] and not r["differences"]


def test_changed_function_under_equal_text_is_a_conflict(tmp_path):
    kw = dict(place=100001, version=1)
    a = world(tmp_path, "a", {"M.luau": ([], "return x")}, hashes={"M.luau": ["f1"]}, **kw)
    b = world(tmp_path, "b", {"M.luau": ([], "return x")}, hashes={"M.luau": ["f9"]}, **kw)
    r, _ = put(tmp_path, a, b)
    assert len(r["scripts"]["M.luau"]) == 2 and len(r["conflicts"]) == 1


@pytest.mark.parametrize("a, b, conflicts, kind", [
    ([("f", 1, "h1")], [("f", 1, "h1"), ("g", 9, "h2")], 0, "other functions loaded"),
    ([("f", 1, "h1"), ("e", 5, "h3")], [("f", 1, "h1"), ("g", 9, "h2")], 0, "other functions loaded"),
    ([("f", 1, "h1")], [("f", 1, "h1"), ("f", 1, "h2")], 0, "other functions loaded"),
    ([("e", 5, "h3")], [("g", 9, "h2")], 0, "no function in common"),
    ([("f", 1, "h1"), ("e", 5, "h3")], [("f", 1, "h9"), ("g", 9, "h2")], 1, "changed"),
])
def test_only_a_function_loaded_in_both_can_show_a_change(tmp_path, a, b, conflicts, kind):
    dirs = []
    for name, fs in (("a", a), ("b", b)):
        dirs.append(world(tmp_path, name, {"M.luau": ([], name)}, place=100001, version=1))
        (tmp_path / name / "functions.jsonl").write_text(
            "".join(json.dumps(dict(file="M.luau", name=n, line=l, hash=h)) + "\n" for n, l, h in fs))
    r, _ = put(tmp_path, *dirs)
    (entry,) = r["conflicts"] + r["differences"]
    assert entry == {"path": "M.luau", "worlds": ["w0", "w1"], "kind": kind} and len(r["conflicts"]) == conflicts


def test_a_dump_without_hashes_is_compared_by_text(tmp_path):
    a = world(tmp_path, "a", {"M.luau": ([], "return 1")}, hashes={"M.luau": ["f1"]})
    r, _ = put(tmp_path, a, world(tmp_path, "b", {"M.luau": ([], "return 1")}))
    assert not r["differences"]


def test_combine_lists_candidates_and_the_unvisited(tmp_path, capsys):
    a = world(tmp_path, "a", {"M.luau": ([], "TeleportService:Teleport(8888001, p)\n"
                                            "TeleportService:Teleport(8888002, p)")}, place=8888001)
    out = tmp_path / "out"
    from reblox.places.combine import cli_combine
    args = types.SimpleNamespace(out=str(out), dumps=[a], json=False)
    assert cli_combine(args) == 0
    r = json.loads((out / "combined.json").read_text(encoding="utf-8"))
    assert [c["place_id"] for c in r["candidates"]] == [8888001, 8888002]
    assert [c["place_id"] for c in r["unvisited"]] == [8888002]
    assert r["candidates"][0]["evidence"][0]["world"] == "w0"
    assert "does not prove" in r["note"]
    assert cli_combine(args) == 2
    assert cli_combine(types.SimpleNamespace(out=None, dumps=[a], json=False)) == 2
    assert cli_combine(types.SimpleNamespace(out=str(tmp_path / "o2"), dumps=[str(tmp_path)], json=False)) == 1
