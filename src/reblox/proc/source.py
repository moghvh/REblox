"""Memory sources: one interface over a live process, a dump file, or synthetic bytes.

A Region is (base, size, protect, type) using Win32 values (type 0x20000 = MEM_PRIVATE).
read(addr, n) returns exactly n bytes or None if any part is unreadable.
"""
from __future__ import annotations

import bisect
import mmap
import os
import struct
from abc import ABC, abstractmethod
from typing import Iterable, Iterator, Sequence

Region = tuple  # (base:int, size:int, protect:int, type:int)

MEM_PRIVATE = 0x20000
PAGE_WRITECOMBINE = 0x400
MEM_MAPPED = 0x40000
MEM_IMAGE = 0x1000000
PAGE_EXECUTABLE = 0xF0      # any of the four PAGE_EXECUTE* protections
PAGE_READWRITE = 0x04


def readable_runs(src, addr: int, n: int, granule: int = 4096) -> list[tuple[int, bytes]]:
    """Best-effort read of [addr, addr+n): [(addr, bytes), ...] of the readable runs.

    A failed span is bisected down to `granule` bytes (readability is page-granular), the same
    way proc.mem.carve_bytes does, so readable pages next to unreadable ones are recovered.
    """
    runs: list[tuple[int, bytearray]] = []

    def piece(a: int, m: int) -> None:
        d = src.read(a, m)
        if d is not None and len(d) == m:
            if runs and runs[-1][0] + len(runs[-1][1]) == a:
                runs[-1][1].extend(d)
            else:
                runs.append((a, bytearray(d)))
            return
        if m <= granule:
            return
        h = (m // 2 // granule or 1) * granule
        piece(a, h)
        piece(a + h, m - h)

    if n > 0:
        piece(addr, n)
    return [(a, bytes(b)) for a, b in runs]


class MemorySource(ABC):
    @abstractmethod
    def regions(self) -> list[Region]:
        """Readable regions as (base, size, protect, type)."""

    @abstractmethod
    def read(self, addr: int, n: int) -> bytes | None:
        """Exactly n bytes at addr, or None."""

    def main_module(self) -> tuple[int, int, str] | None:
        """(base, end, name) of the main executable image if the source can say; else None
        (callers then fall back to MEM_IMAGE region info)."""
        return None

    def iter_readable(self, types: Iterable[int] | None = None,
                      chunk: int = 16 << 20) -> Iterator[tuple[int, bytes]]:
        """Yield (addr, bytes) chunks of every readable region (optionally filtered by type)."""
        tset = set(types) if types is not None else None
        for base, size, _prot, typ in self.regions():
            if tset is not None and typ not in tset:
                continue
            off = 0
            while off < size:
                n = min(chunk, size - off)
                d = self.read(base + off, n)
                if d:
                    yield base + off, d
                else:  # partial region: fall back to page-wise reads, yield readable runs
                    yield from ((a, r) for a, r in readable_runs(self, base + off, n) if r)
                off += n

    def scan(self, pattern: bytes, types: Iterable[int] | None = None,
             chunk: int = 16 << 20) -> Iterator[int]:
        """Yield every address where `pattern` occurs (chunk-boundary safe)."""
        if not pattern:
            return
        keep = len(pattern) - 1
        tset = set(types) if types is not None else None
        for base, size, _prot, typ in self.regions():
            if tset is not None and typ not in tset:
                continue
            off = 0
            tail = b""
            tail_addr = base
            while off < size:
                n = min(chunk, size - off)
                d = self.read(base + off, n)
                runs = [(base + off, d)] if d else readable_runs(self, base + off, n)
                if not runs:
                    tail = b""
                    off += n
                    continue
                for ra, rd in runs:
                    if ra != tail_addr:
                        tail = b""
                    buf = tail + rd
                    start = ra - len(tail)
                    i = buf.find(pattern)
                    while i >= 0:
                        # skip matches wholly inside the carried tail (already reported)
                        if i + len(pattern) > len(tail):
                            yield start + i
                        i = buf.find(pattern, i + 1)
                    tail = buf[-keep:] if keep else b""
                    tail_addr = ra + len(rd)
                off += n


class BytesSource(MemorySource):
    """Synthetic memory: {base: bytes}. All regions readable."""

    def __init__(self, blocks: dict[int, bytes], protect: int = PAGE_READWRITE,
                 type_: int = MEM_PRIVATE):
        self._blocks = {int(b): bytes(d) for b, d in sorted(blocks.items())}
        self._bases = list(self._blocks)
        self._protect = protect
        self._type = type_

    def regions(self) -> list[Region]:
        return [(b, len(d), self._protect, self._type) for b, d in self._blocks.items()]

    def read(self, addr: int, n: int) -> bytes | None:
        if n < 0:
            return None
        if n == 0:
            return b""
        out = bytearray()
        while len(out) < n:
            cur = addr + len(out)
            i = bisect.bisect_right(self._bases, cur) - 1
            if i < 0:
                return None
            b = self._bases[i]
            d = self._blocks[b]
            o = cur - b
            if o >= len(d):
                return None
            out += d[o:o + n - len(out)]
        return bytes(out)


def _module_data(mod, r) -> bool:
    """A data region of the main module: class descriptors hang off these."""
    return bool(mod) and mod[0] <= r[0] < mod[1] and not r[2] & PAGE_EXECUTABLE


class HeldMemory(BytesSource):
    """One pass over `source`, kept in RAM: several times faster than writing it to a file, so a
    client that leaves a world after seconds can still be read whole while it is there. Graphics
    upload buffers are left out, unreadable pages are zeros and the main module's data pages are kept
    and read first whatever `types` says, as in DumpFile.write; `coverage` has the same fields.
    Save it with DumpFile.write(path, held)."""

    def __init__(self, source: MemorySource, types: Iterable[int] | None = None,
                 chunk: int = 16 << 20, alive=None):
        tset = set(types) if types is not None else None
        self._module = mod = source.main_module()
        regs = sorted((r for r in source.regions()
                       if (tset is None or r[3] in tset or _module_data(mod, r)) and not r[2] & PAGE_WRITECOMBINE),
                      key=lambda r: (not _module_data(mod, r), r))
        self._blocks, self._held, got, stopped = {}, [], 0, False
        for base, size, prot, typ in regs:
            off = 0
            while off < size and not stopped:
                n = min(chunk, size - off)
                d = source.read(base + off, n)
                if alive is not None and not alive():
                    stopped = True
                    break
                if d is None:
                    buf = bytearray(n)
                    for a, r in readable_runs(source, base + off, n):
                        buf[a - base - off:a - base - off + len(r)] = r
                        got += len(r)
                    d = bytes(buf)
                else:
                    got += len(d)
                self._blocks[base + off] = d
                off += n
            if off:
                self._held.append((base, off, prot, typ))
            if stopped:
                break
        self._held.sort()
        self._bases = sorted(self._blocks)
        wanted = sum(r[1] for r in regs)
        self.coverage = dict(bytes_wanted=wanted, bytes_read=got, stopped_early=stopped,
                             ordinary_wanted=wanted, ordinary_read=got)

    def regions(self) -> list[Region]:
        return list(self._held)

    def main_module(self) -> tuple[int, int, str] | None:
        return self._module


class DumpFile(MemorySource):
    """Region dump container (all little-endian).

    header: magic b"READUMP1" | u32 nregions
    per region: u64 base | u64 size | u32 protect | u32 type | <size bytes of data>
    Regions are stored back to back; unreadable gaps are simply absent.
    trailer (optional): magic b"MODULE01" | u64 lo | u64 hi, the range of the main module.
    """
    MODULE = b"MODULE01"
    MAGIC = b"READUMP1"
    _REC = struct.Struct("<QQII")

    def __init__(self, path: str):
        self.path = path
        self._index: list[tuple[int, int, int, int, int]] = []  # base,size,prot,type,fileoff
        cut = f"{path}: truncated dump (interrupted write or partial copy); take the snapshot again"
        with open(path, "rb") as f:
            if f.read(8) != self.MAGIC:
                raise ValueError(f"{path}: not a READUMP1 dump")
            end = os.fstat(f.fileno()).st_size
            head = f.read(4)
            if len(head) < 4:
                raise ValueError(cut)
            for _ in range(struct.unpack("<I", head)[0]):
                rec = f.read(self._REC.size)
                if len(rec) < self._REC.size:
                    raise ValueError(cut)
                base, size, prot, typ = self._REC.unpack(rec)
                if f.tell() + size > end:       # reading it would never finish: the map has no more bytes
                    raise ValueError(cut)
                self._index.append((base, size, prot, typ, f.tell()))
                f.seek(size, os.SEEK_CUR)
            tail = f.read(24)
            if 0 < len(tail) < 24 and self.MODULE.startswith(tail[:8]):
                raise ValueError(cut)           # cut inside the trailer: class names would be lost unnoticed
        self._module = (struct.unpack("<QQ", tail[8:]) if len(tail) == 24 and tail[:8] == self.MODULE
                        else None)
        self._index.sort()
        self._bases = [r[0] for r in self._index]
        self._f = open(path, "rb")
        self._map = mmap.mmap(self._f.fileno(), 0, access=mmap.ACCESS_READ)

    def close(self) -> None:
        self._map.close()
        self._f.close()

    @classmethod
    def write(cls, path: str, source: MemorySource, types: Iterable[int] | None = None,
              chunk: int = 16 << 20, alive=None, coverage: dict | None = None,
              write_combined: bool = True) -> int:
        """Dump `source` to `path`; unreadable pages are zero-filled. Returns region count.

        Write-combined regions (graphics upload buffers) come last: reading them is uncached and
        takes far longer than everything else, and a client may leave the world meanwhile.
        `write_combined=False` leaves them out.
        The main module's data pages are always kept, first, whatever `types` says: class
        descriptors hang off them, and without them no object in the file has a class.
        `coverage` receives bytes_wanted, bytes_read and stopped_early, and the same two counts
        without those regions (ordinary_wanted, ordinary_read). When `alive()` turns false
        (process gone, or it left the world) nothing more is read: the file ends at the last good
        chunk, still loadable, so memory that was never read is absent rather than zeros.
        """
        tset = set(types) if types is not None else None
        mod = source.main_module()
        regs = [r for r in source.regions() if tset is None or r[3] in tset or _module_data(mod, r)]
        if not write_combined:
            regs = [r for r in regs if not r[2] & PAGE_WRITECOMBINE]
        # stable: address order otherwise
        regs.sort(key=lambda r: (bool(r[2] & PAGE_WRITECOMBINE), not _module_data(mod, r)))
        got, ordinary, count, stopped = 0, 0, 0, False
        with open(path, "wb") as f:
            f.write(cls.MAGIC + struct.pack("<I", len(regs)))
            for base, size, prot, typ in regs:
                rec, before = f.tell(), got
                f.write(cls._REC.pack(base, size, prot, typ))
                off = 0
                while off < size:
                    n = min(chunk, size - off)
                    d = source.read(base + off, n)
                    # ask before bisecting a failed chunk: a dead process fails every page of it
                    if alive is not None and not alive():
                        stopped = True
                        break
                    if d is None:
                        buf = bytearray(n)
                        for a, r in readable_runs(source, base + off, n):
                            buf[a - base - off:a - base - off + len(r)] = r
                            got += len(r)
                        d = bytes(buf)
                    else:
                        got += len(d)
                    f.write(d)
                    off += n
                if off:
                    count += 1
                if not prot & PAGE_WRITECOMBINE:
                    ordinary += got - before
                if stopped:
                    f.truncate()
                    f.seek(rec)
                    if off:
                        f.write(cls._REC.pack(base, off, prot, typ))
                    else:
                        f.truncate()
                    f.seek(len(cls.MAGIC))
                    f.write(struct.pack("<I", count))
                    f.seek(0, os.SEEK_END)
                    break
            if mod:
                f.write(cls.MODULE + struct.pack("<QQ", mod[0], mod[1]))
        if coverage is not None:
            coverage.update(bytes_wanted=sum(r[1] for r in regs), bytes_read=got, stopped_early=stopped,
                            ordinary_wanted=sum(r[1] for r in regs if not r[2] & PAGE_WRITECOMBINE),
                            ordinary_read=ordinary)
        return count

    def regions(self) -> list[Region]:
        return [(b, s, p, t) for b, s, p, t, _ in self._index]

    def main_module(self) -> tuple[int, int, str] | None:
        return (*self._module, "") if self._module else None

    def read(self, addr: int, n: int) -> bytes | None:
        if n == 0:
            return b""
        out = bytearray()
        while len(out) < n:
            cur = addr + len(out)
            i = bisect.bisect_right(self._bases, cur) - 1
            if i < 0:
                return None
            b, s, _p, _t, fo = self._index[i]
            o = cur - b
            if o >= s:
                return None
            out += self._map[fo + o:fo + o + min(n - len(out), s - o)]
        return bytes(out)


def cli_snapshot(args) -> int:
    """Save the target's memory to a dump file that every `--source` option accepts."""
    import json
    import sys
    if not args.out:
        print("error: --out FILE is required", file=sys.stderr)
        return 2
    try:
        src = open_source(pid=args.pid, name=args.name, dump=args.source)
    except (LookupError, OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if args.source and os.path.exists(args.out) and os.path.samefile(args.out, args.source):
        print("error: --out is the source file", file=sys.stderr)
        return 2
    try:
        r = capture(src, args.out, None if args.all else [MEM_PRIVATE], getattr(args, "log", None))
    except OSError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(json.dumps(r) if args.json else
          f"{r['path']}: {r['regions']} regions, {r['bytes'] / 2**30:.2f} GiB in {r['seconds']} s")
    return 0


def capture(src, out: str, types: list[int] | None, log: str | None = None) -> dict:
    """Write the memory to `out`; for a running client also which world it was, to its .world.json."""
    import sys
    import time
    from ..places import logfile, stamp
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    live = hasattr(src, "started")          # only a running client can say which world this is
    events, pos = [], 0
    if live:
        log = logfile.find_log(src.started(), log)
        if log:
            lines, pos = logfile.tail(log)
            events = logfile.parse(lines)
    before, cov = logfile.current(events), {}
    t0 = time.monotonic()
    part = out + ".part"                    # a capture that fails leaves the one already there as it was
    try:
        n = DumpFile.write(part, src, types, alive=src.alive if live else None, coverage=cov)
        os.replace(part, out)
    finally:
        if os.path.exists(part):
            os.remove(part)
    if os.path.exists(stamp.beside(out)):
        os.remove(stamp.beside(out))        # it described the file just replaced
    r = {"path": out, "regions": n, "bytes": os.path.getsize(out),
         "seconds": round(time.monotonic() - t0, 1)}
    if live:
        if log:
            events += logfile.parse(logfile.tail(log, pos)[0])
        after = logfile.current(events)
        mixed = (before and before.job) != (after and after.job)
        if before:          # the world as it was at the start; its universe line may have come since
            before = next(w for w in logfile.worlds(events) if (w.job, w.time) == (before.job, before.time))
        st = stamp.from_world(before, client_version=logfile.client_version(log), coverage=cov, mixed=mixed)
        stamp.write(stamp.beside(out), st)
        r.update(complete=st["complete"], mixed=st["mixed"])
    if live and not (r["complete"] and not r["mixed"]):
        print("warning: the capture is partial or spans two worlds (see the .world.json)", file=sys.stderr)
    return r


class LiveProcess(MemorySource):
    """Read-only live process (Windows). Wraps proc.mem.Process."""

    def __init__(self, pid: int):
        from .mem import Process
        self.proc = Process(pid)
        self.pid = pid

    def regions(self) -> list[Region]:
        return self.proc.regions()

    def read(self, addr: int, n: int) -> bytes | None:
        return self.proc.read(addr, n)

    def read_to(self, addr: int, n: int, to: int) -> bool:
        return self.proc.read_to(addr, n, to)

    def alive(self) -> bool:
        """False once the process has exited."""
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k.GetExitCodeProcess.restype = wintypes.BOOL
        code = wintypes.DWORD(0)
        ok = k.GetExitCodeProcess(self.proc.h, ctypes.byref(code))
        return bool(ok) and code.value == 259          # STILL_ACTIVE

    def started(self) -> float | None:
        """Process creation time in unix seconds."""
        from ..graph.layout import _process_start
        ft = _process_start(self.proc)
        return None if ft is None else ft / 1e7 - 11644473600

    def main_module(self) -> tuple[int, int, str] | None:
        """First entry of the target's module list (the executable), read-only: EnumProcessModulesEx
        + GetModuleInformation + GetModuleFileNameExW need only QUERY_INFORMATION|VM_READ."""
        try:
            import ctypes
            from ctypes import wintypes
            k = ctypes.WinDLL("kernel32", use_last_error=True)

            class MODINFO(ctypes.Structure):
                _fields_ = [("base", ctypes.c_void_p), ("size", wintypes.DWORD),
                            ("entry", ctypes.c_void_p)]
            k.K32EnumProcessModulesEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_void_p),
                                                  wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                                  wintypes.DWORD]
            k.K32EnumProcessModulesEx.restype = wintypes.BOOL
            k.K32GetModuleInformation.argtypes = [wintypes.HANDLE, ctypes.c_void_p,
                                                  ctypes.POINTER(MODINFO), wintypes.DWORD]
            k.K32GetModuleInformation.restype = wintypes.BOOL
            k.K32GetModuleFileNameExW.argtypes = [wintypes.HANDLE, ctypes.c_void_p,
                                                  wintypes.LPWSTR, wintypes.DWORD]
            k.K32GetModuleFileNameExW.restype = wintypes.DWORD
            mods = (ctypes.c_void_p * 1024)()
            need = wintypes.DWORD(0)
            if not k.K32EnumProcessModulesEx(self.proc.h, mods, ctypes.sizeof(mods),
                                             ctypes.byref(need), 0x02) or need.value < 8:
                return None
            mi = MODINFO()
            if not k.K32GetModuleInformation(self.proc.h, mods[0], ctypes.byref(mi), ctypes.sizeof(mi)):
                return None
            buf = ctypes.create_unicode_buffer(520)
            k.K32GetModuleFileNameExW(self.proc.h, mods[0], buf, 520)
            base = int(mi.base or 0)
            return base, base + int(mi.size), os.path.basename(buf.value)
        except Exception:
            return None

    def close(self) -> None:
        self.proc.close()


def open_cli(args) -> MemorySource | None:
    """open_source for a command's --source/--pid/--name, or None after printing why it cannot."""
    import sys
    try:
        return open_source(pid=getattr(args, "pid", None), name=getattr(args, "name", None),
                           dump=getattr(args, "source", None))
    except (LookupError, OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return None


def open_source(pid: int | None = None, name: str | None = None,
                dump: str | None = None) -> MemorySource:
    """Resolve CLI-style arguments to a MemorySource (dump wins, then pid, then name)."""
    if dump:
        return DumpFile(dump)
    if pid is None:
        from .probe import find_pids
        pids = find_pids(name or "RobloxPlayerBeta.exe")
        if not pids:
            raise LookupError(f"no process named {name or 'RobloxPlayerBeta.exe'} found")
        if len(pids) > 1:       # the first one could be another account in another game
            raise LookupError(f"{len(pids)} processes named {name or 'RobloxPlayerBeta.exe'} are open "
                              f"({', '.join(map(str, pids))}); choose one with --pid")
        pid = pids[0]
    return LiveProcess(pid)
