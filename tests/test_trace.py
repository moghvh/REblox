import json
import struct

import pytest

from reblox.proc.source import MemorySource
from reblox.trace.bundle import (read_spec, read_trace, spec_values, write_spec,
                                     write_trace)
from reblox.trace.sample import Sampler, sample_many
from synth.heap import Heap, Vec3

FIELDS = {"elapsed": "elapsed", "pos": "_lastPosition", "despawned": "despawned"}
DT = 1 / 60


class Scripted(MemorySource):
    """Live-heap stand-in: node array reads are counted; after_read(r) may mutate memory."""

    def __init__(self, heap, nodes, after_read):
        self.heap, self.nodes, self.after_read = heap, nodes, after_read
        self.r = 0
        self.armed = False

    def regions(self):
        return [(self.heap.base, len(self.heap.buf), 4, 0x20000)]

    def read(self, addr, n):
        o = addr - self.heap.base
        if o < 0 or o + n > len(self.heap.buf):
            return None
        d = bytes(self.heap.buf[o:o + n])
        if self.armed and addr == self.nodes and n == 128:
            self.r += 1
            self.after_read(self, self.r)
        return d


def build(after_read, extra_fields=None):
    h = Heap()
    t = h.table({"elapsed": 0.0, "_lastPosition": Vec3(1.0, 2.0, 0.0), "despawned": False,
                 **(extra_fields or {})})
    src = Scripted(h, t.nodes, after_read)
    return h, t, src


def bump(src, k=1):
    """Advance elapsed by one frame and x by 10 (node 0 = elapsed, node 1 = position)."""
    b = src.heap.base
    (e,) = struct.unpack_from("<d", src.heap.buf, src.nodes - b)
    struct.pack_into("<d", src.heap.buf, src.nodes - b, e + DT)
    (x, y, z) = struct.unpack_from("<3f", src.heap.buf, src.nodes - b + 32)
    struct.pack_into("<3f", src.heap.buf, src.nodes - b + 32, x + 10.0, y, z)


class Clock:
    def __init__(self, dt=1 / 240):
        self.t, self.dt = 0.0, dt

    def __call__(self):
        self.t += self.dt
        return self.t


def make(after, **kw):
    h, t, src = build(after)
    smp = Sampler(src, t.addr, FIELDS, clock=Clock(), sleep=lambda s: None,
                  elapsed_field="elapsed", **kw)
    smp._slots = smp.rd.resolve(FIELDS)
    assert smp._slots is not None
    src.armed = True
    return smp, src


def normal(src, r):
    if r % 2 == 0:
        bump(src)


def test_resolves_by_key_not_offset():
    smp, _ = make(normal, duration=0.2)
    assert {k: v[0] for k, v in smp._slots.items()} == {"elapsed": 0, "pos": 32, "despawned": 64}


def test_duration_stop_and_decode():
    smp, _ = make(normal, duration=0.1)
    res = smp.run()
    assert res.header["capture"]["stop_reason"] == "duration"
    s = res.samples
    assert len(s) >= 10 and s[0]["pos"][1] == 2.0 and s[0]["despawned"] is False
    assert all(b["elapsed"] > a["elapsed"] for a, b in zip(s, s[1:]))
    assert "addr" not in json.dumps(res.header)


def test_torn_read_retried_not_recorded():
    def after(src, r):
        if r == 5:      # between the two reads of one sample: tear
            bump(src)
        elif r % 2 == 0 and r != 6:
            bump(src)
    smp, _ = make(after, duration=0.1)
    res = smp.run()
    assert smp.retried >= 1 and smp.rejected == 0
    assert res.header["capture"]["torn_read_guard"] is True


def test_persistent_tear_is_rejected():
    def after(src, r):
        if 5 <= r <= 12:   # 4 consecutive attempts torn
            if r % 2 == 1:
                bump(src)
        elif r % 2 == 0:
            bump(src)
    smp, _ = make(after, duration=0.15)
    res = smp.run()
    assert res.header["capture"]["rejected"] >= 1


def test_elapsed_reset_stops():
    def after(src, r):
        if r == 20:
            struct.pack_into("<d", src.heap.buf, src.nodes - src.heap.base, 0.001)
        elif r % 2 == 0:
            bump(src)
    smp, _ = make(after, duration=5.0)
    res = smp.run()
    assert res.header["capture"]["stop_reason"] == "elapsed_reset"
    assert 5 <= len(res.samples) <= 12


def test_field_predicate_stop():
    def after(src, r):
        normal(src, r)
        if r == 16:  # despawned := true
            struct.pack_into("<I", src.heap.buf, src.nodes - src.heap.base + 64, 1)
    smp, _ = make(after, duration=5.0, stop_field="despawned")
    res = smp.run()
    assert res.header["capture"]["stop_reason"] == "field:despawned"
    assert res.samples[-1]["despawned"] is True


def test_monotone_filter_drops_stalls():
    smp, _ = make(lambda s, r: None, duration=0.05)  # memory never changes
    res = smp.run()
    assert len(res.samples) == 1 and res.header["capture"]["stalled"] > 0


def test_sample_many():
    h = Heap()
    a = h.table({"elapsed": 0.0, "_lastPosition": Vec3(0, 0, 0), "despawned": False})
    b = h.table({"elapsed": 0.0, "_lastPosition": Vec3(5, 5, 0), "despawned": False})
    src = Scripted(h, a.nodes, lambda s, r: None)
    out = sample_many(src, {"a": a.addr, "b": b.addr}, FIELDS, clock=Clock(),
                      sleep=lambda s: None, duration=0.02)
    assert set(out) == {"a", "b"}
    assert out["b"].samples[0]["pos"][0] == 5.0


def test_bundle_roundtrip(tmp_path):
    smp, _ = make(normal, duration=0.05)
    res = smp.run()
    p = tmp_path / "t.jsonl"
    write_trace(str(p), res.header, res.samples)
    h, s = read_trace(str(p))
    assert h["kind"] == "trace_header" and h["schema"] == 1 and s == res.samples
    sp = tmp_path / "spec.json"
    write_spec(str(sp), [{"name": "speed", "value": 560, "source": "fit", "evidence": "t.jsonl"}])
    assert spec_values(read_spec(str(sp))) == {"speed": 560}
    try:
        write_spec(str(sp), [{"name": "x"}])
        assert False
    except ValueError:
        pass


def test_partial_sampler_leaves_out_only_the_bad_field():
    h = Heap()
    t = h.table({"x": 5.0, "cooldown": float("inf")})
    src, f = h.build(), {"x": "x", "cooldown": "cooldown"}
    strict = Sampler(src, t.addr, f, give_up=3, hz=0).run()
    assert not strict.samples and strict.header["capture"]["why"]["value:cooldown"] > 0
    part = Sampler(src, t.addr, f, give_up=3, hz=0, partial=True, stop_when=lambda s: True).run()
    assert [{k: v for k, v in s.items() if k != "t"} for s in part.samples] == [{"x": 5.0}]


@pytest.mark.parametrize("many", [False, True])
def test_ctrl_c_keeps_the_samples(many):
    h = Heap()
    t = h.table({"x": 5.0})
    n = {"k": 0}

    def sleep(_s):
        n["k"] += 1
        if n["k"] == 3:
            raise KeyboardInterrupt

    if many:
        res = sample_many(h.build(), {"a": t.addr}, {"x": "x"}, sleep=sleep, hz=100)["a"]
    else:
        res = Sampler(h.build(), t.addr, {"x": "x"}, sleep=sleep, hz=100).run()
    assert len(res.samples) == 3 and res.header["capture"]["stop_reason"] == "interrupted"


def test_cli_sample_truncated_dump_is_a_message(tmp_path, capsys):
    from reblox.cli import main
    p = tmp_path / "cut.dump"
    p.write_bytes(b"not a dump")
    rc = main(["sample", "--source", str(p), "--table", "0x1000", "--fields", "x",
               "--out", str(tmp_path / "o.jsonl")])
    assert rc == 1 and capsys.readouterr().err.startswith("error:")
