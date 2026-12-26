"""Bytecode to Luau source with REblox's own decompiler (reader.py, lift.py, source.py).

Bytecode copied from a client has its opcode bytes encoded; the output of the open-source compiler does
not. "auto" lets the reader tell which one a chunk is.
"""
import glob
import json
import os
import subprocess
import sys
import tempfile
from importlib import resources

from ..check import find_lune
from .reader import read
from .same import compare, kids
from .source import decompile

ABORT_AFTER = 50
DIFFERS = 3         # exit code: everything decompiled, but --check found a difference or could not compare all
_ENCODED = {None: None, "auto": None, "encoded": True, "raw": False}


def decompile_one(data: bytes, mode: str | None = None) -> tuple[bool, str]:
    """(True, source) or (False, why not). Damaged data is expected here, so no error escapes."""
    try:
        return True, decompile(data, encoded=_ENCODED[mode])
    except Exception as e:  # any wrong byte can surface anywhere while reading or lifting
        return False, f"{type(e).__name__}: {e}"


def decompile_blobs(blobs: dict) -> dict:
    """{key: source} for every chunk (with the client's encoded opcodes) that decompiles."""
    out = {}
    for key, data in blobs.items():
        ok, text = decompile_one(data, "encoded")
        if ok:
            out[key] = text
    return out


def _error_key(error: str) -> str:
    """Error text without digits, so that offsets and sizes do not defeat the same-error check."""
    return "".join(c for c in error[:160] if not c.isdigit())


def decompile_all(chunks_dir: str, out_dir: str, mode: str | None = None, limit: int | None = None,
                  abort_after: int | None = ABORT_AFTER) -> dict[str, dict]:
    """Decompile every <hash>.luac in chunks_dir to out_dir/src/<hash>.luau; {hash: {ok, error?}}.

    mode: "encoded", "raw", or None/"auto". limit: only the first N chunks (sorted by name).
    abort_after: stop early (the result gets an "_aborted" entry) if the first N chunks all fail with
    the same error; None or 0 never stops.
    """
    if mode not in _ENCODED:
        raise ValueError(f"bad mode {mode!r}")
    folder = os.path.join(out_dir, "src")
    os.makedirs(folder, exist_ok=True)
    res: dict[str, dict] = {}
    errors: set[str] = set()
    for path in sorted(glob.glob(os.path.join(chunks_dir, "*.luac")))[:limit or None]:
        name = os.path.splitext(os.path.basename(path))[0]
        with open(path, "rb") as f:
            data = f.read()
        ok, text = decompile_one(data, mode)
        if ok:
            with open(os.path.join(folder, name + ".luau"), "w", encoding="utf-8") as f:
                f.write(text)
            res[name] = {"ok": True}
            continue
        res[name] = {"ok": False, "size": len(data), "error": f"{len(data)} B chunk: {text[:500]}"}
        errors.add(_error_key(text))
        if abort_after and len(res) == abort_after and len(errors) == 1 and not any(r["ok"] for r in res.values()):
            res["_aborted"] = {"ok": False, "error": (
                f"first {abort_after} chunks all failed with the same error ({text[:200]}); stopping. Likely a "
                "carve or format problem, not damage to single chunks. --no-abort goes on regardless.")}
            break
    return res


def check_sources(pairs: dict[str, tuple[bytes, str]], lune: str, mode: str | None = None) -> dict[str, dict]:
    """Compile each source again and compare what its functions do with the bytecode it came from.

    pairs: {name: (bytecode, source)}. Returns {name: {functions, same, reached, differ: [...]}} or, if the
    source does not compile, {name: {error}}. See same.py for what "same" can and cannot say.
    """
    out: dict[str, dict] = {}
    with tempfile.TemporaryDirectory(prefix="reblox-check-") as folder:
        names = {f"s{i}": name for i, name in enumerate(pairs)}
        for short, name in names.items():
            with open(os.path.join(folder, short + ".luau"), "w", encoding="utf-8", newline="\n") as f:
                f.write(pairs[name][1])
        with resources.as_file(resources.files(__package__) / "compile.luau") as script:
            for level in "12":
                p = subprocess.run([lune, "run", str(script), folder.replace("\\", "/"), level],
                                   capture_output=True, text=True, encoding="utf-8", errors="replace")
                if p.returncode:
                    raise RuntimeError(f"lune failed: {(p.stderr or p.stdout).strip()[-400:]}")
        for short, name in names.items():
            try:
                out[name] = _check(pairs[name][0], os.path.join(folder, short), mode)
            except Exception as e:      # one odd chunk must not cost the others their result
                out[name] = {"error": f"{type(e).__name__}: {e}"}
    return out


def _check(data: bytes, stem: str, mode: str | None) -> dict:
    first, best = read(data, _ENCODED[mode]), {}
    for level in "12":          # which level the game was compiled at is not known: either may fit
        try:
            with open(f"{stem}.{level}.luac", "rb") as f:
                second = read(f.read(), False)
        except FileNotFoundError:
            with open(f"{stem}.{level}.err", encoding="utf-8", errors="replace") as f:
                return {"error": "source does not compile: " + f.read()[:300]}
        for r in compare(first, second):
            old = best.get(r.path)
            if old is None or (r.same, r.reached) > (old.same, old.reached):
                best[r.path] = r
        if all(r.same for r in best.values()):
            break
    same = [r for r in best.values() if r.same]
    return {"functions": len(first.functions), "places": _places(first), "same": len(same),
            "reached": round(sum(r.reached for r in same) / len(same), 4) if same else 0.0,
            "differ": [{"function": r.name, "path": list(r.path), "why": r.why, "bytecode": repr(r.left)[:600],
                        "source": repr(r.right)[:600]} for r in best.values() if not r.same]}


def _places(c) -> int:
    """How often the chunk creates a function: a small function the compiler copied into its callers counts at each."""
    known: dict[int, int] = {}

    def count(f: int) -> int:
        if f not in known:
            known[f] = 1 + sum(map(count, kids(c.functions[f])))
        return known[f]
    return count(c.main)


def _report(checked: dict[str, dict], file=None) -> bool:
    """Print what the check found; whether everything was compared and is the same."""
    good = [r for r in checked.values() if "error" not in r]
    for name, r in checked.items():
        if "error" in r:
            print(f"NOT CHECKED {name}: {r['error'][:160]}", file=file)
        for d in r.get("differ", ()):
            where = ".".join(map(str, d["path"])) or "main"
            print(f"DIFFERS {name} function {where} {d['function'] or ''}: {d['why']}", file=file)
    total, same = sum(r["places"] for r in good), sum(r["same"] for r in good)
    differ = sum(len(r["differ"]) for r in good)
    print(f"{same}/{total} functions do the same after compiling the source again, {differ} differ, "
          f"{total - same - differ} not compared", file=file)
    return len(good) == len(checked) and same == total


def cli_decompile(args) -> int:
    lune = find_lune(getattr(args, "lune", None)) if getattr(args, "check", False) else None
    if getattr(args, "check", False) and not lune:
        print("--check needs lune, which holds the Luau compiler: https://github.com/lune-org/lune", file=sys.stderr)
        return 2
    out = getattr(args, "out", None) or "."
    one = getattr(args, "file", None)
    if one:
        with open(one, "rb") as f:
            data = f.read()
        ok, text = decompile_one(data, getattr(args, "mode", None))
        if ok and hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")        # source is UTF-8 wherever it is sent
        print(text, end="" if ok else "\n", file=sys.stdout if ok else sys.stderr)
        if ok and lune:
            fine = _report(check_sources({os.path.basename(one): (data, text)}, lune, getattr(args, "mode", None)), sys.stderr)
            return 0 if fine else DIFFERS
        return 0 if ok else 1
    chunks = getattr(args, "input", None) or os.path.join(out, "chunks")
    if not os.path.isdir(chunks):
        print(f"error: no folder {chunks}", file=sys.stderr)
        return 1
    res = decompile_all(chunks, out,
                        getattr(args, "mode", None), getattr(args, "limit", None),
                        0 if getattr(args, "no_abort", False) else ABORT_AFTER)
    aborted = res.pop("_aborted", None)
    good = sum(r["ok"] for r in res.values())
    if getattr(args, "json", False):
        print(json.dumps(res))
    else:
        for name, r in res.items():
            if not r["ok"]:
                print(f"FAIL {name}: {r['error'][:120]}")
        print(f"{good}/{len(res)} decompiled -> {os.path.join(out, 'src')}")
    fine = True
    if lune:
        pairs = {}
        for name, r in res.items():
            if r["ok"]:
                with open(os.path.join(chunks, name + ".luac"), "rb") as f, \
                        open(os.path.join(out, "src", name + ".luau"), encoding="utf-8") as g:
                    pairs[name] = f.read(), g.read()
        checked = check_sources(pairs, lune, getattr(args, "mode", None))
        with open(os.path.join(out, "check.json"), "w", encoding="utf-8") as f:
            json.dump(checked, f, indent=1)
        fine = _report(checked, sys.stderr if getattr(args, "json", False) else None)
    if aborted:
        print(f"ABORTED: {aborted['error']}")
    if not res or good < len(res) or aborted:       # nothing to decompile is not a success
        return 1
    return 0 if fine else DIFFERS
