"""`engine reflect`: the client's own reflection metadata, read from the ClassDescriptors that live
instances point at: class hierarchy (base class, derived classes) and each class's property table
(property name, declaring class, value type).

Nothing here knows an offset. Everything is derived per run from invariants and kept only when
the checks pass:
  owner round trip   a property's declaring-class pointer leads to a class whose own table lists
                     that same property descriptor;
  self declared      the table of class X contains at least one property declared by X (this
                     rejects a neighbouring descriptor's table);
  inheritance        the base class's property set is a subset of the class's set;
  derived round trip every class in the base's derived-class list points back at that base;
  external truth     property names found among the carved bytecode string constants.

Shapes that ARE assumed and validated by decoding: names are MSVC std::string (see model.py); the
property table is {pointer, count, capacity} or {begin, end, capacity}; table entries are 8 or 16
bytes with the descriptor pointer first; the derived-class list is a std::vector of 8-byte pointers.
Read-only: only MemorySource.read is used. No addresses are written to the output.
"""
from __future__ import annotations

import datetime
import json
import os
import struct
import sys

from .model import IDENT, Reader, is_ptr, qat, read_msvc_string

DESC_BLOCK = 0x300        # bytes of a ClassDescriptor searched for fields
MEMBER_BLOCK = 0x100      # bytes of a property descriptor searched for fields
NAME_OFFS = range(0, 0x40, 8)
STRIDES = (16, 8)
FORMS = ("count", "end")
MAX_MEMBERS = 4096
MAX_DERIVED = 4096
MEMBER_SAMPLE = 4000
THRESHOLDS = {"min_classes": 3, "min_tables": 0.9, "min_name": 0.95, "min_owner_round_trip": 0.95,
              "min_self_declared": 0.2, "min_type": 0.9, "min_base": 0.9,
              "min_derived_round_trip": 0.95, "min_truth_props": 20}
REFLECT_REL = os.path.join("engine", "reflect.json")


class Meta:
    def __init__(self, src, E: int):
        self.src, self.E = src, E
        self.rd = Reader(src)
        self.sc: dict = {}
        self._t: dict = {}

    def str_at(self, p: int) -> str | None:
        """Identifier std::string whose pointer is stored at address p."""
        q = self.rd.q(p) if is_ptr(p) else None
        if q is None:
            return None
        s = read_msvc_string(self.src, q, cache=self.sc)
        return s if s and IDENT.match(s) else None

    def dname(self, d: int) -> str | None:
        """Name of a descriptor-shaped object (name pointer at the calibrated class-name offset)."""
        return self.str_at(d + self.E) if is_ptr(d) else None

    def table(self, d: int, T: int, s: int, form: str) -> tuple | None:
        key = (d, T, s, form)
        if key in self._t:
            return self._t[key]
        r = None
        b = self.rd.block(d, DESC_BLOCK) if is_ptr(d) else None
        if b is not None and T + 24 <= len(b):
            arr, x, cap = struct.unpack_from("<QQQ", b, T)
            if form == "count":
                n = x if x <= cap <= 1 << 20 else -1
            else:
                n = (x - arr) // s if is_ptr(arr) and arr <= x <= cap and (x - arr) % s == 0 else -1
            if n == 0:
                r = ()
            elif 0 < n <= MAX_MEMBERS and is_ptr(arr):
                raw = self.src.read(arr, n * s)
                if raw is not None and len(raw) == n * s:
                    ps = tuple(qat(raw, i * s) for i in range(n))
                    if all(is_ptr(p) for p in ps) and len(set(ps)) == n:
                        r = ps
        self._t[key] = r
        return r

    def mblock(self, p: int) -> bytes | None:
        return self.rd.block(p, MEMBER_BLOCK)


def _derive_table(m: Meta, descs: list, T_: dict) -> list:
    """Candidate (table offset, form, stride, member name/owner offsets) that pass the owner round
    trip, best first: by how many classes list a member they declare themselves, then by the round
    trip. A descriptor holds more than one such table (properties, functions, events); the caller
    keeps the first whose members carry a value type."""
    found = {}
    for T in range(0, DESC_BLOCK - 24, 8):
        for s in STRIDES:
            for form in FORMS:
                tabs = {d: m.table(d, T, s, form) for d in descs}
                good = [d for d, t in tabs.items() if t]
                if len(good) < T_["min_tables"] * len(descs):
                    continue
                mem = sorted({p for d in good for p in tabs[d]})[:MEMBER_SAMPLE]
                Np = None
                for k in NAME_OFFS:
                    if sum(1 for p in mem if m.str_at(p + k)) >= T_["min_name"] * len(mem):
                        Np = k
                        break
                if Np is None:
                    continue
                blocks = {p: m.mblock(p) for p in mem}
                for Op in range(0, MEMBER_BLOCK, 8):
                    if Op == Np:
                        continue
                    ok = 0
                    for p in mem:
                        b = blocks[p]
                        o = qat(b, Op) if b is not None else 0
                        t = m.table(o, T, s, form) if m.dname(o) else None
                        ok += bool(t) and p in t
                    rt = ok / len(mem)
                    if rt < T_["min_owner_round_trip"]:
                        continue
                    selfd = sum(1 for d in good if any(
                        blocks.get(p) is not None and qat(blocks[p], Op) == d for p in tabs[d]))
                    key = (selfd, rt, -T)
                    if T not in found or key > found[T]["_key"]:
                        found[T] = {"_key": key, "table": T, "form": form, "stride": s, "member_name": Np,
                                "member_owner": Op, "owner_round_trip": round(rt, 6),
                                "self_declared": round(selfd / len(good), 6), "members_checked": len(mem)}
    out = sorted(found.values(), key=lambda c: c["_key"], reverse=True)
    for c in out:
        c.pop("_key")
    return out


def _derive_type(m: Meta, mem: list, Np: int, Op: int, min_type: float) -> tuple:
    """Member field pointing at a named descriptor for (nearly) every property, other than the
    owner: the value type. Ties go to the field with the fewest distinct targets."""
    best = None
    for k in range(0, MEMBER_BLOCK, 8):
        if k in (Np, Op):
            continue
        tg = []
        for p in mem:
            b = m.mblock(p)
            t = qat(b, k) if b is not None else 0
            if m.dname(t):
                tg.append(t)
        cov = len(tg) / len(mem) if mem else 0.0
        if cov >= min_type:
            key = (cov, -len(set(tg)))
            if best is None or key > best[0]:
                best = (key, k, cov)
    return (best[1], round(best[2], 6)) if best else (None, 0.0)


def _vec8(m: Meta, a: int) -> tuple | None:
    h = m.src.read(a, 24)
    if h is None or len(h) != 24:
        return None
    b, e, c = struct.unpack("<QQQ", h)
    if b == 0 and e == 0:
        return ()
    if not (is_ptr(b) and b <= e <= c) or (e - b) % 8 or (e - b) // 8 > MAX_DERIVED:
        return None
    n = (e - b) // 8
    raw = m.src.read(b, n * 8) if n else b""
    if raw is None or len(raw) != n * 8:
        return None
    return tuple(qat(raw, i * 8) for i in range(n))


def _derive_hierarchy(m: Meta, descs: list, tb, min_base: float, min_rt: float) -> dict | None:
    """Base-class pointer: the base's property set is a subset of the class's. Among such fields
    prefer one confirmed by a derived-class list that points back (derived round trip), then the
    closest ancestor (largest base table)."""
    cands = []
    for B in range(0, DESC_BLOCK, 8):
        ok, size = 0, 0
        for d in descs:
            b = qat(m.rd.block(d, DESC_BLOCK) or b"\0" * DESC_BLOCK, B)
            if b == d or not m.dname(b):
                continue
            t, td = tb(b), tb(d)
            if t is not None and td is not None and set(t) <= set(td):
                ok += 1
                size += len(t)
        if ok >= min_base * len(descs):
            cands.append((B, ok, size))
    if not cands:
        return None
    pool = set(descs)
    for B, _ok, _sz in cands:
        for d in descs:
            b = qat(m.rd.block(d, DESC_BLOCK) or b"\0" * DESC_BLOCK, B)
            if m.dname(b):
                pool.add(b)
    best = None
    for B, ok, size in cands:
        for V in range(0, DESC_BLOCK - 24, 8):
            good = bad = 0
            for d in pool:
                v = _vec8(m, d + V)
                if v is None:
                    bad += 1
                    continue
                if not v:
                    continue
                if all(m.dname(c) and qat(m.rd.block(c, DESC_BLOCK) or b"\0" * DESC_BLOCK, B) == d
                       for c in v):
                    good += 1
                else:
                    bad += 1
            if good and good / (good + bad) >= min_rt:
                key = (1, good, ok, size)
                if best is None or key > best[0]:
                    best = (key, {"base": B, "derived": V, "derived_round_trip": round(good / (good + bad), 6),
                                  "derived_lists": good, "base_subset": round(ok / len(descs), 6)})
        key = (0, 0, ok, size)
        if best is None or key > best[0]:
            best = (key, {"base": B, "derived": None, "derived_round_trip": 0.0, "derived_lists": 0,
                          "base_subset": round(ok / len(descs), 6)})
    return best[1]


def reflect(m: Meta, descs: list, truth: set | None = None, **over) -> dict:
    T_ = {**THRESHOLDS, **{k: v for k, v in over.items() if v is not None}}
    doc: dict = {"kind": "engine_reflect", "schema": 1, "ok": False, "reason": "", "truth_checked": False,
                 "truth_given": truth is not None, "thresholds": T_,
                 "reflected_at": datetime.datetime.now(datetime.timezone.utc).isoformat()}
    descs = sorted({d for d in descs if m.dname(d)})
    doc["tree_classes"] = len(descs)
    if len(descs) < T_["min_classes"]:
        doc["reason"] = f"only {len(descs)} named class descriptors"
        return doc
    cands = _derive_table(m, descs, T_)
    if not cands:
        doc["reason"] = "no property table passes the owner round trip"
        return doc
    t, Ty, tcov = cands[0], None, 0.0
    for c in cands:
        mem = sorted({p for d in descs for p in (m.table(d, c["table"], c["stride"], c["form"]) or ())})
        ty, cov = _derive_type(m, mem[:MEMBER_SAMPLE], c["member_name"], c["member_owner"], T_["min_type"])
        if ty is not None:
            t, Ty, tcov = c, ty, cov
            break
    off = dict(t)
    off["tables_round_trip"] = len(cands)
    T, s, form, Np, Op = t["table"], t["stride"], t["form"], t["member_name"], t["member_owner"]

    def tb(d):
        return m.table(d, T, s, form)

    off["member_type"], off["type_coverage"] = Ty, tcov
    h = _derive_hierarchy(m, descs, tb, T_["min_base"], T_["min_derived_round_trip"])
    if h:
        off.update(h)
    doc["offsets"] = off

    # catalog: the tree's classes, their ancestors, and (with a derived list) every descendant
    allc = set(descs)
    if h:
        B = h["base"]
        for d in descs:
            x = d
            for _ in range(64):
                b = qat(m.rd.block(x, DESC_BLOCK) or b"\0" * DESC_BLOCK, B)
                if b == x or not m.dname(b) or tb(b) is None:
                    break
                allc.add(b)
                x = b
        if h["derived"] is not None:
            todo = list(allc)
            while todo:
                d = todo.pop()
                for c in _vec8(m, d + h["derived"]) or ():
                    if c not in allc and m.dname(c) and tb(c) is not None:
                        allc.add(c)
                        todo.append(c)
    classes: dict = {}
    pnames: set = set()
    for d in allc:
        nm = m.dname(d)
        props, inherited = [], 0
        for p in tb(d) or ():
            b = m.mblock(p)
            if b is None:
                continue
            pn = m.str_at(p + Np)
            if pn is None:
                continue
            pnames.add(pn)
            if qat(b, Op) != d:
                inherited += 1
                continue
            props.append([pn, m.dname(qat(b, Ty)) if Ty is not None else None])
        base = None
        if h:
            bb = qat(m.rd.block(d, DESC_BLOCK) or b"\0" * DESC_BLOCK, h["base"])
            base = m.dname(bb) if bb != d else None
        classes[nm] = {"base": base, "in_tree": d in descs, "properties": sorted(props),
                       "inherited": inherited}
    doc["classes"] = dict(sorted(classes.items()))
    doc["counts"] = {"classes": len(classes), "properties": len(pnames),
                     "declared": sum(len(c["properties"]) for c in classes.values())}
    checks = [("owner_round_trip", t["owner_round_trip"] >= T_["min_owner_round_trip"]),
              ("self_declared", t["self_declared"] >= T_["min_self_declared"]),
              ("member_type", Ty is not None), ("base", h is not None)]
    if h and h["derived"] is not None:
        checks.append(("derived_round_trip", h["derived_round_trip"] >= T_["min_derived_round_trip"]))
    if truth is not None:
        hit = sorted(pnames & truth)
        doc["truth"] = {"property_names_in_constants": len(hit), "of": len(pnames), "examples": hit[:30]}
        doc["truth_checked"] = True
        checks.append(("truth", len(hit) >= T_["min_truth_props"]))
    doc["ok"] = all(c for _n, c in checks)
    if not doc["ok"]:
        doc["reason"] = "checks failed: " + ", ".join(n for n, c in checks if not c)
    return doc


def tree_descriptors(src, lay: dict, max_nodes: int = 1_000_000) -> list | None:
    from .tree import acquire
    got = acquire(src, lay, max_nodes)
    if got is None:
        return None
    rd, w, _root = got
    D = lay["offsets"]["class_desc"]
    out = set()
    for a in w.addrs:
        b = rd.block(a)
        if b is not None:
            out.add(qat(b, D))
    return sorted(out)


def cli_engine_reflect(args) -> int:
    from ..proc.source import open_source
    from .calibrate import chunk_constants, resolve_engine_layout
    out = getattr(args, "out", None)
    if not out:
        print("engine reflect: --out DIR required", file=sys.stderr)
        return 2
    try:
        src = open_source(pid=getattr(args, "pid", None), name=getattr(args, "name", None),
                          dump=getattr(args, "source", None))
    except (LookupError, OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    lay = resolve_engine_layout(args, src)
    if lay is None:
        return 2
    truth = None
    ch = getattr(args, "chunks", None)
    if ch:
        try:
            truth = chunk_constants(ch)
        except (OSError, ValueError) as e:
            print(f"engine reflect: cannot read chunks: {e}", file=sys.stderr)
            return 2
    descs = tree_descriptors(src, lay)
    if descs is None:
        print("engine reflect: no root found with the calibrated offsets (is the client in a game?)",
              file=sys.stderr)
        return 1
    m = Meta(src, lay["offsets"]["class_name_in_desc"])
    doc = reflect(m, descs, truth, min_truth_props=getattr(args, "min_truth_props", None))
    d = os.path.join(out, "engine")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(out, REFLECT_REL)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=1)
    if getattr(args, "json", False):
        print(json.dumps({k: doc.get(k) for k in ("ok", "reason", "truth_checked", "offsets", "counts",
                                                   "truth")}))
    else:
        print(f"engine reflect: {'OK' if doc['ok'] else 'FAILED'} {doc.get('reason', '')}".rstrip())
        if "offsets" in doc:
            print("  offsets: " + ", ".join(f"{k}={v:#x}" if isinstance(v, int) and k not in (
                "stride", "members_checked", "derived_lists", "tables_round_trip") else f"{k}={v}" for k, v in doc["offsets"].items()))
        if "counts" in doc:
            c = doc["counts"]
            print(f"  classes={c['classes']} property names={c['properties']} declared={c['declared']}")
        if "truth" in doc:
            t = doc["truth"]
            print(f"  truth: {t['property_names_in_constants']} of {t['of']} property names in bytecode constants")
        print(f"  -> {path}")
    return 0 if doc["ok"] else 1
