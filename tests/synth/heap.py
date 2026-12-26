"""Synthetic heap builder: plants Luau-style strings/tables at addresses in a BytesSource.

Layout comes from reblox.graph.layout.LayoutProfile (see its docstring).
"""
from __future__ import annotations

import math
import struct

from reblox.graph.layout import DEFAULT_PROFILE, LayoutProfile
from reblox.proc.source import BytesSource

BASE = 0x1DA00200000


class Vec3(tuple):
    """Marks a 3xf32 vector value."""
    def __new__(cls, x, y, z):
        return super().__new__(cls, (x, y, z))


class Heap:
    def __init__(self, base: int = BASE, layout: LayoutProfile = DEFAULT_PROFILE):
        self.L = layout
        self.base = base
        self.buf = bytearray()
        self._strings: dict[str, int] = {}
        self._planted: dict[int, bytes] = {}

    # raw -------------------------------------------------------------
    def alloc(self, size: int, align: int = 16) -> int:
        pad = (-(self.base + len(self.buf))) % align
        self.buf += b"\0" * pad
        addr = self.base + len(self.buf)
        self.buf += b"\0" * size
        return addr

    def put(self, addr: int, data: bytes) -> None:
        """Write into the bump region (addr must be inside it)."""
        o = addr - self.base
        assert 0 <= o and o + len(data) <= len(self.buf), "put outside bump region"
        self.buf[o:o + len(data)] = data

    def plant(self, addr: int, data: bytes) -> None:
        """Place bytes in their own region at an arbitrary address."""
        self._planted[addr] = bytes(data)

    # luau objects ----------------------------------------------------
    def string(self, s: str) -> int:
        """Interned string object; returns its address."""
        if s in self._strings:
            return self._strings[s]
        L, raw = self.L, s.encode()
        addr = self.alloc(L.string_data_off + len(raw) + 1, 8)
        self.put(addr + L.string_tag_off, bytes([L.tag_string]))
        self.put(addr + L.string_len_off, struct.pack("<I", len(raw)))
        self.put(addr + L.string_data_off, raw + b"\0")
        self._strings[s] = addr
        return addr

    def _node(self, key: str, value) -> bytes:
        L = self.L
        n = bytearray(L.node_size)
        if isinstance(value, bool):
            struct.pack_into("<I", n, L.node_value_off, int(value))
            vt = L.vt_bool
        elif isinstance(value, (int, float)):
            struct.pack_into("<d", n, L.node_value_off, float(value))
            vt = L.vt_number
        elif isinstance(value, Vec3):
            struct.pack_into("<3f", n, L.node_value_off, *value)
            vt = L.vt_vector
        elif isinstance(value, str):
            struct.pack_into("<Q", n, L.node_value_off, self.string(value))
            vt = L.vt_string
        elif isinstance(value, _TableRef):
            struct.pack_into("<Q", n, L.node_value_off, value.addr)
            vt = L.vt_table
        else:
            raise TypeError(f"unsupported value {value!r}")
        struct.pack_into("<i", n, L.node_vtag_off, vt)
        struct.pack_into("<Q", n, L.node_key_ptr_off, self.string(key))
        struct.pack_into("<I", n, L.node_key_tag_off, L.tag_string)
        return bytes(n)

    def table(self, fields: dict) -> "_TableRef":
        """Table with string keys. Values: float/int, bool, Vec3, str, or another table() result."""
        L = self.L
        nn = max(1, len(fields))
        lsz = max(0, math.ceil(math.log2(nn)))
        count = 1 << lsz
        nodes = self.alloc(count * L.node_size, 16)
        # keys are interned before the header so string addresses are stable
        for i, (k, v) in enumerate(fields.items()):
            self.put(nodes + i * L.node_size, self._node(k, v))
        hdr = self.alloc(L.table_header_size, 16)
        self.put(hdr + L.table_tag_off, bytes([L.tag_table]))
        self.put(hdr + L.table_lsizenode_off, bytes([lsz]))
        self.put(hdr + L.table_nodemask_off, bytes([count - 1]))
        self.put(hdr + L.table_node_ptr_off, struct.pack("<Q", nodes))
        return _TableRef(hdr, nodes, lsz)

    def build(self) -> BytesSource:
        blocks = {self.base: bytes(self.buf)}
        blocks.update(self._planted)
        return BytesSource(blocks)


class _TableRef:
    def __init__(self, addr: int, nodes: int, lsz: int):
        self.addr, self.nodes, self.lsz = addr, nodes, lsz

    def __int__(self):
        return self.addr
