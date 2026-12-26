"""Locate Luau string objects by structure (tag, length, characters, NUL)."""
from __future__ import annotations

import json
import os
import re
import struct
import sys

import numpy as np

from .layout import DEFAULT_PROFILE, LayoutProfile, iter_chunks

MANY_NAMES = 8      # from here on one pass over the structure beats a byte search for each name
_IDENT = re.compile(rb"^[A-Za-z_][A-Za-z0-9_]*$")


def _valid_at(src, addr: int, name_len: int | None, L: LayoutProfile) -> bool:
    h = src.read(addr, L.string_data_off)
    if h is None or h[L.string_tag_off] != L.tag_string:
        return False
    (n,) = struct.unpack_from("<I", h, L.string_len_off)
    if name_len is not None and n != name_len:
        return False
    d = src.read(addr + L.string_data_off, n + 1)
    return d is not None and d[n] == 0


def _find_many(src, names: list[str], L: LayoutProfile) -> dict[str, list[int]]:
    """The same answer as one search per name, in a single pass: objects of the right tag, length and first characters."""
    wanted = {nm.encode(): nm for nm in names}
    out: dict[str, set[int]] = {nm: set() for nm in names}
    lengths = np.array(sorted({len(r) for r in wanted}), dtype=np.uint32)
    # a string of three characters or more fills the first four bytes together with its NUL
    first = np.array(sorted({struct.unpack("<I", (r + b"\0")[:4])[0] for r in wanted if len(r) >= 3}), dtype=np.uint32)
    for a, d, ns in iter_chunks(src, overlap=L.string_data_off + int(lengths[-1]) + 8):
        k = min(ns // 8, (len(d) - L.string_data_off - 4) // 8 + 1)
        if k <= 0:
            continue
        u8, u32 = np.frombuffer(d, dtype=np.uint8), np.frombuffer(d, dtype=np.uint32)
        n = u32[L.string_len_off // 4::2][:k]
        at = np.flatnonzero((u8[L.string_tag_off::8][:k] == L.tag_string) & (n <= lengths[-1]))
        n = n[at]
        fits = np.isin(n, lengths) & ((n < 3) | np.isin(u32[at * 2 + L.string_data_off // 4], first))
        for i, size in zip(at[fits].tolist(), n[fits].tolist()):
            s = i * 8 + L.string_data_off
            nm = wanted.get(d[s:s + size])
            if nm is not None and d[s + size:s + size + 1] == b"\0":
                out[nm].add(a + i * 8)
    return {nm: sorted(v) for nm, v in out.items()}


def find_strings(src, names: list[str] | None = None, layout: LayoutProfile = DEFAULT_PROFILE,
                 min_len: int = 3, max_len: int = 48, limit: int = 200000) -> dict[str, list[int]]:
    """{name: [string object addr, ...]}.

    names given: byte-scan `name\\0`, then verify tag/length at the implied object start.
    names None: enumerate identifier-like strings found by structure (at most `limit` objects).
    """
    L = layout
    out: dict[str, list[int]] = {}
    if names is not None:
        if len(names) >= MANY_NAMES:
            return _find_many(src, names, L)
        for nm in names:
            raw = nm.encode()
            hits = []
            for a in src.scan(raw + b"\0"):
                obj = a - L.string_data_off
                if obj % 8 == 0 and _valid_at(src, obj, len(raw), L):
                    hits.append(obj)
            out[nm] = sorted(set(hits))
        return out

    total = 0
    ov = L.string_data_off + max_len + 8
    for a, d, ns in iter_chunks(src, overlap=ov):
        if len(d) < L.string_data_off + 2 or total >= limit:
            break
        u8 = np.frombuffer(d, dtype=np.uint8)
        u32 = np.frombuffer(d, dtype=np.uint32)
        k = min(ns // 8, (len(d) - L.string_data_off) // 8)
        if k <= 0:
            continue
        idx = np.arange(k)
        tagc = u8[idx * 8 + L.string_tag_off]
        lenc = u32[idx * 2 + L.string_len_off // 4]
        m = (tagc == L.tag_string) & (lenc >= min_len) & (lenc <= max_len)
        for i in idx[m]:
            s = int(i) * 8
            n = int(lenc[i])
            end = s + L.string_data_off + n
            if end + 1 > len(d) or d[end] != 0:
                continue
            raw = d[s + L.string_data_off:end]
            if not _IDENT.match(raw):
                continue
            out.setdefault(raw.decode(), []).append(a + s)
            total += 1
            if total >= limit:
                break
    return out


def cli_graph_strings(args) -> int:
    from ..proc.source import open_cli
    from .layout import resolve_layout, run_meta
    src = open_cli(args)
    if src is None:
        return 1
    L = resolve_layout(args, src)
    if L is None:
        return 2
    names = None
    nf = getattr(args, "names_file", None)
    if nf:
        with open(nf, encoding="utf-8") as f:
            names = [ln.strip() for ln in f if ln.strip()]
    limit = getattr(args, "limit", 200000) or 200000
    res = find_strings(src, names, L, limit=limit)
    capped = names is None and sum(len(v) for v in res.values()) >= limit
    if capped:
        print(f"warning: graph strings stopped at --limit {limit}; later strings were not listed", file=sys.stderr)
    outdir = getattr(args, "out", None)
    if outdir:
        d = os.path.join(outdir, "graph")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "strings.json"), "w", encoding="utf-8") as f:
            found = {k: [hex(x) for x in v] for k, v in res.items()}
            json.dump({**run_meta(src), "capped": capped, "strings": found}, f)
    if getattr(args, "json", False):
        print(json.dumps({k: len(v) for k, v in res.items()}))
    else:
        print(f"strings: {len(res)} names, {sum(len(v) for v in res.values())} objects")
    return 0
