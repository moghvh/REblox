"""Live tracker: find node arrays of one key-signature class and record each until it dies.

Short-lived pooled Luau objects cannot be sampled from an address list
captured minutes earlier. This module keeps its own set of the class and records every "life":

  identity    The NODE ARRAY, not the table header. Measured live: a freed table's array is
              recycled for the next object of the class while the old header is already gone, so
              the array address is the stable slot; sampling pins it (TableReader pin) and
              re-validates key pointers on every read.
  discovery   full_scan: header-driven over every readable region (tens of seconds on a 3 GB
              client). Candidates are table headers whose lsizenode is plausible for the class
              (a class with N keys needs 2**lsz >= N nodes) and whose node array holds every
              signature key (names resolved through a shared pointer->name cache; strings are
              interned). It also learns each signature key's string pointer and node index.
              hot_scan (every ~0.5-1 s, 30-100 ms): reads only the blocks that held known arrays
              and looks for qwords equal to an anchor key's string pointer; base = node address -
              32 * (index that key had in known arrays); verified like any candidate. No header
              and no string search needed. A periodic full_scan (background thread) catches the rest.
  activity    Idle arrays are probed (round-robin) with ONE 32-byte read of the elapsed node. Pooled
              slots are recycled in place, so an elapsed value that moves or resets starts a life.
  sampling    A `Sampler` (double read, torn-read guard, monotone elapsed filter) runs per active
              array until elapsed_reset / stalled / unreadable / table_gone, then one trace file
              is written per life in the standard trace format. The slot goes back to idle.

Read-only. The layout must come from a passing calibration (cli_track refuses otherwise). Trace
files carry decoded values only, never addresses.
"""
from __future__ import annotations

import json
import math
import os
import re
import struct
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

import numpy as np

from ..graph.layout import DEFAULT_PROFILE, LayoutProfile
from ..graph.tables import iter_range_chunks, iter_table_headers
from ..proc.source import MemorySource
from .bundle import write_trace
from .sample import Sampler, TableReader, default_clock


@dataclass
class TableInfo:
    """One node array of the class. Tracked by ARRAY address: a freed table's array is recycled
    for the next object of the same class while its old header is already gone, so the array
    (not the header) is the stable identity of a pooled slot."""
    nptr: int            # node array address
    lsz: int
    slot: int            # absolute address of the elapsed node
    elapsed_kp: int      # key pointer expected in that node
    idx: dict = field(default_factory=dict)   # signature key name -> node index
    kps: dict = field(default_factory=dict)   # signature key name -> key string pointer


class Finder:
    """Finds node arrays that hold all `keys`; keeps the set and the hot blocks."""

    def __init__(self, src: MemorySource, layout: LayoutProfile, keys: list[str], elapsed_key: str,
                 class_size: int | None = None, lsz_extra: int | None = None, block: int = 0x4000,
                 neg_ttl: float = 10.0, max_candidates: int = 400000, anchors: int = 2,
                 keycache: dict | None = None, clock: Callable[[], float] = time.perf_counter):
        self.src, self.L = src, layout
        self.keys = frozenset(keys)
        self.elapsed_key = elapsed_key
        if elapsed_key not in self.keys:
            raise ValueError("elapsed key must be part of the class signature")
        # lsizenode candidates: a class with `class_size` keys needs 2**lsz >= class_size nodes.
        # class_size unknown (only a key subset given) -> any lsz from the subset minimum up to
        # +6; given -> minimum +2. After the first scan, hot scans narrow to the observed values.
        n = max(1, class_size or len(self.keys))
        lo = max(0, math.ceil(math.log2(n)))
        extra = lsz_extra if lsz_extra is not None else (2 if class_size else 6)
        self.lsz_full = {z for z in range(lo, lo + max(0, extra) + 1) if z <= layout.max_lsizenode}
        self.lsz_set = set(self.lsz_full)
        self.block, self.neg_ttl, self.max_candidates, self.anchors = block, neg_ttl, max_candidates, anchors
        self.keycache: dict[int, str | None] = keycache if keycache is not None else {}
        self._names = TableReader(src, 0, layout, self.keycache)
        self.clock = clock
        self.known: dict[int, TableInfo] = {}     # node array address -> info
        self.ever: set[int] = set()               # every array accepted during this run
        self.hot: set[int] = set()                # block numbers that held known arrays
        self.idx_seen: dict[str, set[int]] = {}   # key name -> node indexes seen
        self.ptr_seen: dict[str, set[int]] = {}   # key name -> string pointers seen
        self._neg: dict[tuple[int, int], float] = {}
        self._lock = threading.Lock()
        self.stats = {"full": [], "hot": []}

    # -- verification ----------------------------------------------------
    def check(self, nptr: int, lsz: int) -> TableInfo | None:
        """TableInfo if the array at nptr holds every signature key with a non-nil value."""
        L = self.L
        ns = L.node_size
        d = self.src.read(nptr, ns << lsz)
        if not d or len(d) != ns << lsz:
            return None
        a = np.frombuffer(d, dtype=np.uint8).reshape(-1, ns)
        kp = a[:, L.node_key_ptr_off:L.node_key_ptr_off + 8].copy().view("<u8").ravel()
        ktt = a[:, L.node_key_tag_off:L.node_key_tag_off + 4].copy().view("<u4").ravel()
        vt = a[:, L.node_vtag_off:L.node_vtag_off + 4].copy().view("<i4").ravel()
        ok = (((ktt & 0xF) == L.tag_string) & (kp >= np.uint64(L.ptr_min))
              & (kp <= np.uint64(L.ptr_max)) & (vt != L.vt_nil))
        if int(ok.sum()) < len(self.keys):
            return None
        idx: dict[str, int] = {}
        kps: dict[str, int] = {}
        for i in np.nonzero(ok)[0]:
            nm = self._names._key(int(kp[i]))
            if nm is not None and nm in self.keys and nm not in idx:
                idx[nm], kps[nm] = int(i), int(kp[i])
        if len(idx) != len(self.keys):
            return None
        i = idx[self.elapsed_key]
        return TableInfo(nptr, lsz, nptr + i * ns, kps[self.elapsed_key], idx, kps)

    def _accept(self, info: TableInfo) -> None:
        with self._lock:
            self.known[info.nptr] = info
            self.ever.add(info.nptr)
            self.hot.add(info.nptr // self.block)
            for nm, i in info.idx.items():
                self.idx_seen.setdefault(nm, set()).add(i)
                self.ptr_seen.setdefault(nm, set()).add(info.kps[nm])

    def _fresh(self, nptr: int, lsz: int, now: float) -> bool:
        with self._lock:
            if nptr in self.known:
                return False
            return now - self._neg.get((nptr, lsz), -1e18) >= self.neg_ttl

    # -- scans -------------------------------------------------------------
    def full_scan(self) -> list[TableInfo]:
        """Header-driven over every readable region: headers whose lsizenode is plausible and
        whose node array holds the whole signature."""
        t0 = self.clock()
        self.keycache.clear()
        self._neg.clear()
        cands, found = 0, []
        for _h, nptr, lsz in iter_table_headers(self.src, self.L, lsz_set=self.lsz_full):
            if not self._fresh(nptr, lsz, t0):
                continue
            cands += 1
            if cands > self.max_candidates:
                break
            info = self.check(nptr, lsz)
            if info is None:
                self._neg[(nptr, lsz)] = t0
                continue
            found.append(info)
            self._accept(info)
        if found:
            with self._lock:
                self.lsz_set = {i.lsz for i in self.known.values()}
                self.hot = {i.nptr // self.block for i in self.known.values()}
        self.stats["full"].append({"s": round(self.clock() - t0, 4), "candidates": cands,
                                   "new": len(found), "known": len(self.known),
                                   "hot_blocks": len(self.hot)})
        return found

    def hot_scan(self) -> list[TableInfo]:
        """Anchor-key scan of the hot blocks: a qword equal to an anchor key's string pointer
        sits at node_key_ptr_off of a node; the array base follows from the node indexes that key
        has had in known arrays. Candidates are verified like any other array. No headers needed."""
        t0 = self.clock()
        L = self.L
        with self._lock:
            ranges = [(b * self.block, self.block) for b in self.hot]
            names = sorted(self.ptr_seen, key=lambda k: (-len(k), k))[:self.anchors]
            targets = {p: nm for nm in names for p in self.ptr_seen[nm]}
            idx_seen = {nm: sorted(self.idx_seen[nm]) for nm in names}
            lsz_set = sorted(self.lsz_set)
        if not ranges or not targets:
            return []
        bases: set[int] = set()
        for a, d, _ns in iter_range_chunks(self.src, ranges):
            q = np.frombuffer(d, dtype=np.uint64)
            for p, nm in targets.items():
                for i in np.flatnonzero(q == np.uint64(p)):
                    node = a + int(i) * 8 - L.node_key_ptr_off
                    for ix in idx_seen[nm]:
                        bases.add(node - ix * L.node_size)
        cands, found = 0, []
        for nptr in sorted(bases):
            for lsz in lsz_set:
                if not self._fresh(nptr, lsz, t0):
                    continue
                cands += 1
                info = self.check(nptr, lsz)
                if info is None:
                    self._neg[(nptr, lsz)] = t0
                    continue
                found.append(info)
                self._accept(info)
                break
        self.stats["hot"].append({"s": round(self.clock() - t0, 4), "candidates": cands,
                                  "new": len(found), "known": len(self.known),
                                  "hot_blocks": len(ranges)})
        return found

    def forget(self, nptr: int) -> None:
        with self._lock:
            self.known.pop(nptr, None)


@dataclass
class _State:
    info: TableInfo
    last_e: float | None = None
    sampler: Sampler | None = None
    static0: dict | None = None
    lives: int = 0


class Tracker:
    def __init__(self, src: MemorySource, layout: LayoutProfile, out_dir: str, class_keys: list[str],
                 fields: dict[str, str], elapsed_field: str, static: dict[str, str] | None = None,
                 min_samples: int = 10, hz: float = 240.0, stall_time: float = 0.15,
                 give_up: int = 200, prefix: str = "trace", lsz_extra: int | None = None,
                 class_size: int | None = None, probe_slices: int = 4,
                 clock: Callable[[], float] | None = None,
                 sleep: Callable[[float], None] | None = None, write: bool = True,
                 origin_static: str | None = None):
        if elapsed_field not in fields:
            raise ValueError("--elapsed-field must name one of the --fields")
        if origin_static and origin_static not in (static or {}):
            raise ValueError("--origin-static must name one of the --static fields")
        self.origin_static = origin_static
        self.src, self.L, self.out_dir = src, layout, out_dir
        self.fields, self.static = dict(fields), dict(static or {})
        self.elapsed_field = elapsed_field
        sig = set(class_keys) | set(self.fields.values()) | set(self.static.values())
        self.keycache: dict[int, str | None] = {}
        self.clock = clock or default_clock()
        self.sleep = sleep or time.sleep
        self.finder = Finder(src, layout, sorted(sig), self.fields[elapsed_field],
                             class_size=class_size, lsz_extra=lsz_extra, keycache=self.keycache)
        self.min_samples, self.hz, self.stall_time, self.give_up = min_samples, hz, stall_time, give_up
        self.prefix, self.write = prefix, write
        self.tables: dict[int, _State] = {}
        self._new: list[TableInfo] = []
        self._stop = threading.Event()
        self.seq = 0
        self.traces: list[dict] = []
        self.counts = {"lives": 0, "short": 0, "dropped_tables": 0, "passes": 0}
        self.pass_ms: list[float] = []
        self.stop_reasons: dict[str, int] = {}
        self.short_why: list[dict] = []
        self._t_start: float | None = None
        self._pass = 0
        self.probe_slices = max(1, probe_slices)
        if write:
            os.makedirs(out_dir, exist_ok=True)
            # numbering restarts at 1, so an earlier run's higher-numbered traces would stay and be read as this one's
            one = re.compile(re.escape(prefix) + r"\.\d{5,}\.jsonl")
            old = sum(1 for f in os.listdir(out_dir) if one.fullmatch(f))
            if old:
                raise ValueError(f"{out_dir} already holds {old} {prefix}.NNNNN.jsonl trace(s) of an earlier run; "
                                 "use a new --out (or another --prefix)")

    # -- discovery ---------------------------------------------------------
    def _adopt(self, infos: list[TableInfo]) -> None:
        for i in infos:
            self._new.append(i)

    def _merge_new(self) -> None:
        while self._new:
            i = self._new.pop()
            old = self.tables.get(i.nptr)
            if old is not None and old.sampler is not None:
                continue
            self.tables[i.nptr] = _State(i, last_e=old.last_e if old else None,
                                         lives=old.lives if old else 0)

    def full_scan(self) -> int:
        n = len(f := self.finder.full_scan())
        self._adopt(f)
        self._merge_new()
        return n

    def hot_scan(self) -> int:
        f = self.finder.hot_scan()
        self._adopt(f)
        return len(f)

    def _discover_hot(self, every: float) -> None:
        while not self._stop.wait(every):
            self.hot_scan()

    def _discover_full(self, every: float) -> None:
        while not self._stop.wait(every):
            self._adopt(self.finder.full_scan())

    # -- per-table logic ---------------------------------------------------
    def _drop(self, h: int) -> None:
        self.tables.pop(h, None)
        self.finder.forget(h)
        self.counts["dropped_tables"] += 1

    def _read_elapsed(self, st: _State) -> float | None:
        L = self.L
        d = self.src.read(st.info.slot, L.node_size)
        if d is None:
            return None
        kp, _kx, ktt = struct.unpack_from("<QiI", d, L.node_key_ptr_off)
        if kp != st.info.elapsed_kp or (ktt & 0xF) != L.tag_string \
                or struct.unpack_from("<i", d, L.node_vtag_off)[0] != L.vt_number:
            return None
        e = struct.unpack_from("<d", d, L.node_value_off)[0]
        return e if math.isfinite(e) else None

    def _read_static(self, info: TableInfo) -> dict | None:
        if not self.static:
            return {}
        s = Sampler(self.src, info.nptr, self.static, layout=self.L, keycache=self.keycache,
                    pin=(info.nptr, info.lsz))
        return s._read_guarded()

    def _start(self, st: _State) -> None:
        st.lives += 1
        st.static0 = self._read_static(st.info)
        st.sampler = Sampler(self.src, st.info.nptr, self.fields, layout=self.L, clock=self.clock,
                             pin=(st.info.nptr, st.info.lsz),
                             hz=self.hz, elapsed_field=self.elapsed_field,
                             stall_time=self.stall_time, give_up=self.give_up,
                             keycache=self.keycache)
        st.sampler.start()
        st.sampler._wall0 = self.clock() - (self._t_start or 0.0)
        self.counts["lives"] += 1

    def _finish(self, st: _State, forced: str | None = None) -> None:
        smp = st.sampler
        st.sampler = None
        if smp is None:
            return
        if forced and not smp.stop_reason:
            smp.stop_reason = forced
        res = smp.result()
        reason = res.header["capture"]["stop_reason"]
        self.stop_reasons[reason] = self.stop_reasons.get(reason, 0) + 1
        st.last_e = smp._last_el
        n = len(res.samples)
        if n >= self.min_samples:
            self.seq += 1
            label = f"{self.prefix}.{self.seq:05d}"
            end = self._read_static(st.info) if reason not in ("unreadable", "table_gone") else None
            hdr = res.header
            hdr.update({"object": label, "life": st.lives, "wall_start_s": round(smp._wall0, 4),
                        "layout_calibrated": True, "tracker": True,
                        "static": st.static0, "static_end": end,
                        "static_consistent": bool(st.static0 is not None and end is not None
                                                  and st.static0 == end)})
            if self.origin_static and st.static0 and self.origin_static in st.static0:
                hdr["origin"] = st.static0[self.origin_static]
            path = os.path.join(self.out_dir, label + ".jsonl")
            if self.write:
                write_trace(path, hdr, res.samples)
            self.traces.append({"file": os.path.basename(path), "n": n, "stop": reason,
                                "rejected": hdr["capture"]["rejected"],
                                "retries": hdr["capture"]["retries"],
                                "span_s": round(res.samples[-1]["t"] - res.samples[0]["t"], 4),
                                "static_consistent": hdr["static_consistent"]})
        else:
            self.counts["short"] += 1
            self.short_why.append({"n": n, "stop": reason, **res.header["capture"]["why"]})
        if reason in ("unreadable", "table_gone") and self._read_elapsed(st) is None:
            self._drop(st.info.nptr)

    # -- main loop ---------------------------------------------------------
    def poll(self) -> None:
        self._merge_new()
        self._pass += 1
        slices = self.probe_slices
        for h, st in list(self.tables.items()):
            if st.sampler is not None:
                if st.sampler.poll():
                    self._finish(st)
                continue
            if slices > 1 and (h >> 11) % slices != self._pass % slices:
                continue                   # idle arrays are probed round-robin; active ones every pass
            e = self._read_elapsed(st)
            if e is None:                  # array recycled for something else (or freed)
                self._drop(h)
                continue
            if st.last_e is None:
                st.last_e = e
            elif e != st.last_e:
                st.last_e = e
                self._start(st)
                if st.sampler.poll():
                    self._finish(st)

    def run(self, duration: float, hot_every: float = 1.0, full_every: float = 60.0,
            initial_full: bool = True, threads: bool = True) -> dict:
        if initial_full:
            self.full_scan()
        self._t_start = self.clock()
        t_end = self._t_start + duration
        # discovery threads need the GIL back after every ReadProcessMemory call; the default
        # 5 ms switch interval makes a 2000-read hot scan take seconds while the sampler spins.
        old_switch = sys.getswitchinterval()
        sys.setswitchinterval(0.0002)
        ths: list[threading.Thread] = []
        if threads:
            if hot_every:
                ths.append(threading.Thread(target=self._discover_hot, args=(hot_every,), daemon=True))
            if full_every:
                ths.append(threading.Thread(target=self._discover_full, args=(full_every,), daemon=True))
            for t in ths:
                t.start()
        period = 1.0 / self.hz if self.hz > 0 else 0.0
        try:
            while self.clock() < t_end:
                t = self.clock()
                self.poll()
                dt = self.clock() - t
                self.pass_ms.append(dt * 1000)
                self.counts["passes"] += 1
                if period and dt < period:
                    self.sleep(period - dt)
        finally:
            sys.setswitchinterval(old_switch)
            self._stop.set()
            for t in ths:
                t.join(timeout=60)
        for st in list(self.tables.values()):
            if st.sampler is not None:
                self._finish(st, forced="tracker_stop")
        return self.summary(duration)

    def summary(self, duration: float | None = None) -> dict:
        ns = sorted(t["n"] for t in self.traces)
        pm = sorted(self.pass_ms)
        return {
            "duration_s": duration, "arrays_found": len(self.finder.ever),
            "tables_known_end": len(self.finder.known),
            "tables_tracked": len(self.tables), "lives_started": self.counts["lives"],
            "traces_written": len(self.traces), "short_dropped": self.counts["short"],
            "traces_ge_min": sum(1 for n in ns if n >= self.min_samples), "min_samples": self.min_samples,
            "samples_total": sum(ns), "samples_min": ns[0] if ns else 0,
            "samples_median": ns[len(ns) // 2] if ns else 0, "samples_max": ns[-1] if ns else 0,
            "stop_reasons": dict(self.stop_reasons),
            "pass_ms_median": round(pm[len(pm) // 2], 3) if pm else None,
            "pass_ms_p95": round(pm[int(len(pm) * 0.95)], 3) if pm else None,
            "pass_ms_max": round(pm[-1], 3) if pm else None,
            "lsz_full": sorted(self.finder.lsz_full), "lsz_hot": sorted(self.finder.lsz_set),
            "scans": self.finder.stats, "traces": self.traces, "short_lives": self.short_why[:50],
        }


def cli_track(args) -> int:
    from ..graph.layout import resolve_layout
    from ..proc.source import open_cli
    g = lambda n, d=None: getattr(args, n, d) if getattr(args, n, None) is not None else d

    def parse(items):
        out = {}
        for it in items or []:
            name, _, key = it.partition("=")
            out[name] = key or name
        return out

    fields, static = parse(g("fields")), parse(g("static"))
    keys = [k for k in (g("class_keys") or "").split(",") if k]
    ef = g("elapsed_field")
    out = g("out")
    if not fields or not ef or not out or g("duration") is None or ef not in fields:
        print("track: need --fields NAME[=KEY] ..., --elapsed-field F (one of the fields), "
              "--duration S and --out DIR")
        return 2
    if not keys and not fields:
        print("track: --class-keys k1,k2,... required")
        return 2
    if g("origin_static") and g("origin_static") not in static:
        print("track: --origin-static must name one of the --static fields")
        return 2
    src = open_cli(args)
    if src is None:
        return 1
    L = resolve_layout(args, src, out)
    if L is None:
        return 2
    try:
        tr = Tracker(src, L, out, keys, fields, ef, static, min_samples=int(g("min_samples", 10)),
                     hz=float(g("hz", 240.0)), stall_time=float(g("stall_time", 0.15)),
                     prefix=g("prefix", "trace"), lsz_extra=g("lsz_extra"), class_size=g("class_size"),
                     origin_static=g("origin_static"))
    except ValueError as e:
        print(f"track: {e}")
        return 2
    if g("unsafe_default_layout", False):
        print("warning: traces are from an uncalibrated layout")
    summ = tr.run(float(g("duration")), hot_every=float(g("hot_every", 1.0)),
                  full_every=float(g("full_every", 60.0)))
    with open(os.path.join(out, "track_summary.json"), "w", encoding="utf-8") as f:
        json.dump(summ, f, indent=1)
    if g("json"):
        print(json.dumps({k: v for k, v in summ.items() if k != "traces"}))
    else:
        print(f"arrays found {summ['arrays_found']} (known at end {summ['tables_known_end']}), lives {summ['lives_started']}, "
              f"traces {summ['traces_written']} (short dropped {summ['short_dropped']}), "
              f"samples/trace min/med/max {summ['samples_min']}/{summ['samples_median']}/{summ['samples_max']}")
        for s in summ["scans"]["full"][:3]:
            print(f"  full scan {s['s']}s, {s['candidates']} candidates")
        if summ["scans"]["hot"]:
            hs = sorted(s["s"] for s in summ["scans"]["hot"])
            print(f"  hot scans {len(hs)}, median {hs[len(hs) // 2]}s, max {hs[-1]}s")
    if not summ["arrays_found"]:
        print("track: no table matched the class keys (check --class-keys / calibration / "
              "that the game is running)")
        return 1
    if not summ["traces_written"]:
        print("track: tables found but none produced a trace (no activity during the run?)")
        return 1
    return 0
