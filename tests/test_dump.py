"""Script assembly for `dump`, on the synthetic heap from test_live_functions."""
import glob
import json
import os
import shutil
import struct
import subprocess

import pytest
from test_live_functions import GET, PERM, Heap, _corpus, abc

from reblox.bytecode import dump as D
from reblox.bytecode import live
from reblox.bytecode.live import ENC, OP_ID, Rebuilder, find_functions
from reblox.cli import main
from reblox.proc.source import DumpFile


def closure(h, proto, ups=()):
    b = bytes([7, 0, 0, 0, 0, 0, len(ups), 0]) + bytes(16) + struct.pack("<Q", proto)
    return 7, h.put(b + b"".join(h.tv(u) for u in ups))


USE = [("GETUPVAL", abc(1), None), ("RETURN", abc(1, 2), None)]


def module(h):
    """Script Mod: `get`, and `use` capturing [get, module table of Other, 40]."""
    other = h.function(b"new", GET, [b"x"], source=b"=ReplicatedStorage.Other")
    get = h.function(b"get", GET, [b"speed"], source=b"=ReplicatedStorage.Mod")
    use = h.function(b"use", USE, [], nups=3, line=9, source=b"=ReplicatedStorage.Mod")
    c_get, c_new = closure(h, get), closure(h, other)
    closure(h, use, [c_get, h.table([(b"new", c_new)]), 40.0])
    return get, use


def test_captured_variables_are_named_from_live_values():
    h = Heap()
    get, use = module(h)
    src = h.source()
    fns = find_functions(src)
    roots = D.script_roots(src, fns, {})["=ReplicatedStorage.Mod"]
    assert [f["addr"] for f in roots] == [get, use]
    entries, notes, _ = D.name_script(roots, D.Values(src, fns))
    assert [e[0] for e in entries] == ["get", "use"]
    assert entries[1][2] == ["get", "Other", "captured_9_2"]
    assert notes[0].startswith("-- Other = =ReplicatedStorage.Other table {new}")
    assert notes[1] == "-- captured_9_2 = 40"


def test_values_that_differ_between_closures_are_not_named():
    h = Heap()
    f = h.function(b"f", USE, [], nups=2)
    closure(h, f, [1.0, 2.0])
    closure(h, f, [1.0, 3.0])
    src = h.source()
    v = D.Values(src, find_functions(src))
    a, b = v.captured(v.fn[f])
    assert a == (3, struct.unpack("<Q", struct.pack("<d", 1.0))[0]) and b is None


def test_bundle_creates_every_function_with_its_captures():
    h = Heap()
    module(h)
    src = h.source()
    fns = find_functions(src)
    roots = D.script_roots(src, fns, {})["=ReplicatedStorage.Mod"]
    entries, _, _ = D.name_script(roots, D.Values(src, fns))
    got = live.parse_serialized(Rebuilder(src, fns, {v: k for k, v in PERM.items()}).chunk(entries))
    m = got[-1]
    ops = [o for _, o in live.serialized_ops(m["code"])]
    assert ops == ["PREPVARARGS", "NEWCLOSURE", "SETGLOBAL"] + ["GETGLOBAL"] * 3 + ["NEWCLOSURE"] \
        + ["CAPTURE"] * 3 + ["SETGLOBAL", "RETURN"]
    assert [got[i]["name"] for i in m["children"]] == [b"get", b"use"]
    assert [k[1] for k in m["k"]] == [b"get", b"Other", b"captured_9_2", b"use"]


def test_identical_copies_of_a_script_are_merged_and_nested_functions_are_not_roots():
    h = Heap()
    kid = h.function(b"get", GET, [b"speed"])
    top = h.function(b"top", [("RETURN", abc(0, 1), None)], kids=[kid])
    h.function(b"top", [("RETURN", abc(0, 1), None)], kids=[kid])
    src = h.source()
    fns = find_functions(src)
    roots = D.script_roots(src, fns, {f["addr"]: [kid] for f in fns if f["name"] == "top"})
    assert [f["name"] for f in roots["=Players.Somebody.Mod"]] == ["top"]
    assert top in {f["addr"] for f in fns}


def test_script_paths_are_safe_and_unique():
    taken = set()
    assert D._script_path("=Players.Somebody.A", taken) == os.path.join("Players", "LocalPlayer", "A")
    assert D._script_path("=RS.aux", taken) == os.path.join("RS", "aux_")
    assert D._script_path("=RS.Foo", taken) != D._script_path("=RS.foo", taken).replace("foo", "Foo")
    for s in ("=../../x", "=C:\\x", "=RS." + "a.b" * 200, "="):
        p = D._script_path(s, taken)
        assert not os.path.isabs(p) and ".." not in p.split(os.sep) and len(p) <= 150


@pytest.fixture
def fake(tmp_path, monkeypatch):
    h = Heap()
    ser = _corpus(h)
    h.function(b"engine", GET, [b"x"], source=b"=CoreGui.Thing")
    snap = str(tmp_path / "s.readump")
    DumpFile.write(snap, h.source())
    monkeypatch.setattr(live, "load_serialized", lambda d: ser)
    return snap, str(tmp_path / "out"), ser


def test_dump_reports_recovered_and_lost_functions(fake, monkeypatch, capsys):
    snap, out, _ = fake

    def decompiler(blobs):  # rejects whole scripts, then one function
        return {k: "-- body\n" for k in blobs if isinstance(k, tuple) and k[1] != 0}
    monkeypatch.setattr(D, "decompile_blobs", decompiler)
    assert main(["dump", "--source", snap, "--chunks", "x", "--out", out, "--json"]) == 0
    r = json.loads(capsys.readouterr().out)
    assert (r["scripts"], r["top_level_functions"], r["recovered"]) == (1, 30, 29)
    assert r["not_recovered"] == {"decompiler rejected the function": 1}
    assert r["engine_scripts_skipped"] == 1
    with open(os.path.join(out, "scripts", "Players", "LocalPlayer", "Mod.luau"), encoding="utf-8") as f:
        text = f.read()
    assert "-- NOT RECOVERED: f0, line 1" in text and "Somebody" not in text
    assert main(["dump", "--source", snap, "--chunks", "x", "--out", out]) == 2  # never overwrites a dump


def test_dump_refuses_an_unproven_opcode_table(fake, monkeypatch, capsys):
    snap, out, ser = fake
    for p in ser:
        p["k"] = [("str", b"other")]
    assert main(["dump", "--source", snap, "--chunks", "x", "--out", out]) == 1
    assert "opcode table rejected" in capsys.readouterr().err
    assert not os.path.exists(os.path.join(out, "scripts"))


def variable(h, v):
    """A cell shared by closures: type byte, pointer to the value, value."""
    a = h.put(b"\x0f" + bytes(31))
    struct.pack_into("<Q", h.b, a - h.base + 8, a + 16)
    h.b[a - h.base + 16:a - h.base + 32] = h.tv(v)
    return live.T_UPVAL, a


SET = [("SETUPVAL", abc(0), None), ("RETURN", abc(0, 1), None)]
READ = [("GETUPVAL", abc(1), None), ("RETURN", abc(1, 2), None)]
CALL = [("GETUPVAL", abc(1), None), ("CALL", abc(1, 1, 2), None), ("RETURN", abc(1, 2), None)]


def shared_module(h):
    """`set` and `get` share `state`; `run` calls `later`, a local function assigned after `run` is created."""
    at = dict(source=b"=ReplicatedStorage.Mod", nups=1)
    f_set, f_get = h.function(b"set", SET, line=1, **at), h.function(b"get", READ, line=2, nparams=0, **at)
    f_run, f_later = h.function(b"run", CALL, line=3, nparams=0, **at), h.function(b"later", READ, line=4, nparams=0, **at)
    state = variable(h, 7.0)
    c_later = closure(h, f_later, [state])
    for f, u in ((f_set, state), (f_get, state), (f_run, variable(h, c_later))):
        closure(h, f, [u])
    src = h.source()
    fns = find_functions(src)
    entries, notes, shared = D.name_script(D.script_roots(src, fns, {})["=ReplicatedStorage.Mod"], D.Values(src, fns))
    return Rebuilder(src, fns, {v: k for k, v in PERM.items()}).chunk(entries, shared=shared), entries, notes, shared


def test_functions_that_share_a_variable_capture_one_local_by_reference():
    blob, entries, notes, shared = shared_module(Heap())
    assert [e[2] for e in entries] == [["captured_1_0"], ["captured_1_0"], ["later"], ["captured_1_0"]]
    assert shared == {"captured_1_0": None, "later": "later"}
    assert notes == ["-- captured_1_0 = shared variable, now 7"]
    m = live.parse_serialized(blob)[-1]
    ins = live.serialized_ops(m["code"])
    assert [o for _, o in ins].count("GETGLOBAL") == 1  # loaded once, not once per function
    caps = [m["code"][i] >> 8 & 0xFFFF for i, o in ins if o == "CAPTURE"]
    assert caps == [1, 1, 1 | 1 << 8, 1]  # type 1 is by reference; second byte is the register
    made = [m["code"][i] >> 8 & 255 for i, o in ins if o == "NEWCLOSURE"]
    assert made == [2, 2, 2, 1]  # `later` is created in the register that `run` captured


def test_a_function_that_calls_itself_captures_itself_and_not_a_global_set_later():
    h = Heap()
    f = h.function(b"again", CALL, line=1, nparams=0, nups=1, source=b"=ReplicatedStorage.Loop")
    user = h.function(b"user", CALL, line=2, nparams=0, nups=1, source=b"=ReplicatedStorage.Loop")
    c = closure(h, f, [(0, 0)])
    up = c[1] - h.base + 32
    h.b[up:up + 16] = h.tv(c)
    closure(h, user, [c])
    src = h.source()
    fns = find_functions(src)
    entries, _, shared = D.name_script(D.script_roots(src, fns, {})["=ReplicatedStorage.Loop"], D.Values(src, fns))
    assert [e[2] for e in entries] == [["again"], ["again"]] and not shared
    m = live.parse_serialized(Rebuilder(src, fns, {v: k for k, v in PERM.items()}).chunk(entries, shared=shared))[-1]
    ins = live.serialized_ops(m["code"])
    assert "GETGLOBAL" not in [o for _, o in ins]
    made = [m["code"][i] >> 8 & 255 for i, o in ins if o == "NEWCLOSURE"]
    caps = [m["code"][i] >> 8 & 0xFFFF for i, o in ins if o == "CAPTURE"]
    assert caps == [made[0] << 8] * 2  # both by value, from the register that `again` was made in


def test_recovered_script_runs_with_its_shared_variables(tmp_path):
    real = glob.glob(os.path.expanduser("~/.rokit/tool-storage/lune-org/lune/*/lune*"))  # rokit's shim needs a manifest
    lune = real[0] if real else shutil.which("lune")
    if not lune:
        pytest.skip("needs lune")
    text = D.decompile_blobs({"m": shared_module(Heap())[0]})["m"]
    p = tmp_path / "m.luau"
    p.write_text(text + "\nset(41)\nprint(get(), run())\nset(5)\nprint(get(), run())\n", encoding="utf-8")
    r = subprocess.run([lune, "run", str(p)], capture_output=True, text=True, timeout=60)
    assert r.stdout.split() == ["41", "41", "5", "5"], text + r.stderr


def test_functions_that_differ_only_in_a_constant_are_both_kept():
    h = Heap()
    for key in (b"open", b"shut", b"open"):
        h.function(b"get", GET, [key])
    src = h.source()
    assert len(D.script_roots(src, find_functions(src), {})["=Players.Somebody.Mod"]) == 2
