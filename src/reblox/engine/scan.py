"""Derivation steps for the engine Instance tree (all read-only, numpy over private regions)."""
from __future__ import annotations

import random
from collections import Counter

import numpy as np

from ..proc.source import MEM_IMAGE, MEM_PRIVATE
from .model import (BLOCK, ELEM, IDENT, PTR_MAX, PTR_MIN, Reader, Walk, is_instance_block, is_ptr,
                    qat, read_msvc_string, vec_elems, walk)

SELF_OFFSETS = tuple(range(8, 0x41, 8))


# ---------------------------------------------------------------- (a) module range + self offset
def main_module_range(src) -> tuple[int, int, str, str]:
    """(lo, hi, name, how). how = 'module_list' (EnumProcessModulesEx) or 'regions' (largest run of
    touching MEM_IMAGE regions) or 'objects' (snapshots store neither: the address cluster that most
    self-pointing objects take their first word from). ValueError if none works."""
    m = src.main_module()
    if m:
        return m[0], m[1], m[2], "module_list"
    runs: list[list[int]] = []
    for base, size, _p, typ in sorted(src.regions()):
        if typ != MEM_IMAGE:
            continue
        if runs and runs[-1][1] == base:
            runs[-1][1] = base + size
        else:
            runs.append([base, base + size])
    if not runs:
        got = _range_from_objects(src)
        if got is None:
            raise ValueError("no main module range: module list unavailable, no MEM_IMAGE regions and no "
                             "cluster of vtable pointers")
        return *got, "", "objects"
    lo, hi = max(runs, key=lambda r: r[1] - r[0])
    return lo, hi, "", "regions"


def _range_from_objects(src, gap: int = 16 << 20, min_objects: int = 500) -> tuple[int, int] | None:
    """(lo, hi) of the first words of self-pointing objects, split where addresses lie > gap apart."""
    if (memo := getattr(src, "_object_range", None)) is not None:
        return memo
    seen = []
    for v in _self_first_words(src):
        seen.append(v)
    if not seen:
        return None
    v = np.sort(np.concatenate(seen))
    groups = np.split(v, np.nonzero(np.diff(v) > np.uint64(gap))[0] + 1)
    # Vtables are shared: a heap cluster of first words has about as many values as objects.
    groups = [g for g in groups if len(g) >= min_objects and len(np.unique(g)) < len(g) / 4]
    if not groups:
        return None
    best = max(groups, key=len)
    src._object_range = int(best[0]) & ~0xFFF, (int(best[-1]) | 0xFFF) + 1
    return src._object_range


def _self_first_words(src, chunk: int = 16 << 20):
    for base, d in src.iter_readable(types=[MEM_PRIVATE], chunk=chunk):
        skip = -base % 8
        q = np.frombuffer(d, "<u8", (len(d) - skip) // 8, skip) if len(d) > skip + 8 else np.zeros(0, "<u8")
        addr = np.uint64(base + skip) + np.arange(len(q), dtype=np.uint64) * np.uint64(8)
        for s in SELF_OFFSETS:
            k = s // 8
            if len(q) > k:
                v = q[:len(q) - k][q[k:] == addr[:len(q) - k]]
                yield v[(v > np.uint64(PTR_MIN)) & (v <= np.uint64(PTR_MAX)) & (v % np.uint64(8) == 0)]


def scan_self_candidates(src, lo: int, hi: int, offsets=SELF_OFFSETS,
                         chunk: int = 16 << 20) -> dict[int, np.ndarray]:
    """{S: sorted uint64 addresses a} with q(a+S) == a and q(a) in [lo, hi), over private regions.
    (An object straddling a 16 MiB chunk edge is missed; at most a few objects per chunk.)"""
    found: dict[int, list] = {s: [] for s in offsets}
    for base, d in src.iter_readable(types=[MEM_PRIVATE], chunk=chunk):
        skip = (-base) % 8
        d = d[skip:]
        d = d[:len(d) - len(d) % 8]
        n = len(d) // 8
        if n < 2:
            continue
        arr = np.frombuffer(d, dtype="<u8")
        addr = np.uint64(base + skip) + np.arange(n, dtype=np.uint64) * np.uint64(8)
        vt = (arr >= np.uint64(lo)) & (arr < np.uint64(hi))
        if not vt.any():
            continue
        for s in offsets:
            k = s // 8
            if n <= k:
                continue
            m = vt[:n - k] & (arr[k:] == addr[:n - k])
            if m.any():
                found[s].append(addr[:n - k][m])
    return {s: (np.unique(np.concatenate(v)) if v else np.zeros(0, dtype=np.uint64))
            for s, v in found.items()}


def decimate(a: np.ndarray, n: int) -> list[int]:
    if len(a) <= n:
        return [int(x) for x in a]
    idx = np.linspace(0, len(a) - 1, n).astype(np.int64)
    return [int(x) for x in a[idx]]


def _member(sorted_arr: np.ndarray, vals: np.ndarray) -> np.ndarray:
    if len(sorted_arr) == 0:
        return np.zeros(len(vals), dtype=bool)
    i = np.searchsorted(sorted_arr, vals)
    i = np.minimum(i, len(sorted_arr) - 1)
    return sorted_arr[i] == vals


def block_matrix(rd: Reader, addrs: list[int], n: int = BLOCK) -> tuple[np.ndarray, list[int]]:
    """(len x n/8 uint64 matrix, addresses that were readable)."""
    rows, ok = [], []
    for a in addrs:
        b = rd.block(a, n)
        if b is not None:
            rows.append(b)
            ok.append(a)
    if not rows:
        return np.zeros((0, n // 8), dtype=np.uint64), []
    return np.frombuffer(b"".join(rows), dtype="<u8").reshape(len(rows), n // 8), ok


# ---------------------------------------------------------------- (b) children + parent offsets
def derive_children_parent(rd: Reader, cand: np.ndarray, sample: list[int], S: int, *,
                           probe: int = 3000, pairs_max: int = 4000, col_rows: int = 600,
                           seed: int = 1) -> dict:
    """Pick the (C, P) pair with the most verified round trips (child.P == parent).

    C: column holding a pointer to a std::vector whose 16-byte elements start with candidate
    objects (and a non-null ctrl). P: column of the child block equal to the owner address.
    Both scanned over 0..0x1F8."""
    rng = random.Random(seed)
    objs = list(sample)
    rng.shuffle(objs)
    M, ok = block_matrix(rd, objs[:probe])
    ncol = M.shape[1]
    vecs: dict[int, list] = {}      # col -> [(owner, [(child, ctrl)...])]
    for c in range(ncol):
        if c == S // 8 or c == 0:
            continue
        col = M[:, c]
        pl = (col >= PTR_MIN) & (col <= PTR_MAX) & (col % 8 == 0)
        if pl.sum() < 3:
            continue
        hits = []
        for i in np.nonzero(pl)[0][:col_rows]:
            els = vec_elems(rd.src, int(col[i]))
            if not els:
                continue
            first = els[:3]
            kv = np.array([e[0] for e in first], dtype=np.uint64)
            if all(e[1] and is_ptr(e[1]) for e in first) and _member(cand, kv).all():
                hits.append((ok[i], els))
        if len(hits) >= 3:
            vecs[c] = hits
    results = []
    for c, hits in vecs.items():
        pairs = []
        for o, els in hits:
            for k, _ in els[:3]:
                pairs.append((o, k))
        pairs = pairs[:pairs_max]
        kb, kok = block_matrix(rd, [k for _, k in pairs])
        if not len(kok):
            continue
        kset = {k: i for i, k in enumerate(kok)}
        owners = np.array([o for o, k in pairs if k in kset], dtype=np.uint64)
        rows = np.array([kset[k] for _, k in pairs if k in kset])
        eq = (kb[rows] == owners[:, None]).sum(axis=0)
        eq[c] = 0
        eq[S // 8] = 0
        p = int(np.argmax(eq))
        results.append({"children_off": c * 8, "parent_off": p * 8, "round_trips": int(eq[p]),
                        "pairs": len(owners), "vector_hits": len(hits)})
    if not results:
        return {"ok": False, "reason": "no children-vector offset found", "candidates": []}
    results.sort(key=lambda r: (-r["round_trips"], r["children_off"]))
    best = results[0]
    return {"ok": best["round_trips"] > 0, "reason": "" if best["round_trips"] else "no round trips",
            "children_off": best["children_off"], "parent_off": best["parent_off"],
            "round_trips": best["round_trips"], "pairs": best["pairs"],
            "sampled": len(ok), "candidates": results[:6]}


# ---------------------------------------------------------------- (c) root
def find_roots(rd: Reader, sample: list[int], S: int, P: int, lo: int, hi: int,
               ascend: int = 50000) -> Counter:
    """Ascend parent pointers from sample objects; Counter {top object: sampled descendants}."""
    tops: Counter = Counter()
    memo: dict[int, int | None] = {}
    for a in sample[:ascend]:
        chain, cur, top = [], a, None
        for _ in range(512):
            if cur in memo:
                top = memo[cur]
                break
            b = rd.block(cur)
            if not is_instance_block(b, cur, S, lo, hi):
                break
            chain.append(cur)
            par = qat(b, P)
            if par == 0:
                top = cur
                break
            cur = par
        for c in chain:
            memo[c] = top
        if top is not None:
            tops[top] += 1
    return tops


def pick_root(rd: Reader, sample: list[int], S: int, P: int, C: int, lo: int, hi: int,
              max_nodes: int, top_n: int = 8) -> tuple[int | None, Walk | None, list[dict]]:
    """Root = parent-less candidate with the largest verified subtree among the best-populated tops."""
    tops = find_roots(rd, sample, S, P, lo, hi)
    best, bw, info = None, None, []
    for t, cnt in tops.most_common(top_n):
        w = walk(rd, t, S, P, C, lo, hi, max_nodes)
        info.append({"sampled_descendants": cnt, "nodes": len(w.addrs), "links": w.links,
                     "ok_links": w.ok_links})
        if bw is None or len(w.addrs) > len(bw.addrs):
            best, bw = t, w
    return best, bw, info


# ---------------------------------------------------------------- (d)(e) name, class
def _frac_strings(src, vals, cache) -> tuple[float, int, list]:
    out = [read_msvc_string(src, int(v), cache=cache) for v in vals]
    n = len(out)
    good = [s for s in out if s is not None]
    return (len(good) / n if n else 0.0), len(set(good)), out


def derive_name(rd: Reader, B: np.ndarray, skip_cols: set[int], *, min_valid: float = 0.95) -> dict:
    n = B.shape[0]
    cache: dict = {}
    rng = np.random.default_rng(1)
    sub = rng.choice(n, size=min(n, 1500), replace=False) if n else np.zeros(0, dtype=int)
    need_distinct = min(20, max(2, int(0.3 * n)))
    found = []
    for j in range(B.shape[1]):
        if j in skip_cols:
            continue
        col = B[:, j]
        pl = (col >= PTR_MIN) & (col <= PTR_MAX)
        if pl.mean() < min_valid:
            continue
        f0, _, _ = _frac_strings(rd.src, col[sub], cache)
        if f0 < min_valid - 0.05:
            continue
        f, nd, _ = _frac_strings(rd.src, col, cache)
        found.append({"offset": j * 8, "valid_frac": round(f, 4), "distinct": nd})
    good = [x for x in found if x["valid_frac"] >= min_valid and x["distinct"] >= need_distinct]
    good.sort(key=lambda x: (-x["distinct"], x["offset"]))
    if not good:
        return {"ok": False, "reason": "no name offset reached the valid/distinct thresholds",
                "candidates": found, "need_distinct": need_distinct}
    return {"ok": True, "offset": good[0]["offset"], "valid_frac": good[0]["valid_frac"],
            "distinct": good[0]["distinct"], "need_distinct": need_distinct, "candidates": found}


def derive_class(rd: Reader, B: np.ndarray, skip_cols: set[int], *, min_valid: float = 0.99) -> dict:
    """Descriptor offset D (few distinct values shared by many nodes) + inner offset E with
    q(desc+E) a valid std::string on >= min_valid of nodes."""
    n = B.shape[0]
    cache: dict = {}
    found = []
    for j in range(B.shape[1]):
        if j in skip_cols:
            continue
        col = B[:, j]
        pl = (col >= PTR_MIN) & (col <= PTR_MAX) & (col % 8 == 0)
        if pl.mean() < min_valid:
            continue
        vals, counts = np.unique(col, return_counts=True)
        if len(vals) < 2 or len(vals) > max(2, n // 2) or len(vals) > 5000:
            continue
        blocks = {int(v): rd.block(int(v), 0x88) for v in vals}
        for e in range(0, 0x88, 8):
            names = {}
            for v in vals:
                b = blocks[int(v)]
                s = read_msvc_string(rd.src, qat(b, e), cache=cache) if b is not None else None
                names[int(v)] = s
            good = sum(int(c) for v, c in zip(vals, counts) if names[int(v)])
            ident = sum(int(c) for v, c in zip(vals, counts) if names[int(v)] and IDENT.match(names[int(v)]))
            f = good / n
            if f >= min_valid:
                found.append({"desc_off": j * 8, "inner_off": e, "valid_frac": round(f, 4),
                              "ident_frac": round(ident / n, 4), "distinct_desc": int(len(vals)),
                              "distinct_names": len({s for s in names.values() if s})})
    if not found:
        return {"ok": False, "reason": "no (descriptor, inner) pair decodes a class string on enough nodes",
                "candidates": []}
    found.sort(key=lambda x: (-x["ident_frac"], -x["valid_frac"], x["desc_off"], x["inner_off"]))
    b = found[0]
    return {"ok": True, "desc_off": b["desc_off"], "inner_off": b["inner_off"],
            "valid_frac": b["valid_frac"], "ident_frac": b["ident_frac"],
            "distinct_desc": b["distinct_desc"], "distinct_names": b["distinct_names"],
            "candidates": found[:6]}


def class_of(rd: Reader, b: bytes | None, D: int, E: int, cache: dict, dcache: dict) -> str | None:
    if b is None:
        return None
    d = qat(b, D)
    if d in dcache:
        return dcache[d]
    db = rd.block(d, 0x88) if is_ptr(d) and d % 8 == 0 else None
    r = read_msvc_string(rd.src, qat(db, E), cache=cache) if db is not None else None
    dcache[d] = r
    return r
