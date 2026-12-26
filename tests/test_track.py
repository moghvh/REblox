"""Live tracker on synthetic heaps (no Roblox needed)."""
import json
import math
import os
import struct

import pytest

from reblox.cli import main
from reblox.proc.source import DumpFile, MemorySource
from reblox.trace.bundle import read_trace
from reblox.trace.track import Finder, Tracker
from reblox.verify.build import build_cases
from synth.heap import Heap, Vec3

DT = 1 / 60
CLASS = ["elapsed", "_lastPosition", "origin", "projectileId", "lifetime", "speed", "a", "b", "c", "d"]
FIELDS = {"elapsed": "elapsed", "pos": "_lastPosition"}
STATIC = {"origin": "origin", "projectileId": "projectileId"}


class LiveHeap(MemorySource):
    """Mutable view of a Heap (page padded): reads see the current bytes, so tests can move objects."""
    PAD = 0x10000

    def __init__(self, heap: Heap):
        self.heap = heap
        self.extra: dict[int, bytearray] = {}

    def _blocks(self):
        return [(self.heap.base, self.heap.buf), *self.extra.items()]

    def regions(self):
        return [(b, -(-max(len(buf), 1) // self.PAD) * self.PAD, 4, 0x20000) for b, buf in self._blocks()]

    def read(self, addr, n):
        for base, buf in self._blocks():
            o = addr - base
            if 0 <= o and o + n <= -(-max(len(buf), 1) // self.PAD) * self.PAD:
                d = bytes(buf[o:o + n])
                return d + b"\0" * (n - len(d))
        return None

    def poke(self, addr, data):
        for base, buf in self._blocks():
            o = addr - base
            if 0 <= o and o + len(data) <= len(buf):
                buf[o:o + len(data)] = data
                return
        raise AssertionError("poke outside heap")


def proj_fields(pid, origin=(5000.0, 4000.0, 0.0)):
    return {"elapsed": 0.0, "_lastPosition": Vec3(*origin), "origin": Vec3(*origin),
            "projectileId": float(pid), "lifetime": 0.5, "speed": 300.0,
            "a": 1.0, "b": 2.0, "c": True, "d": 4.0}


def make_world(n=3, decoys=True):
    h = Heap()
    if decoys:
        h.table({k: 1.0 for k in CLASS if k != "speed"})            # missing one key
        h.table({"x": 1.0, "y": 2.0})
    tabs = [h.table(proj_fields(i)) for i in range(n)]
    return h, tabs, LiveHeap(h)


def slot(src, tbl, key):
    """Offset of `key`'s node in the table's node array (insertion order == node index)."""
    keys = list(proj_fields(0))
    return tbl.nodes + keys.index(key) * 32


def advance(src, tbl, e, angle=0.0, speed=300.0, origin=(5000.0, 4000.0, 0.0)):
    src.poke(slot(src, tbl, "elapsed"), struct.pack("<d", e))
    src.poke(slot(src, tbl, "_lastPosition"),
             struct.pack("<3f", origin[0] + math.cos(angle) * speed * e,
                         origin[1] + math.sin(angle) * speed * e, 0.0))


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def make_tracker(src, tmp_path, clock, **kw):
    kw.setdefault("class_size", len(CLASS))
    kw.setdefault("min_samples", 10)
    kw.setdefault("probe_slices", 1)
    kw.setdefault("origin_static", "origin")
    return Tracker(src, __import__("reblox.graph.layout", fromlist=["x"]).DEFAULT_PROFILE,
                   str(tmp_path / "tr"), ["lifetime", "speed"], FIELDS, "elapsed", STATIC, clock=clock,
                   sleep=lambda s: None, **kw)


def run_life(tr, src, tbl, clock, frames, angle=0.0, start=0, origin=(5000.0, 4000.0, 0.0)):
    for i in range(start, start + frames):
        advance(src, tbl, i * DT, angle, origin=origin)
        clock.t += DT
        tr.poll()


def test_full_scan_finds_only_the_class_and_hot_scan_finds_new_tables():
    h, tabs, src = make_world(3)
    from reblox.graph.layout import DEFAULT_PROFILE
    f = Finder(src, DEFAULT_PROFILE, CLASS, "elapsed", class_size=len(CLASS))
    found = f.full_scan()
    assert sorted(i.nptr for i in found) == sorted(t.nodes for t in tabs)
    assert f.lsz_set == {4}
    assert f.hot_scan() == []                       # nothing new
    late = h.table(proj_fields(99))                 # allocated next to the known ones
    assert [i.nptr for i in f.hot_scan()] == [late.nodes]
    far = 0x7000_0000_0000
    h2 = Heap(base=far)
    far_tab = h2.table(proj_fields(100))
    # a table in memory the finder has never seen is only found by a full scan
    src.extra[far] = bytearray(h2.buf)
    f2 = Finder(src, DEFAULT_PROFILE, CLASS, "elapsed", class_size=len(CLASS), block=0x1000)
    f2.full_scan()
    assert far_tab.nodes in f2.known
    assert f2.hot_scan() == []


def test_hot_scan_reads_only_hot_blocks():
    h, tabs, src = make_world(3)
    from reblox.graph.layout import DEFAULT_PROFILE
    f = Finder(src, DEFAULT_PROFILE, CLASS, "elapsed", class_size=len(CLASS))
    f.full_scan()
    far = 0x7000_0000_0000
    h2 = Heap(base=far)
    far_tab = h2.table(proj_fields(100))
    src.extra[far] = bytearray(h2.buf)
    reads = []
    orig = src.read
    src.read = lambda a, n: (reads.append(a), orig(a, n))[1]
    f.hot_scan()
    assert reads and not [a for a in reads if a >= far - 0x100000]
    assert far_tab.nodes not in f.known
    src.read = orig
    assert [i.nptr for i in f.full_scan()] == [far_tab.nodes]


def test_lifecycle_stall_then_reuse_gives_two_traces(tmp_path):
    h, tabs, src = make_world(3)
    clock = FakeClock()
    tr = make_tracker(src, tmp_path, clock, stall_time=0.1)
    assert tr.full_scan() == 3
    tr.poll()                                      # baselines
    run_life(tr, src, tabs[1], clock, 30, angle=0.5)
    assert len(tr.traces) == 0                     # still active
    for _ in range(40):                            # frozen: elapsed stops
        clock.t += DT
        tr.poll()
    assert [t["stop"] for t in tr.traces] == ["stalled"]
    assert tr.traces[0]["n"] >= 25
    run_life(tr, src, tabs[1], clock, 30, angle=1.0)   # pooled table recycled: elapsed reset to 0
    run_life(tr, src, tabs[1], clock, 3, angle=1.0, start=30)
    for _ in range(40):
        clock.t += DT
        tr.poll()
    assert len(tr.traces) == 2 and tr.counts["lives"] == 2
    hdr, rows = read_trace(os.path.join(tr.out_dir, tr.traces[0]["file"]))
    assert hdr["origin"] == [5000.0, 4000.0, 0.0] and hdr["static_consistent"] is True
    assert hdr["object"].startswith("trace.") and hdr["capture"]["torn_read_guard"] is True
    assert hdr["layout_calibrated"] is True and "addr" not in json.dumps(hdr)
    es = [r["elapsed"] for r in rows]
    assert es == sorted(es) and len(set(es)) == len(es)
    other = [t for t in tr.traces if t["file"] != tr.traces[0]["file"]][0]
    assert other["n"] >= 25


def test_origin_only_from_named_static(tmp_path):
    h, tabs, src = make_world(1)
    clock = FakeClock()
    tr = make_tracker(src, tmp_path, clock, stall_time=0.1, origin_static=None)
    tr.full_scan()
    tr.poll()
    run_life(tr, src, tabs[0], clock, 30)
    for _ in range(40):
        clock.t += DT
        tr.poll()
    hdr, _rows = read_trace(os.path.join(tr.out_dir, tr.traces[0]["file"]))
    assert "origin" not in hdr and "origin" in hdr["static"]
    with pytest.raises(ValueError):
        make_tracker(src, tmp_path, clock, origin_static="nope")


def test_elapsed_reset_ends_a_life_and_next_life_starts(tmp_path):
    h, tabs, src = make_world(2)
    clock = FakeClock()
    tr = make_tracker(src, tmp_path, clock, stall_time=0.1)
    tr.full_scan()
    tr.poll()
    run_life(tr, src, tabs[0], clock, 30)
    run_life(tr, src, tabs[0], clock, 30)          # reset to 0 without any freeze in between
    for _ in range(30):
        clock.t += DT
        tr.poll()
    assert [t["stop"] for t in tr.traces][0] == "elapsed_reset"
    assert len(tr.traces) == 2


def test_short_lives_are_dropped_not_written(tmp_path):
    h, tabs, src = make_world(2)
    clock = FakeClock()
    tr = make_tracker(src, tmp_path, clock, stall_time=0.1)
    tr.full_scan()
    tr.poll()
    run_life(tr, src, tabs[0], clock, 4)
    for _ in range(30):
        clock.t += DT
        tr.poll()
    assert tr.traces == [] and tr.counts["short"] == 1
    assert not [f for f in os.listdir(tr.out_dir) if f.endswith(".jsonl")]


def test_recycled_array_is_dropped_and_rediscovered(tmp_path):
    h, tabs, src = make_world(2)
    clock = FakeClock()
    tr = make_tracker(src, tmp_path, clock)
    tr.full_scan()
    tr.poll()
    n0 = len(tr.tables)
    kp_at = slot(src, tabs[0], "elapsed") + 16
    saved = bytes(h.buf[kp_at - h.base:kp_at - h.base + 8])
    src.poke(kp_at, b"\0" * 8)                     # array reused for unrelated data
    tr.poll()
    assert len(tr.tables) == n0 - 1 and tr.counts["dropped_tables"] == 1
    src.poke(kp_at, saved)
    assert [i.nptr for i in tr.finder.hot_scan()] == [tabs[0].nodes]   # same array comes back via hot path


def test_array_keeps_being_sampled_after_its_header_is_freed(tmp_path):
    """Recycled node arrays outlive their header: sampling must not depend on the header."""
    h, tabs, src = make_world(2)
    clock = FakeClock()
    tr = make_tracker(src, tmp_path, clock, stall_time=0.1)
    tr.full_scan()
    tr.poll()
    src.poke(tabs[0].addr, b"\0" * 48)             # header gone, array still alive
    run_life(tr, src, tabs[0], clock, 25)
    for _ in range(30):
        clock.t += DT
        tr.poll()
    assert len(tr.traces) == 1 and tr.traces[0]["n"] >= 20


def test_new_table_found_by_hot_scan_is_tracked(tmp_path):
    h, tabs, src = make_world(1)
    clock = FakeClock()
    tr = make_tracker(src, tmp_path, clock, stall_time=0.1)
    tr.full_scan()
    tr.poll()
    late = h.table(proj_fields(7))
    assert tr.hot_scan() == 1
    tr.poll()                                      # merges + baselines
    run_life(tr, src, late, clock, 25)
    for _ in range(30):
        clock.t += DT
        tr.poll()
    assert len(tr.traces) == 1


def test_torn_array_is_rejected_by_guard(tmp_path):
    """A table whose array changes between the two guard reads never yields a sample."""
    h, tabs, src = make_world(1)
    clock = FakeClock()
    tr = make_tracker(src, tmp_path, clock, stall_time=0.1, give_up=5)
    tr.full_scan()
    tr.poll()
    nodes = tabs[0].nodes
    reads = {"n": 0}
    orig = src.read

    def torn(a, n):
        if a == nodes and n == 32 * 16:            # every guarded pair straddles a "write"
            reads["n"] += 1
            src.poke(slot(src, tabs[0], "_lastPosition"),
                     struct.pack("<3f", float(reads["n"]), 0.0, 0.0))
        return orig(a, n)
    src.read = torn
    for i in range(1, 12):
        src.poke(slot(src, tabs[0], "elapsed"), struct.pack("<d", i * DT))
        clock.t += DT
        tr.poll()
    assert reads["n"] > 0
    assert tr.traces == [] and tr.counts["short"] >= 1
    assert tr.stop_reasons.get("unreadable", 0) >= 1


def test_traces_feed_cases_build(tmp_path):
    h, tabs, src = make_world(8)
    clock = FakeClock()
    tr = make_tracker(src, tmp_path, clock, stall_time=0.1)
    tr.full_scan()
    tr.poll()
    for i, t in enumerate(tabs):
        ang = 0.3 * i
        o = (5000.0 + 10 * i, 4000.0 - 7 * i, 0.0)
        src.poke(slot(src, t, "origin"), struct.pack("<3f", *o))
        run_life(tr, src, t, clock, 32, angle=ang, origin=o)
        for _ in range(12):
            clock.t += DT
            tr.poll()
    assert len(tr.traces) == 8
    out = str(tmp_path / "cases")
    r = build_cases(tr.out_dir, out, heldout_frac=0.4, seed=1, pos_field="pos", t_field="elapsed")
    assert r["cases"] and r["spec"]["model"] == "linear"
    assert abs(r["spec"]["speed"] - 300.0) < 1.0


def test_summary_has_no_addresses(tmp_path):
    h, tabs, src = make_world(2)
    clock = FakeClock()
    tr = make_tracker(src, tmp_path, clock, stall_time=0.1)
    tr.full_scan()
    s = json.dumps(tr.summary())
    assert hex(tabs[0].addr) not in s and str(tabs[0].addr) not in s


def test_cli_track_refuses_without_calibration(tmp_path, capsys):
    h, tabs, src = make_world(2)
    p = tmp_path / "d.dump"
    DumpFile.write(str(p), h.build())
    rc = main(["track", "--source", str(p), "--fields", "elapsed=elapsed", "--elapsed-field", "elapsed",
               "--duration", "0.1", "--out", str(tmp_path / "o")])
    assert rc == 2
    assert "calibration" in capsys.readouterr().err


def test_cli_track_arg_validation(tmp_path):
    assert main(["track", "--source", "x", "--out", str(tmp_path)]) == 2
    assert main(["track", "--source", "x", "--fields", "e=elapsed", "--elapsed-field", "nope",
                 "--duration", "1", "--out", str(tmp_path)]) == 2


def test_cli_track_nonzero_when_nothing_matches_or_idle(tmp_path, capsys):
    h, tabs, src = make_world(2)
    p = tmp_path / "d.dump"
    DumpFile.write(str(p), h.build())
    base = ["track", "--source", str(p), "--unsafe-default-layout", "--fields", "elapsed=elapsed",
            "pos=_lastPosition", "--elapsed-field", "elapsed", "--duration", "0.2",
            "--out", str(tmp_path / "o"), "--full-every", "0", "--hot-every", "0"]
    assert main(base + ["--class-keys", "lifetime,speed", "--class-size", "10"]) == 1   # idle: tables, no life
    out = capsys.readouterr().out
    assert "none produced a trace" in out
    assert json.load(open(tmp_path / "o" / "track_summary.json"))["arrays_found"] == 2
    assert main(base + ["--class-keys", "noSuchKey"]) == 1
    assert "no table matched" in capsys.readouterr().out


def _sample_dump(tmp_path, rows):
    h = Heap()
    h.table({"elapsed": 0.0, "x": 1.0})
    p = tmp_path / "d.dump"
    DumpFile.write(str(p), h.build())
    g = tmp_path / "g.jsonl"
    g.write_text("\n".join([json.dumps({"kind": "graph_header", "n": len(rows)})] +
                           [json.dumps({"addr": a, "fields": {}}) for a in rows]) + "\n")
    return ["sample", "--source", str(p), "--unsafe-default-layout", "--from-graph", str(g),
            "--fields", "e=elapsed", "--out", str(tmp_path / "o.jsonl"), "--hz", "1000"]


def test_sample_exit_nonzero_when_no_tables_selected(tmp_path, capsys):
    assert main(_sample_dump(tmp_path, [])) != 0
    assert "no tables selected" in capsys.readouterr().out


def test_sample_stale_address_list_ends_and_is_nonzero(tmp_path, capsys):
    """A stale address (no table there) used to poll until --duration (forever without it)."""
    rc = main(_sample_dump(tmp_path, ["0x1234567890"]))   # no --duration
    assert rc != 0
    assert "unreadable" in capsys.readouterr().out


def test_round_robin_probing_still_catches_every_life(tmp_path):
    h, tabs, src = make_world(6)
    clock = FakeClock()
    tr = make_tracker(src, tmp_path, clock, stall_time=0.1, probe_slices=4)
    tr.full_scan()
    for _ in range(4):
        tr.poll()                                  # one full probe cycle: baselines
    for t in tabs:
        run_life(tr, src, t, clock, 40)
        for _ in range(12):
            clock.t += DT
            tr.poll()
    assert len(tr.traces) == 6 and min(t["n"] for t in tr.traces) >= 30


def test_a_second_run_into_the_same_folder_is_refused(tmp_path):
    h, tabs, src = make_world(1)
    (tmp_path / "tr").mkdir()
    (tmp_path / "tr" / "trace.00007.jsonl").write_text("earlier run")
    with pytest.raises(ValueError, match="earlier run"):
        make_tracker(src, tmp_path, FakeClock())
    assert (tmp_path / "tr" / "trace.00007.jsonl").read_text() == "earlier run"
    make_tracker(src, tmp_path, FakeClock(), prefix="other")


def test_cli_track_refuses_a_used_folder(tmp_path, capsys):
    h, tabs, src = make_world(1)
    p = tmp_path / "d.dump"
    DumpFile.write(str(p), h.build())
    (tmp_path / "o").mkdir()
    (tmp_path / "o" / "trace.00001.jsonl").write_text("x")
    assert main(["track", "--source", str(p), "--unsafe-default-layout", "--fields", "elapsed=elapsed",
                 "--elapsed-field", "elapsed", "--duration", "0.1", "--out", str(tmp_path / "o")]) == 2
    assert "earlier run" in capsys.readouterr().out
