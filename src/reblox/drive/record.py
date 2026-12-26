"""Run the key driver while sampling Luau tables as fast as ReadProcessMemory allows.

Two JSONL files in one clock domain (time.perf_counter): OUT/input.jsonl (driver log) and
OUT/samples.jsonl: a header row, then {"t0","t1","tables"} rows (t0/t1 = pass start/end), plus
{"type":"heartbeat"} rows at least every second when nothing changed (so a gap in the file means
"unreadable", not "unchanged"), and a closing {"type":"end"} row with counts.
Data rows are flushed at least every 0.25 s (a hard kill loses at most that much). Memory access is read-only (decode_table_ex); the driver is runner.run_schedule.
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import threading
import time

TAIL_SECONDS = 1.0
HEARTBEAT = 1.0
DEGRADED_TAIL = 1.0       # seconds without a good pass
DEGRADED_FRACTION = 0.01  # share of bad passes (unreadable, identity mismatch, clock-less), and of missed frames


class NoNoneCache(dict):
    """String-name cache that never remembers a failed (None) lookup."""
    def __setitem__(self, k, v):
        if v is not None:
            super().__setitem__(k, v)

    def __getitem__(self, k):
        return super().get(k)


def _follow_targets(fields: dict, follow) -> dict[str, int]:
    out = {}
    for f in follow or ():
        v = fields.get(f)
        if isinstance(v, tuple) and v[:1] == ("table",):
            out[f] = v[1]
    return out


def normalize_follow(follow) -> list[str]:
    """--follow values as a field list: repeatable and comma-separated (`body,gameobject`), deduplicated."""
    out: list[str] = []
    for item in follow or ():
        for f in str(item).split(","):
            f = f.strip()
            if f and f not in out:
                out.append(f)
    return out


def check_follow(read_table, roots: dict[str, int], follow: list[str]) -> str | None:
    """Error message if any followed field is not a readable table reference on every root, else None.
    Without this a misspelled or non-table field would be skipped silently and the recording
    would lack the followed table while still reporting success."""
    for name, addr in roots.items():
        fields = read_table(addr) or {}
        targets = _follow_targets(fields, follow)
        for f in follow:
            if f not in targets:
                kind = "missing" if f not in fields else "not a table reference"
                return f"follow field {f!r} on table {hex(addr)} is {kind}"
            if read_table(targets[f]) is None:
                return f"follow field {f!r} on table {hex(addr)} points to {hex(targets[f])}, which is not readable/strict"
    return None


FLUSH_EVERY = 0.25  # data rows are flushed at least this often: a hard kill loses <= 0.25 s of rows
COUNTERS = ("passes", "written", "unreadable", "identity_mismatch", "torn", "clock_missing",
            "skipped_unchanged", "heartbeats", "frames_seen", "frames_missed")


def sample_loop(read_table, roots: dict[str, int], follow, stop: threading.Event, out_f, *,
                clock_field: str | None = None, clock=time.perf_counter, stats: dict | None = None,
                heartbeat: float = HEARTBEAT, warn=None) -> int:
    """Sample every root (and followed tables, re-resolved each pass) until `stop` is set.
    read_table(addr) -> fields dict | None (None = unreadable / not strict).
    Identity: key sets of every table AND the resolved address of every followed table are fixed
    from the first good pass; a pass that differs is dropped and counted (identity_mismatch).
    Torn guard (clock_field): the root clock is read before the first and after the last read of the
    pass (followed tables included); a moved clock drops the pass (torn); a root without the field
    drops it too (clock_missing). A frame is one distinct value of the root clock(s) seen at pass
    start; a frame that ends without any good pass is missed. Torn passes are expected at every
    frame boundary and cost data only when they make a frame missed, so `degraded` counts missed
    frames (>= 1 % of frames_seen), not torn passes; slower passes (a big followed table) raise the
    torn share without losing frames. Unreadable, identity_mismatch and clock_missing passes count
    toward `degraded` too (>= 1 % of passes), as does any gap > 1 s without a good pass (warned
    on every such gap). Unchanged passes are counted, not written, except a heartbeat row at least
    every `heartbeat` s. Data rows are flushed at least every 0.25 s."""
    from ..graph.tables import jsonable_fields
    st = stats if stats is not None else {}
    for k in COUNTERS:
        st.setdefault(k, 0)
    st.setdefault("last_good_t", None)
    st["gaps_over_1s"] = st.get("gaps_over_1s", 0)
    warn = warn or (lambda m: print(m, file=sys.stderr, flush=True))
    idents = addr_ident = None
    last_snap, last_write, gap_warned = None, None, False
    started = clock()
    last_flush = started
    n = 0
    frame = {"key": None, "good": False}

    def frame_start(key) -> None:
        if key != frame["key"]:
            if frame["key"] is not None and not frame["good"]:
                st["frames_missed"] += 1
            frame["key"], frame["good"] = key, False
            st["frames_seen"] += 1

    def read_pass():
        tabs, addrs = {}, {}
        for name, addr in roots.items():
            f = read_table(addr)
            if f is None:
                return None
            tabs[name] = f
            for fld, a in _follow_targets(f, follow).items():
                ff = read_table(a)
                if ff is None:
                    return None
                tabs[f"{name}.{fld}"] = ff
                addrs[f"{name}.{fld}"] = hex(a)
        return tabs, addrs

    while not stop.is_set():
        t0 = clock()
        st["passes"] += 1
        c0 = None
        missing = False
        if clock_field:
            c0 = {}
            for name, addr in roots.items():
                r = read_table(addr)
                if r is not None and clock_field not in r:
                    missing = True
                c0[name] = None if r is None else r.get(clock_field)
            if not missing and all(v is not None for v in c0.values()):
                frame_start(json.dumps(c0, sort_keys=True))
        got = None if missing else read_pass()
        if missing:
            st["clock_missing"] += 1
            stop.wait(0.001)
        elif got is None:
            st["unreadable"] += 1
            stop.wait(0.001)
        else:
            tabs, addrs = got
            ids = {k: frozenset(v) for k, v in tabs.items()}
            if idents is None:
                idents, addr_ident = ids, addrs
            if ids != idents or addrs != addr_ident:
                st["identity_mismatch"] += 1
            else:
                torn = False
                if clock_field:
                    for name, addr in roots.items():
                        r = read_table(addr)
                        if r is None or r.get(clock_field) != c0.get(name):
                            torn = True
                            break
                t1 = clock()
                if torn:
                    st["torn"] += 1
                else:
                    st["last_good_t"] = t1
                    frame["good"] = True
                    gap_warned = False
                    snap = json.dumps({k: jsonable_fields(v) for k, v in tabs.items()}, sort_keys=True)
                    if snap == last_snap:
                        st["skipped_unchanged"] += 1
                        if last_write is not None and t1 - last_write >= heartbeat:
                            out_f.write(json.dumps({"type": "heartbeat", "t": t1,
                                                    "skipped_unchanged": st["skipped_unchanged"]}) + "\n")
                            out_f.flush()
                            last_flush = t1
                            st["heartbeats"] += 1
                            last_write = t1
                    else:
                        last_snap, last_write = snap, t1
                        n += 1
                        st["written"] += 1
                        out_f.write('{"t0": %r, "t1": %r, "addrs": %s, "tables": %s}\n'
                                    % (t0, t1, json.dumps(addrs), snap))
                        if t1 - last_flush >= FLUSH_EVERY:
                            out_f.flush()
                            last_flush = t1
        now = clock()
        ref = st["last_good_t"] if st["last_good_t"] is not None else started
        if not gap_warned and now - ref > DEGRADED_TAIL:
            gap_warned = True   # re-armed by the next good pass, so every gap is warned about
            st["gaps_over_1s"] += 1
            warn(f"WARNING: sampler has had no good pass for {now - ref:.1f}s "
                 f"(unreadable={st['unreadable']}, identity_mismatch={st['identity_mismatch']}, "
                 f"clock_missing={st['clock_missing']}, torn={st['torn']})")
    if frame["key"] is not None and not frame["good"]:
        st["frames_missed"] += 1   # the last frame ended (run stopped) without a good pass
    bad = st["unreadable"] + st["identity_mismatch"] + st["clock_missing"]
    end = clock()
    lg = st["last_good_t"]
    tail_bad = (lg is None and st["passes"] > 0) or (lg is not None and end - lg > DEGRADED_TAIL)
    # one clock value for several different states: the field is not the clock, so no pass was checked for tearing
    frozen = bool(clock_field and st["frames_seen"] <= 1 and st["written"] > 1)
    if frozen:
        warn(f"WARNING: clock field {clock_field!r} never changed while the tables did: torn reads were not detected")
    st["degraded"] = bool(frozen or tail_bad or st["gaps_over_1s"]
                          or (st["passes"] and bad / st["passes"] >= DEGRADED_FRACTION)
                          or (st["frames_seen"] and st["frames_missed"] / st["frames_seen"] >= DEGRADED_FRACTION))
    out_f.write(json.dumps({"type": "end", "t": end, **{k: st[k] for k in COUNTERS},
                            "last_good_t": lg, "degraded": st["degraded"]}) + "\n")
    out_f.flush()
    if st["degraded"]:
        warn("WARNING: sample recording DEGRADED: "
             f"{bad}/{st['passes']} passes unreadable, clock-less or with a changed table identity, "
             f"{st['frames_missed']}/{st['frames_seen']} frames without a good pass ({st['torn']} torn passes); "
             f"last good pass at {lg}. Treat this recording as unreliable.")
    return n


def record(args, schedule, *, backend, pid: int, allow_keys=(), max_duration=None,
           dry_run: bool = False, tail: float = TAIL_SECONDS, stop_key=None, countdown: float = 0.0) -> dict:
    """Open the live process, resolve the calibrated layout, run driver + sampler. Returns the
    driver result plus sample counts and file paths. `args` carries the usual layout flags."""
    from ..graph.layout import resolve_layout
    from ..graph.tables import decode_table_ex
    from ..proc.source import open_source
    from .backend import FakeBackend
    from .runner import instance_lock, run_schedule

    if not getattr(args, "clock_field", None):
        return {"status": "error", "error": "--clock-field is required for drive record", "exit": 2}
    if not getattr(args, "out", None):
        return {"status": "error", "error": "--out DIR is required for drive record", "exit": 2}
    if getattr(args, "source", None):
        return {"status": "error", "error": "--source (dump) is not allowed for drive commands", "exit": 2}
    src = open_source(pid=pid, name=None, dump=None)
    L = resolve_layout(args, src)
    if L is None:
        return {"status": "error", "error": "no valid calibration (see stderr)", "exit": 2}
    cache = NoNoneCache()

    def read_table(addr: int):
        r = decode_table_ex(src, addr, L, cache)
        return r["fields"] if r and r["strict_ok"] else None

    roots = {f"t{i}": int(a, 0) for i, a in enumerate(args.table)}
    for name, a in roots.items():
        if read_table(a) is None:
            return {"status": "error", "error": f"table {hex(a)} is not readable/strict", "exit": 2}
    follow = normalize_follow(getattr(args, "follow", None))
    err = check_follow(read_table, roots, follow)
    if err:
        return {"status": "error", "error": err, "exit": 2}
    outdir = args.out
    os.makedirs(outdir, exist_ok=True)
    in_path, sm_path = os.path.join(outdir, "input.jsonl"), os.path.join(outdir, "samples.jsonl")
    stop, dead = threading.Event(), threading.Event()
    stats: dict = {}
    box: dict = {}

    def sampler() -> None:
        try:
            with open(sm_path, "w", encoding="utf-8") as f:
                f.write(json.dumps({"type": "header", "pid": pid, "start_wall": time.time(),
                                    "start_perf": time.perf_counter(),
                                    "roots": {k: hex(v) for k, v in roots.items()},
                                    "follow": follow, "clock": "perf_counter"}) + "\n")
                f.flush()
                box["n"] = sample_loop(read_table, roots, follow, stop, f,
                                       clock_field=getattr(args, "clock_field", None), stats=stats)
        except BaseException as e:  # noqa: BLE001
            box["error"] = f"{type(e).__name__}: {e}"
            if not stop.is_set():
                dead.set()  # sampler died while the driver is running: abort the driver

    th = threading.Thread(target=sampler, daemon=True)
    real = not dry_run and backend is not None and not isinstance(backend, FakeBackend)
    # held from before the sampler opens samples.jsonl: a refused second run must not wipe a running one's file
    with instance_lock() if real else contextlib.nullcontext():
        th.start()
        try:
            res = run_schedule(schedule, pid, backend, allow_keys=allow_keys, max_duration=max_duration,
                               log_path=in_path, dry_run=dry_run, stop_key=stop_key, countdown=countdown,
                               abort_event=dead, lock=False)
            if not dead.is_set():
                time.sleep(0 if dry_run else tail)
        finally:
            stop.set()
            th.join(timeout=10)
    res.update({"samples": box.get("n", 0), "sampler_error": box.get("error"), "sampler_stats": stats,
                "sampler_joined": not th.is_alive(), "input_log": in_path, "samples_file": sm_path})
    if box.get("error"):
        res["status"] = "error"
        res["error"] = res.get("error") or f"sampler failed: {box['error']}"
    elif not res["sampler_joined"]:
        res["status"] = "error"
        res["error"] = "sampler thread did not stop"
    elif stats.get("degraded") and res["status"] == "completed" and not dry_run:
        res["status"] = "degraded"
    return res
