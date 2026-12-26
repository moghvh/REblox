"""reblox command line. Memory access is read-only; `drive` sends bounded keyboard input."""
from __future__ import annotations

import argparse
import importlib
import json
import os
import sys

from . import __version__

DEFAULT_NAME = "RobloxPlayerBeta.exe"

# (command path, help).
# packages that add their own commands (`<package>/cli.py`, register(sub))
PACKAGES = ("project", "rebuild", "layouts", "terrain", "motion", "compare", "agent")
COMMANDS = [
    (("probe",), "find the Roblox process and report access/state"),
    (("calibrate",), "validate heap layout constants against the live process"),
    (("scan", "chunks"), "find Luau bytecode chunks in memory"),
    (("carve",), "carve bytes or chunks out of memory"),
    (("decompile",), "decompile carved bytecode"),
    (("classify",), "classify chunks as engine vs game code"),
    (("assets",), "harvest tagged blocks / localization / json"),
    (("graph", "strings"), "find interned Luau strings"),
    (("graph", "tables"), "find and decode tables by key set"),
    (("graph", "instances"), "match or discover object instances by key set"),
    (("discover", "live"), "rank graph classes by live behaviour (samples every field of a few instances per class)"),
    (("sample",), "sample object fields over time with torn-read guard"),
    (("track",), "live-track tables of a key-signature class and write one trace per life"),
    (("fit",), "fit motion models to sampled traces"),
    (("verify",), "verify a port against held-out traces"),
    (("cases", "build"), "split traces, fit on train, write held-out cases"),
    (("cases", "import-capture"), "convert a legacy capture json into per-object trace jsonl"),
    (("containers",), "every script the client was sent, whole, including those that never started"),
    (("dump",), "one command: snapshot the client and write every loaded game script as readable source"),
    (("search",), "search the scripts of a finished `dump` (text or regex; an asset id also returns its record)"),
    (("check",), "run recovered functions on live states and count how often they predict what the game does next"),
    (("map",), "write the world the client has loaded: parts as a Studio model, script-made worlds as objects and grids"),
    (("functions", "calibrate"), "derive this client's opcode table by matching live functions to carved chunks"),
    (("functions", "list"), "list loaded Luau functions (script, name, line) read from memory"),
    (("functions", "decompile"), "rebuild loaded functions as bytecode and decompile them"),
    (("snapshot",), "save process memory to a dump file usable with --source (keep it out of the repo)"),
    (("peek",), "hex-dump memory at an address"),
    (("watch",), "follow the running client from world to world and snapshot each place once (read-only)"),
    (("places", "brief"), "record a visit of seconds or less and recover the scripts that arrived, with their times"),
    (("places", "combine"), "put captures of several places of one game together"),
    (("places", "candidates"), "list other places the captured scripts point to"),
    (("engine", "calibrate"), "derive the engine Instance-tree layout from invariants (no hardcoded offsets)"),
    (("engine", "tree"), "dump the live Instance hierarchy (class, name, parent) as jsonl"),
    (("engine", "sample"), "sample engine objects (part transforms, raw 4-byte slots) over time"),
    (("engine", "reflect"), "read the client's class hierarchy and property tables (names, types)"),
    (("engine", "ruler"), "find where each property is stored, by measuring marker objects in your own open Studio place"),
    (("engine", "held"), "write what recovered scripts hold from outside: settings, shared tables, objects of the game's tree"),
    (("engine", "export"), "write parts of the game's instance tree (interface, sounds, models) as Studio model files"),
    (("engine", "rebuild"), "write recovered scripts and what they held as one runnable tree for Studio"),
    (("engine", "audit"), "list what a rebuild most likely gets wrong: recorded session state, modules never started"),
    (("engine", "scaffold"), "write an empty Studio project around a rebuild: start script, server stand-in, probes"),
    (("engine", "assets"), "ask Roblox, through your open Studio, which asset ids of an export it will serve"),
    (("engine", "play"), "drive your own open Studio place: play, input, screenshots, log, questions, recordings"),
    (("drive", "schedule"), "generate a deterministic key-excitation schedule (JSON; sends nothing)"),
    (("drive", "run"), "send a bounded key schedule to the Roblox window (keyboard only; --dry-run sends nothing)"),
    (("drive", "press"), "click on-screen buttons by their path in the game's tree (mouse needs --allow-keys MouseLeft); no path: list them"),
    (("drive", "release"), "cleanup after a killed run: release W/A/S/D/Space and allowed keys seen down (--all: every key and button)"),
    (("drive", "record"), "run a key schedule while sampling tables; writes input.jsonl + samples.jsonl"),
]


def _common(p: argparse.ArgumentParser, out_is_file: bool = False) -> None:
    p.add_argument("--pid", type=int, help="target process id")
    p.add_argument("--name", default=DEFAULT_NAME, help=f"process image name (default {DEFAULT_NAME})")
    p.add_argument("--source", help="read from a dump file instead of a live process")
    p.add_argument("--out", help="output file" if out_is_file else "output directory")
    p.add_argument("--json", action="store_true", help="machine-readable output")


def _lazy(mod: str, fn: str):
    """Handler that imports reblox.<mod> only when the command runs."""
    def run(args) -> int:
        import importlib
        return getattr(importlib.import_module(f"reblox.{mod}"), fn)(args)
    return run


def _layout_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--calibration", help="calibration.json from `calibrate` (default OUT/graph/calibration.json)")
    p.add_argument("--allow-unchecked", action="store_true",
                   help="accept a calibration with truth_checked=false (debug only)")
    p.add_argument("--unsafe-default-layout", action="store_true",
                   help="use the uncalibrated default heap layout (warns; results may be wrong)")


def _extras(name: str, p: argparse.ArgumentParser) -> None:
    a = p.add_argument
    if name == "watch":
        a("out", metavar="OUT", help="folder for snapshots, their .world.json files and worlds.jsonl")
        a("--log", help="client log to follow (default: the one this process writes)")
    if name in ("places_combine", "places_candidates"):
        a("dumps", nargs="+", metavar="DUMP", help="folders written by `dump`, one per place")
    if name in ("graph_strings", "graph_tables", "graph_instances", "sample", "track", "discover_live", "drive_record"):
        _layout_args(p)
    if name == "map":
        a("--no-parts", action="store_true", help="skip the engine's parts")
        a("--no-scripts", action="store_true", help="skip worlds kept in script tables")
        a("--strings", action="store_true", help="keep text fields (they can hold player names)")
    if name in ("engine_tree", "engine_sample", "engine_reflect", "map"):
        a("--calibration", help="engine/layout.json from `engine calibrate` (default OUT/engine/layout.json)")
        a("--allow-unchecked", action="store_true",
          help="accept an engine layout with truth_checked=false (debug only)")
    if name == "engine_calibrate":
        a("--chunks", help="chunks.jsonl (or its dir) from `scan chunks`: bytecode string constants are the external truth")
        a("--min-truth-hit", type=float, help="required share of root child class names found in the chunks (default 0.6)")
        a("--min-nodes", type=int, help="minimum verified tree size (default 1000)")
    elif name == "engine_tree":
        a("--max-nodes", type=int, help="stop the walk after N nodes (default 1000000)")
        a("--no-redact", action="store_true", help="keep Player names (account names) in the output")
    elif name == "engine_reflect":
        a("--chunks", help="chunks.jsonl (or its dir): property names found among bytecode constants are the external truth")
        a("--min-truth-props", type=int, help="property names required among the constants (default 20)")
    elif name == "engine_sample":
        a("--duration", type=float, help="seconds of sampling (default 10)")
        a("--hz", type=float, help="passes per second, upper bound (default 10)")
        a("--class", dest="klass", nargs="+", action="extend", help="class name(s) to sample (default: every class in the tree, up to --max-classes)")
        a("--per-class", type=int, help="instances sampled per class (default 4)")
        a("--max-classes", type=int, help="at most M classes (default 400)")
        a("--raw", action="store_true", help="also write OUT/engine/raw/<class>.jsonl (pointer slots masked)")
    if name in ("drive_run", "drive_record"):
        a("--schedule", help="schedule JSON from `drive schedule`")
        a("--dry-run", action="store_true", help="no OS input: record what would be sent")
        a("--allow-keys", help="comma-separated extra keys beyond W,A,S,D,Space (explicit opt-in)")
        a("--max-duration", type=float, help="duration cap in seconds (default 300, hard max 900)")
        a("--stop-key", help="extra key that aborts the run (F8 is always polled too; must not be a driven key)")
        a("--wait-focus", type=float, help="seconds to wait for the target window to be foreground before starting (default 10, max 60); a 3 s countdown follows")
        a("--no-focus", action="store_true", help="do not bring the Roblox window to the front automatically (wait for the user to focus it)")
    if name == "drive_press":
        a("buttons", nargs="*", metavar="BUTTON", help="path in the tree, or its ending, like Menu/PlayButton; clicked in this order")
        a("--calibration", help="engine/layout.json of this client run (default: OUT/engine/layout.json, derived when not there)")
        a("--allow-unchecked", action="store_true", help=argparse.SUPPRESS)
        a("--allow-keys", help="MouseLeft: the explicit opt-in to clicking")
        a("--wait", type=float, default=5.0, help="seconds to wait for each button to be there and react (default 5)")
        a("--stop-key", help="extra key that aborts (F8 always does)")
    if name == "drive_release":
        a("--allow-keys", help="comma-separated extra keys/buttons of the driven set to release if down")
        a("--all", action="store_true", help="broad sweep: key-up for every supported key and mouse button")
        a("--stop-key", help=argparse.SUPPRESS)
    if name == "drive_record":
        a("--table", action="append", help="root table address (hex), repeatable")
        a("--follow", action="append", help="field of a root table holding a table reference to sample too, repeatable or comma-separated; a field that is missing or not a readable table is an error")
        a("--clock-field", help="REQUIRED: root field used as torn-read guard (a pass is dropped if it moved; missing field = degraded)")
    elif name == "drive_schedule":
        a("--seed", type=int, help="generator seed (default 0)")
        a("--duration", type=float, help="schedule length in seconds (default 60)")
        a("--keys", help="comma-separated movement keys (default W,A,S,D)")
        a("--jumps", action="store_true", help="include Space taps")
        a("--mouse", action="store_true", help="include open-loop click patterns at fixed client-area fractions (running them needs --allow-keys MouseLeft)")
        a("--allow-keys", help="comma-separated extra keys beyond W,A,S,D,Space")
        a("--max-duration", type=float, help="duration cap in seconds (default 300, hard max 900)")
    if name == "places_brief":
        a("--place", type=int, help="wait for this place id (default: the next join)")
        a("--seconds", type=float, default=15, help="stop this long after the join (default 15)")
        a("--wait", type=float, default=300, help="give up when no join came within this long (default 300)")
        a("--ram", type=float, default=4.5, help="GB of changed memory to keep at most (default 4.5)")
        a("--log", help="the client's log file (default: found from the process start time)")
    if name in ("containers", "places_brief"):
        a("--calibration", help="engine/layout.json from `engine calibrate` (default: derived again and saved in OUT/engine)")
        a("--allow-unchecked", action="store_true", help="accept a calibration with truth_checked=false (debug only)")
    if name == "dump":
        a("--chunks", help="reuse .luac chunks carved from the same client version (default: scan the snapshot)")
        a("--engine", action="store_true", help="include Roblox's own scripts (CoreGui, CorePackages)")
    if name == "search":
        a("--in", dest="dump", required=True, help="output directory of `dump`")
        a("--text", required=True, help="text to find (literal unless --regex)")
        a("--regex", action="store_true", help="treat --text as a Python regular expression")
        a("--ignore-case", action="store_true")
        a("--file", help="only scripts whose path contains this text")
        a("--limit", type=int, default=100, help="lines shown (default 100); totals always cover every match")
    if name == "check":
        a("spec", nargs="+", help="Luau spec files: which function, which live table, which fields it predicts")
        a("--in", dest="dump", required=True, help="output directory of `dump`")
        a("--seconds", type=float, default=45, help="how long to record (default 45)")
        a("--hz", type=float, default=300, help="reads per second and table (default 300)")
        a("--states", help="judge states recorded earlier instead of the live client (one spec)")
        a("--close-ms", type=float, default=8, help="a change counts as closely watched if no unread gap was longer (default 8)")
        a("--lune", help="path to the lune executable")
    if name == "functions_calibrate":
        a("--chunks", required=True, help="directory of .luac chunks carved from the same client version")
    elif name in ("functions_list", "functions_decompile"):
        a("--module", help="only scripts whose path contains this component, e.g. Inventory")
        a("--function", help="only functions with this name")
    if name == "functions_decompile":
        a("--opcodes", required=True, help="opcodes.json from `functions calibrate`")
    if name == "scan_chunks":
        a("--min-version", type=int); a("--max-version", type=int); a("--min-idents", type=int)
    elif name == "carve":
        a("--addr", help="address (0x...); omit to scan chunks"); a("--size", type=int)
        a("--chunk", action="store_true", help="treat addr as a bytecode chunk start")
    elif name == "decompile":
        a("file", nargs="?", help="one bytecode file: print its source instead of working through a directory")
        a("--input", help="chunks directory (default OUT/chunks)")
        a("--limit", type=int, help="decompile only the first N chunks")
        a("--check", action="store_true", help="compile the source again and compare what both versions do, function by "
                                               "function (needs lune; results in OUT/check.json)")
        a("--lune", help="path to the lune executable, for --check")
        a("--no-abort", action="store_true", help="do not stop when the first 50 all fail identically")
        g = p.add_mutually_exclusive_group()
        g.add_argument("--encoded", dest="mode", action="store_const", const="encoded", help="force encoded bytecode (-e)")
        g.add_argument("--raw", dest="mode", action="store_const", const="raw", help="force raw bytecode")
    elif name == "classify":
        a("--markers", help="JSON file {bucket: [strings]}")
    elif name == "assets":
        a("--tag", action="append", help="block tag to harvest (repeatable)")
        a("--json-key", help="harvest JSON templates containing this key")
        a("--census", action="store_true"); a("--max-block", type=int)
        a("--ids", action="store_true", help="list every asset id with its table, sheet position and script uses (OUT/assets.jsonl)")
        a("--scripts", help="scripts directory of an earlier `dump`, to find uses in source")
    elif name == "calibrate":
        a("--truth-file", help="file of known strings, one per line"); a("--sample", type=int)
        a("--truth-from-chunks", help="chunks.jsonl (or its dir) from `scan chunks`: bytecode string tables as ground truth")
        a("--min-truth-hit", type=float, help="required ground-truth hit ratio (default 0.5)")
    elif name == "graph_strings":
        a("--names-file"); a("--limit", type=int)
    elif name == "graph_tables":
        a("--keys", help="comma-separated key names")
        a("--where", action="append", help="key=value filter (repeatable)")
    elif name == "graph_instances":
        a("--discover", action="store_true"); a("--min-count", type=int); a("--keys")
        a("--max-tables", type=int, help="cap the header scan (default: whole heap; a cap warns)")
    elif name == "discover_live":
        a("--graph", help="graph dir (or a dir containing graph/) with classes.json + tables/*.jsonl (default --out)")
        a("--duration", type=float, help="seconds of sampling (default 30)")
        a("--hz", type=float, help="round-robin passes per second, upper bound (default 10)")
        a("--per-class", type=int, help="instances sampled per class (default 4)")
        a("--max-classes", type=int, help="only the M classes with the most instances (default all)")
        a("--chunks", help="chunks dir or chunks.jsonl: label each class game/engine/unknown (report only)")
        a("--raw", action="store_true", help="also write per-class raw samples to OUT/raw/<class>.jsonl")
    elif name == "sample":
        a("--table", help="table address (hex)")
        a("--from-graph", help="graph tables/instances jsonl (or graph dir with --class) to pick tables from")
        a("--class", dest="klass", help="class id (with --from-graph DIR)")
        a("--where", action="append", help="key=value filter on --from-graph rows (repeatable)")
        a("--limit", type=int, help="max tables taken from --from-graph")
        a("--fields", "--field", dest="fields", nargs="+", action="extend", help="NAME[=KEY] ...")
        a("--hz", type=float); a("--duration", type=float); a("--until", help="stop field")
        a("--elapsed-field"); a("--stall-limit", type=int)
    elif name == "track":
        a("--class-keys", help="comma-separated key names that identify the class (fields/static keys are added)")
        a("--fields", "--field", dest="fields", nargs="+", action="extend", help="NAME[=KEY] ... sampled per life")
        a("--static", nargs="+", action="extend", help="NAME[=KEY] ... read at life start/end into the header")
        a("--origin-static", help="name of the --static field whose value becomes the trace header origin (default: none)")
        a("--elapsed-field", help="one of --fields; its movement starts a life, reset/stall ends it")
        a("--duration", type=float, help="seconds of tracking (after the initial full scan)")
        a("--hz", type=float); a("--min-samples", type=int, help="drop lives shorter than this (default 10)")
        a("--stall-time", type=float, help="end a life when elapsed is flat this long (default 0.15 s)")
        a("--hot-every", type=float, help="seconds between hot-region scans (default 1; 0 = off)")
        a("--full-every", type=float, help="seconds between full rescans (default 60; 0 = off)")
        a("--class-size", type=int, help="total number of keys of the class (tightens the lsizenode filter)")
        a("--lsz-extra", type=int, help="lsizenode values tried above the minimum (default 2 with --class-size, else 6)")
        a("--prefix", help="trace file name prefix (default trace)")
    elif name == "fit":
        a("--trace"); a("--pos-field"); a("--t-field")
        a("--model", choices=["auto", "linear", "sine"]); a("--speed", type=float)
        a("--origin", nargs="+", help="x,y or x,y,z (comma or space separated)")
        a("--axes", help="two component indices, default 0,1")
        a("--x-field"); a("--y-field"); a("--z-field")
        a("--freq-range", help="LO,HI in Hz"); a("--no-robust", action="store_true")
    elif name == "verify":
        a("--cases", help="case JSON file or directory"); a("--port-cmd", help="command string")
        a("--cwd"); a("--mutate", action="store_true"); a("--frame", type=float); a("--spec-file")
        a("--allow-insample", action="store_true", help="run non-held-out cases, labelled in-sample")
    elif name == "cases_build":
        a("--traces", help="directory of trace jsonl, or a legacy capture json")
        a("--heldout-frac", type=float); a("--seed", type=int); a("--k", type=float)
        a("--pos-field"); a("--t-field"); a("--x-field"); a("--y-field"); a("--z-field")
        a("--axes"); a("--origin", nargs="+"); a("--freq-range", help="LO,HI in Hz")
        a("--input-static", nargs="+", action="extend", help="header static field(s) passed to the port per case as inputs (read from memory at spawn)")
        a("--angle-from", help="header static field holding the heading (angle in rad or a vector); per-case input, spec keeps only angle_offset")
        a("--trim-ends", type=int, help="drop N first and last samples of every life (train and held-out)")
        a("--regular-tol", type=float, help="keep samples whose adjacent time steps are within R (relative) of the life's median step")
    elif name == "engine_ruler":
        a("classes", nargs="+", help="engine classes to measure, e.g. Frame TextLabel Sound")
        a("--reflect", required=True, help="reflect.json written by `engine reflect`")
        a("--meshes", nargs="+", metavar="ID", help="mesh asset ids for the MeshPart markers (a dozen of the game's own)")
        a("--keep", action="store_true", help="leave the marker objects in the Studio place")
        p.set_defaults(name="RobloxStudioBeta.exe")
    elif name == "engine_held":
        a("files", nargs="*", help="parts of recovered script paths; all scripts and loaded modules when left out")
        a("--dump", required=True, help="folder written by `dump` for the same source")
        a("--index", required=True, help="object list written by `engine export`")
        a("--returned", nargs="*", default=[], metavar="SCRIPT=VALUE",
          help="keys under which the game keeps a ModuleScript and, in the same table, what it returned")
    elif name == "engine_export":
        a("roots", nargs="+", help="dotted ends of the paths to export, e.g. PlayerGui.HudScreenGui Lighting")
        a("--layout", required=True, help="property places written by `engine ruler`")
        a("--index", help="object list with class names: read if the file exists, else made and saved there")
        a("--offsets", help="engine/layout.json from `engine calibrate`, needed to make the object list")
        a("--names", help="for a snapshot: an object list made from a live client of the same build, for its class names")
        a("--held", help="held.json: also write ModuleScripts, each returning what the recorded one did")
        a("--blank", nargs="*", default=[], metavar="ROOT", help="leave the texts under these empty (chat, player lists)")
        a("--anchor", action="store_true", help="write every part as anchored")
    elif name == "engine_rebuild":
        a("scripts", help="recovered scripts of one container, e.g. DUMP/scripts/ReplicatedFirst")
        a("--held", required=True, help="held.json written by `engine held`")
        a("--index", required=True, help="object list written by `engine export`")
        a("--layout", required=True, help="property places written by `engine ruler`")
        a("--ours", help="json of values that replace recorded ones: {files: {MODULE: {NAME: value}}}")
    elif name == "engine_audit":
        a("--held", required=True, help="held.json written by `engine held`")
        a("--top", type=int, default=30, help="how many tables to list (30)")
        a("--cache", help="path of the game loader's list of modules, as held.json names it, e.g. Loader.luau:captured_25_0._cache")
        a("--field", help="count a module as started only if its entry has this key")
        a("--loaded", help="file with the rebuild's answer to the LOADED probe, one name per line")
    elif name == "engine_assets":
        a("folder", help="folder with exported .rbxmx files")
        a("--sample", type=int, help="ask only N ids of each kind")
    elif name == "engine_play":
        from .playtest import HELP
        a("steps", nargs="+", help=HELP)
        a("--timeout", type=float, default=90.0, help="seconds one step may take (90)")
    elif name == "cases_import-capture":
        a("file", help="legacy capture json"); a("--pos-field"); a("--t-field")


HANDLERS = {
    "probe": None, "peek": None,
    "containers": ("bytecode.containers", "cli_containers"),
    "dump": ("bytecode.dump", "cli_dump"),
    "search": ("search", "cli_search"),
    "check": ("check", "cli_check"),
    "map": ("worldmap.cli", "cli_map"),
    "functions_calibrate": ("bytecode.live", "cli_functions_calibrate"),
    "functions_list": ("bytecode.live", "cli_functions_list"),
    "functions_decompile": ("bytecode.live", "cli_functions_decompile"),
    "snapshot": ("proc.source", "cli_snapshot"),
    "watch": ("places.watch", "cli_watch"),
    "places_brief": ("places.brief", "cli_brief"),
    "places_combine": ("places.combine", "cli_combine"),
    "places_candidates": ("places.discover", "cli_candidates"),
    "scan_chunks": ("bytecode.chunks", "cli_scan_chunks"),
    "carve": ("bytecode.chunks", "cli_carve"),
    "decompile": ("bytecode.decompile", "cli_decompile"),
    "classify": ("bytecode.classify", "cli_classify"),
    "assets": ("assets.carve", "cli_assets"),
    "calibrate": ("graph.layout", "cli_calibrate"),
    "engine_calibrate": ("engine.calibrate", "cli_engine_calibrate"),
    "engine_tree": ("engine.tree", "cli_engine_tree"),
    "engine_sample": ("engine.sample", "cli_engine_sample"),
    "engine_reflect": ("engine.reflect", "cli_engine_reflect"),
    "engine_ruler": ("engine.ruler", "cli_engine_ruler"),
    "engine_rebuild": ("worldmap.rebuild", "cli_engine_rebuild"),
    "engine_audit": ("worldmap.audit", "cli_engine_audit"),
    "engine_scaffold": ("worldmap.scaffold", "cli_engine_scaffold"),
    "engine_assets": ("worldmap.assetcheck", "cli_engine_assets"),
    "engine_play": ("playtest", "cli_engine_play"),
    "engine_held": ("worldmap.held", "cli_engine_held"),
    "engine_export": ("worldmap.instances", "cli_engine_export"),
    "graph_strings": ("graph.strings", "cli_graph_strings"),
    "graph_tables": ("graph.tables", "cli_graph_tables"),
    "graph_instances": ("graph.instances", "cli_graph_instances"),
    "discover_live": ("trace.live", "cli_discover_live"),
    "sample": ("trace.sample", "cli_sample"),
    "track": ("trace.track", "cli_track"),
    "fit": ("trace.fit", "cli_fit"),
    "verify": ("verify.runner_contract", "cli_verify"),
    "cases_build": ("verify.build", "cli_cases_build"),
    "cases_import-capture": ("verify.build", "cli_cases_import_capture"),
    "drive_schedule": ("drive.cli", "cli_drive_schedule"),
    "drive_run": ("drive.cli", "cli_drive_run"),
    "drive_record": ("drive.cli", "cli_drive_record"),
    "drive_press": ("drive.press", "cli_drive_press"),
    "drive_release": ("drive.cli", "cli_drive_release"),
}


def _cmd_probe(args) -> int:
    from .proc import probe
    if args.source:
        print("error: probe looks at a running process; --source is not used", file=sys.stderr)
        return 2
    r = probe.probe(args.name, args.pid)
    if args.json:
        print(json.dumps(r, indent=2))
    else:
        print(probe.format_report(r))
    return 0 if r["found"] else 1


def hexdump(data: bytes, base: int) -> str:
    rows = []
    for i in range(0, len(data), 16):
        c = data[i:i + 16]
        hx = " ".join(f"{b:02x}" for b in c).ljust(47)
        asc = "".join(chr(b) if 32 <= b < 127 else "." for b in c)
        rows.append(f"{base + i:016x}  {hx}  {asc}")
    return "\n".join(rows)


def _cmd_peek(args) -> int:
    from .proc.mem import carve_bytes
    from .proc.source import open_source
    try:
        src = open_source(args.pid, args.name, args.source)
    except (LookupError, OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    addr = int(args.addr, 0)
    data = carve_bytes(src, addr, args.len) if args.zero_fill else src.read(addr, args.len)
    if data is None:
        print(f"error: cannot read {args.len} bytes at 0x{addr:x}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"addr": hex(addr), "len": len(data), "hex": data.hex()}))
    else:
        print(hexdump(data, addr))
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="reblox",
                                 description="Read-only external observation of a Roblox client.")
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd", metavar="COMMAND")
    groups: dict[str, argparse._SubParsersAction] = {}
    for path, helptext in COMMANDS:
        if len(path) == 1:
            p = sub.add_parser(path[0], help=helptext, description=helptext)
        else:
            if path[0] not in groups:
                gp = sub.add_parser(path[0], help=f"{path[0]} commands")
                groups[path[0]] = gp.add_subparsers(dest="sub", metavar="SUBCOMMAND", required=True)
            p = groups[path[0]].add_parser(path[1], help=helptext, description=helptext)
        _common(p, out_is_file=path[0] in ("sample", "fit") or path in (("snapshot",), ("drive", "schedule"), ("drive", "run"), ("engine", "ruler")))
        name = "_".join(path)
        if name == "probe":
            p.set_defaults(func=_cmd_probe)
        elif name == "peek":
            p.add_argument("--addr", required=True, help="address (0x... or decimal)")
            p.add_argument("--len", type=int, required=True, help="byte count")
            p.add_argument("--zero-fill", action="store_true", help="zero-fill unreadable chunks instead of failing")
            p.set_defaults(func=_cmd_peek)
        elif name == "snapshot":
            p.add_argument("--all", action="store_true", help="include mapped and image memory, not only private")
            p.add_argument("--log", help="client log naming the world (default: the one this process writes)")
            p.set_defaults(func=_lazy(*HANDLERS[name]))
        else:
            _extras(name, p)
            p.set_defaults(func=_lazy(*HANDLERS[name]))
    for package in PACKAGES:
        importlib.import_module(f"reblox.{package}.cli").register(sub)
    return ap


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # game names need not fit the code page of a pipe
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    ap = build_parser()
    args = ap.parse_args(argv)
    if not getattr(args, "func", None):
        ap.print_help()
        return 2
    try:
        return args.func(args)
    except BrokenPipeError:
        # stdout closed early (e.g. piped into `head`); not an error of ours.
        try:
            sys.stdout = open(os.devnull, "w")
        except OSError:
            pass
        return 0
    except KeyboardInterrupt:
        print("stopped", file=sys.stderr)
        return 130
    except (OSError, LookupError, ValueError, RuntimeError) as e:
        # what the code raises with a message for the user; a KeyError or RecursionError is a mistake of ours
        if os.environ.get("REBLOX_DEBUG") or isinstance(e, (KeyError, IndexError, RecursionError, NotImplementedError)):
            raise
        print(f"error: {_told(e)}", file=sys.stderr)
        return 1


def _told(e: Exception) -> str:
    if isinstance(e, OSError) and e.strerror and e.filename:
        return f"{e.strerror}: {e.filename}"
    return str(e) or type(e).__name__


if __name__ == "__main__":
    sys.exit(main())
