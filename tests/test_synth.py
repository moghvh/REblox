import struct

from reblox.graph.layout import DEFAULT_PROFILE as L
from synth.heap import Heap, Vec3


def cstr(src, p):
    h = src.read(p, L.string_data_off)
    assert h[L.string_tag_off] == L.tag_string
    (n,) = struct.unpack_from("<I", h, L.string_len_off)
    return src.read(p + L.string_data_off, n).decode()


def decode_table(src, addr):
    h = src.read(addr, L.table_header_size)
    assert h[L.table_tag_off] == L.tag_table
    lsz = h[L.table_lsizenode_off]
    assert h[L.table_nodemask_off] == (1 << lsz) - 1
    (np_,) = struct.unpack_from("<Q", h, L.table_node_ptr_off)
    d = src.read(np_, L.node_size << lsz)
    out = {}
    for i in range(0, len(d), L.node_size):
        kp, _kx, ktt = struct.unpack_from("<QiI", d, i + L.node_key_ptr_off)
        if (ktt & 0xF) != L.tag_string:
            continue
        vt = struct.unpack_from("<i", d, i + L.node_vtag_off)[0]
        if vt == L.vt_number:
            v = struct.unpack_from("<d", d, i)[0]
        elif vt == L.vt_vector:
            v = struct.unpack_from("<3f", d, i)
        elif vt == L.vt_bool:
            v = bool(struct.unpack_from("<I", d, i)[0])
        elif vt == L.vt_string:
            v = cstr(src, struct.unpack_from("<Q", d, i)[0])
        elif vt == L.vt_table:
            v = decode_table(src, struct.unpack_from("<Q", d, i)[0])
        else:
            v = None
        out[cstr(src, kp)] = v
    return out


def test_roundtrip_nested():
    h = Heap()
    inner = h.table({"speed": 5.5, "homing": False})
    t = h.table({"elapsed": 0.25, "pos": Vec3(1.0, 2.0, 3.0), "name": "thing", "desc": inner, "id": 1917})
    src = h.build()
    got = decode_table(src, t.addr)
    assert got == {"elapsed": 0.25, "pos": (1.0, 2.0, 3.0), "name": "thing",
                   "desc": {"speed": 5.5, "homing": False}, "id": 1917.0}


def test_strings_interned_and_findable():
    h = Heap()
    a = h.string("_kindId")
    assert h.string("_kindId") == a
    h.table({"_kindId": 1.0})
    src = h.build()
    assert cstr(src, a) == "_kindId"
    # key pointer qword must be present in memory (refscan relies on it)
    from reblox.proc.mem import scan_qwords
    assert len(scan_qwords(src, [a])[a]) == 1


def test_empty_and_single_node_table():
    h = Heap()
    t = h.table({"a": 1})
    assert decode_table(h.build(), t.addr) == {"a": 1.0}
    assert h.build().read(t.addr + L.table_lsizenode_off, 1) == b"\0"
