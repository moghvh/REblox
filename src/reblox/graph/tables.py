"""Find and decode Luau tables by header invariants and node-array back-resolution."""
from __future__ import annotations

import json
import os
import struct
from typing import Iterator

import numpy as np

from ..proc.mem import scan_qwords
from .layout import DIAG, DEFAULT_PROFILE, LayoutProfile, iter_chunks, pagewise_parts, read_string


def _headers_in_chunk(a: int, d: bytes, ns: int, L: LayoutProfile, lsz_set=None):
    """Yield (header_addr, node_ptr, lsizenode) for header-invariant hits at the first `ns` bytes
    of the chunk d (8-aligned base a). lsz_set (optional) restricts lsizenode."""
    hq = L.table_header_size // 8
    if len(d) < L.table_header_size:
        return
    u8 = np.frombuffer(d, dtype=np.uint8).reshape(-1, 8)
    q = np.frombuffer(d, dtype=np.uint64)
    K = min(ns // 8, len(q) - hq + 1)
    if K <= 0:
        return

    def col(off):
        r = off // 8
        return u8[r:r + K, off % 8]

    tag, lsz, nm = col(L.table_tag_off), col(L.table_lsizenode_off), col(L.table_nodemask_off)
    nptr = q[L.table_node_ptr_off // 8:L.table_node_ptr_off // 8 + K]
    lsz32 = lsz.astype(np.uint32)
    exp = ((np.uint32(1) << np.minimum(lsz32, 31)) - np.uint32(1)) & np.uint32(0xFF)
    m = ((tag == L.tag_table) & (lsz <= L.max_lsizenode) & (nm.astype(np.uint32) == exp)
         & (nptr >= np.uint64(L.ptr_min)) & (nptr <= np.uint64(L.ptr_max))
         & ((nptr & np.uint64(7)) == 0))
    if lsz_set is not None:
        m &= np.isin(lsz, np.array(sorted(lsz_set), dtype=np.uint8))
    for i in np.nonzero(m)[0]:
        yield a + int(i) * 8, int(nptr[i]), int(lsz[i])


def iter_range_chunks(src, ranges, overlap: int = 0, chunk: int = 16 << 20):
    """Like layout.iter_chunks, but over explicit (addr, length) ranges instead of every region.
    Ranges are merged, 8-aligned, read in pieces of at most `chunk` bytes (plus `overlap` context);
    unreadable parts are skipped page-wise."""
    merged: list[list[int]] = []
    for a, n in sorted((int(a) - int(a) % 8, int(n)) for a, n in ranges):
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], a + n)
        else:
            merged.append([a, a + n])
    for lo, hi in merged:
        off = lo
        while off < hi:
            n = min(chunk, hi - off)
            d = src.read(off, n + overlap)
            if d is None and overlap:
                d = src.read(off, n)
            parts = [(off, d, n)] if d is not None else pagewise_parts(src, off, n, overlap)
            for a, dd, nn in parts:
                skip = (-a) % 8
                dd, a = dd[skip:], a + skip
                dd = dd[:len(dd) - len(dd) % 8]
                nn = max(0, nn - skip)
                nn -= nn % 8
                if dd:
                    yield a, dd, min(nn, len(dd))
            off += n


def iter_table_headers(src, layout: LayoutProfile = DEFAULT_PROFILE,
                       limit: int | None = None, lsz_set=None,
                       ranges=None) -> Iterator[tuple[int, int, int]]:
    """Yield (header_addr, node_ptr, lsizenode) for every address satisfying the header invariants:
    tag == table, lsz <= max, nodemask == (1<<lsz)-1, node ptr 8-aligned within the user window.
    lsz_set restricts lsizenode; ranges ((addr, length) pairs) restricts the scan to those bytes
    instead of every readable region."""
    L = layout
    assert L.table_node_ptr_off % 8 == 0
    chunks = iter_chunks(src, overlap=L.table_header_size) if ranges is None else \
        iter_range_chunks(src, ranges, overlap=L.table_header_size)
    n = 0
    for a, d, ns in chunks:
        for hit in _headers_in_chunk(a, d, ns, L, lsz_set):
            yield hit
            n += 1
            if limit is not None and n >= limit:
                return


def decode_table_ex(src, addr: int, layout: LayoutProfile = DEFAULT_PROFILE,
                    cache: dict | None = None) -> dict | None:
    """Decode with diagnostics: {'fields','attempted','resolved','strict_ok'} or None if the
    header/node array is invalid. strict_ok: >=1 string-keyed node and ALL of them resolved."""
    L = layout
    h = src.read(addr, L.table_header_size)
    if h is None or h[L.table_tag_off] != L.tag_table:
        return None
    lsz = h[L.table_lsizenode_off]
    if lsz > L.max_lsizenode or (h[L.table_nodemask_off] != ((1 << lsz) - 1) & 0xFF):
        return None
    if (L.node_size << lsz) > L.max_node_read:
        DIAG["node_array_too_large"] += 1
        return None
    (nptr,) = struct.unpack_from("<Q", h, L.table_node_ptr_off)
    if not (L.ptr_min <= nptr <= L.ptr_max) or nptr % 8:
        return None
    d = src.read(nptr, L.node_size << lsz)
    if d is None:
        return None
    cache = cache if cache is not None else {}

    def name(p):
        if p not in cache:
            cache[p] = read_string(src, p, L)
        return cache[p]

    fields: dict = {}
    attempted = resolved = unresolved_values = 0
    for i in range(0, len(d) - L.node_size + 1, L.node_size):
        (kp,) = struct.unpack_from("<Q", d, i + L.node_key_ptr_off)
        (ktt,) = struct.unpack_from("<I", d, i + L.node_key_tag_off)
        if (ktt & 0xF) != L.tag_string or kp == 0:
            continue
        attempted += 1
        if not (L.ptr_min <= kp <= L.ptr_max):
            continue
        k = name(kp)
        if k is None:
            continue
        resolved += 1
        (vt,) = struct.unpack_from("<i", d, i + L.node_vtag_off)
        if vt == L.vt_nil:
            continue  # nil value == absent key
        if vt == L.vt_number:
            v = struct.unpack_from("<d", d, i + L.node_value_off)[0]
        elif vt == L.vt_vector:
            v = struct.unpack_from("<3f", d, i + L.node_value_off)
        elif vt == L.vt_bool:
            v = bool(struct.unpack_from("<I", d, i + L.node_value_off)[0])
        elif vt == L.vt_string:
            (sp,) = struct.unpack_from("<Q", d, i + L.node_value_off)
            v = read_string(src, sp, L, maxlen=1 << 20, printable=False) \
                if L.ptr_min <= sp <= L.ptr_max else None
            if v is None:
                v = {"unresolved": "string"}
                unresolved_values += 1
        elif vt == L.vt_table:
            v = ("table", struct.unpack_from("<Q", d, i + L.node_value_off)[0])
        elif vt == L.vt_function:
            v = {"type": "function"}
        elif vt == L.vt_userdata:
            v = {"type": "userdata"}
        else:
            v = {"type": f"tag{vt}"}
        fields[k] = v
    return {"fields": fields, "attempted": attempted, "resolved": resolved,
            "unresolved_values": unresolved_values,
            "strict_ok": attempted > 0 and resolved == attempted}


def decode_table(src, addr: int, layout: LayoutProfile = DEFAULT_PROFILE) -> dict | None:
    """name -> value (float, bool, (x,y,z), str, ('table', addr), {'type': 'function'|...},
    {'unresolved': 'string'}). {} for a valid empty table; None only for an invalid header."""
    r = decode_table_ex(src, addr, layout)
    return None if r is None else r["fields"]


def find_tables_with_keys(src, key_addrs, layout: LayoutProfile = DEFAULT_PROFILE) -> dict[int, list[int]]:
    """{table_addr: [matched key string addrs]} for tables whose node array holds a key pointer
    equal to any of key_addrs. Owner resolved via header invariants (node ptr range + stride)."""
    L = layout
    keys = sorted(set(int(k) for k in key_addrs))
    if not keys:
        return {}
    hits = scan_qwords(src, keys)
    nodes_hit: list[tuple[int, int]] = []  # (node address, key)
    for k, poss in hits.items():
        for p in poss:
            nodes_hit.append((p - L.node_key_ptr_off, k))
    if not nodes_hit:
        return {}
    hdrs = list(iter_table_headers(src, L))
    if not hdrs:
        return {}
    hdrs.sort(key=lambda t: t[1])
    nptrs = np.array([h[1] for h in hdrs], dtype=np.uint64)
    res: dict[int, set[int]] = {}
    for naddr, k in nodes_hit:
        j = int(np.searchsorted(nptrs, np.uint64(naddr), side="right")) - 1
        span = min(L.node_size << L.max_lsizenode, L.max_node_read)
        while j >= 0:
            haddr, nptr, lsz = hdrs[j]
            if nptr <= naddr - span:
                break
            if naddr < nptr + (L.node_size << lsz) and (naddr - nptr) % L.node_size == 0:
                res.setdefault(haddr, set()).add(k)
            j -= 1
    return {h: sorted(v) for h, v in sorted(res.items())}


def _eq(a, b) -> bool:
    if isinstance(b, str) and not isinstance(a, str):     # typed on the command line: read it as the field's type
        try:
            if isinstance(a, bool):
                b = {"true": True, "false": False}[b]
            elif isinstance(a, (int, float)):
                b = float(b)
            elif isinstance(a, (tuple, list)):
                b = [float(x) for x in b.split(",")]
        except (KeyError, ValueError):
            return False
    if isinstance(a, tuple) and isinstance(b, (tuple, list)) and a[:1] != ("table",):
        return len(a) == len(b) and all(abs(x - y) <= 1e-4 * max(1.0, abs(y)) for x, y in zip(a, b))
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b or a == b and type(a) == type(b)
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) <= 1e-9 * max(1.0, abs(b))
    return a == b


def filter_where(tables: dict[int, dict], where: dict) -> dict[int, dict]:
    """Keep decoded tables where every field in `where` is present and equal."""
    return {a: t for a, t in tables.items()
            if t and all(f in t and _eq(t[f], v) for f, v in where.items())}


def _parse_where(items) -> dict:
    """{key: text}; what the text means is decided by the field it is compared with."""
    return {k: v for k, _, v in (it.partition("=") for it in items or [])}


def jsonable_value(v):
    """Table refs become {"table": "0x..."} so object-graph edges survive serialization."""
    return {"table": hex(v[1])} if isinstance(v, tuple) and v[:1] == ("table",) else v


def jsonable_fields(fields: dict) -> dict:
    return {k: jsonable_value(v) for k, v in fields.items()}


def write_rows(path: str, rows: list[tuple[int, dict]], meta: dict) -> None:
    """jsonl: a graph_header line, then one {"addr": hex, "fields": {...}} row per table."""
    with open(path, "w", encoding="utf-8") as f:
        f.write(json.dumps({"kind": "graph_header", **meta, "n": len(rows)}) + "\n")
        for a, fields in rows:
            f.write(json.dumps({"addr": hex(a), "fields": jsonable_fields(fields)}) + "\n")


def read_rows(path: str) -> tuple[dict, list[dict]]:
    """(header, rows) written by write_rows."""
    header: dict = {}
    rows = []
    with open(path, encoding="utf-8") as f:
        for ln in f:
            if not ln.strip():
                continue
            o = json.loads(ln)
            if o.get("kind") == "graph_header":
                header = o
            elif "addr" in o:
                rows.append(o)
    return header, rows


def cli_graph_tables(args) -> int:
    from ..proc.source import open_cli
    from .layout import resolve_layout, run_meta
    from .strings import find_strings
    src = open_cli(args)
    if src is None:
        return 1
    keys = [k for k in (getattr(args, "keys", None) or "").split(",") if k]
    if not keys:
        print("graph tables: --keys k1,k2,... required")
        return 2
    L = resolve_layout(args, src)
    if L is None:
        return 2
    smap = find_strings(src, keys, L)
    name_at = {a: kn for kn, addrs in smap.items() for a in addrs}
    # one pass over the memory for all keys together, not one for each
    owners = {t: {name_at[a] for a in found} for t, found in find_tables_with_keys(src, name_at, L).items()}
    tables = {}
    rejected = 0
    for t, got in owners.items():
        if got >= set(keys):
            r = decode_table_ex(src, t, L)
            if r is not None and r["strict_ok"]:
                tables[t] = r["fields"]
            else:
                rejected += 1
    tables = filter_where(tables, _parse_where(getattr(args, "where", None)))
    rows = sorted(tables.items())
    meta = run_meta(src)
    outdir = getattr(args, "out", None)
    if outdir:
        d = os.path.join(outdir, "graph", "tables")
        os.makedirs(d, exist_ok=True)
        write_rows(os.path.join(d, "query.jsonl"), rows, meta)
    if getattr(args, "json", False):
        print(json.dumps({"count": len(rows), "rejected": rejected, **meta,
                          "addresses": [hex(a) for a, _ in rows]}))
    else:
        print(f"tables: {len(rows)} match ({rejected} rejected as not strictly decodable)")
    return 0
