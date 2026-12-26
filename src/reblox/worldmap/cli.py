"""`map`: write the world the client has loaded, whether it is made of parts or of script tables."""
from __future__ import annotations

import json
import os
import sys


def _jsonl(path: str, rows) -> None:
    with open(path, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, separators=(",", ":"), default=str) + "\n")


def _bounds(rows) -> list | None:
    p = [r["position"] for r in rows if r.get("position")]
    n = min(map(len, p), default=0)
    return [[min(v[i] for v in p) for i in range(n)], [max(v[i] for v in p) for i in range(n)]] if n else None


def _parts(args, src, out: str) -> dict:
    from ..engine.calibrate import calibrate, chunk_constants, resolve_engine_layout
    from .parts import extract, model_xml
    if args.calibration:
        lay = resolve_engine_layout(args, src)
        if lay is None:
            return {"ok": False, "reason": "engine calibration refused (see the error above)"}
    else:
        truth, ch = None, os.path.join(out, "chunks.jsonl")
        if os.path.isfile(ch):
            truth = chunk_constants(ch)
        lay = calibrate(src, truth)
        os.makedirs(os.path.join(out, "engine"), exist_ok=True)
        with open(os.path.join(out, "engine", "layout.json"), "w", encoding="utf-8") as f:
            json.dump(lay, f, indent=1)
        if not lay["ok"]:
            hint = "; the snapshot may lack the client's module pages; take a new one with this version" if args.source else ""
            return {"ok": False, "reason": f"engine calibration failed: {lay['reason']}{hint}"}
    rows, rep = extract(src, lay)
    rep["layout_truth_checked"] = bool(lay.get("truth_checked"))
    if rep["ok"]:
        _jsonl(os.path.join(out, "parts.jsonl"), rows)
        with open(os.path.join(out, "map.rbxmx"), "w", encoding="utf-8") as f:
            f.write(model_xml(rows))
        rep["bounds"] = _bounds(rows)
    return rep


def _scripts(args, src, out: str) -> dict:
    from .tables import Extractor
    say = (lambda m: None) if args.json else (lambda m: print("  " + m, flush=True))
    objects, grids, classes = Extractor(src, strings=args.strings).run(say)
    _jsonl(os.path.join(out, "objects.jsonl"), objects)
    _jsonl(os.path.join(out, "grids.jsonl"), grids)
    return {"ok": bool(objects or grids), "objects": len(objects), "grids": len(grids),
            "not_written": sum(c.get("not_written", 0) for c in classes.values()),
            "grid_cells": sum(len(g["values"]) for g in grids), "classes": classes}


def cli_map(args) -> int:
    from ..proc.source import open_source
    if not args.out:
        print("map: --out DIR required", file=sys.stderr)
        return 2
    if args.no_parts and args.no_scripts:
        print("map: --no-parts and --no-scripts leave nothing to do", file=sys.stderr)
        return 2
    try:
        src = open_source(pid=args.pid, name=args.name, dump=args.source)
    except (LookupError, OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    os.makedirs(args.out, exist_ok=True)
    rep = {"limits": [
        "only what the client has loaded: areas the server has not sent are absent, walk there and run again",
        "objects the game dropped but has not freed yet can still appear in objects.jsonl",
        "terrain cells are not in here: see the `terrain` command; shapes of meshes are asset ids only",
        # player names are not known from script tables alone, so they cannot be taken out of keys
        "table keys in objects.jsonl and grids.jsonl are written as they are: a table keyed by player name names them",
    ] + ([] if args.strings else ["text fields are left out (--strings keeps them, player names included)"])}
    for key, skip, run, files in (("parts", args.no_parts, _parts, ("parts.jsonl", "map.rbxmx")),
                                  ("scripts", args.no_scripts, _scripts, ("objects.jsonl", "grids.jsonl"))):
        if skip:
            continue
        try:
            for name in files:     # an earlier run's files must not pass for this one's
                if os.path.isfile(old := os.path.join(args.out, name)):
                    os.remove(old)
            rep[key] = run(args, src, args.out)
        except (ValueError, OSError) as e:
            rep[key] = {"ok": False, "reason": str(e)}
    if n := rep.get("scripts", {}).get("not_written"):
        rep["limits"].append(f"{n} objects are not written: each class is cut at a fixed number (`not_written` in map.json)")
    ok = any(rep.get(k, {}).get("ok") for k in ("parts", "scripts"))
    none = [k for k in ("parts", "scripts") if k in rep and not rep[k].get("ok")]
    with open(os.path.join(args.out, "map.json"), "w", encoding="utf-8") as f:
        json.dump({"ok": ok, "no_result": none, **rep}, f, indent=1)
    short = {"ok": ok, "no_result": none, "out": args.out, "limits": rep["limits"]}
    p, s = rep.get("parts"), rep.get("scripts")
    if p:
        short["parts"] = {k: p.get(k) for k in ("ok", "reason", "read", "unread", "unknown", "terrain", "bounds",
                                                "layout_truth_checked") if p.get(k) is not None}
    if s:
        top = sorted(s.get("classes", {}).items(), key=lambda x: -sum(x[1].get(k, 0) for k in ("objects", "records", "grids")))
        short["scripts"] = {k: s.get(k) for k in ("ok", "reason", "objects", "grids", "grid_cells", "not_written")
                        if s.get(k) is not None}
        short["scripts"]["largest"] = {k: {n: v[n] for n in ("objects", "records", "grids") if n in v} for k, v in top[:15]}
    if args.json:
        print(json.dumps(short))
    else:
        print("map:", "nothing found" if not ok else "PARTIAL, no result from " + ", ".join(none) if none else "OK")
        for k in ("parts", "scripts"):
            if k in short:
                print(f"  {k}: " + ", ".join(f"{a}={b}" for a, b in short[k].items() if a != "largest"))
        for k, v in short.get("scripts", {}).get("largest", {}).items():
            print("   ", k, v)
        for line in rep["limits"]:
            print("  note:", line)
    return 0 if ok else 1
