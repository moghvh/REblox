"""Commands of this package: motion."""
from __future__ import annotations

import glob
import json
import os
import sys
import time
from collections import Counter

LIMITS = ["an animation Roblox refuses in Studio plays in a copy only if this capture holds its clip: the client loads a clip when "
          "something first asks for it",
          "a clip held as packed frames has lost the easing it was authored with; what it plays is the same",
          "not_at_rest is harmless by itself: Studio puts the parts at rest when it loads the file (measured)"]


def register(sub) -> None:
    """Add the commands to the main parser. Heavy imports belong inside the handlers."""
    p = sub.add_parser("motion", help="what a place animates and how, its rigs' joint faults, and which animations are missing")
    p.add_argument("--project", required=True)
    p.add_argument("--place", type=int)
    p.add_argument("--layout", help="property places (default: the newest in PROJECT/properties)")
    p.add_argument("--model", action="append", default=[], help="also check this exported .rbxmx file or folder")
    p.add_argument("--ask", action="store_true", help="open a Studio of its own and ask Roblox which animations it serves")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cli_motion)


def _layout(place, given: str | None) -> dict:
    """The place's own layout, then the project's, newest first."""
    own = place.path("properties", "layout.json")
    if given:
        files = [given]
    else:
        files = [own] if os.path.isfile(own) and not place.unusable("properties") else []
        files += sorted((f for f in glob.glob(os.path.join(place.project.dir, "properties", "*.json"))
                         if os.path.abspath(f) != os.path.abspath(own)), key=os.path.getmtime, reverse=True)
    for f in files:
        with open(f, encoding="utf-8") as h:
            d = json.load(h)
        if isinstance(d, dict) and "Motor6D" in (d.get("classes") or {}):
            return d
    raise LookupError("no property layout with joints in it; measure one first (--layout FILE)")


def cli_motion(args) -> int:
    from ..project.model import Project
    from ..worldmap.instances import Index, player_names, redactor
    from . import clips, held, rigs
    start = time.time()
    place = None
    try:
        project = Project(args.project)
        place = project.place(args.place)
        capture = place.started("motion")
        if why := place.unusable("objects"):
            raise LookupError(f"the objects stage cannot be used, {why}; run it again")
        layout, src = _layout(place, args.layout), place.open()
        whole = Index.load(place.path("engine", "index.json"), src)
        clean = redactor(player_names(src, whole))
        idx = rigs.game_only(whole)
    except (LookupError, OSError, ValueError) as e:
        if place:
            place.failed("motion", e)
        print(f"motion: {e}", file=sys.stderr)
        return 1
    data, facts = rigs.from_capture(src, idx, layout, clean)
    problems = rigs.check(data)
    named = clips.referenced(data, lambda a: clean(idx.path(a)))
    limits = list(LIMITS)
    why = "not run" if "scripts" not in place.evidence() else place.unusable("scripts")
    if why:
        limits.append(f"the scripts stage cannot be used, {why}: animations the code names are not in")
    code = clips.scripts(place.path("scripts") if not why else os.devnull)
    for i in code["ids"]:
        named.setdefault(i, {"objects": 0, "at": []})["in_scripts"] = True
    bad = 0
    if args.ask and named:
        try:
            for i, (status, text) in clips.ask(named).items():
                named[i].update(studio=status, answer=text)
        except RuntimeError as e:
            print(f"motion: {e}", file=sys.stderr)
            bad = 1
    # what the client was given of them; whole: a loaded clip hangs in no tree
    got, read = held.recover(src, [a for a, v in whole.obj.items() if v[0] == "KeyframeSequence"], clean)
    folder = place.path("motion", "clips")
    os.makedirs(folder, exist_ok=True)
    for f in glob.glob(os.path.join(folder, "*.luau")):
        os.remove(f)
    for i, c in got.items():
        with open(os.path.join(folder, f"{i}.luau"), "w", encoding="utf-8", newline="\n") as f:
            f.write(held.module(i, c))
        named.setdefault(i, {"objects": 0, "at": []})["held"] = {
            "form": c["form"], "seconds": round(c["length"], 3), "keyframes": len(c["keyframes"]), "faces": c.get("faces", 0),
            "loop": c.get("loop"), "priority": c.get("priority")}
    if n := read["loop_and_priority_unknown"]:
        limits.append(f"loop and priority of {n} clips are not known: their modules say no loop and priority Action")
    models = {}
    for given in args.model:
        for f in sorted(glob.glob(os.path.join(given, "**", "*.rbxmx"), recursive=True)) if os.path.isdir(given) else [given]:
            if found := rigs.check(rigs.from_model(f)):
                models[f] = found
    missing = sorted((i for i, r in named.items() if r.get("studio") == "Failure"), key=int)
    silent = sum(r.get("studio") not in ("Success", "Failure") for r in named.values()) if args.ask and not bad else None
    out = {"animations.json": {"animations": named, "missing": missing if args.ask and not bad else None, "scripts": code,
                               "clips": read},
           "rigs.json": {"facts": facts, "problems": problems, "models": models}}
    os.makedirs(place.path("motion"), exist_ok=True)
    for name, d in out.items():
        with open(place.path("motion", name), "w", encoding="utf-8") as f:
            json.dump(d, f, indent=1)
    have = Counter(v[0] for v in idx.obj.values())
    counts = {"animation_ids": len(named), "animation_objects": have["Animation"], "asked": bool(args.ask and not bad),
              "missing": len(missing) if args.ask and not bad else None,
              "missing_held": sum(i in got for i in missing) if args.ask and not bad else None, "clips_held": len(got),
              "unanswered": silent, "joints": {c: have[c] for c in rigs.PAIR if have[c]}, "bones": have["Bone"],
              "problems": dict(Counter(p["problem"] for p in problems)),
              "model_problems": dict(Counter(p["problem"] for v in models.values() for p in v)),
              "ways": code["ways"], "scripts": code["scripts"]}
    place.record("motion", ok=not bad, capture=capture, counts=counts, limits=limits, seconds=round(time.time() - start, 1),
                 files=[place.path("motion", n) for n in out])
    if args.json:
        print(json.dumps(counts))
        return bad
    print(f"{len(named)} animation ids on {have['Animation']} objects" + (f", {len(missing)} refused by Roblox, {silent} without an answer" if counts["asked"]
                                                                          else ", not asked which Roblox serves (--ask)"))
    print(f"clips in this capture: {len(got)}" + (f", {counts['missing_held']} of them among the refused ones" if counts["asked"] else ""))
    print("joints: " + (", ".join(f"{n} {c}" for c, n in counts["joints"].items()) or "none") + f", {have['Bone']} Bone")
    for title, n in (("rigs", counts["problems"]), ("exported models", counts["model_problems"])):
        print(f"{title}: " + (", ".join(f"{v} {k}" for k, v in n.items()) or "no problem found"))
    print(f"scripts ({code['scripts']}): " + ", ".join(f"{v} {k}" for k, v in code["ways"].items()))
    print(f"wrote {place.path('motion')}")
    return bad
