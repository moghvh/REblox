"""Commands of this package: capture, status, evidence."""
from __future__ import annotations

import json
import os
import re
import sys

STAGES = ("snapshot", "scripts", "objects", "held", "map", "assets")
OPTIONAL = ("held",)
# the counts that say most about a stage
MAIN_COUNTS = {"snapshot": ("bytes",), "scripts": ("scripts_with_code", "scripts", "decompiled"),
               "objects": ("objects", "classes", "tree_nodes"), "held": ("recovered", "top_level_functions"),
               "map": ("read", "unread"), "assets": ("asset_ids",)}


def register(sub) -> None:
    """Add the commands to the main parser. Heavy imports belong inside the handlers."""
    p = sub.add_parser("capture", help="from the running client (or a snapshot file) to a filled project folder")
    p.add_argument("--project", required=True, help="project folder")
    p.add_argument("--pid", type=int, help="target process id")
    p.add_argument("--name", help="process image name")
    p.add_argument("--source", help="take this snapshot file (hard-linked, never moved) instead of reading the client")
    p.add_argument("--log", help="client log naming the world (default: the one the process writes)")
    p.add_argument("--place", type=int, help="work on this place's existing capture; the client is not needed. With --source or --again: "
                                              "refuse a snapshot of any other place")
    p.add_argument("--again", action="store_true", help="take a new snapshot; with --only, run those stages again")
    p.add_argument("--only", help=f"comma-separated stages: {','.join(STAGES)}")
    p.add_argument("--no-held", action="store_true", help="skip what running scripts hold (the slow stage)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=cli_capture)
    p = sub.add_parser("status", help="what a project folder holds, what is missing and the next command")
    p.add_argument("--project", required=True, help="project folder")
    p.add_argument("--place", type=int, help="only this place")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=cli_status)
    p = sub.add_parser("evidence", help="the records behind each stage: counts, checks, limits, files")
    p.add_argument("stage", nargs="?", help="one stage (default: all)")
    p.add_argument("--project", required=True, help="project folder")
    p.add_argument("--place", type=int, help="place id (default: the main place)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=cli_evidence)


def scrub(text: str) -> str:
    """Paths through the game's tree can carry player names; none are printed."""
    text = re.sub(r"\bPlayers([./])(?!X\b)[\w<>-]+", r"Players\1X", text)
    return re.sub(r"\b(\w*Player\w*)-[\w<>]+", r"\1-X", text)


def _open(args):
    from .model import Project
    if not os.path.isfile(os.path.join(args.project, "project.json")):
        raise LookupError(f"no project in {args.project}; run `reblox capture --project {args.project}` first")
    return Project(args.project)


def cli_capture(args) -> int:
    from ..proc.source import open_source
    from .model import Project
    from .pipeline import Refused, from_client, from_file, in_place, stages

    def say(m):
        if not args.json:
            print(scrub(m), flush=True)

    only = [s.strip() for s in args.only.split(",") if s.strip()] if args.only else []
    if bad := [s for s in only if s not in STAGES]:
        print(f"error: unknown stage {', '.join(bad)} (stages: {', '.join(STAGES)})", file=sys.stderr)
        return 2
    wanted = [s for s in only or STAGES if not (args.no_held and s == "held")]
    if not wanted:
        print("error: --only and --no-held leave no stage to run", file=sys.stderr)
        return 2
    # the client is read only for a snapshot: never for --only without it, nor for --place without --again
    live = not args.source and (not only or "snapshot" in only) and (args.again or not args.place)
    try:
        project = Project(args.project)
        if args.source:
            place = from_file(project, args.source, args.again, say, args.place)
        elif not live:
            place = in_place(project.place(args.place), say)
        else:
            try:
                src = open_source(pid=args.pid, name=args.name)
            except (LookupError, OSError) as e:
                # no falling back to a kept capture: the user may be in another place, and nothing was read
                kept = project.data["main"]
                raise Refused(f"the client was not read ({e})"
                              + (f"; to work on a kept capture give --place (main place: {kept})" if kept else ""))
            try:
                place = from_client(project, src, args.again, args.log, say, args.place)
            finally:
                src.close()
    except (Refused, LookupError, OSError, ValueError) as e:
        print(f"error: {scrub(str(e))}", file=sys.stderr)
        return 1
    done = stages(place, wanted, args.again and bool(only), say)
    failed = [r["stage"] for r in done if r["status"] == "failed"]
    if args.json:
        print(scrub(json.dumps({"ok": not failed, "place": place.id, "dir": place.dir, "failed": failed,
                                "stages": done})))
    else:
        say(f"place {place.id}: {place.dir}" + (f"; failed: {', '.join(failed)}" if failed else ""))
    return 1 if failed else 0


# ---------------------------------------------------------------- status
def place_status(project, place) -> dict:
    ev = place.evidence()
    rows = {}
    for s in [*STAGES, *(k for k in ev if k not in STAGES)]:
        r = ev.get(s)
        state = "missing" if r is None else "stale" if r["stale"] else "ok" if r["ok"] else "failed"
        row = {"state": state}
        if r:
            keys = [k for k in MAIN_COUNTS.get(s, list(r["counts"])[:3]) if k in r["counts"]]
            row.update(counts={k: r["counts"][k] for k in keys}, limits=r["limits"], at=r["at"],
                       seconds=r["seconds"])
        rows[s] = row
    return {"place": place.id, "name": project.data["places"][str(place.id)].get("name"),
            "main": project.data["main"] == place.id, "capture": place.capture_id(), "stages": rows}


def next_command(project_arg: str, places: list[dict]) -> str | None:
    base = f"reblox capture --project {project_arg}"
    if not places:
        return base
    places = sorted(places, key=lambda p: not p["main"])
    for p in places:
        if not p["capture"]:
            return f"{base} --again   (with the client in place {p['place']})"
        if any(p["stages"][s]["state"] != "ok" for s in STAGES if s not in OPTIONAL):
            return f"{base} --place {p['place']}"
    for p in places:
        if p["stages"]["held"]["state"] != "ok":
            return f"{base} --place {p['place']} --only held   (optional: what running scripts held)"
    return None


def cli_status(args) -> int:
    try:
        project = _open(args)
        places = [project.place(args.place)] if args.place else project.places()
    except (LookupError, OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    rows = [place_status(project, p) for p in places]
    nxt = next_command(args.project, rows)
    if args.json:
        print(scrub(json.dumps({"project": project.dir, "places": rows, "next": nxt})))
        return 0
    out = [f"project {project.dir}: {len(rows)} place(s)"]
    for p in rows:
        out.append(f"place {p['place']}" + (f" ({p['name']})" if p["name"] else "") + (" [main]" if p["main"] else ""))
        for s, r in p["stages"].items():
            counts = ", ".join(f"{k} {v}" for k, v in r.get("counts", {}).items())
            out.append(f"  {s:9} {r['state']:8} {counts}".rstrip())
            out += [f"            - {x}" for x in r.get("limits", [])]
    out.append(f"next: {nxt}" if nxt else "next: nothing left to capture")
    print(scrub("\n".join(out)))
    return 0


# ---------------------------------------------------------------- evidence
def cli_evidence(args) -> int:
    try:
        place = _open(args).place(args.place)
    except (LookupError, OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    ev = place.evidence()
    if args.stage:
        if args.stage not in ev:
            print(f"error: no record of stage {args.stage} for place {place.id} (recorded: {', '.join(ev) or 'none'})",
                  file=sys.stderr)
            return 1
        ev = {args.stage: ev[args.stage]}
    if args.json:
        print(scrub(json.dumps({"place": place.id, "dir": place.dir, "records": ev})))
        return 0
    out = [f"place {place.id}: {place.dir}"]
    for s, r in ev.items():
        state = "stale" if r["stale"] else "ok" if r["ok"] else "failed"
        took = f", {r['seconds']} s" if r["seconds"] is not None else ""
        out.append(f"{s}: {state}  ({r['at']}{took}, capture {r['capture']})")
        for title in ("counts", "checks"):
            if r[title]:
                out.append(f"  {title}:")
                out += [f"    {k}: {v if isinstance(v, (str, int, float)) else json.dumps(v)}"
                        for k, v in r[title].items()]
        for title in ("limits", "files"):
            if r[title]:
                out.append(f"  {title}:")
                out += [f"    {x}" for x in r[title]]
    print(scrub("\n".join(out)))
    return 0
