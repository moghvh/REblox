"""Calibration gate, calibrated-profile use, graph addresses, sample --from-graph, decode and
partial-read robustness, decompile auto mode."""
import json
import struct
import subprocess
import types

import pytest

from reblox.bytecode import decompile as D
from reblox.bytecode.chunks import ChunkInfo
from reblox.cli import main
from reblox.graph.layout import (CANDIDATE_PROFILES, DEFAULT_PROFILE, CalibrationError, calibrate,
                                     iter_chunks, load_calibration, read_string)
from reblox.graph.strings import find_strings
from reblox.graph.tables import decode_table, iter_range_chunks, iter_table_headers
from reblox.proc.source import BytesSource, DumpFile, MemorySource, readable_runs
from reblox.trace.sample import tables_from_graph
from synth.heap import BASE, Heap, Vec3

ALT = CANDIDATE_PROFILES[3]  # node pointer at header +24: not the default


def _dump(tmp_path, name="d.dump", layout=DEFAULT_PROFILE, n=6):
    h = Heap(layout=layout)
    for i in range(n):
        h.table({"alpha": float(i), "beta": float(i), "gamma": "x", "delta": True})
    p = tmp_path / name
    DumpFile.write(str(p), h.build())
    return str(p)


def _cal(tmp_path, dump, out="o", extra=()):
    o = str(tmp_path / out)
    rc = main(["calibrate", "--source", dump, "--out", o, *extra])
    return o, rc


# ---- calibration gate -------------------------------------------------
@pytest.mark.parametrize("cmd", [["graph", "strings"], ["graph", "tables", "--keys", "alpha,beta"],
                                 ["graph", "instances", "--discover"],
                                 ["sample", "--table", "0x10", "--field", "a"]])
def test_gate_refuses_missing(tmp_path, capsys, cmd):
    d = _dump(tmp_path)
    assert main([*cmd, "--source", d]) == 2
    assert "no calibration" in capsys.readouterr().err


def test_gate_refuses_failed_calibration(tmp_path, capsys):
    h = Heap()  # no tables: calibrate fails and records ok=false
    d = tmp_path / "e.dump"
    DumpFile.write(str(d), h.build())
    o, rc = _cal(tmp_path, str(d))
    assert rc == 1
    assert main(["graph", "tables", "--source", str(d), "--keys", "a", "--out", o]) == 2
    assert "ok=false" in capsys.readouterr().err
    with pytest.raises(CalibrationError):
        load_calibration(o + "/graph/calibration.json")


def test_gate_refuses_mismatched_source(tmp_path, capsys):
    a, b = _dump(tmp_path, "a.dump"), _dump(tmp_path, "b.dump", n=7)
    o, rc = _cal(tmp_path, a)
    assert rc == 0
    capsys.readouterr()
    assert main(["graph", "tables", "--source", a, "--keys", "alpha,beta", "--out", o, "--allow-unchecked"]) == 0
    assert main(["graph", "tables", "--source", b, "--keys", "alpha,beta", "--out", o, "--allow-unchecked"]) == 2
    assert "does not match" in capsys.readouterr().err
    cal = json.load(open(o + "/graph/calibration.json"))
    assert cal["source"]["kind"] == "dump" and cal["source"]["dump_sha"]


def test_gate_live_identity_mismatch():
    from reblox.graph.layout import identity_mismatch
    rec = {"kind": "live", "pid": 10, "process_start": 5}
    assert identity_mismatch(rec, {"kind": "live", "pid": 10, "process_start": 5}) is None
    assert "pid" in identity_mismatch(rec, {"kind": "live", "pid": 11, "process_start": 5})
    assert "start" in identity_mismatch(rec, {"kind": "live", "pid": 10, "process_start": 6})


def test_unsafe_escape_hatch_warns(tmp_path, capsys):
    d = _dump(tmp_path)
    assert main(["graph", "tables", "--source", d, "--keys", "alpha,beta", "--unsafe-default-layout",
                 "--json"]) == 0
    cap = capsys.readouterr()
    assert "UNCALIBRATED" in cap.err and json.loads(cap.out)["count"] == 6


def test_unchecked_refused_without_flag_accepted_with_flag(tmp_path, capsys):
    d = _dump(tmp_path)
    o, _ = _cal(tmp_path, d)
    capsys.readouterr()
    args = ["graph", "tables", "--source", d, "--keys", "alpha,beta", "--out", o]
    assert main(args) == 2
    assert "truth_checked=false" in capsys.readouterr().err
    assert main([*args, "--allow-unchecked"]) == 0
    assert "truth_checked=false" in capsys.readouterr().err   # still warns
    # calibrations written before truth_checked existed: missing key == false
    p = o + "/graph/calibration.json"
    doc = json.load(open(p))
    doc.pop("truth_checked")
    json.dump(doc, open(p, "w"))
    assert main(args) == 2
    assert main([*args, "--allow-unchecked"]) == 0
    # truth_checked true: accepted without the flag
    capsys.readouterr()
    doc["truth_checked"] = True
    json.dump(doc, open(p, "w"))
    assert main(args) == 0
    assert "truth_checked" not in capsys.readouterr().err


def test_truth_unchecked_warns_and_truth_from_chunks(tmp_path, capsys):
    d = _dump(tmp_path)
    o, _ = _cal(tmp_path, d)
    assert json.load(open(o + "/graph/calibration.json"))["truth_checked"] is False
    capsys.readouterr()
    main(["graph", "tables", "--source", d, "--keys", "alpha,beta", "--out", o, "--allow-unchecked"])
    assert "truth_checked=false" in capsys.readouterr().err
    # ground truth from a chunks.jsonl
    ci = ChunkInfo(addr=0x1000, version=6, n_strings=5, strings=["alpha", "beta", "gamma", "delta", "print"])
    cj = tmp_path / "chunks.jsonl"
    cj.write_text(json.dumps(ci.to_json()) + "\n")
    o2, rc = _cal(tmp_path, d, "o2", ["--truth-from-chunks", str(cj)])
    assert rc == 0
    cal = json.load(open(o2 + "/graph/calibration.json"))
    assert cal["truth_checked"] is True and cal["truth_mode"] == "precision"
    capsys.readouterr()
    main(["graph", "tables", "--source", d, "--keys", "alpha,beta", "--out", o2])
    assert "truth_checked" not in capsys.readouterr().err
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "chunks.jsonl").write_text(json.dumps(
        ChunkInfo(addr=1, version=6, n_strings=2, strings=["zzz1", "zzz2"]).to_json()) + "\n")
    _o3, rc = _cal(tmp_path, d, "o3", ["--truth-from-chunks", str(bad)])
    assert rc == 1


def test_calibrated_non_default_profile_is_used(tmp_path, capsys):
    d = _dump(tmp_path, layout=ALT)
    o, rc = _cal(tmp_path, d)
    assert rc == 0
    assert load_calibration(o + "/graph/calibration.json") == ALT
    capsys.readouterr()
    for cmd, key in ((["graph", "tables", "--keys", "alpha,beta"], "count"),
                     (["graph", "instances", "--discover", "--min-count", "3"], "classes")):
        assert main([*cmd, "--source", d, "--out", o, "--allow-unchecked", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)[key] >= 1
    assert main(["graph", "strings", "--source", d, "--out", o, "--allow-unchecked", "--names-file", _names(tmp_path)]) == 0
    # the default layout cannot see these tables at all
    assert main(["graph", "tables", "--source", d, "--keys", "alpha,beta", "--unsafe-default-layout",
                 "--json"]) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["count"] == 0


def _names(tmp_path):
    p = tmp_path / "names.txt"
    p.write_text("alpha\nbeta\n")
    return str(p)


def test_array_only_tables_do_not_sink_ratio():
    h = Heap()
    for i in range(6):
        h.table({"alpha": float(i), "beta": 1.0})
    for _ in range(100):
        h.table({})  # valid headers, no string-keyed nodes
    r = calibrate(h.build(), CANDIDATE_PROFILES)
    assert r.ok and r.stats[0]["valid_ratio"] == 1.0 and r.stats[0]["array_only"] == 100


def test_calibrate_samples_across_regions():
    # first region holds only junk-free empty tables; real tables live in a far region
    h1 = Heap()
    for _ in range(300):
        h1.table({})
    h2 = Heap(base=0x2DA00200000)
    for i in range(40):
        h2.table({"alpha": float(i), "beta": 1.0})
    src = h1.build()
    src._blocks.update(h2.build()._blocks)
    src._bases = sorted(src._blocks)
    r = calibrate(src, CANDIDATE_PROFILES, sample=40)
    assert r.ok and r.stats[0]["valid"] >= 3


# ---- addresses + sample --from-graph ---------------------------------
def test_graph_rows_have_addr_and_sample_from_graph(tmp_path, capsys):
    h = Heap()
    refs = [h.table({"elapsed": float(i), "_lastPosition": Vec3(1.0, 2.0 * i, 0.0), "id": float(i)})
            for i in range(4)]
    h.table({"other": 1.0, "thing": 2.0})
    d = tmp_path / "h.dump"
    DumpFile.write(str(d), h.build())
    o, _ = _cal(tmp_path, str(d))
    capsys.readouterr()
    assert main(["graph", "tables", "--source", str(d), "--keys", "elapsed,id", "--out", o, "--allow-unchecked"]) == 0
    q = o + "/graph/tables/query.jsonl"
    lines = [json.loads(l) for l in open(q)]
    assert lines[0]["kind"] == "graph_header" and lines[0]["volatile"] is True and "captured_at" in lines[0]
    assert sorted(int(r["addr"], 16) for r in lines[1:]) == sorted(r.addr for r in refs)
    assert lines[1]["fields"]["elapsed"] in (0.0, 1.0, 2.0, 3.0)

    assert len(tables_from_graph(q)) == 4
    assert len(tables_from_graph(q, limit=2)) == 2
    assert tables_from_graph(q, where={"id": 2.0}) == [refs[2].addr]

    tr = str(tmp_path / "tr.jsonl")
    capsys.readouterr()
    assert main(["sample", "--source", str(d), "--out", tr, "--allow-unchecked", "--calibration", o + "/graph/calibration.json",
                 "--from-graph", q, "--where", "id=2", "--field", "pos=_lastPosition", "--hz", "200",
                 "--duration", "0.05", "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert res["n"] > 0
    head = json.loads(open(tr).readline())
    assert head["layout_calibrated"] is True
    # several tables -> sample_many, one trace file per table
    assert main(["sample", "--source", str(d), "--out", tr, "--allow-unchecked", "--calibration", o + "/graph/calibration.json",
                 "--from-graph", q, "--limit", "3", "--field", "pos=_lastPosition", "--hz", "200",
                 "--duration", "0.05", "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert len(res["traces"]) == 3 and all(t["n"] > 0 for t in res["traces"])


def test_instances_class_rows_and_sample_class(tmp_path, capsys):
    d = _dump(tmp_path)
    o, _ = _cal(tmp_path, d)
    capsys.readouterr()
    assert main(["graph", "instances", "--source", d, "--discover", "--out", o, "--allow-unchecked", "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    cid, addrs = next(iter(res["addresses"].items()))
    assert len(addrs) == 6 and res["volatile"] is True
    got = tables_from_graph(o + "/graph", cls=cid)
    assert sorted(hex(a) for a in got) == sorted(addrs)
    with pytest.raises(ValueError):
        tables_from_graph(o + "/graph/tables/" + cid + ".jsonl", cls="nope")


# ---- decode robustness ------------------------------------------------
def test_utf8_empty_and_unresolved_strings():
    h = Heap()
    s_ok = h.string("héllo 日本")
    s_empty = h.string("")
    s_bad = h.string("abc")
    h.put(s_bad + DEFAULT_PROFILE.string_data_off, b"\xff\xfe\xfd")
    src_probe = h.build()
    assert read_string(src_probe, s_ok, maxlen=64) == "héllo 日本"
    assert read_string(src_probe, s_empty) == ""
    assert read_string(src_probe, s_bad) is None
    h2 = Heap()
    long = "x" * 5000
    assert read_string((lambda: (h2.string(long), h2.build())[1])(), h2.string(long), maxlen=4096) is None
    h3 = Heap()
    bad = h3.string("abc")
    t = h3.table({"k": "naïve\nline", "e": "", "b": "q", "n": 1.0, "name": "日本"})
    h3.put(h3.string("q") + DEFAULT_PROFILE.string_data_off, b"\xc3")  # truncated sequence
    src = h3.build()
    d = decode_table(src, t.addr)
    assert d["k"] == "naïve\nline" and d["e"] == "" and d["n"] == 1.0 and d["name"] == "日本"
    assert d["b"] == {"unresolved": "string"}


def test_value_kinds_and_empty_table():
    h = Heap()
    t = h.table({"f": 1.0, "u": 1.0, "z": 1.0, "w": 2.0})
    L = DEFAULT_PROFILE
    h.put(t.nodes + 0 * L.node_size + L.node_vtag_off, struct.pack("<i", L.vt_function))
    h.put(t.nodes + 1 * L.node_size + L.node_vtag_off, struct.pack("<i", L.vt_userdata))
    h.put(t.nodes + 2 * L.node_size + L.node_vtag_off, struct.pack("<i", L.vt_nil))
    e = h.table({})
    src = h.build()
    assert decode_table(src, t.addr) == {"f": {"type": "function"}, "u": {"type": "userdata"}, "w": 2.0}
    assert decode_table(src, e.addr) == {}
    assert decode_table(src, 0x1234) is None


def test_ptr_window_and_lsizenode_limits():
    L = DEFAULT_PROFILE
    assert L.ptr_min == 0x10000 and L.max_lsizenode == 24
    h = Heap(base=0x20000)  # low heap: previously rejected by the 0x10000000000 lower bound
    for i in range(4):
        h.table({"alpha": float(i), "beta": 2.0})
    assert len(list(iter_table_headers(h.build()))) == 4


# ---- partial reads ----------------------------------------------------
class HoleSource(MemorySource):
    """Delegates to a source but fails any read touching a hole range."""

    def __init__(self, inner, holes):
        self.inner, self.holes = inner, holes

    def regions(self):
        return self.inner.regions()

    def read(self, addr, n):
        for a, b in self.holes:
            if addr < b and addr + n > a:
                return None
        return self.inner.read(addr, n)


def _holey():
    h = Heap()
    h.table({"alpha": 1.0, "beta": 2.0})
    pad = (-(h.base + len(h.buf))) % 4096
    h.alloc(pad + 4096 + 4096)  # skip to a page boundary, then a whole page to blank out
    hole_start = h.base + (len(h.buf) - 4096)
    h.table({"gamma": 1.0, "delta": 2.0})
    return h, HoleSource(h.build(), [(hole_start, hole_start + 4096)])


def test_pagewise_fallback_iter_chunks_and_scan():
    h, src = _holey()
    chunks = list(iter_chunks(src))
    assert len(chunks) >= 2  # both sides of the hole survive
    assert len(list(iter_table_headers(src))) == 2
    assert list(src.scan(b"gamma\0"))
    assert [b for b, _ in src.iter_readable()]
    runs = readable_runs(src, h.base, len(h.buf))
    assert len(runs) == 2 and sum(len(r) for _, r in runs) == len(h.buf) - 4096


def test_dump_and_bytes_sources_unchanged(tmp_path):
    h, _ = _holey()
    s = h.build()
    p = tmp_path / "x.dump"
    DumpFile.write(str(p), s)
    for src in (s, DumpFile(str(p))):
        assert len(list(iter_table_headers(src))) == 2
        assert readable_runs(src, h.base, len(h.buf)) == [(h.base, bytes(h.buf))]


# ---- decompile --------------------------------------------------------
def _fake_decompile(data, encoded=None):
    if data == b"broken" or (data == b"raw only" and encoded):
        raise ValueError("bad opcode 7")
    return f"-- {encoded}\n"


def _folder(tmp_path, monkeypatch, **chunks):
    (tmp_path / "chunks").mkdir()
    for name, data in chunks.items():
        (tmp_path / "chunks" / f"{name}.luac").write_bytes(data)
    monkeypatch.setattr(D, "decompile", _fake_decompile)
    return str(tmp_path / "chunks")


def test_decompile_folder_reports_what_failed(tmp_path, monkeypatch):
    chunks = _folder(tmp_path, monkeypatch, good=b"x", raw=b"raw only", bad=b"broken")
    res = D.decompile_all(chunks, str(tmp_path))
    assert res["good"] == res["raw"] == {"ok": True}
    assert res["bad"] == {"ok": False, "size": 6, "error": "6 B chunk: ValueError: bad opcode 7"}
    assert (tmp_path / "src" / "raw.luau").read_text() == "-- None\n" and not (tmp_path / "src" / "bad.luau").exists()
    assert D.decompile_all(chunks, str(tmp_path), mode="encoded")["raw"]["ok"] is False


def test_decompile_cli_flags(tmp_path, monkeypatch, capsys):
    _folder(tmp_path, monkeypatch, raw=b"raw only")
    assert main(["decompile", "--out", str(tmp_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"raw": {"ok": True}}
    assert main(["decompile", "--out", str(tmp_path), "--encoded"]) == 1
    assert main(["decompile", "--out", str(tmp_path), "--raw", "--json"]) == 0
    with pytest.raises(SystemExit):
        main(["decompile", "--out", str(tmp_path), "--raw", "--encoded"])


def test_pagewise_fallback_keeps_objects_straddling_a_chunk_end():
    base, end = 0x10000000, 16 << 20

    class Holey(BytesSource):
        def read(self, addr, n):
            if addr < base + 8192 and addr + n > base + 4096:
                return None
            return super().read(addr, n)

    heap = bytearray(end + 8192)
    obj = end - 24                      # the header ends one chunk, the characters begin the next
    heap[obj] = DEFAULT_PROFILE.tag_string
    struct.pack_into("<I", heap, obj + DEFAULT_PROFILE.string_len_off, 8)
    heap[obj + 24:obj + 32] = b"Boundary"
    src = Holey({base: bytes(heap)})
    names = ["Boundary"] + [f"zz{i}xx" for i in range(7)]
    assert find_strings(src, names)["Boundary"] == find_strings(src, ["Boundary"])["Boundary"] == [base + obj]
    assert find_strings(src, None)["Boundary"] == [base + obj]
    for a, d, ns in iter_range_chunks(src, [(base, len(heap))], overlap=48):
        if a <= base + obj < a + ns:
            assert d[base + obj - a:][:33] == bytes(heap[obj:obj + 33])
            break
    else:
        raise AssertionError("the object's start was not yielded")
