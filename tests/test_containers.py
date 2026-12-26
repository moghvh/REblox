"""Script containers, on a synthetic client whose offsets differ from the real one's."""
import json
import struct
import tracemalloc
import types

import numpy as np
import pytest
import zstandard

from reblox.bytecode import containers as C
from reblox.engine.calibrate import calibrate
from reblox.places import brief as B
from reblox.proc.source import BytesSource
from synth.blobs import make_chunk
from synth.engine import HEAP, INNER, OFF, Builder, HeapSource

LAY = {"offsets": dict(OFF, class_name_in_desc=INNER)}


def pack(d: bytes, key: bytes | None = b"\x91\x07\xe2\x3c") -> bytes:
    plain = b"RSB1" + struct.pack("<I", len(d)) + zstandard.compress(d)
    return C.unmask(plain, key)


def code(n: int) -> bytes:
    return make_chunk(strings=(b"print", b"number%d" % n))


@pytest.mark.parametrize("key", [None, b"\x91\x07\xe2\x3c", b"\xff\xff\xff\xff"])
def test_found_and_decoded_at_rest_and_plain(key):
    b = bytes(64) + pack(code(1), key) + bytes(64)
    src = BytesSource({0x10000: b})
    blobs, count = C.scan(src)
    assert blobs == {0x10040: code(1)} and count["rejected"] == 0


def test_wrong_size_or_broken_frame_is_refused():
    p = pack(code(1), None)
    size = struct.unpack_from("<I", p, 4)[0]
    assert C.decode(p, 0, None) == code(1)
    assert C.decode(p[:4] + struct.pack("<I", size + 1) + p[8:], 0, None) is None
    assert C.decode(p[:len(p) // 2], 0, None) is None


def test_a_frame_that_unpacks_to_more_than_it_says_costs_no_memory():
    b = b"RSB1" + struct.pack("<I", 100_000) + zstandard.compress(bytes(300 << 20))     # 300 MB in a few KB
    assert len(b) < C.stored(b[:8], None)
    tracemalloc.start()
    try:
        assert C.decode(b, 0, None) is None
        assert tracemalloc.get_traced_memory()[1] < 20 << 20
    finally:
        tracemalloc.stop()


def world(attached: bool):
    """Scripts leading to containers; `attached`: whether they hang in the game's tree yet."""
    src = HeapSource()
    b = Builder(src)
    want = {}
    top = b.obj("DataModel", "Game") if attached else 0
    for cls, n, off in (("ModuleScript", 5, 0x120), ("LocalScript", 4, 0x178), ("Script", 1, 0x178)):
        folder = b.obj("Folder", "All" + cls, top)
        for i in range(n):
            s = b.obj(cls, f"{cls}{i}", folder)
            d = code(len(want))
            p = pack(d)
            at, holder = b.alloc(len(p)), b.alloc(0x60)
            b.put(at, p)
            b.q(holder + 0x18, at)
            b.q(s + off, holder)
            want[f"All{cls}.{cls}{i}"] = (cls, d)
    b.finish()
    return src, want


@pytest.mark.parametrize("attached", [True, False])
def test_owners_names_scripts_backwards(attached):
    src, want = world(attached)
    blobs, _ = C.scan(src)
    assert len(blobs) == len(want)
    r = C.owners(src, LAY, blobs)
    head = "" if attached else C.UNPLACED + "."
    assert {p: (c, d) for p, c, d in r["scripts"]} == {head + p: v for p, v in want.items()}
    assert r["routes"]["Script"] == (0x178, 0x18)       # too few to vote: another class's route


def test_owners_hides_player_names():
    src, _ = world(False)
    blobs, _ = C.scan(src)
    r = C.owners(src, LAY, blobs, players={"AllModuleScript"})
    assert not any("AllModuleScript" in p for p, _, _ in r["scripts"])


def test_services_must_exist_under_the_root():
    from synth.engine import build_world
    src = build_world()[0]
    doc = calibrate(src, services={"NoSuchA", "NoSuchB", "NoSuchC", "NoSuchD", "NoSuchE"})
    assert not doc["truth_checked"]


def test_brief_dates_each_container():
    """One container before the join, one after it, one that arrives in two parts."""
    old, new, late = pack(code(1)), pack(code(2)), pack(bytes(np.random.default_rng(1).integers(0, 256, B.BLOCK + 2000, np.uint8)))
    block = lambda d: d.ljust(B.BLOCK, b"\0")
    key = (HEAP, 4 * B.BLOCK)
    zero = bytes(B.BLOCK)
    cut = [late[i:i + B.BLOCK] for i in range(0, len(late), B.BLOCK)]
    assert len(cut) == 2
    rec = B.Recording({key: [block(old), zero, zero, zero]}, join=100.0, place=5)
    rec.deltas = [(100.4, key, 1, block(new)), (100.9, key, 2, cut[0]), (101.4, key, 3, block(cut[1]))]
    rec.passes = [(100.3, 100.5, [key]), (100.8, 101.0, [key]), (101.3, 101.5, [key])]
    a = B.analyse(rec)
    assert {len(d): t for d, t in a["first"].items()}[B.BLOCK + 2000] == 1.5
    assert a["first"][code(1)] is None and a["first"][code(2)] == 0.5 and len(a["first"]) == 3
    assert a["passes"] == [(0.5, 1), (1.0, 1), (1.5, 2)]


def test_recorder_keeps_what_changed_since_the_join():
    now = [0.0]
    mem = {HEAP: bytearray(4 * B.BLOCK)}

    class Src(BytesSource):
        def __init__(self): pass
        def regions(self): return [(HEAP, 4 * B.BLOCK, 4, B.MEM_PRIVATE)]
        def read(self, a, n): return bytes(mem[HEAP][a - HEAP:a - HEAP + n])

    def clock():
        now[0] += 0.01
        return now[0]

    r = B.Recorder(Src(), lambda: [], clock=clock)
    r.follow = lambda: None
    ready = []

    def begin():
        ready.append(1)
        r.rec.join = now[0]
        mem[HEAP][B.BLOCK:B.BLOCK + 5] = b"hello"

    rec = r.run(1.0, 5.0, 1 << 30, lambda: True, begin)
    assert ready == [1] and rec.why == "time"
    assert [(i, d[:5]) for _, _, i, d in rec.deltas if d is not B.ZERO][-1:] == [(1, b"hello")]


def test_every_whole_container_is_listed_as_a_chunk(tmp_path):
    from reblox.bytecode.chunks import load_index
    plain, trailing, cut = code(1), code(2) + bytes(range(24)), code(3)[:-1]
    C.write(str(tmp_path), [("A", "Script", plain), ("B", "Script", trailing), ("C", "Script", cut)], [], {})
    listed = {c.header_hash: c.size_est for c in load_index(str(tmp_path))}
    assert listed == {C.ident(plain): len(plain), C.ident(trailing): len(trailing)}
    assert (tmp_path / "chunks" / f"{C.ident(trailing)}.luac").read_bytes() == trailing


def test_an_overwritten_copy_is_not_counted_as_a_script(tmp_path):
    from reblox.compare.load import unnamed_scripts
    whole = code(1) + bytes(range(24))
    third = len(whole) // 4
    left, other = whole[:5] + b"Q" * third + whole[5 + third:], bytes(255 - b for b in whole)
    r = C.write(str(tmp_path), [("A", "Script", whole)], [left, other], {C.ident(whole): "body"})
    rows = {x["bytecode"]: x for x in map(json.loads, (tmp_path / "containers.jsonl").open(encoding="utf-8"))}
    assert rows[C.ident(left)]["overwritten_copy_of"] == C.ident(whole)
    assert "overwritten_copy_of" not in rows[C.ident(other)]
    assert (r["distinct"], r["unnamed"], r["overwritten"], r["decompiled"]) == (2, 1, 1, 1)
    assert unnamed_scripts(str(tmp_path)) == 1


def test_scripts_with_one_tree_path_keep_their_own_source(tmp_path):
    ds = [code(1), code(2), code(3)]
    C.write(str(tmp_path), [("A.S", "Script", d) for d in ds], [], {C.ident(d): f"body{i}" for i, d in enumerate(ds)})
    rows = [json.loads(line) for line in (tmp_path / "containers.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len({r["file"] for r in rows}) == 3 and len(list((tmp_path / "whole" / "A").glob("*.luau"))) == 3
    assert rows[0]["file"] == "whole/A/S.luau"
    for i, r in enumerate(rows):
        assert (tmp_path / r["file"]).read_text(encoding="utf-8").endswith(f"body{i}")


def test_a_class_too_small_to_vote_borrows_a_proven_route():
    src, want = world(True)
    blobs, _ = C.scan(src)
    scripts, unnamed, way = C.name_or_not(src, None, blobs, {}, lay=LAY)
    assert {p: (c, d) for p, c, d in scripts} == want and not unnamed
    assert way["Script"][:2] == ["0x178", "0x18"] and way["Script"][2].startswith("borrowed from ")
    assert len(way["LocalScript"]) == 2


def test_one_unreadable_page_does_not_hide_the_rest():
    data = bytes(64) + pack(code(1)) + bytes(8192)

    class Hole(BytesSource):
        def regions(self):
            return [(0x10000, len(data) + 4096, 4, C.MEM_PRIVATE)]

    blobs, count = C.scan(Hole({0x10000: data}))
    assert list(blobs.values()) == [code(1)] and count["unreadable"] == 1


def test_a_script_is_listed_once_when_others_are_not_in_the_tree_yet():
    src = HeapSource()
    b = Builder(src)
    n = 0

    def scripts(cls, count, parent, off):
        nonlocal n
        for i in range(count):
            s = b.obj(cls, f"{cls}{n}", parent)
            p = pack(code(n))
            at, holder = b.alloc(len(p)), b.alloc(0x60)
            b.put(at, p)
            b.q(holder + 0x18, at)
            b.q(s + off, holder)
            n += 1

    folder = b.obj("Folder", "F", b.obj("DataModel", "Game"))
    scripts("ModuleScript", 5, folder, 0x120)
    scripts("LocalScript", 4, folder, 0x178)
    scripts("Script", 1, folder, 0x178)
    scripts("LocalScript", 3, b.obj("Folder", "Loose", 0), 0x178)
    b.finish()
    named, unnamed, _ = C.name_or_not(src, None, C.scan(src)[0], {}, lay=LAY)
    assert len(named) == n and not unnamed and all(d for _, _, d in named)


def test_a_line_break_in_a_script_name_starts_no_code(tmp_path):
    C.write(str(tmp_path), [("A.S\nprint(1)", "Script", code(1))], [], {C.ident(code(1)): "body"})
    text, = (p.read_text(encoding="utf-8") for p in (tmp_path / "whole").rglob("*.luau"))
    assert text.split("\n") == ["-- A.S\\x0Aprint(1)", "", "body"]
