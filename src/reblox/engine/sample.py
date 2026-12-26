"""`engine sample`: sample engine objects over time, offline only.

Per target instance each tick: one read of up to WINDOW (0x1000) bytes from the instance. The window
is cut, on the first read, at the first later offset that holds another object header (a main-module
vtable followed by its own self pointer at the calibrated self offset), so a neighbouring
allocation's bytes are not attributed to this instance. Every 4-byte slot is viewed as
float32 and int32, and every 8-byte slot as float64, and classified with the shape labels and score weights of trace/live.py
(imported, not copied). Classes with a derived transform additionally get position/rotation per
tick for EVERY (P2, K) copy the calibration recorded (no copy is preferred by guessing).

Qword-pairs that look like a user-mode pointer (high dword 1..0x7fff, value >= 0x10000) are
masked: their slots are never ranked and never written, so no raw address reaches the output.
Reads are single RPM calls (not torn-read guarded); a pointer-shaped pair that is really two
small ints is masked too (documented false negative)."""
from __future__ import annotations

import json
import math
import os
import re
import struct
import sys
import time

import numpy as np

from ..trace.live import (CHURN_WEIGHT, CLOCK_R2, CLOCK_TOL, DISTINCT_CAP, MIN_FLIPS, MIN_SAMPLES,
                          REL_EPS, SHAPE_PRIORITY, SHAPE_WEIGHT, _FieldStat, _median, _RawSink)
from ..trace.sample import default_clock
from .model import BIG_BLOCK, is_ptr, qat

TOP_FIELDS = 48
WINDOW = 0x1000
MAX_SERIES = 4
# An 8-byte slot whose float64 view is a clock or monotonic series is one float64 field: its two
# 4-byte halves are then not ranked on their own (they look erratic only because they are halves).
WHOLE_F64 = ("clock", "monotonic")
SCORE_DEFINITION = (
    "score = mean over read instances of a_i  +  0.5 * churn_fraction. a_i = max shape weight over the "
    "instance's changing, non-pointer slots (f32/i32 view of 4 bytes, f64 view of 8 bytes) and its transform position/rotation "
    "(oscillating 1.0, irregular 1.0, monotonic 0.5, counter 0.15, clock 0.1, constant 0). "
    "churn_fraction = instances that vanished after being read / instances read. Values only, never names."
)


def _safe(cls: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", cls)[:80] or "_"


def _fadd(st: _FieldStat, t: float, bits: int) -> None:
    v = struct.unpack("<f", struct.pack("<I", bits))[0]
    if math.isfinite(v):
        st.add(t, v)


def _dadd(st: _FieldStat, t: float, bits: int) -> None:
    v = struct.unpack("<d", struct.pack("<Q", bits))[0]
    if math.isfinite(v):
        st.add(t, v)


def _iadd(st: _FieldStat, t: float, bits: int) -> None:
    st.add(t, bits - (1 << 32) if bits >= 1 << 31 else bits)


class _Series:
    def __init__(self, p2: int | None, k: int):
        self.p2, self.k = p2, k
        self.pos = _FieldStat("vector")
        self.rows = [_FieldStat("vector") for _ in range(3)]
        self.reads = 0

    @property
    def key(self) -> tuple:
        return (self.p2, self.k)

    def label(self) -> dict:
        return {"via": None if self.p2 is None else f"+0x{self.p2:x}", "k": f"+0x{self.k:x}"}


class _Target:
    def __init__(self, addr: int, cls: str, idx: int, series: list[_Series]):
        self.addr, self.cls, self.idx, self.series = addr, cls, idx, series
        self.alive, self.read, self.end = True, False, "duration"
        self.prev: np.ndarray | None = None
        self.masked = np.zeros(WINDOW // 4, dtype=bool)
        self.limit: int | None = None
        self.stats: dict[int, tuple[_FieldStat, _FieldStat]] = {}
        self.stats64: dict[int, _FieldStat] = {}
        self.prev64: np.ndarray | None = None
        self.times64: list[float] = []
        self.ever: set[int] = set()
        self.times: list[float] = []
        self.miss = 0


def _ptr_pairs(q: np.ndarray) -> np.ndarray:
    hi = q >> np.uint64(32)
    return np.repeat((q >= np.uint64(0x10000)) & (hi >= np.uint64(1)) & (hi <= np.uint64(0x7FFF)), 2)


def _read_window(src, a: int):
    """WINDOW bytes from a, zero-padded past the end of a's page when the full read fails."""
    b = src.read(a, WINDOW)
    if b is not None and len(b) == WINDOW:
        return b
    n = ((a | 0xFFF) + 1) - a
    b = src.read(a, n)
    if b is None or len(b) != n or n < BIG_BLOCK:
        return None
    return b + b"\0" * (WINDOW - n), n


def object_limit(b: bytes, addr: int, S: int, lo: int, hi: int, valid: int) -> int:
    """Offset of the first following object header inside b (vtable in [lo, hi) and q(x+S) == addr+x),
    else the valid length."""
    for x in range(0x10, valid - S - 8 + 1, 8):
        if lo <= qat(b, x) < hi and qat(b, x + S) == addr + x:
            return x
    return valid


def sample_engine(src, lay: dict, by_class: dict[str, list[int]], classes: list[str], *, per_class: int,
                  duration: float, hz: float, lo: int, hi: int, clock=None, sleep=None,
                  raw: _RawSink | None = None) -> tuple[list[_Target], dict]:
    clock = clock or default_clock()
    sleep = sleep or time.sleep
    S = lay["offsets"]["self"]
    tcl = lay.get("transform", {}).get("classes", {})
    targets: list[_Target] = []
    for cls in classes:
        addrs = by_class[cls]
        step = max(1, len(addrs) // per_class)
        t = tcl.get(cls) or {}
        spec: list[tuple] = []
        for v in t.get("via_pointer", []):
            if v.get("per_instance"):
                spec += [(v["offset"], k["k"]) for k in v["k"]]
        spec += [(None, k["k"]) for k in t.get("direct", [])]
        for a in addrs[::step][:per_class]:
            targets.append(_Target(a, cls, len(targets), [_Series(p, k) for p, k in spec[:MAX_SERIES]]))
    period = 1.0 / hz
    t0 = clock()
    ticks, stop = 0, "duration"
    try:
        while True:
            if not any(t.alive for t in targets):
                stop = "all_gone"
                break
            if clock() - t0 >= duration:
                break
            for tg in targets:
                if tg.alive:
                    _tick(src, tg, S, lo, hi, clock() - t0, raw, tcl)
            ticks += 1
            nxt = t0 + ticks * period
            now = clock()
            if nxt > now:
                sleep(nxt - now)
    except KeyboardInterrupt:
        stop = "interrupted"
    if raw is not None:
        raw.close()
    el = clock() - t0
    return targets, {"ticks": ticks, "elapsed_s": el, "achieved_hz": ticks / el if el > 0 else 0.0,
                     "stop": stop}


def _tick(src, tg: _Target, S: int, lo: int, hi: int, t: float, raw, tcl) -> None:
    r = _read_window(src, tg.addr)
    valid = WINDOW
    if isinstance(r, tuple):
        r, valid = r
    b = r
    if b is None:
        tg.miss += 1
        if tg.miss >= 5:
            tg.alive, tg.end = False, "unreadable" if tg.read else "never_read"
        return
    if not (lo <= qat(b, 0) < hi and qat(b, S) == tg.addr):
        tg.alive, tg.end = False, "gone" if tg.read else "never_read"
        return
    tg.miss = 0
    if tg.limit is None:
        tg.limit = object_limit(b, tg.addr, S, lo, hi, valid)
        tg.masked[tg.limit // 4:] = True
    first = not tg.read
    tg.read = True
    cur = np.frombuffer(b, dtype="<u4")
    pm = _ptr_pairs(np.frombuffer(b, dtype="<u8"))
    newly = pm & ~tg.masked
    tg.masked |= pm
    for s in np.nonzero(newly)[0]:
        tg.stats.pop(int(s), None)
        tg.stats64.pop(int(s) // 2, None)
    cur64 = np.frombuffer(b, dtype="<u8")
    m64 = tg.masked[0::2] | tg.masked[1::2]
    if tg.prev64 is not None:
        for q in np.nonzero((cur64 != tg.prev64) & ~m64)[0]:
            q = int(q)
            if q not in tg.stats64:
                ds = _FieldStat("number")
                _dadd(ds, tg.times[-1], int(tg.prev64[q]))
                tg.stats64[q] = ds
    for q, ds in tg.stats64.items():
        if not m64[q]:
            _dadd(ds, t, int(cur64[q]))
    tg.prev64 = cur64.copy()
    if tg.prev is not None:
        for s in np.nonzero((cur != tg.prev) & ~tg.masked)[0]:
            s = int(s)
            if s not in tg.stats:
                fs, is_ = _FieldStat("number"), _FieldStat("number")
                for tt in tg.times:
                    _fadd(fs, tt, int(tg.prev[s]))
                    _iadd(is_, tt, int(tg.prev[s]))
                tg.stats[s] = (fs, is_)
                tg.ever.add(s)
    for s, (fs, is_) in tg.stats.items():
        v = int(cur[s])
        _fadd(fs, t, v)
        _iadd(is_, t, v)
    line = None
    if raw is not None:
        if first:
            z = cur.copy()
            z[tg.masked] = 0
            line = {"i": tg.idx, "t": t, "b0": z.tobytes().hex()}
        else:
            ch = np.nonzero((cur != tg.prev) & ~tg.masked)[0]
            line = {"i": tg.idx, "t": t, "d": {f"0x{int(s) * 4:03x}": int(cur[s]) for s in ch}}
    tfs = []
    for se in tg.series:
        if se.p2 is None:
            a = tg.addr + se.k
        else:
            p = qat(b, se.p2)
            if not is_ptr(p):
                continue
            a = p + se.k
        d = src.read(a, 48)
        if d is None or len(d) != 48:
            continue
        f = struct.unpack("<12f", d)
        if not all(math.isfinite(x) for x in f):
            continue
        se.reads += 1
        se.pos.add(t, f[9:12])
        for r in range(3):
            se.rows[r].add(t, f[3 * r:3 * r + 3])
        tfs.append({**se.label(), "pos": list(f[9:12]), "rot": list(f[:9])})
    if raw is not None:
        if tfs:
            line["tf"] = tfs
        raw.add(_safe(tg.cls), line)
    tg.times.append(t)
    tg.prev = cur.copy()


def build_report(targets: list[_Target], classes: list[str], counts: dict[str, int]) -> dict:
    out: dict = {}
    for cls in classes:
        lst = [t for t in targets if t.cls == cls]
        read = [t for t in lst if t.read]
        n = len(read)
        churn = sum(1 for t in read if t.end == "gone")
        agg: dict = {}
        a_vals = []
        changing_inst = 0
        for t in read:
            a, any_ch = 0.0, False
            views = [(q * 2, "f64", ds) for q, ds in t.stats64.items() if not t.masked[q * 2: q * 2 + 2].any()]
            whole = {h for s, _k, st in views if st.n and st.summary()["shape"] in WHOLE_F64 for h in (s, s + 1)}
            views += [(s, kind, st) for s, (fs, is_) in t.stats.items() if s not in whole
                      for kind, st in (("f32", fs), ("i32", is_))]
            for s, kind, st in views:
                if st.n < 1:
                    continue
                sm = st.summary()
                if sm["changed"]:
                    any_ch = True
                    a = max(a, SHAPE_WEIGHT[sm["shape"]])
                    agg.setdefault((s, kind), []).append(sm)
            for se in t.series:
                for st in [se.pos] + se.rows:
                    if st.n:
                        sm = st.summary()
                        if sm["changed"]:
                            any_ch = True
                            a = max(a, SHAPE_WEIGHT[sm["shape"]])
            a_vals.append(a)
            changing_inst += any_ch
        fields = []
        for (s, kind), sms in agg.items():
            shapes: dict[str, int] = {}
            for sm in sms:
                shapes[sm["shape"]] = shapes.get(sm["shape"], 0) + 1
            top = min(shapes, key=SHAPE_PRIORITY.index)
            sl = [sm["slope"] for sm in sms if sm["shape"] == top and sm["slope"] is not None]
            fields.append({"field": f"+0x{s * 4:03x} {kind}", "shape": top, "shapes": shapes,
                           "instances_changed": len(sms), "of": n,
                           "score": round(SHAPE_WEIGHT[top] * len(sms) / n, 4) if n else 0.0,
                           "distinct": max(sm["distinct"] for sm in sms),
                           "slope": _median(sl) if top in ("clock", "monotonic", "counter") else None,
                           "_k": (s, kind)})
        fields.sort(key=lambda f: (-f["score"], -f["instances_changed"], f["_k"][0], f["_k"][1]))
        for f in fields:
            del f["_k"]
        tf = []
        for key in sorted({se.key for t in read for se in t.series}, key=lambda k: (k[0] is not None, k)):
            ses = [se for t in read for se in t.series if se.key == key and se.reads]
            if not ses:
                continue
            sums = [se.pos.summary() for se in ses]
            shapes: dict[str, int] = {}
            for sm in sums:
                shapes[sm["shape"]] = shapes.get(sm["shape"], 0) + 1
            top = min(shapes, key=SHAPE_PRIORITY.index)
            tf.append({**ses[0].label(), "instances": len(ses), "pos_moved": sum(sm["changed"] for sm in sums),
                       "pos_shape": top, "pos_shapes": shapes,
                       "rot_moved": sum(any(r.summary()["changed"] for r in se.rows) for se in ses),
                       "reads": sum(se.reads for se in ses)})
        cs = churn / n if n else 0.0
        out[cls] = {"class": cls, "instances_total": counts[cls], "instances_sampled": len(lst),
                    "instances_read": n, "never_read": sum(1 for t in lst if not t.read), "churn": churn,
                    "frac_changing": changing_inst / n if n else 0.0,
                    "changing_slots": len({s for t in read for s in t.ever if s not in t.masked}),
                    "object_bytes": sorted({t.limit for t in read if t.limit is not None}),
                    "pointer_masked_slots": max((int(t.masked[:(t.limit or WINDOW) // 4].sum()) for t in read),
                                                default=0),
                    "transform": tf, "fields": fields[:TOP_FIELDS],
                    "fields_truncated": max(0, len(fields) - TOP_FIELDS),
                    "score": (sum(a_vals) / n if n else 0.0) + CHURN_WEIGHT * cs}
    return out


def cli_engine_sample(args) -> int:
    from ..graph.layout import source_identity
    from ..proc.source import open_source
    from .calibrate import resolve_engine_layout
    from .scan import main_module_range
    from .tree import acquire, describe
    g = lambda n, d=None: getattr(args, n, d) if getattr(args, n, None) is not None else d
    out = g("out")
    duration, hz = float(g("duration", 10.0)), float(g("hz", 10.0))
    per_class, max_classes = int(g("per_class", 4)), int(g("max_classes", 400))
    want = g("klass") or []
    bad = None
    if not out:
        bad = "--out DIR required"
    elif not (duration > 0 and math.isfinite(duration)):
        bad = "--duration must be > 0"
    elif not (hz > 0 and math.isfinite(hz)):
        bad = "--hz must be > 0"
    elif per_class < 1:
        bad = "--per-class must be >= 1"
    elif max_classes < 1:
        bad = "--max-classes must be >= 1"
    if bad:
        print(f"engine sample: {bad}", file=sys.stderr)
        return 2
    try:
        src = open_source(pid=g("pid"), name=g("name"), dump=g("source"))
    except (LookupError, OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    lay = resolve_engine_layout(args, src)
    if lay is None:
        return 2
    try:
        got = acquire(src, lay)
        lo, hi, _n, _h = main_module_range(src)
    except ValueError as e:
        print(f"engine sample: {e}", file=sys.stderr)
        return 1
    if got is None:
        print("engine sample: no root found with the calibrated offsets", file=sys.stderr)
        return 1
    rd, w, _root = got
    cls_list, _names = describe(rd, w, lay)
    by_class: dict[str, list[int]] = {}
    for a, c in zip(w.addrs, cls_list):
        if c:
            by_class.setdefault(c, []).append(a)
    tcl = lay.get("transform", {}).get("classes", {})
    if want:
        miss = [c for c in want if c not in by_class]
        if miss:
            print(f"engine sample: class not in the live tree: {', '.join(miss)}", file=sys.stderr)
            return 2
        classes = list(dict.fromkeys(want))
    else:
        classes = sorted(by_class, key=lambda c: (not (tcl.get(c) or {}).get("derived"), -len(by_class[c]), c))
        classes = classes[:max_classes]
    if want and len(classes) > max_classes:
        classes = classes[:max_classes]
    raw_dir = os.path.join(out, "engine", "raw") if g("raw") else None
    if raw_dir and os.path.isdir(raw_dir):
        for fn in os.listdir(raw_dir):
            if fn.endswith(".jsonl"):
                os.remove(os.path.join(raw_dir, fn))
    raw = _RawSink(raw_dir) if raw_dir else None
    targets, run = sample_engine(src, lay, by_class, classes, per_class=per_class, duration=duration, hz=hz,
                                 lo=lo, hi=hi, raw=raw)
    counts = {c: len(by_class[c]) for c in classes}
    rep = build_report(targets, classes, counts)
    order = sorted(rep, key=lambda c: (-rep[c]["score"], -rep[c]["instances_total"], c))
    doc = {"kind": "engine_sample", "schema": 1,
           "params": {"duration": duration, "hz": hz, "per_class": per_class, "max_classes": max_classes,
                      "classes": classes, "raw": bool(raw),
                      "thresholds": {"min_samples": MIN_SAMPLES, "clock_tol": CLOCK_TOL, "clock_r2": CLOCK_R2,
                                     "min_flips": MIN_FLIPS, "distinct_cap": DISTINCT_CAP, "rel_eps": REL_EPS,
                                     "window_bytes": WINDOW, "slots": WINDOW // 4, "top_fields": TOP_FIELDS}},
           "calibration": {"truth_checked": bool(lay.get("truth_checked"))},
           "source": source_identity(src), "score_definition": SCORE_DEFINITION,
           "shape_weights": SHAPE_WEIGHT, "churn_weight": CHURN_WEIGHT, "run": run,
           "ranking": order, "classes": {c: rep[c] for c in order}}
    d = os.path.join(out, "engine")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "sample.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=1)
    n_read = sum(r["instances_read"] for r in rep.values())
    if g("json"):
        print(json.dumps({"classes": len(rep), "instances_read": n_read, "run": run, "top": order[:20]}))
    else:
        print(f"engine sample: {len(rep)} classes, {n_read} instances read, {run['ticks']} ticks "
              f"({run['achieved_hz']:.1f} Hz achieved), stop {run['stop']} -> {path}")
        for c in order[:15]:
            r = rep[c]
            top = ", ".join(f"{f['field']}:{f['shape']}" for f in r["fields"][:3])
            tfx = "; ".join(f"pos {x['pos_shape']}" for x in r["transform"][:1])
            print(f"  {c:20} score {r['score']:.3f} read {r['instances_read']:>3} {tfx} {top}")
    return 0 if n_read else 1
