"""`dump`: one command from a running client to a readable tree of every loaded script."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import struct
import sys
import time
import zlib
from collections import Counter, defaultdict

import numpy as np

from . import live
from .decompile import decompile_blobs
from .source import comment
from .live import T_FUN, T_NUM, T_STR, T_TAB, T_UPVAL, Rebuilder, Unsupported, redact

ENGINE = ("CorePackages", "CoreGui", "RobloxGui")  # Roblox's own scripts, present in every game
_IDENT = re.compile(r"^[A-Za-z_]\w*$")
_KEYWORDS = frozenset("and break do else elseif end false for function if in local nil not or repeat return "
                      "then true until while continue export type self".split())
_CLOSURE_PROTO, _CLOSURE_UPS, _CLOSURE_NUPS = 0x18, 0x20, 6
# Seen on a real client: the VM rewrites operand C of these (an inline cache) while running, and
# sets the aux word of CALLFB (a feedback slot) to all ones when it drops the feedback.
_CACHED_C = frozenset("GETTABLEKS SETTABLEKS NAMECALL GETGLOBAL SETGLOBAL".split())


class _Stable(Rebuilder):
    """A Rebuilder that leaves out what the VM writes into the code, so the bytes depend on the code only."""

    def instructions(self, f):
        return [(o, w & 0x00FFFFFF if o in _CACHED_C else w, 0xFFFFFFFF if o == "CALLFB" else x)
                for o, w, x in super().instructions(f)]


def fingerprint(src, functions: list[dict], opcodes: dict[int, str], f: dict) -> str:
    """Hash of a function's code, constants and nested functions; load addresses do not enter it."""
    return hashlib.sha256(_Stable(src, functions, opcodes).chunk(f, wrap=False)).hexdigest()[:32]


def _number(v: int) -> str:
    """A live number in full: place ids have more digits than %g keeps."""
    x = struct.unpack("<d", struct.pack("<Q", v))[0]
    return str(int(x)) if x.is_integer() and abs(x) < 2 ** 53 else f"{x:g}"


class Values:
    """Names and short descriptions for live values captured by functions."""

    def __init__(self, src, functions):
        self.src = src
        self.fn = {f["addr"]: f for f in functions}
        self.closures = self._closures()
        self.memo: dict[int, tuple[str | None, str]] = {}

    def _closures(self) -> dict[int, list[int]]:
        out = defaultdict(list)
        t = np.array(sorted(self.fn), np.uint64)
        if not len(t):
            return out
        off = _CLOSURE_PROTO // 8
        for base, d in self.src.iter_readable(chunk=64 << 20):
            q = np.frombuffer(d[:len(d) & ~7], np.uint64)
            if len(q) <= off:
                continue
            v = q[off:]
            j = np.nonzero((v >= t[0]) & (v <= t[-1]))[0]
            j = j[(q[j] & np.uint64(255)) == T_FUN]
            for i in j[t[np.searchsorted(t, v[j])] == v[j]]:
                out[int(v[i])].append(base + int(i) * 8)
        return out

    def captured(self, f) -> list[tuple[int, int]] | None:
        """[(tag, payload)] shared by every live closure of `f`; None entries differ between closures."""
        seen = []
        for c in self.closures.get(f["addr"], ())[:8]:
            b = self.src.read(c, _CLOSURE_UPS + 16 * f["nups"])
            if b and b[_CLOSURE_NUPS] == f["nups"]:
                seen.append([(b[_CLOSURE_UPS + 16 * i + 12], struct.unpack_from("<Q", b, _CLOSURE_UPS + 16 * i)[0])
                             for i in range(f["nups"])])
        if not seen:
            return None
        return [x if all(s[i] == x for s in seen) else None for i, x in enumerate(seen[0])]

    def function_at(self, closure: int) -> dict | None:
        b = self.src.read(closure + _CLOSURE_PROTO, 8)
        return self.fn.get(struct.unpack("<Q", b)[0]) if b else None

    def cell(self, a: int) -> tuple[int, int] | None:
        """(tag, payload) a shared variable holds now."""
        b = self.src.read(a, 16)
        t = self.src.read(struct.unpack_from("<Q", b, 8)[0], 16) if b and b[0] == T_UPVAL else None
        return (t[12], struct.unpack_from("<Q", t)[0]) if t else None

    def describe(self, tag: int, v: int) -> tuple[str | None, str]:
        """(suggested variable name or None, description)"""
        if tag == T_UPVAL:
            c = self.cell(v)
            return None, "shared variable, now " + (self.describe(*c)[1] if c and c[0] != T_UPVAL else "unreadable")
        if tag == T_NUM:
            return None, _number(v)
        if tag == T_STR:
            s = live._raw_string(self.src, v)
            return None, json.dumps(s[:80].decode("utf-8", "replace")) if s is not None else "string"
        if tag == T_FUN:
            f = self.function_at(v)
            if not f:
                return None, "native function"
            return f["name"], f"function {redact(f['source'])}:{f['line']}"
        if tag == T_TAB:
            if v not in self.memo:
                self.memo[v] = self._table(v)
            return self.memo[v]
        return None, {0: "nil", 1: str(bool(v & 1)).lower(), 4: "vector", 8: "userdata", 9: "thread",
                      10: "buffer"}.get(tag, f"value of type {tag}")

    def script_of(self, table: int) -> str | None:
        """Path of the script a module or class table belongs to."""
        name, text = self.describe(T_TAB, table)
        return text.split(" table {")[0].lstrip("=@") if name else None

    def _table(self, a: int) -> tuple[str | None, str]:
        """A module or class table is named after the script that most of its functions come from."""
        h = self.src.read(a, 48)
        if not h or h[0] != T_TAB or h[4] > 14:
            return None, "table"
        n = 1 << h[4]
        b = self.src.read(struct.unpack_from("<Q", h, 32)[0], 32 * n)
        keys, origin = [], Counter()
        for i in range(n if b else 0):
            if b[32 * i + 28] & 15 != T_STR or b[32 * i + 12] == 0:
                continue
            k = live._raw_string(self.src, struct.unpack_from("<Q", b, 32 * i + 16)[0])
            if k is None:
                continue
            keys.append(k.decode("utf-8", "replace"))
            if b[32 * i + 12] == T_FUN:
                f = self.function_at(struct.unpack_from("<Q", b, 32 * i)[0])
                if f:
                    origin[f["source"]] += 1
        name = None
        text = "table {" + ", ".join(sorted(keys)[:6]) + (", ..." if len(keys) > 6 else "") + "}"
        if origin:
            s, c = origin.most_common(1)[0]
            if 2 * c > sum(origin.values()):
                name = redact(s).split(".")[-1]
                text = f"{redact(s)} {text}"
        return name, text


def _identifier(s: str | None) -> str | None:
    s = re.sub(r"\W+", "_", s or "").strip("_")
    return s if _IDENT.match(s) and s not in _KEYWORDS else None


def _plain_constants(src, f) -> tuple:
    """The constants that are values, not addresses: two copies of one function agree on them."""
    b = src.read(f["k"], 16 * f["sizek"]) if f["sizek"] else None
    out = []
    for j in range(0, len(b or b""), 16):
        t = b[j + 12]
        if t == T_STR:
            out.append((j, live._raw_string(src, struct.unpack_from("<Q", b, j)[0])))
        elif t in (live.T_BOOL, T_NUM, live.T_VEC):
            out.append((j, b[j:j + {live.T_BOOL: 1, T_NUM: 8, live.T_VEC: 12}[t]]))
    return tuple(out)


def script_roots(src, functions: list[dict], children: dict[int, list[int]]) -> dict[str, list[dict]]:
    """{source: outermost live functions}, identical copies merged, in line order."""
    nested = {c for k in children.values() for c in k}
    by_addr = {f["addr"]: f for f in functions}

    def identity(f) -> tuple:
        code = live._code(src, f) or ()
        kids = tuple(identity(by_addr[a]) for a in children.get(f["addr"], ()) if a in by_addr)
        # the opcode byte may be rewritten at run time, so it is not part of the identity
        return (f["name"], f["line"], f["sizek"], f["nups"], tuple(w >> 8 & 0xFFFF for w in code),
                _plain_constants(src, f), kids)

    out: dict[str, dict] = defaultdict(dict)
    for f in functions:
        if f["addr"] not in nested:
            out[f["source"]].setdefault(identity(f), f)
    return {s: sorted(d.values(), key=lambda f: (f["line"], f["name"] or "")) for s, d in out.items()}


def name_script(roots: list[dict], values: Values) -> tuple[list[tuple], list[str], dict[str, str | None]]:
    """Input for Rebuilder.chunk (entries, shared) with comment lines describing captured variables between."""
    count = Counter(f["name"] for f in roots)
    label, used = {}, set()

    def unique(s):
        t, n = s, 2
        while t in used:
            t, n = f"{s}_{n}", n + 1
        used.add(t)
        return t

    for f in roots:
        s = "main" if f["name"] is None and f["vararg"] and not f["nups"] else _identifier(f["name"]) or "anonymous"
        label[f["addr"]] = unique(s if count[f["name"]] == 1 and s != "anonymous" else f"{s}_{f['line']}")
    names, notes, out, shared = {}, [], [], {}
    for f in roots:
        caps = values.captured(f) or [None] * f["nups"]
        row = []
        for i, c in enumerate(caps):
            if c is None:
                row.append(unique(f"captured_{f['line']}_{i}"))
                notes.append(f"-- {row[-1]}: value unknown or differs between copies")
                continue
            if c not in names:
                now = values.cell(c[1]) if c[0] == T_UPVAL else c
                own = values.function_at(now[1]) if now and now[0] == T_FUN else None
                held = label.get(own["addr"]) if own else None
                if held and not (c[0] == T_UPVAL and held in shared):
                    names[c] = held
                else:
                    hint, text = values.describe(*c)
                    names[c] = unique(_identifier(hint) or f"captured_{f['line']}_{i}")
                    notes.append(f"-- {names[c]} = {comment(text)}")
                if c[0] == T_UPVAL:
                    shared[names[c]] = held
            row.append(names[c])
        out.append((label[f["addr"]], f, row))
    return out, notes, shared


_RESERVED = re.compile(r"^(con|prn|aux|nul|com\d|lpt\d)$", re.I)


def _script_path(source: str, taken: set[str]) -> str:
    """Relative path without extension; unique on a case-insensitive disk, never outside the tree."""
    parts = [re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", p).strip(" .")[:60] or "_" for p in redact(source).lstrip("=@").split(".")]
    path = os.path.join(*(p + "_" if _RESERVED.match(p) else p for p in parts))
    if len(path) > 150 or path.lower() in taken:
        path = stem = path[:140].rstrip(" .\\/") + f"_{zlib.crc32(source.encode()):08x}"
        n = 1
        while path.lower() in taken:  # three scripts can have one tree path
            n += 1
            path = f"{stem}_{n}"
    taken.add(path.lower())
    return path


class _Part:
    """A slice of a dump file's regions, so that a scan can use several processes."""

    def __new__(cls, path, n, i):
        from ..proc.source import DumpFile
        src = DumpFile(path)
        regs = src.regions()
        order = sorted(range(len(regs)), key=lambda r: -regs[r][1])
        load, mine = [0] * n, []
        for r in order:
            k = load.index(min(load))
            load[k] += regs[r][1]
            if k == i:
                mine.append(regs[r])
        src.regions = lambda: sorted(mine)
        return src


def _scan_part(job):
    from .chunks import find_chunks
    return find_chunks(_Part(*job))


def scan_chunks_parallel(path: str, workers: int) -> list:
    from concurrent.futures import ProcessPoolExecutor
    best = {}
    with ProcessPoolExecutor(workers) as ex:
        for part in ex.map(_scan_part, [(path, workers, i) for i in range(workers)]):
            for c in part:
                best.setdefault(c.header_hash, c)
    return list(best.values())


def dump(snapshot: str, out: str, chunks: str | None = None, engine: bool = False,
         log=lambda m: None) -> dict:
    from ..assets.refs import list_assets, summary, write_list
    from ..proc.source import DumpFile
    from .chunks import write_chunks
    t0 = time.monotonic()

    def say(m):
        log(f"[{time.monotonic() - t0:5.0f} s] {m}")

    src = DumpFile(snapshot)
    if not chunks:
        found = scan_chunks_parallel(snapshot, max(1, min(6, (os.cpu_count() or 2) // 2)))
        write_chunks(found, out)
        chunks = os.path.join(out, "chunks")
        say(f"{len(found)} bytecode chunks")
    fns = live.find_functions(src)
    say(f"{len(fns)} loaded functions")
    cal = live.derive_opcodes(src, fns, live.load_serialized(chunks))
    h = cal["heldout"]
    acc = h["ok"] / max(1, sum(h.values()))
    cal.update(functions=len(fns), heldout_accuracy=acc)
    if not cal["matched"] or acc < live.MIN_HELDOUT:
        raise RuntimeError(f"opcode table rejected: {cal['matched']} matched functions, held-out {h}")
    with open(os.path.join(out, "opcodes.json"), "w", encoding="utf-8") as f:
        json.dump(cal, f, indent=1)
    say(f"opcode table: {len(cal['opcodes'])} opcodes, held-out accuracy {acc:.5f}")

    rb = Rebuilder(src, fns, {**cal["opcodes"], **cal["inferred"]})
    children, broken = {}, set()
    for f in fns:
        try:
            children[f["addr"]] = [c["addr"] for c in rb.children(f)]
        except Unsupported:
            broken.add(f["addr"])
    roots = script_roots(src, fns, children)
    skipped = [s for s in roots if s.lstrip("=@").split(".")[0] in ENGINE]
    if not engine:
        for s in skipped:
            del roots[s]
    values = Values(src, fns)
    say(f"{len(roots)} scripts" + ("" if engine else f" ({len(skipped)} Roblox engine scripts skipped)"))

    blobs, singles, meta, why = {}, {}, {}, Counter()
    for s, fs in roots.items():
        good = []
        for f in fs:
            try:
                rb.chunk(f)
                good.append(f)
            except Unsupported as e:
                why[str(e)] += 1
        entries, notes, shared = name_script(good, values)
        lost = [f"-- NOT RECOVERED: {comment(f['name'] or 'anonymous')}, line {f['line']}" for f in fs if f not in good]
        meta[s] = entries, notes, lost, shared
        if entries:
            only = entries[0][1]
            blobs[s] = rb.chunk(only, wrap=False) if len(entries) == 1 and entries[0][0].startswith("main") else rb.chunk(entries, shared=shared)
    text = decompile_blobs(blobs)
    say(f"{len(text)} of {len(blobs)} scripts decompiled whole")
    for s in blobs:
        if s not in text:
            singles.update({(s, i): rb.chunk([e], shared=meta[s][3]) for i, e in enumerate(meta[s][0])})
    parts = decompile_blobs(singles)
    # One rejected function must not cost the others their shared variables: try the script again without it.
    kept = {s: [e for i, e in enumerate(meta[s][0]) if (s, i) in parts] for s in blobs if s not in text}
    again = decompile_blobs({s: rb.chunk(k, shared=meta[s][3]) for s, k in kept.items() if k})

    base = os.path.join(out, "scripts")
    recovered = total = variables = 0
    split: list[str] = []
    taken: set[str] = set()
    with open(os.path.join(out, "functions.jsonl"), "w", encoding="utf-8") as idx:
        for s, (entries, notes, lost, shared) in sorted(meta.items()):
            total += len(entries) + len(lost)
            if s in text:
                body = text[s]
                recovered += len(entries)
            else:
                chunks_ = []
                for i, (n, f, _) in enumerate(entries):
                    if (s, i) in parts:
                        chunks_.append(parts[s, i])
                        recovered += 1
                    else:
                        why["decompiler rejected the function"] += 1
                        lost.append(f"-- NOT RECOVERED: {comment(f['name'] or 'anonymous')}, line {f['line']}")
                body = again.get(s) or "\n".join(chunks_)
                users = Counter(c for e in kept.get(s, ()) for c in set(e[2]) if c in shared)
                if s not in again and any(n > 1 for n in users.values()):
                    split.append(s)
                    lost.append("-- NOT SHARED: functions below were read one by one; equal captured names are one variable")
            pinned = rb.pinned(entries, shared) if entries else {}
            if any(c not in pinned for c in shared):
                split.append(s)
                lost.append("-- NOT SHARED: too many captured variables for one script; equal captured names are one variable")
            variables += len(shared)
            rel = _script_path(s, taken) + ".luau"
            path = os.path.join(base, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join([f"-- {comment(redact(s))}", *notes, *lost, "", body]))
            for n, f, caps in entries:
                idx.write(json.dumps(dict(file=rel.replace("\\", "/"), script=redact(s), name=f["name"], line=f["line"],
                                          label=n, captured=caps,
                                          hash=fingerprint(src, fns, rb.ops, f))) + "\n")
    say("listing assets")
    assets = list_assets(src, values.script_of, base)
    write_list(os.path.join(out, "assets.jsonl"), assets)
    from ..places.discover import write_tables
    write_tables(src, out)
    r = dict(scripts=len(meta), top_level_functions=total, recovered=recovered, not_recovered=dict(why),
             whole_scripts=len(text), loaded_functions=len(fns), engine_scripts_skipped=0 if engine else len(skipped),
             shared_variables=variables, scripts_with_split_variables=len(set(split)),
             opcode_accuracy=acc, matched_functions=cal["matched"], inferred_opcodes=cal["inferred"],
             assets=summary(assets),
             seconds=round(time.monotonic() - t0, 1), out=base)
    with open(os.path.join(out, "report.json"), "w", encoding="utf-8") as f:
        json.dump(r, f, indent=1)
    _copy_stamp(snapshot, out)
    say(f"{recovered} of {total} top-level functions recovered in {len(meta)} scripts")
    src.close()
    return r


def _copy_stamp(snapshot: str, out: str) -> None:
    """world.json says which place this was; a snapshot without a stamp gets none."""
    from ..places.stamp import read_beside
    stamp = read_beside(snapshot)
    if stamp is not None:
        with open(os.path.join(out, "world.json"), "w", encoding="utf-8") as f:
            json.dump(stamp, f, indent=1)


def cli_dump(args) -> int:
    from ..proc.source import MEM_PRIVATE, capture, open_source
    if not args.out:
        print("error: --out DIR is required", file=sys.stderr)
        return 2
    if os.path.isdir(os.path.join(args.out, "scripts")):
        print(f"error: {args.out} already holds a dump; choose another --out", file=sys.stderr)
        return 2
    os.makedirs(args.out, exist_ok=True)
    snap = args.source
    try:
        if not snap:
            src = open_source(pid=args.pid, name=args.name)
            need = sum(r[1] for r in src.regions() if r[3] == MEM_PRIVATE)
            if shutil.disk_usage(args.out).free < need + (5 << 30):
                print(f"error: snapshot needs {need / 2**30:.1f} GiB plus 5 GiB spare on this disk", file=sys.stderr)
                return 1
            snap = os.path.join(args.out, "memory.readump")
            capture(src, snap, [MEM_PRIVATE])
            print(f"snapshot {os.path.getsize(snap) / 2**30:.2f} GiB: {snap}", file=sys.stderr)
        r = dump(snap, args.out, args.chunks, args.engine, log=lambda m: print(m, file=sys.stderr, flush=True))
    except (LookupError, OSError, ValueError, RuntimeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(json.dumps(r) if args.json else f"{r['recovered']}/{r['top_level_functions']} functions, "
          f"{r['scripts']} scripts: {r['out']}")
    return 0 if r["recovered"] else 1
