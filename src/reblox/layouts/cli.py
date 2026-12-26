"""Commands of this package: properties."""
from __future__ import annotations

import json
import time


def register(sub) -> None:
    """Add the commands to the main parser. Heavy imports belong inside the handlers."""
    p = sub.add_parser("properties", help="find where the engine keeps each property of a captured place's classes",
                       description="Writes PROJECT/properties/layout.json (for another place than the "
                       "main one: PROJECT/places/ID/properties/layout.json). Measures marker objects in a Studio it "
                       "starts itself on an empty place of its own, keeps the result per Studio and client version, "
                       "and proves it on the capture.")
    p.add_argument("--project", required=True, help="project folder")
    p.add_argument("--place", type=int, help="place id (default: the main place)")
    p.add_argument("--no-studio", action="store_true", help="only use kept measurements (they must prove themselves)")
    p.add_argument("--remeasure", action="store_true", help="measure again even if this version pair is kept")
    p.add_argument("--json", action="store_true", help="summary for machines")
    p.set_defaults(func=run)


def run(args) -> int:
    from ..project.model import Project
    from .build import build, summary, target
    t = time.time()
    place = None
    try:
        place = Project(args.project).place(args.place)
        capture = place.started("properties")
        say = (lambda *_a, **_k: None) if args.json else (lambda s: print(s, flush=True))
        doc = build(place, studio=not args.no_studio, remeasure=args.remeasure, say=say)
    except (LookupError, OSError, RuntimeError, ValueError) as e:
        if place:
            place.failed("properties", e)
        print(json.dumps({"ok": False, "reason": str(e)}) if args.json else f"error: {e}")
        return 1
    n = summary(doc)
    checked = {"shift": doc["shift_check"], "held_out_markers": [n["held_right"], n["held_wrong"]],
               "values_sane": [n["values_sane"], n["values_checked"]]}
    ok = n["proven"] > 0
    place.record("properties", ok=ok, capture=capture, counts=n, checks=checked, seconds=round(time.time() - t, 1),
                 files=[target(place)],
                 limits=["a class with few objects on the capture is unproven",
                         "sane values show a place is possible, not that it is right"])
    if args.json:
        print(json.dumps({"ok": ok, "from": doc["from"], **n}))
        return 0 if ok else 1
    print(f"properties: {n['classes_with_layout']} classes with a layout ({n['proven']} proven, "
          f"{n['unproven']} unproven), {n['properties']} properties, {n['unread_properties']} unread")
    print(f"  {doc['from']}; shift {doc['shift']}; {n['values_sane']} of {n['values_checked']} captured values sane; "
          f"held-out markers {n['held_right']} right, {n['held_wrong']} wrong")
    print(f"  -> {target(place)}")
    return 0 if ok else 1
