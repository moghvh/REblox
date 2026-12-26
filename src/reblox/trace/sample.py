"""Read-only sampling of Luau table fields from a MemorySource.

Fields are located by key lookup in the table's node array (no fixed offsets), re-validated
on every sample, and every sample is read twice (torn-read guard). Output samples carry
decoded values only, never addresses. The CLI requires a calibrated layout (calibration.json).
"""
from __future__ import annotations

import math
import struct
import time
from dataclasses import dataclass, field
from typing import Callable

from ..graph.layout import DEFAULT_PROFILE, LayoutProfile
from ..proc.source import MemorySource

MAX_KEY = 256


def default_clock() -> Callable[[], float]:
    """QueryPerformanceCounter seconds on Windows, perf_counter elsewhere."""
    try:
        import ctypes
        k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        freq = ctypes.c_int64()
        k32.QueryPerformanceFrequency(ctypes.byref(freq))
        if freq.value <= 0:
            raise OSError
        buf = ctypes.c_int64()

        def qpc() -> float:
            k32.QueryPerformanceCounter(ctypes.byref(buf))
            return buf.value / freq.value
        qpc()
        return qpc
    except Exception:
        return time.perf_counter


def _finite(v) -> bool:
    if isinstance(v, list):
        return all(math.isfinite(x) for x in v)
    if isinstance(v, float):
        return math.isfinite(v)
    return True


class TableReader:
    """Resolves string keys to node slots of one table and decodes the slots."""

    def __init__(self, src: MemorySource, table_addr: int, layout: LayoutProfile = DEFAULT_PROFILE,
                 keycache: dict | None = None, pin: tuple[int, int] | None = None):
        self.src, self.addr, self.L = src, table_addr, layout
        # key string pointer -> name; may be shared by many readers (strings are interned)
        self._keycache: dict[int, str | None] = keycache if keycache is not None else {}
        # pin = (node array address, lsizenode): sample that array and ignore the header. Used by
        # the live tracker: a freed table's node array is recycled for the next object of the
        # same class while the old header is already gone.
        self.pin = pin

    def _key(self, kp: int) -> str | None:
        if kp in self._keycache:
            return self._keycache[kp]
        L = self.L
        name = None
        h = self.src.read(kp, L.string_data_off)
        if h and h[L.string_tag_off] == L.tag_string:
            (n,) = struct.unpack_from("<I", h, L.string_len_off)
            if 0 < n <= MAX_KEY:
                raw = self.src.read(kp + L.string_data_off, n)
                if raw:
                    try:
                        name = raw.decode()
                    except UnicodeDecodeError:
                        name = None
        self._keycache[kp] = name
        return name

    def node_array(self) -> tuple[int, int] | None:
        L = self.L
        if self.pin is not None:
            return self.pin
        h = self.src.read(self.addr, L.table_header_size)
        if not h or h[L.table_tag_off] != L.tag_table:
            return None
        lsz = h[L.table_lsizenode_off]
        if lsz > L.max_lsizenode or (L.node_size << lsz) > L.max_node_read:
            return None
        (np_,) = struct.unpack_from("<Q", h, L.table_node_ptr_off)
        if not (L.ptr_min <= np_ <= L.ptr_max):
            return None
        return np_, lsz

    def resolve(self, keys: dict[str, str]) -> dict[str, tuple[int, int]] | None:
        """{name: (slot_offset, key_ptr)} for each wanted key, or None if any is missing."""
        L = self.L
        na = self.node_array()
        if na is None:
            return None
        base, lsz = na
        d = self.src.read(base, L.node_size << lsz)
        if not d:
            return None
        by_key: dict[str, tuple[int, int]] = {}
        for i in range(0, len(d) - L.node_size + 1, L.node_size):
            kp, _kx, ktt = struct.unpack_from("<QiI", d, i + L.node_key_ptr_off)
            if (ktt & 0xF) != L.tag_string or not (L.ptr_min <= kp <= L.ptr_max):
                continue
            nm = self._key(kp)
            if nm is not None:
                by_key[nm] = (i, kp)
        out = {}
        for name, key in keys.items():
            if key not in by_key:
                return None
            out[name] = by_key[key]
        return out

    def decode(self, node: bytes) -> object:
        L = self.L
        vt = struct.unpack_from("<i", node, L.node_vtag_off)[0]
        if vt == L.vt_number:
            return struct.unpack_from("<d", node, L.node_value_off)[0]
        if vt == L.vt_vector:
            return [float(x) for x in struct.unpack_from("<3f", node, L.node_value_off)]
        if vt == L.vt_bool:
            return bool(struct.unpack_from("<I", node, L.node_value_off)[0])
        return None


@dataclass
class TraceResult:
    header: dict
    samples: list[dict] = field(default_factory=list)


class Sampler:
    def __init__(self, src: MemorySource, table_addr: int, fields: dict[str, str],
                 layout: LayoutProfile = DEFAULT_PROFILE,
                 clock: Callable[[], float] | None = None,
                 sleep: Callable[[float], None] | None = None,
                 hz: float = 240.0, duration: float | None = None,
                 stop_field: str | None = None,
                 stop_when: Callable[[dict], bool] | None = None,
                 elapsed_field: str | None = None, reset_tol: float = 0.05,
                 stall_limit: int | None = None, retries: int = 4, label: str = "",
                 stall_time: float | None = None, give_up: int | None = None,
                 keycache: dict | None = None, pin: tuple[int, int] | None = None, partial: bool = False):
        """partial: leave a nil, retyped or non-finite field out of its sample instead of rejecting the sample
        (never the elapsed field). Off for traces: a fit needs every field in every sample.
        stall_time: stop ("stalled") when elapsed has not advanced for that many seconds.
        give_up: stop ("unreadable") after that many consecutive rejected reads, so a stale or
        recycled table address ends instead of polling forever."""
        self.rd = TableReader(src, table_addr, layout, keycache, pin)
        self.partial = partial
        self._last_why: str | None = None
        self.stall_time, self.give_up = stall_time, give_up
        self._adv_t: float | None = None
        self.why: dict[str, int] = {}   # reject/retry causes: no_slots, node_array, torn, value, rehash
        self._cons_rej = 0
        self.fields, self.hz, self.duration = dict(fields), hz, duration
        self.clock = clock or default_clock()
        self.sleep = sleep or time.sleep
        self.stop_field, self.stop_when = stop_field, stop_when
        self.elapsed_field, self.reset_tol = elapsed_field, reset_tol
        self.stall_limit, self.retries, self.label = stall_limit, retries, label
        self.samples: list[dict] = []
        self.rejected = self.retried = self.stalled = 0
        self.stop_reason: str | None = None
        self._slots: dict[str, tuple[int, int]] | None = None
        self._t0: float | None = None
        self._stall = 0
        self._last_el: float | None = None

    # -- internals ----------------------------------------------------
    def _read_guarded(self) -> dict | None:
        L = self.rd.L
        for attempt in range(max(1, self.retries)):
            if self._slots is None:
                self._slots = self.rd.resolve(self.fields)
                if self._slots is None:
                    self.why["no_slots"] = self.why.get("no_slots", 0) + 1
                    self._last_why = "no_slots"
                    return None
            na = self.rd.node_array()
            if na is None:
                self._slots = None
                self.why["node_array"] = self.why.get("node_array", 0) + 1
                return None
            base, lsz = na
            n = L.node_size << lsz
            a = self.rd.src.read(base, n)
            b = self.rd.src.read(base, n)
            if not a or not b or a != b:
                self.retried += 1
                self.why["torn"] = self.why.get("torn", 0) + 1
                continue
            vals = {}
            ok = True
            for name, (off, kp) in self._slots.items():
                if off + L.node_size > len(a) or \
                        struct.unpack_from("<Q", a, off + L.node_key_ptr_off)[0] != kp:
                    self._slots = None  # table was rehashed: re-resolve next attempt
                    self.why["rehash"] = self.why.get("rehash", 0) + 1
                    ok = False
                    break
                v = self.rd.decode(a[off:off + L.node_size])
                if v is None or not _finite(v):
                    self.why["value"] = self.why.get("value", 0) + 1
                    self.why[f"value:{name}"] = self.why.get(f"value:{name}", 0) + 1
                    if self.partial and name != self.elapsed_field:
                        continue
                    ok = False
                    self.retried += 1
                    break
                vals[name] = v
            if ok and vals:
                return vals
        return None

    def start(self) -> None:
        self._t0 = self.clock()

    def done(self) -> bool:
        return self.stop_reason is not None

    def poll(self) -> bool:
        """Take one sample attempt. Returns True when sampling has finished."""
        if self.done():
            return True
        if self._t0 is None:
            self.start()
        now = self.clock()
        t = now - self._t0
        if self.duration is not None and t >= self.duration:
            self.stop_reason = "duration"
            return True
        vals = self._read_guarded()
        if vals is None:
            self.rejected += 1
            self._cons_rej += 1
            if self.give_up is not None and self._cons_rej > self.give_up:
                self.stop_reason = "unreadable"
                return True
            if self.samples and self._slots is None and \
                    (self.rd.node_array() is None or self._last_why == "no_slots"):
                self.stop_reason = "table_gone"
            return self.done()
        self._cons_rej = 0
        self._last_why = None
        s = {"t": t, **vals}
        ef = self.elapsed_field
        if ef is not None:
            e = s[ef]
            if self._last_el is not None:
                if e < self._last_el - self.reset_tol:
                    self.stop_reason = "elapsed_reset"
                    return True
                if e <= self._last_el:  # monotone-elapsed filter
                    self.stalled += 1
                    self._stall += 1
                    if (self.stall_limit is not None and self._stall > self.stall_limit) or \
                            (self.stall_time is not None and self._adv_t is not None
                             and t - self._adv_t > self.stall_time):
                        self.stop_reason = "stalled"
                        return True
                    return False
            self._stall = 0
            self._adv_t = t
            self._last_el = e
        self.samples.append(s)
        if self.stop_field is not None and s.get(self.stop_field):
            self.stop_reason = f"field:{self.stop_field}"
        elif self.stop_when is not None and self.stop_when(s):
            self.stop_reason = "predicate"
        return self.done()

    def result(self) -> TraceResult:
        header = {
            "kind": "trace_header", "schema": 1, "label": self.label,
            "fields": dict(self.fields), "target_hz": self.hz,
            "clock": "qpc_seconds_from_start", "elapsed_field": self.elapsed_field,
            "n_samples": len(self.samples),
            "capture": {"torn_read_guard": True, "rejected": self.rejected,
                        "retries": self.retried, "stalled": self.stalled, "why": dict(self.why),
                        "stop_reason": self.stop_reason or "unfinished"},
        }
        return TraceResult(header, list(self.samples))

    def run(self) -> TraceResult:
        self.start()
        period = 1.0 / self.hz if self.hz > 0 else 0.0
        try:
            while not self.poll():
                if period:
                    self.sleep(period)
        except KeyboardInterrupt:       # without --duration this is how a run ends: keep the samples
            self.stop_reason = "interrupted"
        return self.result()


def sample_many(src: MemorySource, objects: dict[str, int], fields: dict[str, str],
                **kw) -> dict[str, TraceResult]:
    """Sample several table instances round-robin. objects: {label: table_addr}."""
    clock = kw.pop("clock", None) or default_clock()
    sleep = kw.pop("sleep", None) or time.sleep
    hz = kw.get("hz", 240.0)
    samplers = {k: Sampler(src, a, fields, clock=clock, sleep=sleep, label=k, **kw)
                for k, a in objects.items()}
    for s in samplers.values():
        s.start()
    period = 1.0 / hz if hz > 0 else 0.0
    try:
        while True:
            live = [s for s in samplers.values() if not s.done()]
            if not live:
                break
            for s in live:
                s.poll()
            if period:
                sleep(period)
    except KeyboardInterrupt:
        for s in samplers.values():
            s.stop_reason = s.stop_reason or "interrupted"
    return {k: s.result() for k, s in samplers.items()}


def _graph_rows_path(path: str, cls: str | None) -> str:
    import os
    if os.path.isdir(path):
        for c in ([os.path.join(path, "tables", f"{cls}.jsonl"), os.path.join(path, f"{cls}.jsonl")] if cls
                  else [os.path.join(path, "tables", "query.jsonl"), os.path.join(path, "query.jsonl")]):
            if os.path.isfile(c):
                return c
        raise FileNotFoundError(f"no {'class ' + cls if cls else 'query'} jsonl under {path}")
    return path


def tables_from_graph(path: str, cls: str | None = None, where: dict | None = None,
                      limit: int | None = None) -> list[int]:
    """Table addresses from a graph tables/instances jsonl (or graph dir + --class ID)."""
    import os
    from ..graph.tables import filter_where, read_rows
    p = _graph_rows_path(path, cls)
    header, rows = read_rows(p)
    if cls and os.path.isfile(path) and cls not in (header.get("class"), os.path.splitext(os.path.basename(p))[0]):
        raise ValueError(f"{p} is not class {cls}")
    tabs = {int(r["addr"], 16): r.get("fields", {}) for r in rows}
    if where:
        tabs = filter_where(tabs, where)
    addrs = sorted(tabs)
    return addrs[:limit] if limit else addrs


def cli_sample(args) -> int:
    import json
    import os
    from ..graph.layout import resolve_layout, source_identity
    from ..graph.tables import _parse_where
    from ..proc.source import open_cli
    from .bundle import write_trace
    g = lambda n, d=None: getattr(args, n, d) if getattr(args, n, None) is not None else d
    fields = {}
    for item in g("fields", []) or []:
        name, _, key = item.partition("=")
        fields[name] = key or name
    if not fields or (g("table") is None and g("from_graph") is None):
        print("sample: need --table ADDR (or --from-graph FILE) and --field NAME[=KEY] (repeatable)")
        return 2
    src = open_cli(args)
    if src is None:
        return 1
    out = g("out", "trace.jsonl")
    L = resolve_layout(args, src, g("from_graph"), os.path.dirname(out) or None)
    if L is None:
        return 2
    addrs: list[int] = []
    if g("table") is not None:
        table = g("table")
        addrs.append(int(table, 16) if isinstance(table, str) else int(table))
    if g("from_graph") is not None:
        try:
            addrs += tables_from_graph(g("from_graph"), g("klass"), _parse_where(g("where")), g("limit"))
        except (OSError, ValueError) as e:
            print(f"sample: {e}")
            return 2
    addrs = list(dict.fromkeys(addrs))
    if not addrs:
        print("sample: no tables selected")
        return 1
    kw = dict(hz=float(g("hz", 240.0)), duration=g("duration"), stop_field=g("until"),
              elapsed_field=g("elapsed_field"), stall_limit=g("stall_limit"), layout=L,
              give_up=max(10, int(float(g("hz", 240.0)) * 2)))
    if len(addrs) == 1:
        results = {hex(addrs[0]): Sampler(src, addrs[0], fields, **kw).run()}
        outs = {hex(addrs[0]): out}
    else:
        results = sample_many(src, {hex(a): a for a in addrs}, fields, **kw)
        stem, ext = os.path.splitext(out)
        outs = {lab: f"{stem}.{lab}{ext or '.jsonl'}" for lab in results}
    n_total = 0
    summary = []
    for lab, res in results.items():
        res.header["layout_calibrated"] = not g("unsafe_default_layout", False)
        write_trace(outs[lab], res.header, res.samples)
        n_total += len(res.samples)
        summary.append({"out": outs[lab], **res.header["capture"], "n": len(res.samples)})
    if g("json"):
        print(json.dumps(summary[0] if len(summary) == 1 else {"traces": summary, "n": n_total}))
    else:
        for sm in summary:
            print(f"{sm['n']} samples, rejected {sm['rejected']}, stop {sm['stop_reason']} -> {sm['out']}")
    return 0 if n_total else 1
