"""Content-located Luau bytecode chunk scanner (read-only, no per-build offsets).

Chunk layout (luau lvmload.cpp): version u8, [typesversion u8 if version>=4], stringCount varint,
strings (varint len + bytes), [remap table if typesversion==3], protoCount varint, protos
(varint size + body, size present for version>=12 only -- so only v12+ is carvable exactly).
Validation follows tools/luau-chunk-scan/scan.py: identifier count, first-proto structure and
opcode-byte spread, which together kill the false positives seen on real client binaries.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass, field
from typing import Iterable, Iterator

from ..proc.mem import carve_bytes
from ..proc.source import MemorySource

LBC_TYPE_MIN, LBC_TYPE_MAX = 1, 3
MAX_STRING = 4096
MAX_STRINGS = 65536
MAX_STRING_BYTES = 8 << 20
MAX_PROTOS = 500000
MAX_CHUNK = 8 << 20
DEFAULT_MIN_VERSION, DEFAULT_MAX_VERSION = 12, 14  # carvable (per-proto size) versions
DEFAULT_MIN_IDENTS = 3

_IDENT = re.compile(rb"^[A-Za-z_][A-Za-z0-9_]+$")
_CHUNKNAME = re.compile(rb"@[A-Za-z0-9_.\-]{2,120}")


class Bad(Exception):
    pass


@dataclass
class ChunkInfo:
    addr: int
    version: int
    n_strings: int
    strings: list = field(default_factory=list)  # decoded (latin1) string table
    header_hash: str = ""                        # sha1[:16] of the exact carved chunk bytes
    size_est: int = 0                            # exact size for v12+
    typesversion: int = 0
    protos: int = 0
    name: str = ""                               # chunkname found just before the chunk, if any
    copies: int = 1                              # distinct addresses with identical bytes
    addrs: list = field(default_factory=list)
    data: bytes | None = field(default=None, repr=False)

    def to_json(self) -> dict:
        d = asdict(self)
        d.pop("data")
        d["addr"] = hex(self.addr)
        d["addrs"] = [hex(a) for a in self.addrs]
        return d

    @classmethod
    def from_json(cls, d: dict) -> "ChunkInfo":
        d = dict(d)
        d["addr"] = int(d["addr"], 16) if isinstance(d["addr"], str) else d["addr"]
        d["addrs"] = [int(a, 16) if isinstance(a, str) else a for a in d.get("addrs", [])]
        d.pop("data", None)
        return cls(**d)


def read_varint(buf, off, end):
    result = shift = 0
    while True:
        if off >= end:
            raise Bad("varint past end")
        byte = buf[off]
        off += 1
        result |= (byte & 127) << shift
        shift += 7
        if not byte & 128:
            return result, off
        if shift > 35:
            raise Bad("varint too long")


def _parse_header(buf, off, end, vmin, vmax, min_idents):
    version = buf[off]
    if not vmin <= version <= vmax:
        raise Bad("version")
    off += 1
    tv = 0
    if version >= 4:
        tv = buf[off]
        off += 1
        if not LBC_TYPE_MIN <= tv <= LBC_TYPE_MAX:
            raise Bad("typesversion")
    if off >= end:
        raise Bad("short")
    count, off = read_varint(buf, off, end)
    if count > MAX_STRINGS:
        raise Bad("stringCount")
    strings, total = [], 0
    for _ in range(count):
        n, off = read_varint(buf, off, end)
        if n > MAX_STRING or off + n > end:
            raise Bad("stringLen")
        strings.append(bytes(buf[off:off + n]))
        off += n
        total += n
        if total > MAX_STRING_BYTES:
            raise Bad("stringBytes")
    if tv == 3:
        if off >= end:
            raise Bad("remap")
        index = buf[off]
        off += 1
        guard = 0
        while index != 0:
            _, off = read_varint(buf, off, end)
            if off >= end:
                raise Bad("remap ref")
            index = buf[off]
            off += 1
            guard += 1
            if guard > MAX_STRINGS:
                raise Bad("remap loop")
    if off >= end:
        raise Bad("short")
    pc, off = read_varint(buf, off, end)
    if pc < 1 or pc > MAX_PROTOS:
        raise Bad("protoCount")
    if sum(1 for s in strings if _IDENT.match(s)) < min_idents:
        raise Bad("no identifier")
    return version, tv, strings, pc, off


def _proto_sane(buf, pos, size, version, tv):
    end = pos + size
    if size < 8 or end > len(buf):
        return False
    if buf[pos + 1] > 20 or buf[pos + 2] > 60 or buf[pos + 3] > 2:
        return False
    off = pos + (5 if version >= 4 else 4)
    try:
        if version >= 4 and tv in (1, 2, 3):
            ts, off = read_varint(buf, off, end)
            off += ts
            if off > end:
                return False
        sc, off = read_varint(buf, off, end)
    except Bad:
        return False
    if sc < 1 or off + 4 * sc > end:
        return False
    if sc >= 8 and len({buf[off + 4 * i] for i in range(sc)}) > 128:
        return False  # opcode spread of arbitrary data, not of a Luau proto
    return True


def parse_chunk(buf, start, end=None, vmin=DEFAULT_MIN_VERSION, vmax=DEFAULT_MAX_VERSION,
                min_idents=DEFAULT_MIN_IDENTS):
    """Validate and exactly delimit a chunk at buf[start]. Returns (version, tv, strings, protos, stop)."""
    end = len(buf) if end is None else end
    version, tv, strings, pc, pos = _parse_header(buf, start, end, vmin, vmax, min_idents)
    if version < 12:
        raise Bad("not carvable")
    first = True
    for _ in range(pc):
        size, pos = read_varint(buf, pos, end)
        if size > MAX_CHUNK or pos + size > end:
            raise Bad("protoSize")
        if first:
            if not _proto_sane(buf, pos, size, version, tv):
                raise Bad("proto")
            first = False
        pos += size
    # luau_load ends with `mainid = readVarInt` (index of the main proto); it is part of the chunk.
    main, pos = read_varint(buf, pos, end)
    if main >= pc:
        raise Bad("mainProto")
    if pos - start > MAX_CHUNK:
        raise Bad("too big")
    return version, tv, strings, pc, pos


def iter_windows(src: MemorySource, types: Iterable[int] | None = None,
                 window: int = 16 << 20, overlap: int = MAX_CHUNK + 64
                 ) -> Iterator[tuple[int, bytes, int]]:
    """Yield (addr, data, owned): matches starting at offset < owned belong to this window.

    Windows overlap by `overlap` so a match of up to that length is never split, and no match is
    reported twice. Unreadable pages inside a region are zero-filled.
    """
    tset = set(types) if types is not None else None
    step = max(1, window - overlap)
    for base, size, _prot, typ in src.regions():
        if tset is not None and typ not in tset:
            continue
        off = 0
        while off < size:
            n = min(window, size - off)
            d = src.read(base + off, n)
            if d is None:
                d = carve_bytes(src, base + off, n)
            last = off + n >= size
            yield base + off, d, (len(d) if last else step)
            if last:
                break
            off += step


def _chunkname(buf, start):
    for raw in reversed(_CHUNKNAME.findall(bytes(buf[max(0, start - 8192):start]))):
        return raw.decode("ascii", "replace").lstrip("@")
    return ""


def find_chunks(src: MemorySource, types: Iterable[int] | None = None,
                min_strings: int = 1, min_idents: int = DEFAULT_MIN_IDENTS,
                min_version: int = DEFAULT_MIN_VERSION, max_version: int = DEFAULT_MAX_VERSION,
                dedupe: bool = True, keep_data: bool = True) -> list[ChunkInfo]:
    """Every validated, exactly-delimited Luau chunk in `src`. Identical chunks are merged."""
    cand = re.compile(b"[" + bytes([min_version]) + b"-" + bytes([max_version]) + b"][\\x01-\\x03]"
                      if min_version >= 4 else b"[\\x03-\\x0e][\\x01-\\x03]")
    out: list[ChunkInfo] = []
    by_hash: dict[str, ChunkInfo] = {}
    seen_addr: set[int] = set()
    for addr, data, owned in iter_windows(src, types):
        for m in cand.finditer(data):
            s = m.start()
            if s >= owned:
                break
            if addr + s in seen_addr:
                continue
            try:
                version, tv, strings, pc, stop = parse_chunk(data, s, len(data), min_version,
                                                             max_version, min_idents)
            except (Bad, IndexError):
                continue
            if len(strings) < min_strings:
                continue
            seen_addr.add(addr + s)
            raw = bytes(data[s:stop])
            h = hashlib.sha1(raw).hexdigest()[:16]
            if dedupe and h in by_hash:
                ci = by_hash[h]
                ci.copies += 1
                ci.addrs.append(addr + s)
                continue
            ci = ChunkInfo(addr=addr + s, version=version, n_strings=len(strings),
                           strings=[x.decode("latin1") for x in strings[:20000]],
                           header_hash=h, size_est=len(raw), typesversion=tv, protos=pc,
                           name=_chunkname(data, s), addrs=[addr + s],
                           data=raw if keep_data else None)
            by_hash[h] = ci
            out.append(ci)
    return out


def carve_chunk(src: MemorySource, info: ChunkInfo, tail: int = 256 << 10) -> bytes:
    """Re-read the chunk's bytes from `src`. Exact for v12+ (size_est); `tail` is the fallback
    read length when the size is unknown."""
    n = info.size_est or tail
    return carve_bytes(src, info.addr, n)


def write_chunks(infos: list[ChunkInfo], out_dir: str, src: MemorySource | None = None) -> str:
    """Write out_dir/chunks.jsonl and out_dir/chunks/<hash>.luac. Returns the jsonl path."""
    cdir = os.path.join(out_dir, "chunks")
    os.makedirs(cdir, exist_ok=True)
    jl = os.path.join(out_dir, "chunks.jsonl")
    with open(jl, "w", encoding="utf-8") as f:
        for ci in infos:
            raw = ci.data if ci.data is not None else (carve_chunk(src, ci) if src else None)
            if raw is None:
                raise ValueError("no chunk bytes: pass src or scan with keep_data=True")
            with open(os.path.join(cdir, ci.header_hash + ".luac"), "wb") as g:
                g.write(raw)
            f.write(json.dumps(ci.to_json()) + "\n")
    return jl


def load_index(path: str) -> list[ChunkInfo]:
    """Read chunks.jsonl (or a directory containing it) back into ChunkInfo objects."""
    if os.path.isdir(path):
        path = os.path.join(path, "chunks.jsonl")
    with open(path, encoding="utf-8") as f:
        return [ChunkInfo.from_json(json.loads(l)) for l in f if l.strip()]


# ---------------------------------------------------------------- CLI entry points
def _open(args):
    from ..proc.source import open_source
    return open_source(getattr(args, "pid", None), getattr(args, "name", None),
                       getattr(args, "source", None))


def cli_scan_chunks(args) -> int:
    """args: pid,name,source,out,json + optional min_version,max_version,min_idents."""
    try:
        src = _open(args)
    except (LookupError, OSError, ValueError) as e:
        print(f"error: {e}")
        return 2
    infos = find_chunks(src, min_version=getattr(args, "min_version", None) or DEFAULT_MIN_VERSION,
                        max_version=getattr(args, "max_version", None) or DEFAULT_MAX_VERSION,
                        min_idents=getattr(args, "min_idents", None) or DEFAULT_MIN_IDENTS)
    if getattr(args, "out", None):
        write_chunks(infos, args.out)
    if getattr(args, "json", False):
        print(json.dumps([i.to_json() for i in infos]))
    else:
        for i in infos:
            print(f"{i.addr:#x} v{i.version} t{i.typesversion} strings={i.n_strings} "
                  f"protos={i.protos} {i.size_est} B x{i.copies} {i.header_hash} {i.name}")
        print(f"{len(infos)} unique chunks")
    return 0


def cli_carve(args) -> int:
    """args: pid,name,source,out,json + addr, size (raw bytes), chunk (treat addr as a chunk)."""
    addr = getattr(args, "addr", None)
    if addr is None:
        return cli_scan_chunks(args)
    try:
        src = _open(args)
    except (LookupError, OSError, ValueError) as e:
        print(f"error: {e}")
        return 2
    addr = int(addr, 0) if isinstance(addr, str) else addr
    size = getattr(args, "size", None) or (256 << 10)
    out = getattr(args, "out", None) or "."
    os.makedirs(out, exist_ok=True)
    if getattr(args, "chunk", False):
        head = carve_bytes(src, addr, MAX_CHUNK)
        try:
            v, tv, strs, pc, stop = parse_chunk(head, 0)
        except (Bad, IndexError) as e:
            print(f"error: no valid chunk at {addr:#x}: {e}")
            return 1
        data, ext = head[:stop], ".luac"
    else:
        data, ext = carve_bytes(src, addr, size), ".bin"
    path = os.path.join(out, f"carve_{addr:x}{ext}")
    with open(path, "wb") as f:
        f.write(data)
    if getattr(args, "json", False):
        print(json.dumps({"path": path, "addr": hex(addr), "bytes": len(data)}))
    else:
        print(f"{len(data)} B -> {path}")
    return 0
