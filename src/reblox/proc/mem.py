"""Read-only process memory access (Windows ReadProcessMemory). Imports on any OS.

Opens with PROCESS_QUERY_INFORMATION | PROCESS_VM_READ (0x0410) only. No writes, no injection.
"""
from __future__ import annotations

import sys
from typing import Iterable

import numpy as np

from .source import MEM_PRIVATE, MemorySource, Region

ACCESS_READONLY = 0x0410
MEM_COMMIT = 0x1000
PAGE_NOACCESS = 0x01
PAGE_GUARD = 0x100
_READABLE = 0x02 | 0x04 | 0x08 | 0x20 | 0x40 | 0x80  # R, RW, WC, X-R, X-RW, X-WC
_MAX_ADDR = 0x7FFFFFFFFFFF

IS_WINDOWS = sys.platform == "win32"
_k32 = None
_MBI = None


def _init_win():
    global _k32, _MBI
    if _k32 is not None:
        return
    if not IS_WINDOWS:
        raise OSError("live process access requires Windows")
    import ctypes
    from ctypes import wintypes

    class MBI(ctypes.Structure):
        _fields_ = [("BaseAddress", ctypes.c_void_p), ("AllocationBase", ctypes.c_void_p),
                    ("AllocationProtect", wintypes.DWORD), ("PartitionId", wintypes.WORD),
                    ("RegionSize", ctypes.c_size_t), ("State", wintypes.DWORD),
                    ("Protect", wintypes.DWORD), ("Type", wintypes.DWORD)]

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = wintypes.HANDLE
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    k.VirtualQueryEx.restype = ctypes.c_size_t
    k.VirtualQueryEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.POINTER(MBI), ctypes.c_size_t]
    k.ReadProcessMemory.restype = wintypes.BOOL
    k.ReadProcessMemory.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                    ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
    _k32, _MBI = k, MBI


def open_handle(pid: int, access: int = ACCESS_READONLY):
    """Return a raw handle or None (see ctypes.get_last_error for the reason)."""
    _init_win()
    h = _k32.OpenProcess(access, False, pid)
    return h or None


def close_handle(h) -> None:
    _init_win()
    _k32.CloseHandle(h)


class Process:
    """Read-only handle on a target pid."""

    def __init__(self, pid: int):
        if pid is None:
            raise ValueError("pid required")
        _init_win()
        import ctypes
        self.pid = int(pid)
        self.h = _k32.OpenProcess(ACCESS_READONLY, False, self.pid)
        if not self.h:
            raise OSError(f"OpenProcess(0x{ACCESS_READONLY:04x}) failed for pid {pid}, "
                          f"error {ctypes.get_last_error()}")

    def close(self) -> None:
        if self.h:
            _k32.CloseHandle(self.h)
            self.h = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    def regions(self, types: Iterable[int] | None = None) -> list[Region]:
        """Committed, readable, non-guard regions as (base, size, protect, type)."""
        import ctypes
        tset = set(types) if types is not None else None
        a = 0
        m = _MBI()
        out: list[Region] = []
        while a < _MAX_ADDR:
            if not _k32.VirtualQueryEx(self.h, ctypes.c_void_p(a), ctypes.byref(m), ctypes.sizeof(m)):
                break
            b = m.BaseAddress or 0
            s = m.RegionSize
            if (m.State == MEM_COMMIT and (m.Protect & _READABLE)
                    and not m.Protect & (PAGE_GUARD | PAGE_NOACCESS)
                    and (tset is None or m.Type in tset)):
                out.append((b, s, m.Protect, m.Type))
            a = b + s
            if a == 0:
                break
        return out

    def rd(self, addr: int, n: int) -> bytes:
        """Best-effort read; returns whatever was read (b'' on failure)."""
        import ctypes
        buf = ctypes.create_string_buffer(n)
        got = ctypes.c_size_t(0)
        if _k32.ReadProcessMemory(self.h, ctypes.c_void_p(addr), buf, n, ctypes.byref(got)) and got.value:
            return buf.raw[:got.value]
        return b""

    def read_to(self, addr: int, n: int, to: int) -> bool:
        """Read into memory of our own at address `to`: no copies, for passes over everything."""
        import ctypes
        got = ctypes.c_size_t(0)
        return bool(_k32.ReadProcessMemory(self.h, ctypes.c_void_p(addr), ctypes.c_void_p(to), n, ctypes.byref(got))
                    and got.value == n)

    def read(self, addr: int, n: int) -> bytes | None:
        d = self.rd(addr, n)
        return d if len(d) == n else None

    def scan_qwords(self, targets: Iterable[int], chunk: int = 16 << 20,
                    types: Iterable[int] | None = None) -> dict[int, list[int]]:
        return scan_qwords(_ProcView(self, types), targets, chunk)


class _ProcView(MemorySource):
    def __init__(self, p: Process, types):
        self.p, self.types = p, types

    def regions(self):
        return self.p.regions(self.types)

    def read(self, addr, n):
        # chunk reads may span partial pages: accept short reads by returning what we got
        d = self.p.rd(addr, n)
        return d or None


def scan_qwords(src: MemorySource, targets: Iterable[int],
                chunk: int = 16 << 20) -> dict[int, list[int]]:
    """{target: [addr,...]} for every 8-aligned qword equal to a target."""
    tl = sorted(set(int(t) for t in targets))
    res: dict[int, list[int]] = {t: [] for t in tl}
    if not tl:
        return res
    T = np.array(tl, dtype=np.uint64)
    for base, d in src.iter_readable(chunk=chunk):
        d = d[:len(d) - len(d) % 8]
        if not d:
            continue
        arr = np.frombuffer(d, dtype=np.uint64)
        for i in np.nonzero(np.isin(arr, T))[0]:
            res[int(arr[i])].append(base + int(i) * 8)
    return res


def carve_bytes(src, addr: int, size: int, chunk: int = 65536, granule: int = 4096) -> bytes:
    """Read `size` bytes at addr in chunks; unreadable parts are zero-filled.

    A failed chunk is bisected down to `granule` bytes (readability is page-granular) so that
    readable pages next to unreadable ones are still recovered.
    `src` is a MemorySource or a Process (anything with read(addr, n) -> bytes|None).
    """
    def piece(a: int, n: int) -> bytes:
        d = src.read(a, n)
        if d is not None and len(d) == n:
            return d
        if n <= granule:
            return b"\0" * n
        h = (n // 2 // granule or 1) * granule
        return piece(a, h) + piece(a + h, n - h)

    got = bytearray()
    off = 0
    while off < size:
        n = min(chunk, size - off)
        got += piece(addr + off, n)
        off += n
    return bytes(got)
