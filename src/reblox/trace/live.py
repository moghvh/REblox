"""`discover live`: find live state without being told where it is.

Takes the classes and instance addresses found by `graph instances --discover`, samples every
numeric/bool/vector field of a few instances per class in one round-robin loop, and reduces each
field stream to streaming statistics (no raw traces are kept in memory). Each field gets a
generic shape label from its values alone, each class a score. No field or class names are
used anywhere in this module; the only inputs are values, times and the graph rows.

Read-only: values are read through the same guarded TableReader/Sampler as `sample`.
"""
from __future__ import annotations

import json
import math
import os
import time
from dataclasses import dataclass, field
from typing import Callable

from ..graph.layout import LayoutProfile
from ..graph.tables import decode_table_ex, read_rows
from ..proc.source import MemorySource
from .sample import Sampler, default_clock

# ---------------------------------------------------------------- thresholds (documented in README)
MIN_SAMPLES = 4          # fewer samples than this (and not constant) -> "insufficient"
CLOCK_TOL = 0.10         # |slope| within 10 % of 1 (seconds) or 1000 (ms) -> clock
CLOCK_R2 = 0.98          # and the line must actually fit
MIN_FLIPS = 3            # >= this many sign changes of the first difference -> oscillating
DISTINCT_CAP = 512       # distinct-value set is capped (distinct_capped=true past this)
REL_EPS = 1e-9           # |diff| <= REL_EPS * max(1,|v|) is "unchanged"

# shape -> weight in the class score; also the priority order (highest wins when merging)
SHAPE_WEIGHT = {"oscillating": 1.0, "irregular": 1.0, "monotonic": 0.5, "counter": 0.15,
                "clock": 0.1, "insufficient": 0.0, "constant": 0.0}
SHAPE_PRIORITY = ["oscillating", "irregular", "monotonic", "counter", "clock", "insufficient", "constant"]
CHURN_WEIGHT = 0.5

SCORE_DEFINITION = (
    "score = mean over read instances of a_i  +  0.5 * churn_fraction. "
    "a_i = max shape weight over the instance's changing fields "
    "(oscillating 1.0, irregular 1.0, monotonic 0.5, counter 0.15, clock 0.1, constant/insufficient 0; "
    "0 when nothing changes). churn_fraction = instances that vanished after being read / instances read. "
    "Depends only on values, never on names. Ties: more discovered instances, then class id."
)


def _kind_of(v) -> str | None:
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "number"
    if isinstance(v, (list, tuple)) and len(v) == 3 and all(isinstance(x, (int, float)) for x in v):
        return "vector"
    return None


class _Stream:
    """Streaming statistics of one scalar component."""
    __slots__ = ("n", "first", "last", "t0", "changes", "up", "down", "nz", "flips", "last_sign",
                 "integral", "st", "sv", "stt", "stv", "svv", "tlast")

    def __init__(self):
        self.n = self.changes = self.up = self.down = self.nz = self.flips = 0
        self.first = self.last = self.t0 = self.tlast = 0.0
        self.last_sign = 0
        self.integral = True
        self.st = self.sv = self.stt = self.stv = self.svv = 0.0

    def add(self, t: float, v: float) -> bool:
        """Returns True when v differs from the previous value."""
        moved = False
        if self.n == 0:
            self.first, self.t0 = v, t
        else:
            d = v - self.last
            if abs(d) > REL_EPS * max(1.0, abs(v), abs(self.last)):
                moved = True
                self.changes += 1
                self.nz += 1
                sign = 1 if d > 0 else -1
                if sign > 0:
                    self.up += 1
                else:
                    self.down += 1
                if self.last_sign and sign != self.last_sign:
                    self.flips += 1
                self.last_sign = sign
        if self.integral and v != math.floor(v):
            self.integral = False
        x, y = t - self.t0, v - self.first
        self.st += x; self.sv += y; self.stt += x * x; self.stv += x * y; self.svv += y * y
        self.n += 1
        self.last, self.tlast = v, t
        return moved

    def fit(self) -> tuple[float | None, float]:
        """(least-squares slope in value-units per second, r2)."""
        n = self.n
        den = n * self.stt - self.st * self.st
        if n < 2 or den <= 0:
            return None, 0.0
        slope = (n * self.stv - self.st * self.sv) / den
        vden = n * self.svv - self.sv * self.sv
        if vden <= 0:
            return slope, 1.0
        r = (n * self.stv - self.st * self.sv) / math.sqrt(den * vden)
        return slope, r * r

    def shape(self) -> tuple[str, float | None]:
        if self.n == 0:                  # never held a finite value: not the same as constant
            return "insufficient", None
        slope, r2 = self.fit()
        if self.nz == 0:
            return "constant", None
        if self.n < MIN_SAMPLES:
            return "insufficient", slope
        mono = self.down == 0 or self.up == 0
        if mono and slope is not None and r2 >= CLOCK_R2:
            a = abs(slope)
            if abs(a - 1.0) <= CLOCK_TOL or abs(a - 1000.0) <= CLOCK_TOL * 1000.0:
                return "clock", slope
        if mono:
            if self.down == 0 and self.integral:
                return "counter", slope
            return "monotonic", slope
        if self.flips >= MIN_FLIPS:
            return "oscillating", slope
        return "irregular", slope


class _FieldStat:
    __slots__ = ("kind", "comps", "distinct", "capped", "n", "changes", "t_first", "t_last")

    def __init__(self, kind: str):
        self.kind = kind
        self.comps = [_Stream() for _ in range(3 if kind == "vector" else 1)]
        self.distinct: set = set()
        self.capped = False
        self.n = self.changes = 0
        self.t_first = self.t_last = 0.0

    def add(self, t: float, v) -> None:
        vals = [float(x) for x in v] if isinstance(v, (list, tuple)) else [float(v)]
        if len(vals) != len(self.comps):
            return
        if self.n == 0:
            self.t_first = t
        moved = False
        for s, x in zip(self.comps, vals):
            moved |= s.add(t, x)
        if moved:
            self.changes += 1
        if not self.capped:
            self.distinct.add(tuple(vals))
            if len(self.distinct) > DISTINCT_CAP:
                self.capped = True
                self.distinct.clear()
        self.n += 1
        self.t_last = t

    def summary(self) -> dict:
        shapes = [s.shape() for s in self.comps]
        labels = [lb for lb, _ in shapes]
        best = min(range(len(labels)), key=lambda i: SHAPE_PRIORITY.index(labels[i]))
        span = self.t_last - self.t_first
        return {"kind": self.kind, "n_samples": self.n,
                "distinct": len(self.distinct) if not self.capped else DISTINCT_CAP + 1,
                "distinct_capped": self.capped, "changed": self.changes > 0,
                "change_rate": (self.changes / span) if span > 0 else 0.0,
                "shape": labels[best], "slope": shapes[best][1],
                "components": labels if len(labels) > 1 else None}


@dataclass
class Target:
    cid: str
    addr: int
    fields: dict            # name -> key (identity map)
    kinds: dict             # name -> "number" | "bool" | "vector"
    keys: frozenset


@dataclass
class _Inst:
    tgt: Target
    smp: Sampler
    stats: dict = field(default_factory=dict)
    alive: bool = True
    read: bool = False
    end: str | None = None   # "gone" | "signature" | "unreadable" | "never_read" | None
    next_sig: float = 0.0
    idx: int = 0


# ---------------------------------------------------------------- graph input
def find_graph_dir(path: str) -> str | None:
    for c in (path, os.path.join(path, "graph")):
        if os.path.isfile(os.path.join(c, "classes.json")):
            return c
    return None


def select_targets(graph_dir: str, per_class: int, max_classes: int | None) -> tuple[list[Target], dict]:
    """Instances to sample: classes by descending instance count, per_class instances spread evenly
    over each class's address-sorted rows. Returns (targets, {cid: discovery info})."""
    with open(os.path.join(graph_dir, "classes.json"), encoding="utf-8") as f:
        classes = json.load(f)
    order = sorted(classes, key=lambda c: (-classes[c]["count"], c))
    if max_classes:
        order = order[:max_classes]
    targets: list[Target] = []
    info: dict = {}
    for cid in order:
        info[cid] = {"keys": classes[cid]["keys"], "count": classes[cid]["count"], "rows": 0}
        p = os.path.join(graph_dir, "tables", f"{cid}.jsonl")
        if not os.path.isfile(p):
            continue
        _h, rows = read_rows(p)
        rows.sort(key=lambda r: int(r["addr"], 16))
        info[cid]["rows"] = len(rows)
        if not rows:
            continue
        k = min(per_class, len(rows))
        idx = sorted({(i * len(rows)) // k for i in range(k)})
        keys = frozenset(classes[cid]["keys"])
        for i in idx:
            r = rows[i]
            kinds = {n: kd for n, v in r.get("fields", {}).items() if (kd := _kind_of(v))}
            if not kinds:
                continue
            targets.append(Target(cid, int(r["addr"], 16), {n: n for n in kinds}, kinds, keys))
    return targets, info


# ---------------------------------------------------------------- sampling loop
class _RawSink:
    def __init__(self, d: str):
        self.d, self.buf = d, {}
        os.makedirs(d, exist_ok=True)

    def add(self, cid: str, line: dict) -> None:
        b = self.buf.setdefault(cid, [])
        b.append(json.dumps(line))
        if len(b) >= 2000:
            self.flush(cid)

    def flush(self, cid: str) -> None:
        b = self.buf.get(cid)
        if b:
            with open(os.path.join(self.d, f"{cid}.jsonl"), "a", encoding="utf-8") as f:
                f.write("\n".join(b) + "\n")
            b.clear()

    def close(self) -> None:
        for c in list(self.buf):
            self.flush(c)


def sample_live(src: MemorySource, layout: LayoutProfile, targets: list[Target], duration: float,
                hz: float, clock: Callable[[], float] | None = None,
                sleep: Callable[[float], None] | None = None, sig_every: float = 1.0,
                raw: _RawSink | None = None) -> tuple[list[_Inst], dict]:
    clock = clock or default_clock()
    sleep = sleep or time.sleep
    period = 1.0 / hz
    keycache: dict = {}
    sigcache: dict = {}
    insts: list[_Inst] = []
    for tg in targets:
        s = Sampler(src, tg.addr, tg.fields, layout=layout, clock=clock, sleep=sleep, hz=hz,
                    give_up=max(5, int(hz * 2)), keycache=keycache, label=tg.cid, partial=True)
        i = _Inst(tg, s, idx=len(insts))
        i.stats = {n: _FieldStat(k) for n, k in tg.kinds.items()}
        insts.append(i)
    t0 = clock()
    for n, i in enumerate(insts):
        i.smp.start()
        i.next_sig = (n / max(1, len(insts))) * sig_every
    ticks, stop = 0, "duration"
    try:
        while True:
            alive = [i for i in insts if i.alive]
            if not alive:
                stop = "all_gone"
                break
            if clock() - t0 >= duration:
                break
            for n, i in enumerate(alive):
                if n and n % 256 == 0 and clock() - t0 >= duration:
                    break
                s = i.smp
                prev = s.samples[-1] if s.samples else None
                s.poll()
                cur = s.samples[-1] if s.samples else None
                if cur is not None and cur is not prev:
                    del s.samples[:-1]
                    i.read = True
                    t = cur["t"]
                    for name, st in i.stats.items():
                        if name in cur:          # a nil or infinite value is left out of the sample
                            st.add(t, cur[name])
                    if raw is not None:
                        raw.add(i.tgt.cid, {"i": i.idx, "t": t,
                                            **{k: cur[k] for k in i.stats if k in cur}})
                if s.done():
                    i.alive = False
                    i.end = ("gone" if s.stop_reason == "table_gone" else "unreadable") if i.read else "never_read"
                    continue
                now = clock() - t0
                if i.read and now >= i.next_sig:
                    i.next_sig = now + sig_every
                    r = decode_table_ex(src, i.tgt.addr, layout, sigcache)
                    if r is None or frozenset(r["fields"]) != i.tgt.keys:
                        i.alive, i.end = False, "signature" if r is not None else "gone"
            ticks += 1
            nxt = t0 + ticks * period
            now = clock()
            if nxt > now:
                sleep(nxt - now)
    except KeyboardInterrupt:
        stop = "interrupted"
    if raw is not None:
        raw.close()
    elapsed = clock() - t0
    return insts, {"ticks": ticks, "elapsed_s": elapsed, "achieved_hz": (ticks / elapsed) if elapsed > 0 else 0.0,
                   "stop": stop}


# ---------------------------------------------------------------- reduction
def _median(xs: list[float]) -> float | None:
    xs = sorted(xs)
    return None if not xs else xs[len(xs) // 2]


def build_classes(insts: list[_Inst], info: dict) -> dict:
    by_cls: dict[str, list[_Inst]] = {}
    for i in insts:
        by_cls.setdefault(i.tgt.cid, []).append(i)
    out: dict = {}
    for cid, d in info.items():
        lst = by_cls.get(cid, [])
        read = [i for i in lst if i.read]
        churn = sum(1 for i in read if i.end in ("gone", "signature"))
        a_vals: list[float] = []
        changing_inst = 0
        flds: dict[str, dict] = {}
        per_field: dict[str, list[dict]] = {}
        for i in read:
            a, any_changed = 0.0, False
            for name, st in i.stats.items():
                sm = st.summary()
                per_field.setdefault(name, []).append(sm)
                if sm["changed"]:
                    any_changed = True
                    a = max(a, SHAPE_WEIGHT[sm["shape"]])
            a_vals.append(a)
            changing_inst += any_changed
        for name, sms in per_field.items():
            shapes: dict[str, int] = {}
            for sm in sms:
                shapes[sm["shape"]] = shapes.get(sm["shape"], 0) + 1
            top = min(shapes, key=SHAPE_PRIORITY.index)
            slopes = [sm["slope"] for sm in sms if sm["shape"] == top and sm["slope"] is not None]
            flds[name] = {"kind": sms[0]["kind"], "shape": top, "shapes": shapes,
                          "components": next(sm["components"] for sm in sms if sm["shape"] == top),
                          "n_samples": sum(sm["n_samples"] for sm in sms),
                          "distinct": max(sm["distinct"] for sm in sms),
                          "distinct_capped": any(sm["distinct_capped"] for sm in sms),
                          "changed": any(sm["changed"] for sm in sms),
                          "instances_changed": sum(1 for sm in sms if sm["changed"]),
                          "change_rate": sum(sm["change_rate"] for sm in sms) / len(sms),
                          "slope": _median(slopes) if top in ("clock", "monotonic", "counter") else None}
        n_read = len(read)
        churn_frac = churn / n_read if n_read else 0.0
        score = (sum(a_vals) / n_read if n_read else 0.0) + CHURN_WEIGHT * churn_frac
        out[cid] = {
            "class": cid, "n_keys": len(d["keys"]), "keys": d["keys"], "instances_discovered": d["count"],
            "instances_sampled": len(lst), "instances_read": n_read,
            "never_read": sum(1 for i in lst if not i.read), "churn": churn,
            "unreadable": sum(1 for i in read if i.end == "unreadable"),
            "frac_changing": changing_inst / n_read if n_read else 0.0,
            "changing_fields": {n: f["shape"] for n, f in flds.items() if f["changed"]},
            "fields": flds, "score": score,
        }
    return out


def rank(classes: dict) -> list[str]:
    return sorted(classes, key=lambda c: (-classes[c]["score"], -classes[c]["instances_discovered"], c))


# ---------------------------------------------------------------- optional game/engine label
def label_classes(classes: dict, chunks_path: str) -> dict:
    """Add classes[cid]['label'] / ['label_counts'] from chunk string constants. A key string seen
    only in game-classified chunks counts for game, only in engine-classified chunks for engine; keys
    seen in both or in neither are neutral. Label = whichever side has more own keys, else unknown."""
    from ..bytecode.chunks import load_index
    from ..bytecode.classify import classify
    infos = load_index(chunks_path)
    cj = os.path.join(chunks_path if os.path.isdir(chunks_path) else os.path.dirname(chunks_path) or ".",
                      "classify.json")
    buckets = None
    if os.path.isfile(cj):
        try:
            with open(cj, encoding="utf-8") as f:
                buckets = {h: v["bucket"] for h, v in json.load(f).items()}
        except (OSError, ValueError, KeyError, TypeError):
            buckets = None
    if buckets is None or any(ci.header_hash not in buckets for ci in infos):
        buckets = {h: v["bucket"] for h, v in classify(infos).items()}
    flag: dict[str, int] = {}
    for ci in infos:
        b = buckets.get(ci.header_hash)
        bit = 1 if b == "game" else 2 if b == "engine" else 0
        if bit:
            for s in ci.strings:
                if s:
                    flag[s] = flag.get(s, 0) | bit
    for c in classes.values():
        g = e = both = none = 0
        for k in c["keys"]:
            f = flag.get(k, 0)
            if f == 1: g += 1
            elif f == 2: e += 1
            elif f == 3: both += 1
            else: none += 1
        c["label"] = "game" if g > e else "engine" if e > g else "unknown"
        c["label_counts"] = {"game_only": g, "engine_only": e, "both": both, "neither": none}
    return {"chunks": chunks_path, "n_chunks": len(infos)}


# ---------------------------------------------------------------- CLI
def run_live(src, layout, graph_dir: str, duration: float, hz: float, per_class: int,
             max_classes: int | None, clock=None, sleep=None, raw_dir: str | None = None,
             sig_every: float = 1.0) -> tuple[dict, dict]:
    targets, info = select_targets(graph_dir, per_class, max_classes)
    raw = _RawSink(raw_dir) if raw_dir else None
    insts, run = sample_live(src, layout, targets, duration, hz, clock, sleep, sig_every, raw)
    return build_classes(insts, info), run


def _fmt_table(classes: dict, order: list[str], n: int = 20) -> str:
    lines = [f"{'#':>2} {'class':12} {'score':>6} {'inst':>5} {'chg%':>5} {'churn':>5} {'lbl':7} changing fields (shape)"]
    for r, cid in enumerate(order[:n], 1):
        c = classes[cid]
        fl = ", ".join(f"{k}:{v}" for k, v in list(c["changing_fields"].items())[:4])
        if len(c["changing_fields"]) > 4:
            fl += f", +{len(c['changing_fields']) - 4}"
        lines.append(f"{r:>2} {cid:12} {c['score']:6.3f} {c['instances_read']:>5} {100 * c['frac_changing']:5.0f} "
                     f"{c['churn']:>5} {c.get('label', '-'):7} {fl}")
    return "\n".join(lines)


def cli_discover_live(args) -> int:
    from ..graph.layout import resolve_layout, source_identity
    from ..proc.source import open_source
    g = lambda n, d=None: getattr(args, n, d) if getattr(args, n, None) is not None else d
    out = g("out")
    duration, hz = float(g("duration", 30.0)), float(g("hz", 10.0))
    per_class, max_classes = int(g("per_class", 4)), g("max_classes")
    bad = None
    if not out:
        bad = "--out DIR required"
    elif not (duration > 0 and math.isfinite(duration)):
        bad = "--duration must be > 0"
    elif not (hz > 0 and math.isfinite(hz)):
        bad = "--hz must be > 0"
    elif per_class < 1:
        bad = "--per-class must be >= 1"
    elif max_classes is not None and int(max_classes) < 1:
        bad = "--max-classes must be >= 1"
    gdir = find_graph_dir(g("graph") or out) if out or g("graph") else None
    if not bad and gdir is None:
        bad = f"no graph/classes.json under {g('graph') or out} (run `graph instances --discover --out DIR`)"
    if not bad and g("chunks") and not os.path.exists(g("chunks")):
        bad = f"--chunks {g('chunks')} not found"
    if bad:
        print(f"discover live: {bad}")
        return 2
    try:
        src = open_source(pid=g("pid"), name=g("name"), dump=g("source"))
    except (LookupError, OSError, ValueError) as e:
        print(f"error: {e}")
        return 1
    L = resolve_layout(args, src, gdir, out)
    if L is None:
        return 2
    cal_path = g("calibration")
    if not cal_path and not g("unsafe_default_layout"):
        from ..graph.layout import default_calibration_path
        cal_path = default_calibration_path(out, gdir)
    truth_checked = None
    if cal_path:
        try:
            with open(cal_path, encoding="utf-8") as f:
                truth_checked = bool(json.load(f).get("truth_checked", False))
        except (OSError, ValueError):
            pass
    try:
        raw_dir = os.path.join(out, "raw") if g("raw") else None
        os.makedirs(out, exist_ok=True)
        if raw_dir and os.path.isdir(raw_dir):
            for fn in os.listdir(raw_dir):          # raw is appended; start clean
                if fn.endswith(".jsonl"):
                    os.remove(os.path.join(raw_dir, fn))
        classes, run = run_live(src, L, gdir, duration, hz, per_class,
                                int(max_classes) if max_classes else None, raw_dir=raw_dir)
    except (OSError, ValueError) as e:
        print(f"discover live: {e}")
        return 2
    chunk_info = None
    if g("chunks"):
        try:
            chunk_info = label_classes(classes, g("chunks"))
        except (OSError, ValueError, KeyError, TypeError) as e:
            print(f"discover live: cannot use --chunks: {e}")
            return 2
    order = rank(classes)
    doc = {"kind": "discover_live", "schema": 1,
           "params": {"duration": duration, "hz": hz, "per_class": per_class, "max_classes": max_classes,
                      "graph": gdir, "chunks": g("chunks"), "raw": bool(g("raw")),
                      "thresholds": {"min_samples": MIN_SAMPLES, "clock_tol": CLOCK_TOL, "clock_r2": CLOCK_R2,
                                     "min_flips": MIN_FLIPS, "distinct_cap": DISTINCT_CAP, "rel_eps": REL_EPS}},
           "calibration": {"path": cal_path, "truth_checked": truth_checked,
                           "unsafe_default_layout": bool(g("unsafe_default_layout", False))},
           "source": source_identity(src), "chunks_info": chunk_info,
           "score_definition": SCORE_DEFINITION, "shape_weights": SHAPE_WEIGHT, "churn_weight": CHURN_WEIGHT,
           "run": run, "n_classes": len(classes),
           "ranking": order, "classes": {c: classes[c] for c in order}}
    with open(os.path.join(out, "live.json"), "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=1)
    n_read = sum(c["instances_read"] for c in classes.values())
    if g("json"):
        print(json.dumps({"classes": len(classes), "instances_read": n_read, "run": run, "top": order[:20]}))
    else:
        print(f"discover live: {len(classes)} classes, {n_read} instances read, {run['ticks']} ticks "
              f"({run['achieved_hz']:.1f} Hz achieved), stop {run['stop']} -> {os.path.join(out, 'live.json')}")
        print(_fmt_table(classes, order))
    return 0 if n_read else 1
