"""`containers`: every script the client was sent, whole, whether or not it has ever started.

The client keeps each script as a container: "RSB1", the unpacked size, then a zstd frame holding
Luau bytecode. At rest the container is masked: byte i is xored with (key[i % 4] + 41 * i) & 255. The
key follows from the four known first bytes. Nothing is accepted on looks: a container counts only if
zstd unpacks it to exactly the stated size."""
from __future__ import annotations

import hashlib
import json
import os
import re
import struct
import sys
from collections import Counter, defaultdict

import numpy as np

from ..proc.mem import carve_bytes
from ..proc.source import MEM_PRIVATE

MAGIC, ZSTD = b"RSB1", b"\x28\xb5\x2f\xfd"
UNPLACED = "(no place yet)"
SCRIPTS = ("LocalScript", "ModuleScript", "Script")
ENGINE = ("CorePackages", "CoreGui")
LARGEST = 50_000_000
OBJECT, HOLDER = 0x300, 0x60        # bytes of a script object / of the object between it and its container
VOTERS, SHARE = 400, 0.5            # scripts asked per class; the winning route must serve this share of those with any
_STEP = (np.arange(12) * 41 & 255).astype(np.uint8)


def find(b: bytes, step: int = 8):
    """(offset, key) of everything that looks like a container; key None when it is not masked."""
    a = np.frombuffer(b, np.uint8)
    n = (len(a) - 16) // step
    if n > 0:
        def fits(at, j):
            key = (a[at + j] ^ MAGIC[j]) - _STEP[j]
            return a[at + 8 + j] ^ (key + _STEP[8 + j]).astype(np.uint8) == ZSTD[j]
        # first byte over the whole buffer in place, the other three only where it fits
        x = a[0::step][:n] ^ np.uint8(MAGIC[0])
        x -= _STEP[0]
        x += _STEP[8]
        x ^= a[8::step][:n]
        at = np.flatnonzero(x == ZSTD[0]) * step
        with np.errstate(over="ignore"):
            for j in (1, 2, 3):
                at = at[fits(at, j)]
        for q in at.tolist():
            yield q, bytes((b[q + j] ^ MAGIC[j]) - int(_STEP[j]) & 255 for j in range(4))
    q = b.find(MAGIC)
    while q >= 0:
        if b[q + 8:q + 12] == ZSTD:
            yield q, None
        q = b.find(MAGIC, q + 4)


def unmask(b: bytes, key: bytes | None) -> bytes:
    if key is None:
        return b
    i = np.arange(len(b))
    return (np.frombuffer(b, np.uint8) ^ (np.frombuffer(key, np.uint8)[i & 3] + (i * 41 & 255) & 255).astype(np.uint8)).tobytes()


def stored(head: bytes, key: bytes | None) -> int:
    """How many bytes to hand to `decode`, from the first 8; 0 when the stated size makes no sense."""
    size = struct.unpack_from("<I", unmask(head, key), 4)[0]
    return 8 + size + size // 128 + 1024 if 0 < size <= LARGEST else 0      # a zstd frame is never larger


def decode(b: bytes, off: int, key: bytes | None) -> bytes | None:
    """The bytecode, or None unless it unpacks to exactly the stated size."""
    import zstandard
    size = struct.unpack_from("<I", unmask(b[off:off + 8], key), 4)[0]
    if not 0 < size <= LARGEST:
        return None
    raw = unmask(b[off:off + stored(b[off:off + 8], key)], key)[8:]
    try:
        with zstandard.ZstdDecompressor().stream_reader(raw) as r:      # never more than was announced
            d = r.read(size + 1)
    except zstandard.ZstdError:
        return None
    return d if len(d) == size else None


def _window(src, addr: int, n: int) -> tuple[bytes, bool]:
    """(bytes, whether part was unreadable): one bad page must not cost the rest of the window."""
    b = src.read(addr, n)
    return (carve_bytes(src, addr, n), True) if b is None else (b, False)


def scan(src, chunk: int = 64 << 20, tail: int = 4 << 20) -> tuple[dict[int, bytes], Counter]:
    """({address: bytecode}, counts) over the private memory of a source."""
    out, count = {}, Counter()
    for r in src.regions():
        if r[3] != MEM_PRIVATE:
            continue
        for o in range(0, r[1], chunk):
            b, holes = _window(src, r[0] + o, min(chunk + tail, r[1] - o))
            count["unreadable"] += holes
            for off, key in find(b):
                if off >= chunk:
                    continue
                d = decode(b, off, key)
                count["whole" if d is not None else "rejected"] += 1
                if d is not None:
                    out[r[0] + o + off] = d
    return out, count


def _q(b: bytes, o: int) -> int:
    return struct.unpack_from("<Q", b, o)[0]


def _spread(xs: list, n: int) -> list:
    return xs[::max(1, -(-len(xs) // n))]


def routes(src, scripts: dict[str, list[int]], blobs: dict[int, bytes]) -> dict[str, tuple[int, int]]:
    """{class: (offset in the script, offset in what it points to)}, found by asking many scripts which
    of their pointers lead to a container. No offset is assumed; a class without a clear winner is left out."""
    out = {}
    for cls, addrs in scripts.items():
        votes, any_ = Counter(), 0
        for a in _spread(addrs, VOTERS):
            b = src.read(a, OBJECT)
            hit = set()
            for o in range(0, OBJECT, 8) if b else ():
                p = _q(b, o)
                h = src.read(p, HOLDER) if 0x10000 < p < 1 << 47 else None
                hit |= {(o, u) for u in range(0, HOLDER, 8) if h and _q(h, u) in blobs}
            votes.update(hit)
            any_ += bool(hit)
        if votes:
            (best, n), = votes.most_common(1)
            if n >= max(3, SHARE * any_):
                out[cls] = best
    return out


def name(src, lay: dict, blobs: dict[int, bytes]) -> dict:
    """Give containers their script's place in the game's tree. {scripts: [(path, class, bytecode or None)], at: their
    addresses, routes, borrowed: {class without a route of its own: class whose route named its scripts}}"""
    from ..engine import tree
    got = tree.acquire(src, lay)
    if got is None:
        raise ValueError("no object tree found")
    rd, w, _root = got
    classes, names = tree.describe(rd, w, lay)
    parent = list(w.parent)
    real = names
    names, _ = tree.redact_players(classes, names, parent)
    if not any(c in SCRIPTS for c in classes):
        raise ValueError("class names are not in this source (take the snapshot with --all, or read the live client)")

    def path(i):
        parts = []
        while i >= 0:
            parts.append(names[i] or "?")
            i = parent[i]
        return ".".join(parts[::-1][1:])

    mine = [(i, p) for i, c in enumerate(classes) if c in SCRIPTS and (p := path(i)).split(".")[0] not in ENGINE]
    by = defaultdict(list)
    for i, _ in mine:
        by[classes[i]].append(w.addrs[i])
    way = routes(src, by, blobs)
    out, borrowed = [], {}
    for i, p in mine:
        c, d = classes[i], None
        # a class with too few scripts to vote may use a route proven for another
        for donor, (o, u) in ([(c, way[c])] if c in way else way.items()):
            h = src.read(w.addrs[i] + o, 8)
            b = src.read(_q(h, 0) + u, 8) if h else None
            d = blobs.get(_q(b, 0)) if b else None
            if d:
                if donor != c:
                    borrowed[c] = donor
                break
        out.append((p, c, d))
    known = {n for c, n in zip(classes, real) if c == "Player" and n}
    return dict(scripts=out, at=[w.addrs[i] for i, _ in mine], routes=way, borrowed=borrowed, players=known)


def _pointers(src, targets, chunk: int = 32 << 20):
    """(address, target) of every aligned word in private memory that points at one of the targets."""
    t = np.array(sorted(targets), np.uint64)
    for r in src.regions() if len(t) else ():
        for o in range(0, r[1], chunk) if r[3] == MEM_PRIVATE else ():
            b = _window(src, r[0] + o, min(chunk, r[1] - o))[0]
            w = np.frombuffer(b, np.uint64, len(b) // 8)
            i = np.flatnonzero((w >= t[0]) & (w <= t[-1]))
            if len(i):
                at = np.searchsorted(t, w[i])
                for k, j in zip(i[t[at] == w[i]].tolist(), at[t[at] == w[i]].tolist()):
                    yield r[0] + o + k * 8, int(t[j])


def owners(src, lay: dict, blobs: dict[int, bytes], players=(), proven={}) -> dict:
    """`name` the other way round: from the containers back to the script objects that lead to them. Finds
    scripts that hang in no tree yet, as in the first seconds after a join; their path starts at UNPLACED.
    A class with too few scripts to vote may use a route that won for another class, here or in `name` (`proven`)."""
    from ..engine import tree
    from ..engine.scan import Reader, class_of, read_msvc_string
    o = lay["offsets"]
    S, P, N, D, E = o["self"], o["parent"], o["name"], o["class_desc"], o["class_name_in_desc"]
    rd, cc, dc, nc = Reader(src), {}, {}, {}

    def q(a):
        b = src.read(a, 8) if 0x10000 < a < 1 << 47 else None
        return _q(b, 0) if b else 0

    def cls(a):
        return class_of(rd, rd.block(a), D, E, cc, dc)

    lead = defaultdict(list)                                    # possible holder: [(offset in it, container)]
    for a, b in _pointers(src, blobs):
        for u in range(0, HOLDER, 8):
            lead[a - u].append((u, b))
    hits = defaultdict(set)                                     # (class, route): {(script, container)}
    for a, h in _pointers(src, lead):
        for k in range(0, OBJECT, 8):
            at = a - k
            if q(at + S) == at and (c := cls(at)) in SCRIPTS:
                for u, b in lead[h]:
                    hits[c, (k, u)].add((at, b))
    way = {}
    for c in SCRIPTS:
        mine = {r: len(v) for (k, r), v in hits.items() if k == c}
        if mine:
            best = max(mine, key=mine.get)
            if mine[best] >= max(3, SHARE * len({a for (k, _), v in hits.items() if k == c for a, _ in v})):
                way[c] = best
    won, borrowed = [*way.items(), *proven.items()], {}
    for c in SCRIPTS:
        for donor, r in ([(c, proven[c])] if c in proven else []) + won if c not in way else ():
            if hits.get((c, r)):
                way[c] = r
                if donor != c:
                    borrowed[c] = donor
                break
    found = [(a, b) for c, r in way.items() for a, b in sorted(hits[c, r])]
    at, addrs, parent = {}, [], []                              # the scripts and everything above them

    def node(a, depth=0):
        if a not in at:
            at[a] = i = len(addrs)
            addrs.append(a)
            parent.append(-1)
            up = q(a + P)
            if depth < 200 and up and q(up + S) == up:
                parent[i] = node(up, depth + 1)
        return at[a]

    for a, _ in found:
        node(a)
    classes = [cls(a) for a in addrs]
    names = [read_msvc_string(src, q(a + N), cache=nc) for a in addrs]
    names, _ = tree.redact_players(classes, names, parent)
    names = [tree.PLAYER_TOKEN if n in players else n for n in names]
    out, where = [], []
    for a, b in found:
        i, parts, seen = at[a], [], set()
        while i >= 0 and i not in seen:
            seen.add(i)
            parts.append((classes[i], names[i] or "?"))
            i = parent[i]
        parts = parts[:-1] if parts[-1][0] == "DataModel" else [*parts, (None, UNPLACED)]
        if parts and parts[-1][1] not in ENGINE:
            out.append((".".join(n for _, n in reversed(parts)), parts[0][0], blobs[b]))
            where.append(a)
    return dict(scripts=out, at=where, routes=way, borrowed=borrowed)


def ident(d: bytes) -> str:
    return hashlib.sha1(d).hexdigest()[:16]                     # the name write_chunks gives the file


def decompile(blobs) -> dict[str, str]:
    from .decompile import decompile_blobs
    return decompile_blobs({ident(d): d for d in blobs})


def _chunk(d: bytes, addr: int):
    """The whole container as one chunk, or None when it does not parse. Its size is the container's: most
    containers carry 24 bytes after the main function's index, which the chunk format does not describe."""
    from .chunks import Bad, ChunkInfo, parse_chunk
    try:
        version, tv, strings, protos, stop = parse_chunk(d, 0, min_idents=0)
    except (Bad, IndexError):
        return None
    if len(d) - stop not in (0, 24):
        return None
    return ChunkInfo(addr=addr, version=version, n_strings=len(strings), strings=[s.decode("latin1") for s in strings],
                     header_hash=ident(d), size_est=len(d), typesversion=tv, protos=protos,
                     addrs=[addr], data=d)


def overwritten(unnamed: list[bytes], whole: list[bytes]) -> dict[str, str]:
    """{leftover: script} for containers that are an old copy of a whole one, freed and partly written over: the
    same length, and most bytes still the same at the same place."""
    out = {}
    for d in unnamed:
        for w in whole:
            if len(w) == len(d) and w != d and np.mean(np.frombuffer(d, "u1") == np.frombuffer(w, "u1")) >= 2 / 3:
                out[ident(d)] = ident(w)
                break
    return out


def write(out: str, scripts: list[tuple], unnamed: list[bytes], text: dict[str, str], extra=lambda d: {}) -> dict:
    """OUT/containers.jsonl (one line per script), the bytecode as OUT/chunks.jsonl + OUT/chunks/*.luac
    (what the other commands take as --chunks) and the source in `text` as OUT/whole/<path>.luau."""
    from .source import comment
    from .chunks import write_chunks
    from .dump import _script_path
    from .live import parse_serialized
    blobs = {ident(d): d for d in [*(d for _, _, d in scripts if d), *unnamed]}
    write_chunks([c for i, d in enumerate(blobs.values()) if (c := _chunk(d, i + 1 << 32))], out)
    stale = overwritten([d for d in unnamed if text and ident(d) not in text], [d for k, d in blobs.items() if k in text])
    taken: set[str] = set()
    functions = 0
    with open(os.path.join(out, "containers.jsonl"), "w", encoding="utf-8") as idx:
        rows = [*scripts, *((f"unnamed.{ident(d)}", None, d) for d in unnamed)]
        for p, cls, d in sorted(rows, key=lambda r: r[0]):
            k = ident(d) if d else None
            row = {"script": p, "class": cls, "bytecode": k}
            if d:
                try:
                    row["functions"] = len(parse_serialized(d))
                except (ValueError, IndexError, struct.error):
                    row["functions"] = None
                functions += row["functions"] or 0
                row.update(bytes=len(d), **extra(d))
            if k in stale:
                row["overwritten_copy_of"] = stale[k]
            if k in text:
                rel = _script_path(p, taken) + ".luau"
                row["file"] = "whole/" + rel.replace("\\", "/")
                dst = os.path.join(out, "whole", rel)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                with open(dst, "w", encoding="utf-8") as f:
                    f.write(f"-- {comment(p)}\n\n{text[k]}")
            idx.write(json.dumps(row) + "\n")
    return dict(scripts=len(scripts), scripts_with_code=sum(bool(d) for _, _, d in scripts), functions=functions,
                distinct=len(blobs) - len(stale), unnamed=len(unnamed) - len(stale), overwritten=len(stale),
                decompiled=sum(k in text for k in blobs), out=out)


def layout(src, args, text: dict[str, str]) -> dict | None:
    """The engine layout given with --calibration; without one it is derived here and saved in OUT/engine,
    checked by the services the recovered source asks for: they must exist where the layout says."""
    from ..engine.calibrate import LAYOUT_REL, calibrate, resolve_engine_layout
    if getattr(args, "calibration", None):
        return resolve_engine_layout(args, src)
    if not text:
        print("note: no readable source to check an engine layout against", file=sys.stderr)
        return None
    doc = calibrate(src, services={s for t in text.values() for s in re.findall(r':GetService\("(\w+)"\)', t)})
    dst = os.path.join(args.out, LAYOUT_REL)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    with open(dst, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=1)
    if doc["ok"] and doc["truth_checked"]:
        return doc
    print(f"note: the engine layout did not pass its checks: {doc['reason']}", file=sys.stderr)
    return None


def name_or_not(src, args, blobs: dict[int, bytes], text: dict[str, str], lay=None) -> tuple[list, list, dict]:
    """(named scripts, containers left without a name, routes); says why when nothing can be named. A route that was
    borrowed says from which class: [offset, offset, "borrowed from CLASS"]."""
    scripts, at, way, borrowed = [], [], {}, {}
    lay = lay or layout(src, args, text)
    if lay is None:
        print("note: without an engine layout the scripts stay unnamed", file=sys.stderr)
    else:
        players = ()
        try:
            r = name(src, lay, blobs)
            scripts, at, way, borrowed, players = (r[k] for k in ("scripts", "at", "routes", "borrowed", "players"))
        except (ValueError, LookupError) as e:
            print(f"note: no names from the object tree: {e}", file=sys.stderr)
        used = {d for _, _, d in scripts if d}
        r = owners(src, lay, {a: d for a, d in blobs.items() if d not in used}, players, way)
        # one script, one row: what one side found with code replaces the other side's row without it
        coded = {a for a, (_, _, d) in zip(at, scripts) if d}
        new = [(a, s) for a, s in zip(r["at"], r["scripts"]) if a not in coded]
        found = {a for a, _ in new}
        scripts = [s for a, s in zip(at, scripts) if s[2] or a not in found] + [s for _, s in new]
        borrowed = {**{c: k for c, k in r["borrowed"].items() if c not in way}, **borrowed}
        way = {**r["routes"], **way}
    for c, donor in borrowed.items():
        way.setdefault(c, way[donor])
    used = {d for _, _, d in scripts if d}
    return scripts, sorted(set(blobs.values()) - used), {
        c: [hex(o), hex(u), *([f"borrowed from {borrowed[c]}"] if c in borrowed else [])] for c, (o, u) in way.items()}


def cli_containers(args) -> int:
    from ..proc.source import open_source
    if not args.out:
        print("error: --out DIR is required", file=sys.stderr)
        return 2
    try:
        src = open_source(pid=args.pid, name=args.name, dump=args.source)
    except (LookupError, OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    blobs, count = scan(src)
    scripts, unnamed, way = name_or_not(src, args, blobs, text := decompile(blobs.values()))
    r = dict(write(args.out, scripts, unnamed, text), rejected=count["rejected"], unreadable=count["unreadable"], routes=way)
    lent = "".join(f"; {c} scripts named by the route {v[2]}" for c, v in way.items() if len(v) > 2)
    print(json.dumps(r) if args.json else f"{r['scripts_with_code']} of {r['scripts']} game scripts whole, "
          f"{r['functions']} functions; {r['unnamed']} containers without a script name; {r['decompiled']} of "
          f"{r['distinct']} decompiled; {r['overwritten']} overwritten leftovers of those; {r['rejected']} candidates rejected, {r['unreadable']} memory windows partly "
          f"unreadable{lent}: {r['out']}")
    return 0 if blobs else 1
