"""Commands of this package: compare."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time


def register(sub) -> None:
    """Add the commands to the main parser. Heavy imports belong inside the handlers."""
    p = sub.add_parser("compare", help="how complete and how right a rebuilt place is, against what was captured")
    p.add_argument("--project", required=True)
    p.add_argument("--place", type=int)
    p.add_argument("--no-studio", action="store_true", help="compare files only, do not run the place")
    p.add_argument("--built", help="the built place file (default: the newest in PROJECT/rebuild/<place>)")
    p.add_argument("--models", help="folder of exported .rbxmx files to compare against as well")
    p.add_argument("--wait", type=float, default=20.0, help="seconds the place runs before it is looked at")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cli_compare)


def cli_compare(args) -> int:
    from ..project.model import Project
    from . import load, run
    start = time.time()
    place = None
    try:
        project = Project(args.project)
        place = project.place(args.place)
        capture = place.capture_id()
        # a run that is cut off must not leave an older "ok" standing
        place.failed("compare", "started, not finished")
        if not args.built and (why := place.unusable("rebuild")):
            raise LookupError(f"the rebuilt place cannot be used, {why}; run `rebuild` again or name a file with --built")
        ground = place.evidence().get("terrain")
        no_terrain = bool(ground and ground["ok"] and not ground["stale"] and not ground["counts"].get("cells"))
        own = place.path("properties", "layout.json")
        bad = {s: why for s in ("objects", "scripts", "map", "terrain", "properties", "motion")
               if (why := place.unusable(s))}

        def of(stage, *path):
            return None if stage in bad else place.path(*path)

        with tempfile.TemporaryDirectory(prefix="rea_cmp_built_") as tmp:
            built = args.built or load.built_place(place.rebuild, tmp)
            report = run.compare(
                built, index=of("objects", "engine", "index.json"), scripts=of("scripts", "scripts"),
                parts=of("map", "map", "parts.jsonl"), models=args.models, capture=place.capture,
                layout=None if "properties" in bad else own if os.path.isfile(own) else run.newest_layout(project.dir),
                no_terrain=no_terrain, terrain=of("terrain", "terrain"), motion=of("motion", "motion"),
                terrain_unread=sum(((ground or {}).get("checks", {}).get("unread_cubes") or {}).values()),
                studio=not args.no_studio, wait=args.wait,
                say=(lambda m: None) if args.json else (lambda m: print("  " + m, flush=True)))
    except Exception as e:
        if place:
            place.failed("compare", e)
        print(f"compare: {e}", file=sys.stderr)
        return 1
    report["limits"] += [f"{s} not used: {why}" for s, why in bad.items()]
    if args.built:
        report["limits"].append("--built: which capture that file was made from is not checked")
    elif "rebuild" not in place.evidence():
        report["limits"].append("the built place has no rebuild record: which capture it was made from is not known")
    # a run that was asked for and did not happen is a failed compare, whatever the files alone showed
    not_run = None if args.no_studio else report["checks"].get("run", {}).get("reason")
    compared = not not_run and any(c["right"] + c["wrong"] for c in report["checks"].values())
    os.makedirs(place.rebuild, exist_ok=True)
    out = os.path.join(place.rebuild, "compare.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=1)
    counts = {n: {k: c[k] for k in ("captured", "rebuilt", "right", "wrong", "unknown")}
              for n, c in report["checks"].items()}
    checks = {"gaps": [g["text"] for g in report["gaps"][:25]]}
    if not_run:
        checks["reason"] = not_run
    place.record("compare", ok=compared, counts=counts, checks=checks, capture=capture,
                 limits=report["limits"], files=[out], seconds=round(time.time() - start, 1))
    if args.json:
        print(json.dumps({"ok": compared, "out": out, "counts": counts, "gaps": report["gaps"]}))
    else:
        print(run.summary(report))
        print(f"wrote {out}")
    return 0 if compared else 1
