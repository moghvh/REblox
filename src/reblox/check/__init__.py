"""`check`: run recovered functions on live states and compare their answers with what the game did.

A spec (a small Luau file) names the recovered function, the live table to watch, and which of its fields the function
should predict. The recorder reads that table from outside the process; the runner replays every recorded state through the
recovered code. Nothing is fitted: a function either reproduces the next live value or it does not."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from importlib import resources

RUNNER = "runner.luau"


def find_lune(explicit: str | None = None) -> str | None:
    if explicit:
        return explicit if os.path.isfile(explicit) else None
    home = os.path.expanduser("~/.rokit/tool-storage/lune-org/lune")
    if os.path.isdir(home):
        for v in sorted(os.listdir(home), key=lambda s: [int(x) for x in re.findall(r"\d+", s)], reverse=True):
            for exe in ("lune.exe", "lune"):
                if os.path.isfile(p := os.path.join(home, v, exe)):
                    return p
    return shutil.which("lune")


def _slash(p: str) -> str:
    return os.path.abspath(p).replace("\\", "/")


def run_lune(lune: str, job: dict, out: str, timeout: float = 900, stall: float = 120) -> dict:
    """Run the Luau side on `job`, return what it wrote to `out`."""
    job_file = out + ".job"
    if os.path.exists(out):
        os.remove(out)  # an earlier run's result must not pass for this one
    with open(job_file, "w", encoding="utf-8") as f:
        json.dump(job, f)
    runner = str(resources.files(__package__) / RUNNER)
    cut = False
    try:
        p = subprocess.Popen([lune, "run", _slash(runner), _slash(job_file), _slash(out)], stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
        end = time.monotonic() + timeout
        while True:
            try:
                stdout, stderr = p.communicate(timeout=min(1, timeout))
                break
            except subprocess.TimeoutExpired:
                # Once the runner has written a result it only tries altered copies; one that stops advancing loops.
                wrote = os.path.getmtime(out) if os.path.exists(out) else None
                if time.monotonic() > end or wrote and time.time() - wrote > stall:
                    p.kill()
                    p.communicate()
                    if wrote is None:
                        raise subprocess.TimeoutExpired(p.args, timeout) from None
                    cut = True
                    break
    finally:
        os.remove(job_file)
    if not cut and p.returncode:
        raise RuntimeError((stderr or stdout).strip()[-1500:])
    with open(out, encoding="utf-8") as f:
        return json.load(f)


def describe(lune: str, spec: str, scripts: str, out: str) -> dict:
    """The declarative half of a spec."""
    d = run_lune(lune, {"scripts": _slash(scripts), "spec": _slash(spec), "describe": True}, out, 60)
    os.remove(out)
    for k in ("fields", "inputs", "predicts", "functions", "keys"):
        d[k] = d.get(k) or []
    if not d["predicts"] or not d["functions"] or not d.get("script"):
        raise ValueError("a spec needs script, functions and predicts")
    if bool(d["keys"]) == bool(d.get("root")):
        raise ValueError("a spec needs either keys or root, not both")
    d["fields"] = d["fields"] or list(d["keys"])
    if missing := [k for k in d["inputs"] + d["predicts"] if k not in d["fields"]]:
        raise ValueError(f"not among the recorded fields: {', '.join(missing)}")
    return d


def judge(lune: str, spec: str, scripts: str, states: str, out: str, captured: dict | None = None,
          others: dict | None = None, close_ms: float = 8, mutants: int = 60, timeout: float = 900,
          stall: float = 120) -> dict:
    return run_lune(lune, {"scripts": _slash(scripts), "spec": _slash(spec), "states": _slash(states),
                           "captured": captured or {}, "others": others or {}, "close_ms": close_ms,
                           "mutants": mutants}, out, timeout, stall)


def summary(r: dict) -> str:
    """Plain numbers, including the ones that weaken the result."""
    c, u, m = r["changed"], r["unchanged"], r["mutants"]
    lines = [f"{r['name']}: {c['match']}/{c['total']} changes predicted on {r['objects']} objects"
             + (f" ({c['close_match']}/{c['close_total']} of those watched closely)" if c["total"] else "")]
    if not r["states"]:
        lines.append("  NOT TESTED: nothing was recorded")
    elif not c["total"]:
        lines.append("  NOT TESTED: no watched value changed while recording")
    if r.get("unrecorded"):
        lines.append(f"  never recorded, so nothing is said about them: {', '.join(r['unrecorded'])}")
    if r.get("loosened"):
        lines.append(f"  allowed error was loosened by the spec: {r['loosened']}")
    if r.get("custom_scale"):
        lines.append("  the spec sets its own `scale`: what counts as equal is its choice")
    if c["total"]:
        lines.append(f"  equal to the last bit: {c['identical']}; errors: {c['errors']}"
                     + (f" (first: {c['first_error']})" if c.get("first_error") else ""))
        lines += [f"  control, {k}: {v['match']}/{v['total']}" for k, v in r["controls"].items()]
        left = sorted({s["line"] for s in m["survivors"] or []})
        if m["tried"] < m["planned"]:
            lines.append(f"  altered copies stopped after {m['tried']} of {m['planned']}: one did not finish in time")
        lines.append(f"  altered copies noticed: {m['caught']}/{m['tried']}"
                     + (f"; lines this recording did not exercise: {', '.join(map(str, left))}" if left else ""))
    lines.append(f"  unchanged pairs: {u['match']}/{u['total']} predicted; outside the spec's `when`: {r['not_applicable']}")
    return "\n".join(lines)


def cli_check(args) -> int:
    lune = find_lune(args.lune)
    if not lune:
        print("error: lune not found (see README)", file=sys.stderr)
        return 1
    scripts = os.path.join(args.dump, "scripts")
    if not args.out or not os.path.isdir(scripts):
        print("error: --out DIR and --in DIR (a finished dump) are required", file=sys.stderr)
        return 2
    if args.states and len(args.spec) > 1:
        print("error: --states takes one spec", file=sys.stderr)
        return 2
    os.makedirs(args.out, exist_ok=True)
    jobs, failed = [], {}
    for path in args.spec:
        stem = os.path.join(args.out, os.path.splitext(os.path.basename(path))[0])
        while any(stem == j[1] for j in jobs):
            stem += "_"
        try:
            jobs.append((path, stem, describe(lune, path, scripts, stem + ".tmp")))
        except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as e:
            failed[path] = str(e)
    known: dict[str, dict] = {}
    try:
        if not args.states and jobs:
            from ..proc.source import open_source
            from .record import record
            known = record(open_source(pid=args.pid, name=args.name, dump=args.source), jobs, args.dump,
                           args.seconds, args.hz, log=lambda m: print(m, file=sys.stderr, flush=True))
    except (LookupError, OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    results = []
    for path, stem, spec in jobs:
        k = known.get(stem, {})
        if k.get("error"):
            failed[path] = k["error"]
            continue
        try:
            r = judge(lune, path, scripts, args.states or stem + ".states.jsonl", stem + ".result.json",
                      k.get("captured"), k.get("others"), args.close_ms)
        except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as e:
            failed[path] = str(e)
            continue
        if not r["states"]:
            failed[path] = "nothing was recorded: no live table matched the spec's keys or root, or --states is empty"
            continue
        results.append(r)
    if args.json:
        for r in results:
            r.pop("misses", None)
        print(json.dumps({"results": results, "failed": failed}))
    else:
        for r in results:
            print(summary(r))
        for p, e in failed.items():
            print(f"{os.path.basename(p)}: NOT RUN: {e}")
    return 0 if results and not failed else 1
