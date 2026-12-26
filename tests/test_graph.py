import struct
from dataclasses import replace

import pytest

from reblox.cli import main
from reblox.graph import tables
from reblox.graph.instances import class_id, discover_classes, match_keyset
from reblox.graph.layout import DEFAULT_PROFILE as L
from reblox.graph.strings import find_strings
from reblox.graph.tables import (_parse_where, decode_table, filter_where, find_tables_with_keys,
                                     iter_table_headers)
from reblox.proc.source import DumpFile
from synth.heap import Heap, Vec3


def add_junk(h: Heap):
    """Near-tables that must never be reported as real tables/classes."""
    # 1. wrong nodemask
    nodes = h.alloc(4 * L.node_size)
    hdr = h.alloc(L.table_header_size)
    h.put(hdr, bytes([6])); h.put(hdr + 4, bytes([2])); h.put(hdr + 5, bytes([3]))
    h.put(hdr + 32, struct.pack("<Q", nodes))
    # 2. valid header, node array all zero
    nodes = h.alloc(2 * L.node_size)
    hdr = h.alloc(L.table_header_size)
    h.put(hdr, bytes([6])); h.put(hdr + 4, bytes([1])); h.put(hdr + 5, bytes([1]))
    h.put(hdr + 32, struct.pack("<Q", nodes))
    # 3. valid header, string-tagged key pointing at non-string memory
    junkp = h.alloc(64)
    nodes = h.alloc(L.node_size)
    n = bytearray(L.node_size)
    struct.pack_into("<Q", n, L.node_key_ptr_off, junkp)
    struct.pack_into("<I", n, L.node_key_tag_off, 5)
    struct.pack_into("<i", n, L.node_vtag_off, 3)
    h.put(nodes, bytes(n))
    hdr = h.alloc(L.table_header_size)
    h.put(hdr, bytes([6])); h.put(hdr + 32, struct.pack("<Q", nodes))
    # 4. valid header, node pointer to unmapped memory
    hdr = h.alloc(L.table_header_size)
    h.put(hdr, bytes([6])); h.put(hdr + 32, struct.pack("<Q", 0x7000_0000_0000))
    # 5. pointer-looking noise
    h.put(h.alloc(64), struct.pack("<8Q", *[0x1DA00200000 + i * 8 for i in range(8)]))


def planted(n_a=5, n_b=4, junk=True):
    h = Heap()
    for i in range(n_a):
        h.table({"_kindId": 100.0 + i, "_itemSpeed": 1.5 * i, "_itemLifetime": 5000.0})
    for i in range(n_b):
        h.table({"Damage": 10.0 * i, "pos": Vec3(1.0, 2.0, i), "alive": i % 2 == 0, "name": f"unit{i}"})
    if junk:
        add_junk(h)
    return h, h.build()


def test_strings_found_by_name_and_enumerated():
    h, src = planted()
    r = find_strings(src, ["_kindId", "Damage", "nope"])
    assert r["_kindId"] == [h.string("_kindId")]
    assert r["Damage"] == [h.string("Damage")]
    assert r["nope"] == []
    allr = find_strings(src, None)
    assert "_itemSpeed" in allr and "unit1" in allr
    assert allr["_itemSpeed"] == [h.string("_itemSpeed")]


def test_string_rejects_unterminated():
    h = Heap()
    a = h.string("abcdef")
    h.put(a + L.string_data_off + 6, b"X")  # destroy NUL
    assert find_strings(h.build(), ["abcdef"])["abcdef"] == []


def test_many_names_in_one_pass_give_the_same_as_one_search_each():
    h = Heap()
    names = ["a", "ab", "abc", "abcd", "abcde", "Damage", "DamageMore", "x" * 70, "näme", "nope", "Dam"]
    for nm in names:
        if nm != "nope":
            h.string(nm)
            h.string(nm)
    add_junk(h)
    addr = h.string("abcdef")
    h.put(addr + L.string_data_off + 6, b"\x01")      # no NUL at the end
    names.append("abcdef")
    src = h.build()
    single = {nm: find_strings(src, [nm])[nm] for nm in names}
    assert find_strings(src, names) == single
    assert single["abc"] and single["ab"] and not single["nope"] and not single["abcdef"]


def test_find_tables_by_keys_and_junk_rejected():
    h, src = planted()
    ka = h.string("_kindId")
    got = find_tables_with_keys(src, [ka])
    assert len(got) == 5
    assert all(ka in v for v in got.values())
    # nodes of the 'Damage' class are not reported for another key
    assert not set(got) & set(find_tables_with_keys(src, [h.string("Damage")]))


def test_decode_exact_values():
    h = Heap()
    inner = h.table({"x": 1.0})
    t = h.table({"a": 0.25, "v": Vec3(1.5, 2.0, -3.0), "b": True, "c": False, "s": "hello", "t": inner})
    d = decode_table(h.build(), t.addr)
    assert d == {"a": 0.25, "v": (1.5, 2.0, -3.0), "b": True, "c": False, "s": "hello",
                 "t": ("table", inner.addr)}


def test_decode_rejects_non_table():
    h, src = planted()
    assert decode_table(src, h.string("Damage")) is None
    assert decode_table(src, 0x1234) is None


def test_match_keyset_and_where():
    h, src = planted()
    m = match_keyset(src, ["_kindId", "_itemSpeed"])
    assert len(m) == 5
    assert match_keyset(src, ["_kindId", "Damage"]) == {}
    w = filter_where(m, {"_kindId": 102.0})
    assert len(w) == 1 and next(iter(w.values()))["_itemSpeed"] == 3.0
    assert filter_where(m, {"_itemLifetime": 5000, "_kindId": 999}) == {}
    units = match_keyset(src, ["Damage", "alive"])
    assert len(filter_where(units, {"alive": True})) == 2
    assert len(filter_where(units, {"name": "unit3"})) == 1


def test_discover_two_classes_ignores_junk():
    h, src = planted()
    cls = discover_classes(src, min_count=3)
    assert len(cls) == 2
    ka = ["_itemLifetime", "_itemSpeed", "_kindId"]
    kb = ["Damage", "alive", "name", "pos"]
    by = {c["count"]: c for c in cls.values()}
    assert by[5]["keys"] == ka and by[4]["keys"] == kb
    assert class_id(ka) in cls and class_id(kb) in cls
    assert by[4]["example_values"][0]["pos"] == [1.0, 2.0, 0.0] or by[4]["example_values"][0]["pos"] == (1.0, 2.0, 0.0)
    assert len(discover_classes(src, min_count=5)) == 1


def test_discover_scans_whole_heap_by_default_and_warns_on_cap(capsys):
    # Regression: a fixed 500k header cap silently dropped every table of a game (they load
    # after the Roblox app's tables, so they sat past header #600k of 1.1M).
    h, src = planted()
    n = len(list(iter_table_headers(src)))
    full = discover_classes(src, min_count=1)
    assert capsys.readouterr().err == ""
    assert len(full) == 2
    capped = discover_classes(src, min_count=1, max_tables=n - 1)
    assert "max-tables" in capsys.readouterr().err
    assert sum(c["count"] for c in capped.values()) <= sum(c["count"] for c in full.values())


def test_junk_headers_pass_invariants_but_not_strict():
    h, src = planted(n_a=0, n_b=0)
    hs = list(iter_table_headers(src))
    assert len(hs) >= 3  # junk 2,3,4 satisfy header invariants
    assert discover_classes(src, min_count=1) == {}


def test_jsonable_value_keeps_table_refs_as_edges():
    from reblox.graph.tables import jsonable_fields
    out = jsonable_fields({"body": ("table", 0x1234), "speed": 3.0, "dir": (1.0, 0.0, 0.0)})
    assert out["body"] == {"table": "0x1234"}
    assert out["speed"] == 3.0 and out["dir"] == (1.0, 0.0, 0.0)


def test_where_text_is_read_as_the_fields_type():
    rows = {1: {"name": "1", "n": 1.0, "on": True, "pos": (1.0, 2.0, 3.0)}}
    for text in ("name=1", "n=1", "on=true", "pos=1,2,3"):
        assert filter_where(rows, _parse_where([text])) == rows, text
    for text in ("name=2", "n=x", "on=1", "pos=1,2"):
        assert filter_where(rows, _parse_where([text])) == {}, text


def test_strings_command_says_when_the_limit_cut_the_list(tmp_path, capsys):
    h, src = planted()
    path = str(tmp_path / "d")
    DumpFile.write(path, src)
    assert main(["graph", "strings", "--source", path, "--unsafe-default-layout", "--limit", "2"]) == 0
    assert "stopped at --limit 2" in capsys.readouterr().err


def test_tables_command_scans_once_for_all_keys(tmp_path, monkeypatch, capsys):
    h, src = planted()
    path = str(tmp_path / "d")
    DumpFile.write(path, src)
    calls, real = [], tables.iter_table_headers
    monkeypatch.setattr(tables, "iter_table_headers", lambda *a, **k: (calls.append(1), real(*a, **k))[1])
    argv = ["graph", "tables", "--source", path, "--unsafe-default-layout", "--keys", "Damage,alive,pos,name"]
    assert main(argv) == 0
    assert len(calls) == 1 and "tables: 4 match" in capsys.readouterr().out


@pytest.mark.parametrize("cmd", [["strings"], ["tables", "--keys", "a"], ["instances", "--discover"]])
def test_graph_commands_print_why_a_dump_cannot_be_opened(tmp_path, capsys, cmd):
    path = tmp_path / "d"
    DumpFile.write(str(path), planted()[1])
    path.write_bytes(path.read_bytes()[:100])
    assert main(["graph", *cmd, "--source", str(path), "--unsafe-default-layout"]) == 1
    assert "error:" in capsys.readouterr().err
