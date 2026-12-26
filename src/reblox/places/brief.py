"""`brief OUT`: for places a visitor is thrown out of within seconds. Keeps a rolling copy of the client's
private memory; from the join on, every changed block is kept with the time it was read. Afterwards the
memory is rebuilt as it stood after each pass, so a script that was there for one pass only is still found,
and its time of arrival is known. It only reads: it never joins, never sends input."""
from __future__ import annotations

import bisect
import ctypes
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from ..bytecode import containers
from ..proc.source import MEM_IMAGE, MEM_PRIVATE, PAGE_READWRITE, PAGE_WRITECOMBINE, BytesSource

BLOCK, PIECE = 1 << 16, 1 << 20     # smallest thing kept / read in one go
THREADS = 4
SPARE = 2 << 30                     # RAM left free while recording
AFTER = 1.0                         # keep reading this long after the client left: memory is freed late
ZERO = bytes(BLOCK)
_memcmp = ctypes.CDLL("msvcrt" if os.name == "nt" else None).memcmp        # lets the other readers run meanwhile
_memcmp.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t]


@dataclass
class Recording:
    base: dict                                      # {(address, size): [block, ...]} at the join
    deltas: list = field(default_factory=list)      # (time read, (address, size), block number, block)
    passes: list = field(default_factory=list)      # (start, end, [(address, size), ...])
    join: float | None = None
    left: float | None = None
    place: int | None = None
    why: str = ""
    failed: int = 0


class State(BytesSource):
    """Memory as one pass saw it, with (optionally) the module memory of the process still running."""

    def __init__(self, blocks: dict[int, bytes], image=None):
        self._blocks = dict(sorted(blocks.items()))
        self._bases = list(self._blocks)
        self._runs = []
        for a, d in self._blocks.items():
            if self._runs and self._runs[-1][1] == a:
                self._runs[-1][1] = a + len(d)
            else:
                self._runs.append([a, a + len(d)])
        self._image = image
        lo, hi, _ = (image.main_module() if image else None) or (0, 0, "")
        # The client's own module can be typed "mapped" rather than "image": go by its range too.
        self._module = [r for r in image.regions() if r[3] == MEM_IMAGE or lo <= r[0] < hi] if image else []

    def regions(self):
        return sorted([(a, e - a, PAGE_READWRITE, MEM_PRIVATE) for a, e in self._runs] + self._module)

    def read(self, addr, n):
        d = super().read(addr, n)
        if d is None and self._image and any(r[0] <= addr < r[0] + r[1] for r in self._module):
            return self._image.read(addr, n)
        return d

    def main_module(self):
        return self._image.main_module() if self._image else None


def states(rec: Recording):
    """(pass, {block address: block}, changed block addresses) after the base and after every pass."""
    held = {k: list(v) for k, v in rec.base.items()}

    def blocks(keys):
        return {k[0] + i * BLOCK: b for k in keys if k in held for i, b in enumerate(held[k]) if b is not None}

    before = blocks(held)
    yield None, before, set(before)
    at = 0
    for p in rec.passes:
        while at < len(rec.deltas) and rec.deltas[at][0] <= p[1]:
            _, k, i, b = rec.deltas[at]
            held.setdefault(k, [None] * -(-k[1] // BLOCK))[i] = b
            at += 1
        now = blocks(p[2])
        yield p, now, {a for a, b in now.items() if before.get(a) is not b}
        before = now


def _starts(state: State, a: int) -> list[tuple[int, bytes | None]]:
    """(address, key) of what looks like a container beginning in the block at `a`."""
    d = state._blocks[a]
    if d is ZERO:
        return []
    more = state._blocks.get(a + len(d))
    return [(a + o, k) for o, k in containers.find(b"".join((d, more[:16] if more else b""))) if o < len(d)]


def _whole(state: State, a: int, key) -> tuple[bytes, int] | None:
    """(bytecode, end of the memory it was unpacked from at most)."""
    h = state.read(a, 8)
    if h is None:
        return None
    n = containers.stored(h, key)
    end = min(a + n, state._runs[bisect.bisect_right(state._runs, [a, 1 << 64]) - 1][1])
    b = state.read(a, end - a) if n else None
    d = containers.decode(b, 0, key) if b else None
    return None if d is None else (d, end)


def analyse(rec: Recording, image=None) -> dict:
    """{first: {bytecode: time it was first seen whole, None for before the join}, passes: [(time, distinct
    so far)], state: memory of the last pass before the client left, blobs: {address: bytecode} in it}."""
    first: dict[bytes, float | None] = {}
    timeline, live, last, blobs = [], {}, None, {}
    begun: dict[int, bytes | None] = {}         # looks like a container, not whole yet: tried again every pass
    span: dict[int, tuple] = {}                 # address: (key, end) of the whole ones
    with ThreadPoolExecutor(2) as pool:
        for p, blocks, changed in states(rec):
            s = State(blocks)
            kept, again = {}, {}
            for x, d in live.items():
                if x - x % BLOCK not in blocks or x - x % BLOCK in changed:
                    continue                    # the block it began in changed: looked for afresh below
                kept[x] = d
                if any(q in changed for q in range(x - x % BLOCK, span[x][1], BLOCK)):
                    begun[x], again[x] = span[x][0], d
            live = kept
            begun = {x: k for x, k in begun.items() if x - x % BLOCK in blocks and x - x % BLOCK not in changed}
            for got in pool.map(lambda x: _starts(s, x), sorted(changed & blocks.keys()), chunksize=64):
                begun.update(got)
            for x, key in list(begun.items()):
                if (got := _whole(s, x, key)) is not None:
                    old = again.get(x)
                    if old is not None and old != got[0] and first.get(old) is not None:
                        del first[old]          # the same container, taken for whole before its last part came
                    live[x], span[x] = got[0], (key, got[1])
                    del begun[x]
            t = None if p is None else round(p[1] - rec.join, 2)
            for d in live.values():
                first.setdefault(d, t)
            if p is not None:
                timeline.append(t)
            if last is None or p is None or rec.left is None or p[1] <= rec.left:
                last, blobs = blocks, dict(live)
    came = [v for v in first.values() if v is not None]
    return dict(first=first, passes=[(t, sum(v <= t for v in came)) for t in timeline], state=State(last, image), blobs=blobs)


class Recorder:
    """Rolling copy. `events()` gives the log events new since its last call (called from its own thread)."""

    def __init__(self, src, events, place: int | None = None, clock=time.time):
        self.src, self.events, self.place, self.clock = src, events, place, clock
        self.last: dict = {}
        self.busy: dict = {}
        self.rec = Recording({})
        self.own = threading.local()
        self.read_to = getattr(src, "read_to", None) or self.copy_to
        self.kept, self.done, self.lock = 0, False, threading.Lock()

    def follow(self):
        while not self.done:
            for e in self.events():
                r = self.rec
                if r.join is None:
                    if e.kind == "join" and self.place in (None, e.place):
                        r.place, r.join = e.place, e.time
                elif r.left is None and e.kind in ("join", "leave", "launch"):
                    r.left, r.why = e.time, "the client left"
            time.sleep(0.05)

    def copy_to(self, addr, n, to):
        b = self.src.read(addr, n)
        if b is None or len(b) != n:
            return False
        ctypes.memmove(to, b, n)
        return True

    def piece(self, key):
        """Read one piece; keep the blocks that differ from the last time."""
        if not hasattr(self.own, "buf"):
            self.own.buf = ctypes.create_string_buffer(PIECE)
        start = ctypes.addressof(self.own.buf)
        if not self.read_to(*key, start):
            self.rec.failed += 1
            return
        t = self.clock()
        new = self.last.get(key) or [None] * -(-key[1] // BLOCK)
        some = False
        for i in range(len(new)):
            n = min(BLOCK, key[1] - i * BLOCK)
            if new[i] is not None and _memcmp(start + i * BLOCK, new[i], n) == 0:
                continue
            new[i] = ZERO if n == BLOCK and _memcmp(start + i * BLOCK, ZERO, n) == 0 else \
                ctypes.string_at(start + i * BLOCK, n)
            some = True
            with self.lock:
                self.kept += 0 if new[i] is ZERO else n
                self.rec.deltas.append((t, key, i, new[i]))
        self.last[key] = new
        if some:
            self.busy[key] = self.busy.get(key, 0) + 1

    def keys(self):
        out = []
        for s, n, prot, typ in self.src.regions():
            if typ != MEM_PRIVATE or prot & PAGE_WRITECOMBINE:
                continue
            e = s + n
            while s < e:
                q = min(e, (s // PIECE + 1) * PIECE)
                out.append((s, q - s))
                s = q
        # what changes most is read first: arriving code is near the front of every pass
        return sorted(out, key=lambda k: -self.busy.get(k, 0) if k in self.last else -(1 << 30))

    def run(self, seconds: float, wait: float, cap: int, alive, ready=lambda: None) -> Recording:
        rec, began, said = self.rec, self.clock(), False
        follower = threading.Thread(target=self.follow, daemon=True)
        with ThreadPoolExecutor(THREADS) as pool:
            while True:
                now = self.clock()
                if rec.join is None:
                    if now - began > wait:
                        rec.why = "no join seen"
                        break
                    rec.base = {k: list(v) for k, v in self.last.items()}
                    rec.deltas.clear()
                    rec.passes.clear()
                    self.kept = 0
                elif rec.left and now > rec.left + AFTER:
                    break
                elif now - rec.join > seconds:
                    rec.why = "time"
                    break
                elif self.kept > cap:
                    rec.why = "RAM limit"
                    break
                if not alive():
                    rec.why = "the client closed"
                    break
                keys = self.keys()
                list(pool.map(self.piece, keys, chunksize=8))
                rec.passes.append((now, self.clock(), keys))
                if rec.join is None:
                    now_there = set(keys)
                    for k in [k for k in self.last if k not in now_there]:
                        del self.last[k]
                if not said:                    # joins count only once there is a copy to compare with
                    said = True
                    follower.start()
                    ready()
        self.done = True
        rec.deltas.sort(key=lambda d: d[0])
        return rec


def save(rec: Recording, out: str, args, image) -> dict:
    a = analyse(rec, image)
    os.makedirs(out, exist_ok=True)
    first = a["first"]
    text = containers.decompile(first)
    new = [d for d, t in first.items() if t is not None]
    # the offsets hold for the whole life of the client, and its tree is fullest now
    lay = containers.layout(image or a["state"], args, text)
    named, _, way = containers.name_or_not(a["state"], args, a["blobs"], text, lay)
    seen = {d for _, _, d in named if d}
    r = containers.write(out, [n for n in named if n[2]], [d for d in new if d not in seen], text,
                         lambda d: {"seconds_after_join": first[d]})
    r.update(place=rec.place, stopped=rec.why, stayed=round(rec.left - rec.join, 2) if rec.left else None,
             recorded=round(rec.passes[-1][1] - rec.join, 2), passes=len(rec.passes), unread_pieces=rec.failed,
             arrived_after_join=len(new), there_before_join=len(first) - len(new), routes=way,
             arrival=[dict(seconds=t, scripts=n) for t, n in a["passes"]])
    with open(os.path.join(out, "brief.json"), "w", encoding="utf-8") as f:
        json.dump(r, f, indent=1)
    return r


def cli_brief(args) -> int:
    from ..proc.source import open_source
    from . import logfile
    from .watch import free_ram
    if not args.out:
        print("error: --out DIR is required", file=sys.stderr)
        return 2
    if args.source:
        print("error: places brief records a running client; --source is not used", file=sys.stderr)
        return 2
    if any(os.path.exists(os.path.join(args.out, n)) for n in ("brief.json", "containers.jsonl", "whole")):
        # an earlier visit's scripts would stay beside this one's: refuse before anything is recorded
        print(f"error: {args.out} already holds scripts of an earlier run; choose another --out", file=sys.stderr)
        return 2
    began = time.time()
    while True:                 # started before the client, it is there from the client's first moment
        try:
            src = open_source(pid=args.pid, name=args.name)
            log = logfile.find_log(src.started(), args.log)
            if log and os.path.isfile(log):
                break
        except (LookupError, OSError, ValueError) as e:
            log = e
        if time.time() - began > args.wait:
            print(f"error: no client with a log file: {log or 'no log found'}", file=sys.stderr)
            return 1
        time.sleep(0.2)
    pos = 0 if time.time() - (src.started() or 0) < 30 else logfile.tail(log)[1]

    def events():
        nonlocal pos
        lines, pos = logfile.tail(log, pos)
        return logfile.parse(lines)

    size = sum(r[1] for r in src.regions() if r[3] == MEM_PRIVATE)
    cap = min(int(args.ram * 1e9), free_ram() - size - SPARE)
    if cap <= 0:
        print("error: not enough free RAM for a copy of the client", file=sys.stderr)
        return 1
    rec = Recorder(src, events, args.place).run(args.seconds, args.wait, cap, src.alive,
                                                # beside --json output, stdout holds only the JSON
                                                lambda: print("ready: join now", flush=True,
                                                              file=sys.stderr if args.json else sys.stdout))
    if rec.join is None or not rec.passes:
        print(f"error: nothing recorded: {rec.why}", file=sys.stderr)
        return 1
    r = save(rec, args.out, args, src if src.alive() else None)
    print(json.dumps(r) if args.json else
          f"place {r['place']}: {r['arrived_after_join']} scripts' code arrived within {r['recorded']} s of the join "
          f"({r['there_before_join']} were in memory before); {r['scripts']} have a name, "
          f"{r['decompiled']} decompiled; stopped: {r['stopped']}: {args.out}")
    return 0 if r["arrived_after_join"] else 1
