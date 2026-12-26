import json
import os
import struct

import pytest

from reblox.cli import main
from reblox.engine.calibrate import calibrate, chunk_constants
from reblox.proc.source import DumpFile
from synth import engine as E

SERVICES = ["Workspace", "Players", "Lighting", "ReplicatedStorage", "ServerStorage", "Teams"]


@pytest.fixture(scope="module")
def world():
    return E.build_world()


@pytest.fixture(scope="module")
def doc(world):
    return calibrate(world[0], set(SERVICES) | {"Part", "Folder"})


def test_offsets_derived(doc):
    assert doc["ok"], doc["reason"]
    o = doc["offsets"]
    assert o == {"self": E.OFF["self"], "parent": E.OFF["parent"], "children": E.OFF["children"],
                 "name": E.OFF["name"], "class_desc": E.OFF["class_desc"], "class_name_in_desc": E.INNER}
    assert doc["evidence"]["module"]["how"] == "regions"          # MEM_IMAGE fallback
    assert doc["evidence"]["self"]["best"] == E.OFF["self"]
    assert doc["evidence"]["self"]["counts"]["0x28"] == 300       # decoys counted, not chosen
    assert doc["evidence"]["children_parent"]["round_trips"] > 30


def test_module_list_preferred():
    src, _b, _i = E.build_world(folders=2, per_folder=3, main_module=True, decoys=10)
    d = calibrate(src, None, min_nodes=10)
    assert d["evidence"]["module"]["how"] == "module_list"
    assert d["ok"] and d["offsets"]["self"] == E.OFF["self"]


def test_round_trip_perfect(doc):
    c = doc["checks"]
    assert c["round_trip_ratio"] == 1.0
    assert c["class_decode_frac"] == 1.0 and c["name_decode_frac"] == 1.0
    assert c["nodes"] == 1249       # 1 root + 6 services + 2 players + 3 lighting + workspace content
    assert c["root_class"] == "DataModel"
    assert all(c["pass"].values())
    assert sorted(c["root_children_classes"]) == sorted(SERVICES)


def test_truth_hit_computed(doc):
    assert doc["truth"]["truth_hit"] == round(6 / 6, 4)
    assert doc["truth_checked"] is True


def test_truth_fails(world):
    d = calibrate(world[0], {"Workspace", "NotAClass", "Zzz", "Qqq"})
    assert d["ok"] and d["truth"]["truth_hit"] == round(1 / 6, 4)
    assert d["truth_checked"] is False and "truth check failed" in d["reason"]
    d2 = calibrate(world[0], None)
    assert d2["truth_checked"] is False and "truth" not in d2


def test_tree_checks_fail_small_tree():
    src, _b, _i = E.build_world(folders=1, per_folder=5)
    d = calibrate(src, set(SERVICES))
    assert not d["ok"]
    assert "self-pointer candidates" in d["reason"] or "min_nodes" in d["reason"]


def test_round_trip_breaks():
    src, _b, _i = E.build_world(break_parents=30)
    d = calibrate(src, set(SERVICES))
    assert d["offsets"]["parent"] == E.OFF["parent"]
    assert d["checks"]["round_trip_ratio"] < 0.99
    assert not d["ok"] and "round_trip" in d["reason"]


def _calibrate_while(monkeypatch, change):
    """Calibrate a world that `change(builder, info)` alters between the tree walk and the tree checks."""
    from reblox.engine import calibrate as cal
    src, b, info = E.build_world()
    real = cal.derive_class

    def then_change(rd, *a, **k):
        r = real(rd, *a, **k)
        change(b, info)
        rd._c.clear()                 # a tree larger than the block cache is read again
        return r

    monkeypatch.setattr(cal, "derive_class", then_change)
    return calibrate(src, set(SERVICES))


def _free(b, addrs):
    for a in addrs:
        b.put(a, b"\0" * E.OBJ_SIZE)


def test_objects_freed_during_the_run_are_not_blamed_on_the_layout(monkeypatch):
    d = _calibrate_while(monkeypatch, lambda b, i: _free(b, i["parts"][:16]))
    assert d["ok"], d["reason"]
    assert d["checks"]["freed_during_run"] == 16 and d["checks"]["class_decode_frac"] == 1.0


def test_one_undecodable_object_still_in_place_fails(monkeypatch):
    d = _calibrate_while(monkeypatch, lambda b, i: b.q(i["parts"][0] + E.OFF["class_desc"], 0))
    assert not d["ok"] and "class_decode" in d["reason"] and d["checks"]["freed_during_run"] == 0


def test_too_many_freed_objects_fail(monkeypatch):
    d = _calibrate_while(monkeypatch, lambda b, i: _free(b, i["parts"][:200]))
    assert not d["ok"] and "few_freed" in d["reason"]


def test_transform_offsets(doc):
    t = doc["transform"]["classes"]
    v = t["Part"]["via_pointer"]
    assert [x["offset"] for x in v] == [E.XP]
    assert v[0]["per_instance"] is True
    assert [k["k"] for k in v[0]["k"]] == [E.K1, E.K2]            # both copies recorded, none picked
    assert all(k["ratio"] >= 0.95 for k in v[0]["k"])
    assert t["Part"]["direct"] == [] and t["Part"]["derived"] is True
    assert "MeshPart" not in t                                     # only 10 instances (< 20)
    assert t["Folder"]["derived"] is False and t["Folder"]["via_pointer"] == []
    assert "Player" not in t and "Model" not in t                  # < 20 instances


def test_layout_has_no_names_or_addresses(doc):
    txt = json.dumps(doc)
    assert "alice_acct" not in txt and "bob_acct" not in txt
    assert doc["source"] == {"kind": "memory"}


# ---------------------------------------------------------------- CLI / refusal / tree
@pytest.fixture(scope="module")
def dump(tmp_path_factory, world):
    d = tmp_path_factory.mktemp("eng")
    p = str(d / "w.dump")
    DumpFile.write(p, world[0])
    chunks = str(d / "chunks.jsonl")
    E.write_chunks(chunks, SERVICES + ["print"])
    return p, chunks, d


def test_cli_calibrate_tree_redaction(dump, tmp_path, capsys):
    p, chunks, _ = dump
    out = str(tmp_path)
    assert main(["engine", "calibrate", "--source", p, "--chunks", chunks, "--out", out]) == 0
    lay = json.load(open(os.path.join(out, "engine", "layout.json")))
    assert lay["ok"] and lay["truth_checked"] and lay["source"]["kind"] == "dump"
    assert main(["engine", "tree", "--source", p, "--out", out]) == 0
    rows = [json.loads(l) for l in open(os.path.join(out, "engine", "tree.jsonl"))]
    assert [r["id"] for r in rows] == list(range(len(rows)))
    assert rows[0]["class"] == "DataModel" and rows[0]["parent"] is None and rows[0]["depth"] == 0
    assert all(r["parent"] < r["id"] and r["depth"] == rows[r["parent"]]["depth"] + 1 for r in rows[1:])
    from collections import Counter
    cnt = Counter(r["parent"] for r in rows)
    assert all(r["children"] == cnt[r["id"]] for r in rows)
    ws = next(r for r in rows if r["class"] == "Workspace")
    assert ws["children"] == 1 + 24 + 10
    txt = open(os.path.join(out, "engine", "tree.jsonl")).read()
    assert "alice_acct" not in txt and "bob_acct" not in txt
    pl = [r for r in rows if r["class"] == "Player"]
    assert [r["name"] for r in pl] == ["<player>", "<player>"]
    model = next(r for r in rows if r["class"] == "Model")
    assert model["name"] == "<player>"
    assert any(r["name"] == "Part_with_a_long_name_0_1" for r in rows)   # heap string decoded
    assert main(["engine", "tree", "--source", p, "--out", out, "--no-redact"]) == 0
    txt = open(os.path.join(out, "engine", "tree.jsonl")).read()
    assert "alice_acct" in txt and "bob_acct" in txt
    assert main(["engine", "tree", "--source", p, "--out", out, "--max-nodes", "100"]) == 0
    assert sum(1 for _ in open(os.path.join(out, "engine", "tree.jsonl"))) == 100


def test_tree_refuses_unchecked_and_foreign(dump, tmp_path, capsys):
    p, chunks, d = dump
    out = str(tmp_path)
    bad = str(d / "bad_chunks.jsonl")
    E.write_chunks(bad, ["foo", "bar", "Workspace"])
    assert main(["engine", "calibrate", "--source", p, "--chunks", bad, "--out", out]) == 1
    capsys.readouterr()
    assert main(["engine", "tree", "--source", p, "--out", out]) == 2
    assert "truth_checked=false" in capsys.readouterr().err
    assert main(["engine", "tree", "--source", p, "--out", out, "--allow-unchecked"]) == 0
    # no truth given at all -> unchecked as well
    assert main(["engine", "calibrate", "--source", p, "--out", out]) == 0
    assert main(["engine", "tree", "--source", p, "--out", out]) == 2
    # a layout measured on another process is refused even with --allow-unchecked
    path = os.path.join(out, "engine", "layout.json")
    lay = json.load(open(path))
    lay["source"] = {"kind": "live", "pid": 4, "process_start": 1}
    json.dump(lay, open(path, "w"))
    assert main(["engine", "tree", "--source", p, "--out", out, "--allow-unchecked"]) == 2
    assert "does not match" in capsys.readouterr().err
    # missing layout
    assert main(["engine", "tree", "--source", p, "--out", str(tmp_path / "nowhere")]) == 2


# ---------------------------------------------------------------- sample
class Clk:
    t = 0.0

    def __call__(self):
        return self.t


DCLK = 0x420


def test_object_limit_stops_at_next_header():
    from reblox.engine.sample import WINDOW, object_limit
    lo, hi, S, addr = 0x7FF600000000, 0x7FF600100000, 0x10, 0x1DA00300000
    buf = bytearray(WINDOW)
    struct.pack_into("<QQ", buf, 0, lo + 0x100, 0)
    struct.pack_into("<Q", buf, S, addr)
    struct.pack_into("<Q", buf, 0x200, lo + 0x200)          # vtable-shaped, no self pointer: not a header
    struct.pack_into("<Q", buf, 0x5a0, lo + 0x140)
    struct.pack_into("<Q", buf, 0x5a0 + S, addr + 0x5a0)     # next object
    assert object_limit(bytes(buf), addr, S, lo, hi, WINDOW) == 0x5a0
    assert object_limit(bytes(WINDOW), addr, S, lo, hi, 0x800) == 0x800


def test_sample_shapes_for_moving_part(world):
    import math

    from reblox.engine.sample import build_report, sample_engine
    from reblox.engine.tree import acquire, describe
    src, b, info = E.build_world(folders=2, per_folder=25, decoys=10)
    d = calibrate(src, set(SERVICES), min_nodes=50)
    assert d["ok"], d["reason"]
    rd, w, _r = acquire(src, d, 10000)
    classes, _n = describe(rd, w, d)
    by = {}
    for a, c in zip(w.addrs, classes):
        by.setdefault(c, []).append(a)
    from reblox.engine.scan import main_module_range
    lo, hi, _, _ = main_module_range(src)
    clk, n = Clk(), [0]

    def sleep(dt):
        clk.t += dt
        n[0] += 1
        for i, (a, prim) in enumerate(b.prims.items()):
            x = 3 * math.sin(2 * math.pi * 0.5 * clk.t) + i
            for k in (E.K1, E.K2):
                src.heap[prim + k - E.HEAP + 36:prim + k - E.HEAP + 40] = struct.pack("<f", x)
            src.heap[a - E.HEAP + E.CNT:a - E.HEAP + E.CNT + 4] = struct.pack("<i", n[0])
            src.heap[a - E.HEAP + E.FLT:a - E.HEAP + E.FLT + 4] = struct.pack("<f", x)
            # a float64 clock past the first 0x400 bytes: one f64 field, halves not ranked
            src.heap[a - E.HEAP + DCLK:a - E.HEAP + DCLK + 8] = struct.pack("<d", 5000.0 + clk.t)
        # a pointer-shaped pair that changes: must be masked, never ranked
        for a in b.prims:
            src.heap[a - E.HEAP + 0x300:a - E.HEAP + 0x308] = struct.pack("<Q", E.HEAP + 0x10000 * n[0])

    for a in b.prims:
        src.heap[a - E.HEAP + DCLK:a - E.HEAP + DCLK + 8] = struct.pack("<d", 5000.0)
    tg, run = sample_engine(src, d, by, ["Part", "Folder"], per_class=4, duration=10, hz=10, lo=lo, hi=hi,
                            clock=clk, sleep=sleep)
    rep = build_report(tg, ["Part", "Folder"], {c: len(by[c]) for c in ["Part", "Folder"]})
    assert run["ticks"] >= 95
    p = rep["Part"]
    assert p["instances_read"] == 4
    assert {x["k"] for x in p["transform"]} == {f"+0x{E.K1:x}", f"+0x{E.K2:x}"}
    assert all(x["pos_shape"] == "oscillating" and x["pos_moved"] == 4 for x in p["transform"])
    f = {x["field"]: x for x in p["fields"]}
    assert f[f"+0x{E.CNT:03x} i32"]["shape"] == "counter"
    assert f[f"+0x{E.FLT:03x} f32"]["shape"] == "oscillating"
    assert not any(k.startswith("+0x300") or k.startswith("+0x304") for k in f)
    assert f[f"+0x{DCLK:03x} f64"]["shape"] == "clock"
    assert abs(f[f"+0x{DCLK:03x} f64"]["slope"] - 1.0) < 1e-6
    assert not any(k.startswith(f"+0x{DCLK:03x} f32") or k.startswith(f"+0x{DCLK + 4:03x}") for k in f)
    assert p["pointer_masked_slots"] >= 2
    assert p["score"] >= 1.0
    fo = rep["Folder"]
    assert fo["fields"] == [] and fo["transform"] == [] and fo["score"] == 0.0


def test_cli_sample_no_addresses(dump, tmp_path):
    p, chunks, _ = dump
    out = str(tmp_path)
    assert main(["engine", "calibrate", "--source", p, "--chunks", chunks, "--out", out]) == 0
    assert main(["engine", "sample", "--source", p, "--out", out, "--duration", "0.3", "--hz", "20",
                 "--class", "Part", "Folder", "--per-class", "2", "--raw"]) == 0
    sj = open(os.path.join(out, "engine", "sample.json")).read()
    doc = json.loads(sj)
    assert doc["ranking"] and set(doc["classes"]) == {"Part", "Folder"}
    assert "alice_acct" not in sj
    raw = open(os.path.join(out, "engine", "raw", "Part.jsonl")).read()
    first = json.loads(raw.splitlines()[0])
    assert "b0" in first and first["tf"][0]["k"].startswith("+0x")
    import re
    assert not re.search(r"1da0|1DA0|7ff6", sj + raw, re.I)
    assert main(["engine", "sample", "--source", p, "--out", out, "--class", "Nope"]) == 2
