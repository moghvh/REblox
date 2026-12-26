"""Commands of this package: rebuild."""
from __future__ import annotations

import json
import sys
import time


def register(sub) -> None:
    """Add the commands to the main parser. Heavy imports belong inside the handlers."""
    p = sub.add_parser("rebuild", help="a captured place as a Studio project that runs the game's own client code",
                       description="Writes PROJECT/rebuild/<place id>: the captured tree with every recovered script in its "
                                   "place, a stand-in for the server, and place.rbxl built with rojo. ours/ is never overwritten.")
    p.add_argument("--project", required=True)
    p.add_argument("--place", type=int)
    p.add_argument("--scripts", help="folder with containers.jsonl (default: the place's scripts/)")
    p.add_argument("--layout", help="property places (default: PROJECT/properties/layout.json)")
    p.add_argument("--studio-player-scripts", action="store_true",
                   help="leave Roblox's own player scripts to Studio instead of using the recovered ones")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cli_rebuild)


def cli_rebuild(args) -> int:
    from ..project.model import Project
    from .build import rebuild
    t = time.monotonic()
    try:
        place = Project(args.project).place(args.place)
    except (LookupError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    capture = place.started("rebuild")
    try:
        r = rebuild(place, scripts=args.scripts, layout=args.layout, roblox_scripts=not args.studio_player_scripts)
    except Exception as e:
        place.record("rebuild", ok=False, capture=capture, limits=[f"{type(e).__name__}: {e}"], seconds=round(time.monotonic() - t, 1))
        print(f"error: {e}", file=sys.stderr)
        return 1
    r = place.record("rebuild", capture=capture, seconds=round(time.monotonic() - t, 1), **r)
    if args.json:
        print(json.dumps(r))
        return 0 if r["ok"] else 1
    c = r["counts"]
    print(f"{c['objects']} objects, {c['scripts']} scripts: {c['scripts_whole']} whole, {c['scripts_ours']} ours, "
          f"{c['scripts_stub']} stubs, {c['scripts_missing']} never sent")
    print(f"{c['attributes']} attributes, {c['tags']} tags, {c['remotes']} remotes ({c['remotes_used_in_code']} used in code)")
    for x in r["limits"]:
        print(f"  {x}")
    print(f"rojo: {r['checks']['rojo']}\n{place.rebuild}")
    return 0 if r["ok"] else 1
