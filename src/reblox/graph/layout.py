"""Heap layout constants for Luau objects as observed in a 64-bit Roblox client.

Values were found on ONE build by value-anchor hunting; they are a hypothesis. The calibrate step
validates candidate layouts against the live process and records the winner (plus the process
identity it was measured on) in calibration.json; every graph/sample command loads that
calibrated profile via load_calibration() and refuses to run without one. Derived from the
original scanners:
  table header (48 B): byte0 = type tag (6), byte4 = lsizenode (log2 node count),
      byte5 = node count - 1 (mask), qword at +32 = pointer to node array
  node (32 B): +0 value (f64 | 3xf32 vector | u32 bool | 64-bit pointer), +8 i32 extra,
      +12 i32 value type tag, +16 u64 key pointer, +24 i32 key extra, +28 u32 key type tag
      (low nibble 5 = string)
  string object: byte0 = type tag (5), u32 length at +20, characters at +24, NUL terminated
"""
from __future__ import annotations

import json as _json
import os as _os
import struct as _struct
from collections import Counter
from dataclasses import dataclass, field
from dataclasses import replace as _replace

from ..proc.source import readable_runs


@dataclass(frozen=True)
class LayoutProfile:
    # tags
    tag_string: int = 5
    tag_table: int = 6
    tag_function: int = 7
    tag_userdata: int = 8
    # value type tags stored at node+12
    vt_nil: int = 0
    vt_bool: int = 1
    vt_number: int = 3
    vt_vector: int = 4
    vt_string: int = 5
    vt_table: int = 6
    vt_function: int = 7
    vt_userdata: int = 8
    # table header
    table_header_size: int = 48
    table_tag_off: int = 0
    table_lsizenode_off: int = 4
    table_nodemask_off: int = 5
    table_node_ptr_off: int = 32
    max_lsizenode: int = 24
    max_node_read: int = 64 << 20   # node arrays larger than this are counted, not decoded
    # node
    node_size: int = 32
    node_value_off: int = 0
    node_extra_off: int = 8
    node_vtag_off: int = 12
    node_key_ptr_off: int = 16
    node_key_extra_off: int = 24
    node_key_tag_off: int = 28
    # string object
    string_tag_off: int = 0
    string_len_off: int = 20
    string_data_off: int = 24
    # plausible user-mode pointer window
    ptr_min: int = 0x10000
    ptr_max: int = 0x7FFFFFFFFFFF   # exclusive bound is 0x800000000000


DEFAULT_PROFILE = LayoutProfile()

# diagnostic counters for things the decoders reject (reset by callers that care)
DIAG: Counter = Counter()

# ---------------------------------------------------------------------------
# shared low-level helpers
# ---------------------------------------------------------------------------


def iter_chunks(src, overlap: int = 0, chunk: int = 16 << 20):
    """Yield (addr, data, nstart): 8-aligned address, bytes (multiple of 8), and the number of
    leading bytes where an object may START (the tail is only overlap context).

    When a whole chunk read fails, falls back to page-wise reads and yields each readable run."""
    for base, size, _p, _t in src.regions():
        off = 0
        while off < size:
            n = min(chunk, size - off)
            want = min(n + overlap, size - off)
            d = src.read(base + off, want)
            if d is None and want > n:
                d = src.read(base + off, n)
            if d is not None:
                parts = [(base + off, d, n)]
            else:
                DIAG["chunk_pagewise"] += 1
                parts = pagewise_parts(src, base + off, n, want - n)
            for a, d, nn in parts:
                skip = (-a) % 8
                d = d[skip:]
                a += skip
                d = d[:len(d) - len(d) % 8]
                ns = max(0, nn - skip)
                ns -= ns % 8
                if d:
                    yield a, d, min(ns, len(d))
            off += n


def pagewise_parts(src, addr: int, n: int, overlap: int) -> list[tuple[int, bytes, int]]:
    """The readable runs of [addr, addr+n) as (addr, data, nstart); the run that reaches the end keeps
    the overlap, so an object straddling the end of the chunk is not lost."""
    runs = readable_runs(src, addr, n)
    more = src.read(addr + n, overlap) if overlap > 0 and runs else None
    parts = [(ra, rd, len(rd)) for ra, rd in runs]
    if more is not None and parts[-1][0] + parts[-1][2] == addr + n:
        ra, rd, nn = parts[-1]
        parts[-1] = (ra, rd + more, nn)
    return parts


MAX_STRING = 1 << 20


def read_string(src, addr: int, L: "LayoutProfile" = DEFAULT_PROFILE, maxlen: int = 256,
                printable: bool = True) -> str | None:
    """Strictly validated string object at addr: tag, length (0 allowed, capped at `maxlen`
    <= 1<<20), NUL terminator and strict UTF-8. printable=True (keys) also rejects ASCII
    control characters; values pass printable=False."""
    h = src.read(addr, L.string_data_off)
    if h is None or h[L.string_tag_off] != L.tag_string:
        return None
    (n,) = _struct.unpack_from("<I", h, L.string_len_off)
    if n > min(maxlen, MAX_STRING):
        return None
    d = src.read(addr + L.string_data_off, n + 1)
    if d is None or d[n] != 0:
        return None
    raw = d[:n]
    if printable and any(c < 32 or c == 127 for c in raw):
        return None
    try:
        return raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return None


# ---------------------------------------------------------------------------
# calibration
# ---------------------------------------------------------------------------
CANDIDATE_PROFILES: tuple[LayoutProfile, ...] = (
    DEFAULT_PROFILE,
    # 24-byte node, different field placement
    _replace(DEFAULT_PROFILE, node_size=24, node_vtag_off=8, node_key_tag_off=12,
             node_key_ptr_off=16, node_key_extra_off=20),
    # lsizenode / nodemask in other header bytes
    _replace(DEFAULT_PROFILE, table_lsizenode_off=6, table_nodemask_off=7),
    # node pointer at a different header offset
    _replace(DEFAULT_PROFILE, table_node_ptr_off=24),
)


@dataclass
class CalibrationResult:
    ok: bool
    profile: LayoutProfile | None
    stats: list = field(default_factory=list)   # one dict per candidate
    reason: str = ""
    truth_checked: bool = False


def sample_headers(src, L: LayoutProfile, sample: int) -> list[int]:
    """Up to `sample` table-header addresses spread evenly over ALL regions (decimating
    stride), not just the first N in address order."""
    from .tables import iter_table_headers
    keep: list[int] = []
    stride, i = 1, 0
    for addr, _np, _lsz in iter_table_headers(src, L):
        if i % stride == 0:
            keep.append(addr)
            if len(keep) >= 2 * sample:
                keep = keep[::2]
                stride *= 2
        i += 1
    if len(keep) > sample:
        step = len(keep) / sample
        keep = [keep[int(j * step)] for j in range(sample)]
    return keep


def calibrate(src, layout_candidates=None, ground_truth_strings: list[str] | None = None,
              sample: int = 2000, min_tables: int = 3, min_valid_ratio: float = 0.5,
              min_truth_hit: float = 0.5, truth_mode: str = "recall") -> CalibrationResult:
    """Pick the candidate layout whose invariants hold on a sample of tables.

    Per candidate: sample up to `sample` header addresses spread over all regions, decode them
    strictly (every string-tagged key must resolve to a valid string object) and measure the
    valid ratio over tables that have at least one string-keyed node (array-only/empty tables,
    attempted == 0, are excluded from the denominator). With ground-truth strings the decoded
    key names must hit that set at >= min_truth_hit: truth_mode "recall" = share of truth names
    seen as keys (curated list); "precision" = share of seen keys that are in truth (big
    superset such as bytecode string tables). Hard-fails with an explicit reason otherwise.
    """
    from .tables import decode_table_ex

    cands = list(layout_candidates) if layout_candidates else list(CANDIDATE_PROFILES)
    truth = set(ground_truth_strings or [])
    stats = []
    for i, L in enumerate(cands):
        headers = valid = checked = array_only = 0
        names: set[str] = set()
        for addr in sample_headers(src, L, sample):
            headers += 1
            r = decode_table_ex(src, addr, L)
            if r is not None and r["attempted"] == 0:
                array_only += 1
                continue
            checked += 1
            if r is not None and r["strict_ok"]:
                valid += 1
                names.update(r["fields"])
        ratio = valid / checked if checked else 0.0
        if not truth:
            hit = None
        elif truth_mode == "precision":
            hit = len(truth & names) / len(names) if names else 0.0
        else:
            hit = len(truth & names) / len(truth)
        stats.append({"candidate": i, "headers": headers, "checked": checked, "array_only": array_only,
                      "valid": valid, "valid_ratio": round(ratio, 4), "truth_hit": hit,
                      "distinct_keys": len(names)})
    passing = []
    for i, s in enumerate(stats):
        if s["valid"] < min_tables or s["valid_ratio"] < min_valid_ratio:
            continue
        if truth and (s["truth_hit"] or 0.0) < min_truth_hit:
            continue
        passing.append(i)
    if not passing:
        if truth:
            best = max(stats, key=lambda s: (s["truth_hit"] or 0.0, s["valid"]), default=None)
            reason = (f"no candidate layout passed: need >= {min_tables} valid tables with valid ratio "
                      f">= {min_valid_ratio} and ground-truth hit >= {min_truth_hit}; best truth_hit="
                      f"{best['truth_hit'] if best else None}")
        else:
            reason = (f"no candidate layout passed: need >= {min_tables} valid tables with valid ratio "
                      f">= {min_valid_ratio}; best valid={max((s['valid'] for s in stats), default=0)}")
        return CalibrationResult(False, None, stats, reason, bool(truth))
    best = max(passing, key=lambda i: (stats[i]["valid_ratio"], stats[i]["valid"], -i))
    return CalibrationResult(True, cands[best], stats, "", bool(truth))


def profile_to_dict(p: LayoutProfile) -> dict:
    from dataclasses import asdict
    return asdict(p)


# ---------------------------------------------------------------------------
# calibration persistence / enforcement
# ---------------------------------------------------------------------------
class CalibrationError(RuntimeError):
    pass


def _process_start(proc) -> int | None:
    """Process creation time (FILETIME int) via GetProcessTimes on the read-only handle."""
    try:
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        k.GetProcessTimes.restype = wintypes.BOOL
        ft = [wintypes.FILETIME() for _ in range(4)]
        if not k.GetProcessTimes(proc.h, *[ctypes.byref(x) for x in ft]):
            return None
        return (ft[0].dwHighDateTime << 32) | ft[0].dwLowDateTime
    except Exception:
        return None


def _file_sha(path: str) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for blk in iter(lambda: f.read(8 << 20), b""):
            h.update(blk)
    return h.hexdigest()


def source_identity(src) -> dict:
    """Identity of the memory a layout was measured on: live pid + process creation time, dump
    sha256, or {'kind': 'memory'} for synthetic sources (never mismatches)."""
    if hasattr(src, "proc") and hasattr(src, "pid"):
        return {"kind": "live", "pid": int(src.pid), "process_start": _process_start(src.proc)}
    if hasattr(src, "path") and hasattr(src, "_index"):
        return {"kind": "dump", "dump_sha": _file_sha(src.path)}
    return {"kind": "memory"}


def identity_mismatch(recorded: dict | None, current: dict) -> str | None:
    """Reason string if the calibration was recorded on different memory, else None."""
    if current.get("kind") == "memory":
        return None
    r = recorded or {}
    if r.get("kind") != current["kind"]:
        return f"calibrated on a {r.get('kind') or 'unknown'} source, current source is {current['kind']}"
    if current["kind"] == "live":
        if r.get("pid") != current["pid"]:
            return f"calibrated on pid {r.get('pid')}, current pid is {current['pid']}"
        if r.get("process_start") != current.get("process_start"):
            return "process start time differs (pid reused or process restarted)"
    elif r.get("dump_sha") != current["dump_sha"]:
        return "dump sha256 differs from the calibrated dump"
    return None


def _profile_from(doc: dict, path: str) -> LayoutProfile:
    if not doc.get("ok") or not doc.get("profile"):
        raise CalibrationError(f"{path}: calibration did not pass (ok=false: {doc.get('reason') or 'no reason'}); "
                               "re-run `calibrate`")
    names = {f for f in LayoutProfile.__dataclass_fields__}
    return LayoutProfile(**{k: v for k, v in doc["profile"].items() if k in names})


def load_calibration_doc(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return _json.load(f)
    except (OSError, ValueError) as e:
        raise CalibrationError(f"cannot read calibration {path}: {e}")


def load_calibration(path: str) -> LayoutProfile:
    """LayoutProfile from a calibration.json; CalibrationError if missing or ok=false."""
    return _profile_from(load_calibration_doc(path), path)


def default_calibration_path(*hints: str | None) -> str | None:
    """<hint>/graph/calibration.json (or an ancestor's) if it exists."""
    for h in hints:
        if not h:
            continue
        p = _os.path.abspath(h)
        for _ in range(4):
            for c in (_os.path.join(p, "graph", "calibration.json"), _os.path.join(p, "calibration.json")):
                if _os.path.isfile(c):
                    return c
            q = _os.path.dirname(p)
            if q == p:
                break
            p = q
    return None


def resolve_layout(args, src, *hints: str | None) -> LayoutProfile | None:
    """The calibrated profile for a graph/sample command, or None after printing why we refuse
    (caller exits 2). --unsafe-default-layout is the explicit escape hatch (warns on stderr)."""
    import sys
    if getattr(args, "unsafe_default_layout", False):
        print("warning: --unsafe-default-layout: using the UNCALIBRATED default layout; "
              "results may be wrong", file=sys.stderr)
        return DEFAULT_PROFILE
    path = getattr(args, "calibration", None) or default_calibration_path(getattr(args, "out", None), *hints)
    if not path:
        print("error: no calibration: run `calibrate --out DIR` and pass --calibration FILE "
              "(or --out DIR containing graph/calibration.json); or --unsafe-default-layout",
              file=sys.stderr)
        return None
    try:
        doc = load_calibration_doc(path)
        prof = _profile_from(doc, path)
    except CalibrationError as e:
        print(f"error: {e}", file=sys.stderr)
        return None
    why = identity_mismatch(doc.get("source"), source_identity(src))
    if why:
        print(f"error: calibration {path} does not match this source: {why}; re-run `calibrate`",
              file=sys.stderr)
        return None
    if not doc.get("truth_checked", False):   # missing key (older calibrations) counts as false
        if not getattr(args, "allow_unchecked", False):
            print(f"error: calibration {path} was NOT checked against ground truth (truth_checked=false); "
                  "re-run `calibrate` with --truth-file / --truth-from-chunks, or pass --allow-unchecked "
                  "(debug only)", file=sys.stderr)
            return None
        print("warning: --allow-unchecked: calibration was NOT checked against ground truth "
              "(truth_checked=false)", file=sys.stderr)
    return prof


def run_meta(src) -> dict:
    """Volatile-output header: {pid, captured_at, volatile: true}."""
    import datetime
    ident = source_identity(src)
    return {"pid": ident.get("pid"), "captured_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "volatile": True, "source": {k: v for k, v in ident.items() if k != "pid"}}


def cli_calibrate(args) -> int:
    from ..proc.source import open_cli
    src = open_cli(args)
    if src is None:
        return 1
    truth: list[str] | None = None
    mode = "recall"
    tf = getattr(args, "truth_file", None)
    if tf:
        with open(tf, encoding="utf-8") as f:
            truth = [ln.strip() for ln in f if ln.strip()]
    tc = getattr(args, "truth_from_chunks", None)
    if tc:
        from ..bytecode.chunks import load_index
        names: set[str] = set()
        for ci in load_index(tc):
            names.update(x for x in ci.strings if x)
        truth = sorted(set(truth or []) | names)
        mode = "precision"
    res = calibrate(src, ground_truth_strings=truth, sample=getattr(args, "sample", 2000) or 2000,
                    min_truth_hit=getattr(args, "min_truth_hit", None) or 0.5, truth_mode=mode)
    out = {"ok": res.ok, "reason": res.reason, "stats": res.stats,
           "profile": profile_to_dict(res.profile) if res.profile else None,
           "candidate_index": next((i for i, c in enumerate(CANDIDATE_PROFILES) if c == res.profile), None),
           "truth_checked": res.truth_checked and res.ok, "truth_given": bool(truth), "truth_mode": mode if truth else None,
           "truth_size": len(truth or []), "source": source_identity(src),
           "calibrated_at": run_meta(src)["captured_at"]}
    outdir = getattr(args, "out", None)
    if outdir:
        d = _os.path.join(outdir, "graph")
        _os.makedirs(d, exist_ok=True)
        with open(_os.path.join(d, "calibration.json"), "w", encoding="utf-8") as f:
            _json.dump(out, f, indent=1)
    if getattr(args, "json", False):
        print(_json.dumps(out))
    else:
        print("calibrate:", "OK" if res.ok else f"FAIL ({res.reason})")
        if res.ok and not out["truth_checked"]:
            print("  warning: truth_checked=false (no ground truth given); later commands will refuse "
                  "this calibration unless --allow-unchecked")
        for s in res.stats:
            print("  ", s)
    return 0 if res.ok else 1
