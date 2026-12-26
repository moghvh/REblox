"""`watch OUT`: follow the running client through the worlds it visits and snapshot each place once.
Until a world has settled, the newest whole copy of it is kept in RAM and written out only if the
client leaves first: some places send a visitor back within seconds, and then free their memory.
It only reads: it never sends input, never joins, never retries."""
from __future__ import annotations

import ctypes
import json
import os
import shutil
import sys
import threading
import time

from ..proc.source import MEM_PRIVATE, DumpFile, HeldMemory
from . import logfile, stamp

FIRST = 1.0             # first copy in RAM, this long after the join: the world before is gone by then
SPARE = 3 << 30         # RAM left free beyond the next copy; with less, early captures go to disk
EARLY = 2.0             # first early capture on disk, this long after the join
ASK = 0.25              # during a capture, look for a change of world this often
GROWN = 0.15            # taken again when memory grew this much: game code arrives well after the join
STABLE = 5.0            # loaded: private bytes within DRIFT this long ...
DRIFT = 0.01            # a settled client still moves by about 0.3 %
CAP = 60.0              # ... or this long after the join
LEAST = 20.0            # never judged loaded sooner: loading has quiet stretches of over 5 s
NO_JOIN = 30.0          # a launch with no join this long after it (a join normally takes about 5 s)
POLL = 0.5
RESERVE = 5 << 30       # disk left free beyond the snapshot itself
JOURNAL = "worlds.jsonl"


def _key(world):
    return world and (world.job, world.time)


def _captured_places(out: str) -> set:
    """Places with a whole, loaded, single-world capture already in `out`."""
    done = set()
    for name in os.listdir(out):
        if not name.endswith(stamp.SUFFIX) or not os.path.exists(os.path.join(out, name[:-len(stamp.SUFFIX)])):
            continue
        s = stamp.read(os.path.join(out, name))
        if s and s["complete"] and not s["mixed"] and (s["coverage"] or {}).get("stage") != "early":
            done.add(s["place_id"]["value"])
    done.discard(None)
    return done


def _write(path: str, save) -> tuple:
    """(what save(part) returned, error name or None); a file under its final name is a finished one."""
    part = path + ".part"
    try:
        got = save(part)
        os.replace(part, path)
        return got, None
    except BaseException as e:
        if os.path.exists(part):
            os.remove(part)
        if not isinstance(e, (OSError, ValueError, MemoryError)):
            raise
        return None, type(e).__name__


class _Watch:
    def __init__(self, out, read, alive, capture, clock, sleep, size, free, client_version, say, hold):
        self.hold = hold
        self.out, self.read, self.alive, self.capture = out, read, alive, capture
        self.clock, self.sleep, self.size, self.free = clock, sleep, size, free
        self.client_version, self.say = client_version, say
        self.events: list = []
        self.launched = None        # time of a launch whose join has not been seen
        self.done = _captured_places(out)
        self.saving: list = []      # copies being written by a thread each
        self.early: list[str] = []  # this visit's early or partial files; a whole one replaces those before it

    def note(self, event: str, t: float, **fields):
        rec = {"t": round(t, 3), "event": event, **{k: v for k, v in fields.items() if v is not None}}
        with open(os.path.join(self.out, JOURNAL), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
        self.say(rec)

    def expire(self, now: float):
        if self.launched is not None and now - self.launched > NO_JOIN:
            self.note("no_join_seen", self.launched)    # the log does not say why
            self.launched = None

    def pump(self):
        for e in self.read():
            self.expire(e.time)
            was = logfile.current(self.events)
            self.events.append(e)
            if e.kind == "launch":
                self.expire(float("inf"))
                self.launched = e.time
            elif e.kind == "join":
                self.launched = None
                self.note("join", e.time, place=e.place, job=e.job)
            elif e.kind == "leave" and was:
                self.note("leave", e.time, place=was.place, job=was.job)
        self.expire(self.clock())

    def here(self, world) -> bool:
        self.pump()
        return _key(logfile.current(self.events)) == _key(world)

    def wait(self, world, ready) -> bool:
        """Sleep until ready(); False as soon as the client is no longer in that world."""
        while self.alive() and self.here(world):
            self.saved()
            if ready():
                return True
            self.sleep(POLL)
        return False

    def path(self, world, stage: str) -> str:
        stem = os.path.join(self.out, f"{world.place}-{world.job[:8]}-{stage}")
        path, n = stem + ".readump", 1
        while os.path.exists(path) or os.path.exists(path + ".part"):
            n += 1
            path = f"{stem}-{n}.readump"
        return path

    def room(self, need: int) -> bool:
        return self.free() >= need + RESERVE + sum(job[1][0].coverage["bytes_read"] for job in self.saving)

    def snap(self, world, stage: str, settled=None):
        """One snapshot file of the client as it is now."""
        if not self.room(self.size()):
            return self.note("low_disk", self.clock(), place=world.place, job=world.job, stage=stage)
        path, asked = self.path(world, stage), self.clock()

        def still_here():           # asked thousands of times per capture; reading the log takes milliseconds
            nonlocal asked
            if self.clock() - asked < ASK:
                return self.alive()
            asked = self.clock()
            return self.alive() and self.here(world)

        cov, error = _write(path, lambda part: self.capture(part, still_here, stage != "early"))
        if cov is not None and settled is not None:
            cov = dict(cov, settled=settled)
        self.finish(world, stage, path, cov, error, not self.here(world), self.early)

    def keep(self, world, held):
        """Write the copy `held` = (copy, whole, taken at) beside the watching: the next world may
        last only seconds, less than this file takes."""
        if not self.room(held[0].coverage["bytes_read"]):
            return self.note("low_disk", self.clock(), place=world.place, job=world.job, stage="early")
        path, result = self.path(world, "early"), []
        open(path + ".part", "wb").close()      # takes the name

        def save():
            result.append(_write(path, held[0].save))

        thread = threading.Thread(target=save)
        thread.start()
        self.saving.append((world, held, path, result, thread, self.early))

    def saved(self, wait: bool = False):
        """Stamp and announce the copies whose files are ready."""
        for job in list(self.saving):
            world, (copy, whole, taken), path, result, thread, early = job
            if thread.is_alive() and not wait:
                continue
            thread.join()
            self.saving.remove(job)
            _, error = result[0] if result else (None, "Exception")
            cov = dict(copy.coverage, seconds_after_join=round(taken - world.time, 1))
            self.finish(world, "early", path, cov, error, not whole, early)

    def finish(self, world, stage, path, cov, error, mixed, early):
        ids = {"place": world.place, "job": world.job, "stage": stage}
        if error:
            return self.note("capture_failed", self.clock(), reason=error, **ids)
        now = next(w for w in logfile.worlds(self.events) if _key(w) == _key(world))
        st = stamp.from_world(now, client_version=self.client_version, coverage=dict(cov, stage=stage), mixed=mixed)
        stamp.write(stamp.beside(path), st)
        if st["complete"] and not mixed:
            self.drop_early(early, stamps=stage == "early")
            if stage == "loaded":
                self.done.add(world.place)
        if stage == "early" or mixed or not st["complete"]:
            early.append(path)
        self.note("captured", self.clock(), universe=now.universe, complete=st["complete"], mixed=mixed,
                  file=os.path.basename(path), **ids)

    def drop_early(self, early: list, stamps: bool):
        """A later whole capture replaces this visit's early or partial ones (gigabytes each)."""
        for path in early:
            for p in (path, stamp.beside(path)) if stamps else (path,):
                if os.path.exists(p):
                    os.remove(p)
        early.clear()

    def visit(self, world):
        self.early = []
        if world.place in self.done:
            return self.note("skipped", self.clock(), place=world.place, job=world.job)
        if self.hold and self.visit_held(world):
            return
        if not self.wait(world, lambda: self.clock() >= world.time + EARLY):
            return
        taken = self.size()
        self.snap(world, "early")
        seen = [self.size(), self.clock(), False]        # bytes, since when, stable

        def loaded():
            nonlocal taken
            n = self.size()
            if self.early and n > taken * (1 + GROWN):
                taken = n
                self.snap(world, "early")
                n = self.size()
            if abs(n - seen[0]) > DRIFT * seen[0]:
                seen[0], seen[1] = n, self.clock()
            seen[2] = self.clock() >= max(seen[1] + STABLE, world.time + LEAST)
            return seen[2] or self.clock() >= world.time + CAP

        if self.wait(world, loaded):
            self.snap(world, "loaded", settled=seen[2])

    def visit_held(self, world) -> bool:
        """The same visit with copies in RAM; False when there is not enough of it to begin."""
        kept, rest = None, world.time + FIRST       # newest whole copy; when the next one is due
        seen = [self.size(), self.clock()]          # bytes, since when

        def due():
            return self.clock() >= rest

        while self.wait(world, due):
            asked = self.clock()

            def still_here():
                nonlocal asked
                if self.clock() - asked < ASK:
                    return self.alive()
                asked = self.clock()
                return self.alive() and self.here(world)

            copy = self.hold(still_here)
            if copy is None:
                if kept is None:
                    return False
            else:
                whole = not copy.coverage["stopped_early"] and self.here(world)
                if whole or kept is None:
                    kept = (copy, whole, self.clock())
                copy = None
            now = self.clock()
            rest = now + POLL       # a world can end any moment and what loaded last goes first
            n = self.size()
            if abs(n - seen[0]) > DRIFT * seen[0]:
                seen[:] = n, now
            settled = now >= max(seen[1] + STABLE, world.time + LEAST)
            if settled or now >= world.time + CAP:
                before = len(self.done)
                self.snap(world, "loaded", settled=settled)
                if len(self.done) > before:
                    return True
                break
        if kept:
            self.keep(world, kept)
        return True

    def run(self):
        try:
            self.follow()
        finally:                    # also after Ctrl+C: a file without its stamp says nothing
            self.saved(wait=True)
        self.expire(float("inf"))

    def follow(self):
        handled = None
        while True:
            self.pump()
            self.saved()
            if not self.alive():
                break
            world = logfile.current(self.events)
            if world and _key(world) != handled:
                handled = _key(world)
                self.visit(world)
            else:
                self.sleep(POLL)


def watch(out, events, alive, capture, clock, sleep, *, size=lambda: 0, free=None,
          client_version=None, say=lambda rec: None, hold=None) -> None:
    """Run until `alive()` is false. `events()` gives the log events new since its last call;
    `capture(path, still_here, graphics)` writes one snapshot, with or without the slow
    graphics buffers, and returns its coverage; `hold(still_here)` takes a copy in RAM (with
    `coverage` and `save(path)`), or None when RAM is short; `size()` is the client's private bytes; `clock` must share the events' time base (unix seconds)."""
    os.makedirs(out, exist_ok=True)
    free = free or (lambda: shutil.disk_usage(out).free)
    _Watch(out, events, alive, capture, clock, sleep, size, free, client_version, say, hold).run()


class _Copy(HeldMemory):
    def __init__(self, src, still_here):
        super().__init__(src, [MEM_PRIVATE], alive=still_here)

    def save(self, path):
        DumpFile.write(path, self)


def free_ram() -> int:
    """Physical memory free now, in bytes."""
    class Status(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
            (n, ctypes.c_ulonglong) for n in ("total", "free", "a", "b", "c", "d", "e")]
    s = Status()
    s.length = ctypes.sizeof(s)
    return s.free if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(s)) else 0


def _live(pid, name):
    from ..proc.source import open_source
    src = open_source(pid=pid, name=name)
    return src, src.started()


def cli_watch(args) -> int:
    if args.source:
        print("error: watch follows a running client; --source is not used", file=sys.stderr)
        return 2
    try:
        src, started = _live(args.pid, args.name)
    except (LookupError, OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    log = logfile.find_log(started, args.log)
    if not log or not os.path.isfile(log):
        print("error: no client log found for this process (pass --log FILE)", file=sys.stderr)
        return 1
    pos = 0

    def events():
        nonlocal pos
        lines, pos = logfile.tail(log, pos)
        return logfile.parse(lines)

    def capture(path, still_here, graphics):
        cov: dict = {}
        DumpFile.write(path, src, [MEM_PRIVATE], alive=still_here, coverage=cov, write_combined=graphics)
        return cov

    def private():
        return sum(r[1] for r in src.regions() if r[3] == MEM_PRIVATE)

    def hold(still_here):
        if free_ram() < private() + SPARE:
            return None
        return _Copy(src, still_here)

    whole = partial = failed = 0

    def say(rec):
        nonlocal whole, partial, failed
        if rec["event"] == "captured":
            if rec["complete"] and not rec["mixed"]:
                whole += 1
            else:
                partial += 1
        failed += rec["event"] in ("capture_failed", "low_disk")
        print(json.dumps(rec) if args.json else " ".join(f"{k}={v}" for k, v in rec.items() if k != "t"), flush=True)

    try:
        watch(args.out, events, src.alive, capture, time.time, time.sleep,
              size=private, client_version=logfile.client_version(log), say=say, hold=hold)
    except KeyboardInterrupt:
        pass
    print(f"captures: {whole} whole, {partial} partial or mixed, {failed} failed or skipped for disk space",
          file=sys.stderr)
    return 1 if failed and not whole + partial else 0
