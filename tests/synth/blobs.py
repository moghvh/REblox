"""Synthetic Luau chunks, junk, XML blocks and JSON templates for bytecode/assets tests."""
from __future__ import annotations

import random


def wvarint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 127
        n >>= 7
        out.append(b | (128 if n else 0))
        if not n:
            return bytes(out)


def make_proto(version: int, tv: int, size: int, opcodes=(0, 1, 2, 3, 4, 5, 6, 7)) -> bytes:
    body = bytearray([2, 0, 0, 1])
    if version >= 4:
        body.append(0)
    if version >= 4 and tv in (1, 2, 3):
        body += wvarint(0)
    width = (size - len(body) - 2) // 4
    body += wvarint(width)
    for i in range(width):
        body += bytes([opcodes[i % len(opcodes)], 0, 0, 0])
    return bytes(body) + b"\x00" * (size - len(body))


def make_chunk(version=14, strings=(b"print", b"Instance", b"game", b"script"),
               proto_sizes=(40, 12), tv=3, opcodes=(0, 1, 2, 3, 4, 5, 6, 7)) -> bytes:
    body = bytearray([version])
    if version >= 4:
        body.append(tv)
    body += wvarint(len(strings))
    for s in strings:
        body += wvarint(len(s)) + s
    if tv == 3 and version >= 4:
        body.append(0)
    body += wvarint(len(proto_sizes))
    for n in proto_sizes:
        p = make_proto(version, tv, n, opcodes)
        if version >= 12:
            body += wvarint(len(p))
        body += p
    body += wvarint(0)  # main proto index (luau_load reads it after the protos)
    return bytes(body)


def noise(n: int, seed: int = 1337) -> bytes:
    """Random bytes seeded with misleading 0e 03 pairs."""
    b = bytearray(random.Random(seed).randbytes(n))
    for i in range(0, n - 8, 997):
        b[i], b[i + 1], b[i + 2] = 14, 3, 0xFF
    return bytes(b)


def near_misses() -> dict[str, bytes]:
    return {
        "truncated": make_chunk()[:30],
        "v11": make_chunk(11, (b"require", b"module", b"print"), (30,), 2),
        "wide_opcodes": make_chunk(14, (b"print", b"game", b"x1"), (600,), 3, tuple(range(256))),
        "single_char_ids": make_chunk(14, (b"x", b"A", b"_", b"\x00\x01"), (40,)),
        "few_idents": make_chunk(14, [bytes([i]) for i in range(200)] + [b"Rp", b"Ab"], (40,)),
    }


ENTITY_A = '<Entity id="7"><Name>Orc</Name><Hp>40</Hp></Entity>'
ENTITY_A_FULL = '<Entity id="7"><Name>Orc</Name><Hp>40</Hp><Drop>bone</Drop></Entity>'
ENTITY_B = '<Entity id="9"><Name>Imp</Name></Entity>'
PROJ = '<Projectile speed="3"><Gravity>1</Gravity></Projectile>'
LOC_JSON = ('{"entries":[{"source":"Deals {number} Damage"},{"source":"Heals {number}\\nper tick"},'
            '{"source":"Deals {number} Damage"}]}')


def build_assets_blob() -> bytes:
    pad = b"\x00" * 64
    parts = [ENTITY_A, ENTITY_A_FULL, ENTITY_B, ENTITY_B, PROJ, PROJ, "<Orphan>no close", LOC_JSON]
    return pad + pad.join(p.encode() for p in parts) + pad
