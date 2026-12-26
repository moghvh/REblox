"""`combine`: several worlds' dumps as one tree. Every variant of every script is kept; nothing says
two worlds are the same unless both were read."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from itertools import combinations

from . import discover

_KEPT = re.compile(r"-- NOT (RECOVERED|SHARED):")


def _split_notes(text: str) -> tuple[str, list[str]]:
    """(text without recorded values, the recorded value lines). Values differ between runs of one code."""
    lines = text.split("\n")
    if not lines[0].startswith("-- ") or "" not in lines:
        return text, []
    end = lines.index("")
    head = lines[1:end]
    kept = [x for x in head if _KEPT.match(x)]
    return "\n".join([lines[0], *kept, *lines[end:]]), [x for x in head if not _KEPT.match(x)]


def _hashes(dump_dir: str) -> dict[str, dict[tuple, list[str]]]:
    """{script file: {(function name, line): fingerprints}}; a script with an unfingerprinted function has none."""
    out, partial = {}, set()
    path = os.path.join(dump_dir, "functions.jsonl")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                r = json.loads(line)
                if r.get("hash"):
                    out.setdefault(r["file"], {}).setdefault((r.get("name"), r.get("line")), set()).add(r["hash"])
                else:
                    partial.add(r["file"])
    return {k: {f: sorted(h) for f, h in v.items()} for k, v in out.items() if k not in partial}


def _lost(text: str) -> list[str]:
    """What the dump says it lost: a changed function that was not recovered has no fingerprint."""
    return [x for x in text.split("\n") if _KEPT.match(x)]


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def _world(name: str, dump_dir: str) -> dict:
    s = discover.read_stamp(dump_dir) or {}
    w = dict(name=name, dir=dump_dir, **{k: v for k, v in s.items() if k != "format"})
    for k in ("place_id", "universe_id", "job_id", "place_version"):
        w.setdefault(k, {"value": None, "unread": "no world.json" if not s else "not in world.json"})
    return w


def _identity(w: dict) -> tuple | None:
    """(place, version), only if both were read from a capture that holds one world."""
    ident = w["place_id"].get("value"), w["place_version"].get("value")
    return None if w.get("mixed") or None in ident else ident


def _difference(a: dict, b: dict) -> str | None:
    """How two worlds' copies of one script differ, or None.

    A dump holds only the functions the client had loaded, so a function missing on one side says nothing
    about the script. Only a function loaded on both sides can show that the code changed."""
    if not (a["code"] and b["code"]):  # no fingerprints: text also varies with names taken from live values
        return "text" if a["text"] != b["text"] else None
    if a["code"] == b["code"]:
        return None
    x, y = a["functions"], b["functions"]
    shared = x.keys() & y.keys()
    if any(set(x[f]) - set(y[f]) and set(y[f]) - set(x[f]) for f in shared):
        return "changed"
    return "other functions loaded" if shared else "no function in common"


def _compare(path: str, variants: list[dict], worlds: dict[str, dict]):
    """(is conflict, entry) for every two worlds whose code for `path` differs."""
    held = [(name, v) for v in variants for name in v["worlds"]]
    for (a, x), (b, y) in combinations(sorted(held, key=lambda h: int(h[0][1:])), 2):
        kind = _difference(x, y)
        if kind:
            same = _identity(worlds[a]) is not None and _identity(worlds[a]) == _identity(worlds[b])
            yield same and kind in ("changed", "text"), dict(path=path, worlds=[a, b], kind=kind)


def combine(world_dirs: list[str], out: str) -> dict:
    index, code_dir = os.path.join(out, "combined.json"), os.path.join(out, "combined", "code")
    if os.path.exists(index) or os.path.exists(code_dir):
        raise FileExistsError(f"{out} already holds a combined tree; choose another --out")
    found = {f"w{i}": discover.from_dump(d) for i, d in enumerate(world_dirs)}  # also checks every folder
    worlds = {f"w{i}": _world(f"w{i}", d) for i, d in enumerate(world_dirs)}
    os.makedirs(code_dir)
    scripts: dict[str, dict] = {}
    for name, w in worlds.items():
        base, hashes = os.path.join(w["dir"], "scripts"), _hashes(w["dir"])
        for root, _, files in os.walk(base):
            for file in files:
                if not file.endswith(".luau"):
                    continue
                path = os.path.relpath(os.path.join(root, file), base).replace("\\", "/")
                with open(os.path.join(root, file), encoding="utf-8", errors="replace") as f:
                    text, notes = _split_notes(f.read())
                loaded = hashes.get(path)
                code = _sha("\n".join(sorted({h for hs in loaded.values() for h in hs}) + _lost(text))) if loaded else None
                sha = _sha(text)
                target = os.path.join(code_dir, sha + ".luau")
                if not os.path.exists(target):
                    with open(target, "x", encoding="utf-8", newline="\n") as f:
                        f.write(text)
                v = scripts.setdefault(path, {}).setdefault(
                    (code, sha), dict(code=code, text=f"combined/code/{sha}.luau", worlds=[], notes={}, functions=loaded))
                v["worlds"].append(name)
                if notes:
                    v["notes"][name] = notes
    scripts = {p: list(v.values()) for p, v in sorted(scripts.items())}
    conflicts, differences = [], []
    for path, variants in scripts.items():
        for same, entry in _compare(path, variants, worlds):
            (conflicts if same else differences).append(entry)
        for v in variants:
            del v["functions"]
    candidates = discover.merge(found)
    r = dict(format=1, worlds=list(worlds.values()), scripts=scripts, conflicts=conflicts, differences=differences,
             candidates=candidates, unvisited=discover.unvisited(candidates, list(worlds.values())),
             note=discover.NOTE)
    with open(index, "x", encoding="utf-8") as f:
        json.dump(r, f, indent=1)
    return r


def cli_combine(args) -> int:
    if not args.out:
        print("error: --out DIR is required", file=sys.stderr)
        return 2
    try:
        r = combine(args.dumps, args.out)
    except FileExistsError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    changed = sum(d["kind"] in ("changed", "text") for d in r["differences"])
    summary = dict(worlds=len(r["worlds"]), scripts=len(r["scripts"]), conflicts=len(r["conflicts"]),
                   differences=changed, partly_loaded=len(r["differences"]) - changed, candidates=len(r["candidates"]),
                   unvisited=len(r["unvisited"]), out=args.out)
    print(json.dumps(summary) if getattr(args, "json", False)
          else ", ".join(f"{v} {k.replace('_', ' ')}" for k, v in summary.items() if k != "out") + f": {args.out}\n{r['note']}")
    return 0
