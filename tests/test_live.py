import json
import math
import struct

import pytest

from reblox.bytecode.chunks import ChunkInfo
from reblox.cli import main
from reblox.graph.instances import discover_classes
from reblox.graph.layout import DEFAULT_PROFILE as L
from reblox.graph.tables import write_rows
from reblox.proc.source import DumpFile, MemorySource
from reblox.trace.live import label_classes, rank, run_live
from synth.heap import Heap, Vec3

HZ, DUR = 10.0, 10.0


class Mutable(MemorySource):
    def __init__(self, heap):
        self.h = heap

    def regions(self):
        return [(self.h.base, len(self.h.buf), 4, 0x20000)]

    def read(self, addr, n):
        o = addr - self.h.base
        if o < 0 or o + n > len(self.h.buf):
            return None
        return bytes(self.h.buf[o:o + n])


class Clk:
    t = 0.0

    def __call__(self):
        return self.t


def setf(h, tab, idx, v):
    o = tab.nodes + idx * L.node_size + L.node_value_off - h.base
    if isinstance(v, tuple):
        struct.pack_into("<3f", h.buf, o, *v)
    else:
        struct.pack_into("<d", h.buf, o, v)


def world(tmp_path):
    h = Heap()
    A = [h.table({"a_hp": 100.0, "a_max": 100.0, "a_on": True}) for _ in range(5)]
    B = [h.table({"b_now": 0.0, "b_k": 7.0, "b_z": 1.0}) for _ in range(5)]
    C = [h.table({"c_wob": 0.0, "c_pos": Vec3(0.0, 0.0, 0.0), "c_id": float(i), "c_name": "x"}) for i in range(5)]
    src = Mutable(h)
    classes, members = discover_classes(src, L, min_count=3, return_members=True)
    g = tmp_path / "graph"
    (g / "tables").mkdir(parents=True)
    (g / "classes.json").write_text(json.dumps(classes))
    for cid, lst in members.items():
        write_rows(str(g / "tables" / f"{cid}.jsonl"), lst, {"class": cid})
    ids = {next(k for k in c["keys"] if k[0] in "abc")[0]: cid for cid, c in classes.items()}
    return h, src, A, B, C, str(g), ids


def run(tmp_path, kill=None, **kw):
    h, src, A, B, C, g, ids = world(tmp_path)
    clk, step = Clk(), [0]

    def sleep(dt):
        clk.t += dt
        step[0] += 1
        t = clk.t
        for i, b in enumerate(B):
            setf(h, b, 0, t)
        for i, c in enumerate(C):
            setf(h, c, 0, 5 * math.sin(2 * math.pi * t / 2.0 + i))
            setf(h, c, 1, (t * 7.3 + i, 0.0, 0.0))
        if kill and t >= kill[0]:
            h.buf[kill[1](C).addr - h.base + L.table_tag_off] = 0   # header no longer a table

    cls, run_ = run_live(src, L, g, DUR, HZ, 4, None, clock=clk, sleep=sleep, **kw)
    return cls, run_, ids


def test_shapes_ranking(tmp_path):
    cls, run_, ids = run(tmp_path)
    assert run_["ticks"] == int(DUR * HZ)
    a, b, c = cls[ids["a"]], cls[ids["b"]], cls[ids["c"]]
    assert {f["shape"] for f in a["fields"].values()} == {"constant"}
    assert a["frac_changing"] == 0 and a["changing_fields"] == {}
    assert b["fields"]["b_now"]["shape"] == "clock" and abs(b["fields"]["b_now"]["slope"] - 1.0) < 0.01
    assert b["fields"]["b_k"]["shape"] == "constant"
    assert b["changing_fields"] == {"b_now": "clock"} and b["frac_changing"] == 1.0
    assert c["fields"]["c_wob"]["shape"] == "oscillating"
    assert c["fields"]["c_pos"]["shape"] == "monotonic" and c["fields"]["c_pos"]["kind"] == "vector"
    assert c["fields"]["c_pos"]["components"] == ["monotonic", "constant", "constant"]
    assert c["fields"]["c_id"]["shape"] == "constant"
    assert "c_name" not in c["fields"]                      # strings are not sampled
    assert c["instances_read"] == 4 and c["churn"] == 0
    assert rank(cls) == [ids["c"], ids["b"], ids["a"]]
    assert c["score"] > b["score"] > a["score"] == 0.0


def test_churn_counted(tmp_path):
    cls, run_, ids = run(tmp_path, kill=(5.0, lambda C: C[1]))
    c = cls[ids["c"]]
    assert c["churn"] == 1 and c["instances_read"] == 4
    assert cls[ids["a"]]["churn"] == 0 and cls[ids["b"]]["churn"] == 0
    assert c["score"] > cls[ids["b"]]["score"]


def test_raw_and_chunk_labels(tmp_path):
    cls, _, ids = run(tmp_path, raw_dir=str(tmp_path / "raw"))
    lines = (tmp_path / "raw" / f"{ids['c']}.jsonl").read_text().splitlines()
    assert len(lines) == 4 * int(DUR * HZ) and "t" in json.loads(lines[0])
    infos = [ChunkInfo(addr=1, version=6, n_strings=3, strings=["a_hp", "a_max", "b_now"], header_hash="g"),
             ChunkInfo(addr=2, version=6, n_strings=3, strings=["c_wob", "c_pos", "Roact"], header_hash="e"),
             ChunkInfo(addr=3, version=6, n_strings=2, strings=["c_id", "a_on"], header_hash="e2")]
    (tmp_path / "ch").mkdir()
    (tmp_path / "ch" / "chunks.jsonl").write_text("\n".join(json.dumps(i.to_json()) for i in infos))
    (tmp_path / "ch" / "classify.json").write_text(json.dumps(
        {"g": {"bucket": "game"}, "e": {"bucket": "engine"}, "e2": {"bucket": "game"}}))
    label_classes(cls, str(tmp_path / "ch"))
    assert cls[ids["a"]]["label"] == "game" and cls[ids["a"]]["label_counts"]["game_only"] == 3
    assert cls[ids["c"]]["label"] == "engine"
    assert cls[ids["b"]]["label"] == "game"      # b_now only


def _dump(tmp_path):
    h, src, *_ = world(tmp_path)
    p = tmp_path / "d.dump"
    DumpFile.write(str(p), h.build())
    return str(p)


def test_cli_refuses_unchecked_then_runs(tmp_path, capsys):
    d = _dump(tmp_path)
    o = str(tmp_path / "o")
    assert main(["calibrate", "--source", d, "--out", o]) == 0
    assert main(["graph", "instances", "--discover", "--source", d, "--out", o, "--allow-unchecked"]) == 0
    capsys.readouterr()
    base = ["discover", "live", "--source", d, "--out", o, "--duration", "0.3", "--hz", "20"]
    assert main(base) == 2
    assert "truth_checked=false" in capsys.readouterr().err
    assert main([*base, "--allow-unchecked"]) == 0
    out = capsys.readouterr().out
    assert "score" in out
    doc = json.load(open(o + "/live.json"))
    assert doc["calibration"]["truth_checked"] is False and doc["n_classes"] == 3
    assert all(c["score"] == 0 for c in doc["classes"].values())
    assert "score_definition" in doc and doc["params"]["per_class"] == 4
    assert main([*base, "--allow-unchecked", "--max-classes", "1"]) == 0
    assert json.load(open(o + "/live.json"))["n_classes"] == 1


@pytest.mark.parametrize("extra", [["--duration", "0"], ["--hz", "-1"], ["--per-class", "0"]])
def test_cli_bad_inputs(tmp_path, extra):
    d = _dump(tmp_path)
    assert main(["discover", "live", "--source", d, "--out", str(tmp_path / "o"), *extra,
                 "--unsafe-default-layout"]) == 2
    assert main(["discover", "live", "--source", d, "--out", str(tmp_path / "nograph"),
                 "--unsafe-default-layout"]) == 2
