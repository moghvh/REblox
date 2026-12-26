"""Checks of the running place: a throwaway copy of the rebuild in a Studio this command starts itself and closes
again, so no place that is already open is touched."""
from __future__ import annotations

import collections
import glob
import json
import os
import re
import secrets
import subprocess
import time

from . import load
from .static import block, gap, unknown
from ..engine.ruler import MAPS, UPLOADS

STARTUP = 150.0
ASSETS_ASKED = 200    # ids per kind that Roblox is asked for


def studio_exe() -> str:
    found = glob.glob(os.path.expandvars(r"%LOCALAPPDATA%\Roblox\Versions\*\RobloxStudioBeta.exe"))
    if not found:
        raise RuntimeError("Roblox Studio is not installed")
    return max(found, key=os.path.getmtime)


def _call(steps, timeout: float = 120.0):
    from .. import studio
    return studio.run(steps, timeout)


def _studios() -> list[str]:
    [(_, bad, texts)] = _call([("list_roblox_studios", {})])
    if bad:
        raise RuntimeError("Studio's MCP server did not answer: " + " ".join(texts)[:200])
    return [s["id"] for s in json.loads(texts[0]).get("studios", [])]


def instrumented(place: str, out: str, token: str) -> int:
    """The copy to run; how many scripts of the place were marked."""
    r = subprocess.run([load.lune(), "run", os.path.join(load.HERE, "instrument.luau"), os.path.abspath(place), out,
                        token, ",".join(sorted(UPLOADS)), ",".join(sorted(MAPS))], capture_output=True, text=True, errors="replace", timeout=300)
    if r.returncode or not os.path.isfile(out):
        raise RuntimeError("cannot copy the place for the test run: " + (r.stderr or r.stdout)[-300:])
    return int(r.stdout.split()[-1])


def probe_code(side: str, points) -> str:
    with open(os.path.join(load.HERE, "probe.luau"), encoding="utf-8") as f:
        return f.read().replace("@SIDE@", side).replace("@POINTS@", json.dumps(points))


def answer(texts: list[str]) -> dict:
    text = "\n".join(texts)
    if "rea-probe " not in text:
        raise RuntimeError("the probe did not answer: " + text[:300])
    value, _end = json.JSONDecoder().raw_decode(text[text.index("rea-probe ") + 10:].lstrip())
    return value


def run(place: str, points: list, tmp: str, wait: float = 20.0, assets: dict | None = None, say=lambda m: None) -> dict:
    """{"server": ..., "client": ..., "names": [...], "assets": ...} from a test run of `place`; `assets`
    {kind: ids} are asked for in the same Studio."""
    from ..playtest import WHO, names_in
    from ..worldmap import assetcheck
    token = secrets.token_hex(8)
    copy = os.path.join(tmp, "compare_copy.rbxl")
    marked = instrumented(place, copy, token)
    before = set(_studios())
    say("starting Studio on a copy of the place")
    proc = subprocess.Popen([studio_exe(), copy])
    try:
        sid, until = None, time.monotonic() + STARTUP
        mine = 'return tostring(workspace:GetAttribute("ReaCompare"))'
        while sid is None:
            if time.monotonic() > until or proc.poll() is not None:
                raise RuntimeError("the Studio started for the test did not connect (is Studio's MCP server on in "
                                   "Assistant settings, and is this user signed in?)")
            time.sleep(5)
            for new in set(_studios()) - before:
                [(_, bad, texts)] = _call([("execute_luau", {"studio_id": new, "datamodel_type": "Edit",
                                                             "code": mine})])
                if not bad and token in "".join(texts):
                    sid = new
        lua = lambda side, code: ("execute_luau", {"studio_id": sid, "datamodel_type": side, "code": code})
        served = {}
        for kind, ids in sorted((assets or {}).items()):
            asked = assetcheck.sample(ids, ASSETS_ASKED)
            say(f"asking Roblox for {len(asked)} of {len(ids)} {kind} ids")
            steps = [lua("Edit", assetcheck.code(kind, [*asked[at:at + assetcheck.CALL], *assetcheck.MADE_UP]))
                     for at in range(0, len(asked), assetcheck.CALL)]
            answers: dict = {}
            for _tool, bad, texts in _call(steps, 180):
                if not bad:
                    answers.update(assetcheck.parse("\n".join(texts)))
            control = [answers.pop(i, ("NoAnswer", ""))[0] for i in assetcheck.MADE_UP]
            proves = "Success" not in control
            served[kind] = {"of": len(ids), "asked": len(asked) if proves else 0,
                            "failed": sorted(i for i, a in answers.items() if a[0] == "Failure") if proves else [],
                            "loaded": sum(a[0] == "Success" for a in answers.values()) if proves else 0}
        say("playing")
        results = _call([("start_stop_play", {"studio_id": sid, "is_start": True}), ("sleep", wait),
                         lua("Client", WHO), lua("Server", probe_code("server", points)),
                         lua("Client", probe_code("client", [])),
                         ("start_stop_play", {"studio_id": sid, "is_start": False})], 180)
        who, server, client = results[1], results[2], results[3]
        out = {"names": names_in([who]), "assets": served, "marked": marked}
        for key, (_tool, bad, texts) in (("server", server), ("client", client)):
            if bad:
                raise RuntimeError(f"the {key} probe failed: " + " ".join(texts)[:300])
            out[key] = answer(texts)
        return out
    finally:
        proc.terminate()  # our own process only
        try:
            proc.wait(30)
        except subprocess.TimeoutExpired:
            proc.kill()


_WHERE = re.compile(r"^([^\n:]{1,200}?):(\d+):\s*(.*)$", re.S)


def grouped(log) -> list[dict]:
    """Errors and warnings by script and cause, most frequent first. Numbers in a message do not make a new cause."""
    seen: dict = {}
    for kind, text in log:
        m = _WHERE.match(text)
        script, line, cause = (m[1], m[2], m[3]) if m else ("", "", text)
        key = (kind, script, re.sub(r"\d+", "N", cause))
        got = seen.setdefault(key, {"kind": kind.removeprefix("Message").lower(), "script": script, "line": line,
                                    "cause": cause[:200], "count": 0})
        got["count"] += 1
    return sorted(seen.values(), key=lambda g: (g["kind"] != "error", -g["count"]))


def judge(got: dict, point_names: list[str]) -> tuple[dict, list[dict]]:
    """The probe's answers as check blocks and gaps."""
    server, client = got["server"], got["client"]
    checks, gaps = {}, []

    for kind, a in (got.get("assets") or {}).items():
        name = f"served_{kind}"
        if not a["asked"]:
            checks[name] = unknown("made-up ids load too, or Studio gave no answer", a["of"])
            continue
        checks[name] = block(a["of"], a["asked"], a["loaded"], len(a["failed"]), a["of"] - a["loaded"]
                             - len(a["failed"]), a["failed"], note=f"{a['asked']} of {a['of']} ids asked")
        if a["failed"]:
            gaps.append(gap("assets", len(a["failed"]), a["asked"], f"{len(a['failed'])} of {a['asked']} {kind} ids "
                            "asked are not served to you by Roblox", a["failed"]))

    logs = grouped(server.get("log", []) + client.get("log", []))
    errors = [g for g in logs if g["kind"] == "error"]
    text = [f"{g['script'] or '?'}: {g['cause']} (x{g['count']})" for g in errors]
    lost = server.get("log_dropped", 0) + client.get("log_dropped", 0)
    checks["run_log"] = block(rebuilt=len(logs), wrong=len(errors), unknown=lost, examples=text, groups=logs[:60],
                              not_kept=lost, roblox_own=server.get("log_own_count", 0) + client.get("log_own_count", 0),
                              roblox_own_examples=(server.get("log_own") or [])[:6] + (client.get("log_own") or [])[:6])
    if errors:
        gaps.append(gap("running", len(errors), len(errors), f"{len(errors)} different errors while running "
                        f"({sum(g['count'] for g in errors)} messages)", text))

    total = got.get("marked", 0)
    # [id given by instrument.luau, path] of each running script: clones share the id
    started = dict((server.get("started") or []) + (client.get("started") or []))
    checks["run_scripts"] = block(total, max(server.get("scripts", 0), client.get("scripts", 0)), len(started),
                                  examples=sorted(started.values()), note="scripts of the place that started or were "
                                  "required (the server's and client's own lists, up to what they can see); a module "
                                  "nobody asked for is not a fault by itself")
    if total and not started:
        gaps.append(gap("running", total, total, "no script of the place started at all"))

    ground = server.get("ground") or []
    bad = [f"{name}: {what}" for name, what in zip(point_names, ground) if what != "ground"]
    if ground:
        checks["run_ground"] = block(len(ground), right=len(ground) - len(bad), wrong=len(bad), examples=bad)
        if bad:
            gaps.append(gap("ground", len(bad), len(ground), f"{len(bad)} of {len(ground)} captured positions have "
                            "no visible ground in the running place", bad))
    else:
        checks["run_ground"] = unknown("no captured positions to stand on")

    c = client.get("character")
    if not c:
        checks["run_character"] = unknown("no character was made (the place may not load one)", 1)
    else:
        falls = c["fell"] > 8 and c.get("floor") in (None, "Air") or not c["below"] and not c["anchored"]
        checks["run_character"] = block(1, 1, int(not falls), int(falls), detail=c)
        if falls:
            gaps.append(gap("ground", 1, 1, f"the character does not stand: fell {c['fell']:.1f} studs in 2 s, "
                            f"floor {c.get('floor')}"))

    screens = client.get("screens") or []
    checks["run_screens"] = block(rebuilt=len(screens), examples=[n for n, v in screens if v],
                                  visible=sum(v for _, v in screens), unknown=len(screens),
                                  reason="which screens should be visible is not captured")

    s = client.get("sounds") or {}
    failed = list(s.get("failed") or [])
    lost = s.get("asked", 0) - s.get("loaded", 0)
    whole = s.get("of", s.get("asked", 0))
    checks["run_sounds"] = block(whole, whole, s.get("loaded", 0), lost, whole - s.get("asked", 0), failed)
    if lost:
        gaps.append(gap("sounds", lost, s["asked"], f"{lost} of {s['asked']} sounds do not load", failed))

    a = client.get("animations") or {}
    looked = a.get("playing", 0) + a.get("tried", 0)
    asked = looked - a.get("unsure", 0)
    moving = a.get("moving", 0) + a.get("tried_moving", 0)
    still = list(a.get("still") or []) + list(a.get("tried_still") or [])
    if looked:
        whole = a.get("playing_of", a.get("playing", 0)) + a.get("tried_of", a.get("tried", 0))
        checks["run_animations"] = block(whole, whole, moving, asked - moving, whole - asked, still, detail={
            k: a.get(k) for k in ("rigs", "playing_of", "playing", "moving", "tried_of", "tried", "tried_moving",
                                  "unsure")})
        if asked > moving:
            gaps.append(gap("animations", asked - moving, asked, f"{asked - moving} of {asked} animations tried or "
                            "playing move no joint", still))
    else:
        checks["run_animations"] = unknown(f"{a.get('rigs', 0)} rigs, none playing or naming an animation")

    r = server.get("remotes") or {}
    waiting = r.get("unhandled") or {}
    waiting = waiting if isinstance(waiting, dict) else {}
    lines = [f"{k} (x{v})" for k, v in waiting.items()]
    checks["run_remotes"] = block(rebuilt=r.get("events", 0), wrong=len(waiting), unknown=r.get(
        "functions_not_checked", 0), examples=lines, note="events the client had fired that nothing listened to; "
        "remote functions cannot be checked")
    if waiting:
        gaps.append(gap("running", len(waiting), r.get("events", 0), f"{len(waiting)} remotes fired by the client "
                        "have no handler", lines))
    return checks, gaps
