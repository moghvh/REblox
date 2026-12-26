import json
import os
import types

import pytest

from reblox.bytecode import (carve_chunk, classify, cli_classify, cli_decompile, cli_scan_chunks,
                                 decompile_all, find_chunks, load_index, write_chunks)
from reblox.proc.source import BytesSource
from synth import blobs

A_BASE, B_BASE = 0x10000000, 0x20000000


def _world():
    a = blobs.make_chunk(14, (b"print", b"Instance", b"game"), (40, 12))
    b = blobs.make_chunk(13, (b"require", b"script", b"CoreGui", b"TS.import"), (50,))
    n = blobs.noise(20000)
    blk1 = n + a + blobs.noise(3000, 5) + b"@Game.Foo.Bar\x00" + b + blobs.noise(500, 6)
    junk = b"".join(blobs.noise(300, i) + v for i, v in enumerate(blobs.near_misses().values()))
    # exact duplicate of chunk a in a second region
    blk2 = junk + a
    return a, b, len(n), BytesSource({A_BASE: blk1, B_BASE: blk2})


def test_planted_found_exactly_and_junk_rejected():
    a, b, off, src = _world()
    infos = find_chunks(src)
    assert [i.version for i in infos] == [14, 13]
    ia, ib = infos
    assert ia.addr == A_BASE + off and ia.size_est == len(a)
    assert ia.copies == 2 and len(ia.addrs) == 2
    assert ia.strings == ["print", "Instance", "game"]
    assert ib.name == "Game.Foo.Bar"
    assert ia.data == a


def test_carve_roundtrip_and_write(tmp_path):
    a, b, off, src = _world()
    infos = find_chunks(src, keep_data=False)
    assert carve_chunk(src, infos[0]) == a and carve_chunk(src, infos[1]) == b
    jl = write_chunks(infos, str(tmp_path), src=src)
    back = load_index(str(tmp_path))
    assert [x.header_hash for x in back] == [x.header_hash for x in infos]
    assert (tmp_path / "chunks" / (infos[0].header_hash + ".luac")).read_bytes() == a
    assert back[0].addr == infos[0].addr and jl.endswith("chunks.jsonl")


def test_window_boundary_no_split_or_dupes():
    a = blobs.make_chunk(14, (b"print", b"Instance", b"game"), (200000,))
    pre = blobs.noise(5000)
    src = BytesSource({0x1000: pre + a + b"\0" * 10})
    from reblox.bytecode import chunks as C
    # tiny window forces many overlapping windows
    orig = C.iter_windows
    C.iter_windows = lambda s, t=None: orig(s, t, window=(300000), overlap=len(a) + 64)
    try:
        infos = find_chunks(src)
    finally:
        C.iter_windows = orig
    assert len(infos) == 1 and infos[0].copies == 1


def test_classify():
    _, _, _, src = _world()
    infos = find_chunks(src)
    res = classify(infos, {"mine": ["Instance"]})
    assert res[infos[0].header_hash]["bucket"] == "mine"
    assert res[infos[1].header_hash]["bucket"] == "engine"
    assert res[infos[1].header_hash]["framework"] == "roblox-ts"
    assert classify(infos)[infos[0].header_hash]["bucket"] == "game"


def test_cli_scan_and_classify(tmp_path, capsys):
    a, b, off, src = _world()
    from reblox.proc.source import DumpFile
    dump = str(tmp_path / "d.dump")
    DumpFile.write(dump, src)
    ns = types.SimpleNamespace(pid=None, name=None, source=dump, out=str(tmp_path / "o"), json=True)
    assert cli_scan_chunks(ns) == 0
    assert len(json.loads(capsys.readouterr().out)) == 2
    assert cli_classify(ns) == 0
    assert set(json.load(open(tmp_path / "o" / "classify.json")).values().__iter__().__next__()) >= {"bucket"}


def test_decompile_a_folder(tmp_path):
    a, *_ = _world()
    (tmp_path / "chunks").mkdir()
    (tmp_path / "chunks" / "x.luac").write_bytes(a)
    assert "x" in decompile_all(str(tmp_path / "chunks"), str(tmp_path))
    with pytest.raises(ValueError):
        decompile_all(str(tmp_path / "chunks"), str(tmp_path), mode="other")


def test_chunk_includes_main_proto_index():
    # luau_load reads a trailing main-proto varint; a carve that stops before it makes the
    # decompiler fail with "Parsing requires 1 bytes" on every chunk.
    a = blobs.make_chunk(14, (b"print", b"Instance", b"game"), (40, 12))
    assert a[-1] == 0
    from reblox.bytecode import chunks as C
    v, tv, strs, pc, stop = C.parse_chunk(a, 0)
    assert stop == len(a)
    with pytest.raises(C.Bad):
        C.parse_chunk(a[:-1], 0)  # main index missing -> not a complete chunk
    bad_main = a[:-1] + b"\x05"
    with pytest.raises(C.Bad):
        C.parse_chunk(bad_main, 0)


def test_decompile_aborts_on_uniform_failure(tmp_path, monkeypatch):
    from reblox.bytecode import decompile as D
    monkeypatch.setattr(D, "decompile_one", lambda data, mode=None: (False, "IndexError: index out of range"))
    cdir = tmp_path / "chunks"
    cdir.mkdir()
    for i in range(80):
        (cdir / f"{i:03d}.luac").write_bytes(b"\x0e\x03abc")
    res = D.decompile_all(str(cdir), str(tmp_path))
    assert "_aborted" in res and len(res) == 51
    assert "5 B chunk" in res["000"]["error"]
    res = D.decompile_all(str(cdir), str(tmp_path), abort_after=0)
    assert len(res) == 80 and "_aborted" not in res
    assert len(D.decompile_all(str(cdir), str(tmp_path), limit=3, abort_after=0)) == 3


def test_decompiling_nothing_is_not_a_success(tmp_path):
    args = types.SimpleNamespace(out=str(tmp_path), input=str(tmp_path / "none"))
    assert cli_decompile(args) == 1
