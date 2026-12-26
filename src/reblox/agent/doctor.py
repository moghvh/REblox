"""Readiness: what each part of the workflow needs, whether it is there and how to get it.

Looks at files, processes, sizes and the client's log. No memory is read, and nothing but the place id
leaves the log."""
from __future__ import annotations

import json
import os
import shutil
import sys
from importlib.util import find_spec

GIB = 1 << 30
GUESS = 4 * GIB     # size taken for a capture when no client runs to be asked; measured ones were several GB
DISK_SPARE = 5 * GIB  # what `dump` and `watch` leave free
RAM_SPARE = 3 * GIB   # what `watch` leaves free beside a copy of the client


def _item(name: str, ok: bool, needed_for: str, detail: str = "", fix: str = "", required: bool = True) -> dict:
    return {"name": name, "status": "ok" if ok else "missing", "needed_for": needed_for, "detail": detail,
            "fix": "" if ok else fix, "required": required}


def _client() -> tuple[list[dict], int | None]:
    """The client and its world; second value: bytes a capture of it would take, when it can be asked."""
    from ..places import logfile
    from ..proc import probe
    need = place = None
    detail, ok = "not running", False
    fix = "start Roblox and join the game"
    if sys.platform == "win32":
        pids = probe.find_pids()
        if len(pids) > 1:
            detail, fix = f"{len(pids)} client processes", "leave one open, or give `capture` the --pid of one"
        elif pids:
            try:
                from ..proc.source import MEM_PRIVATE, LiveProcess
                src = LiveProcess(pids[0])
                need = sum(r[1] for r in src.regions() if r[3] == MEM_PRIVATE)
                ok, detail = True, f"pid {pids[0]}, {need / GIB:.1f} GiB private memory"
                log = logfile.find_log(src.started())
                if log:
                    world = logfile.current(logfile.parse(logfile.tail(log)[0]))
                    place = world.place if world else None
            except OSError as e:
                detail, fix = f"pid {pids[0]} cannot be read: {e}", "run as the same user as the client"
    return [_item("client", ok, "capture and every live read", detail, fix),
            _item("game", place is not None, "capture", f"place {place}" if place else "no join seen in the client's log",
                  "join the game and wait until it has loaded")], need


def _tools() -> list[dict]:
    from ..check import find_lune
    from ..proc import probe
    from ..studio import SERVER
    rokit = os.path.expanduser("~/.rokit/bin/rojo.exe")
    rojo = shutil.which("rojo") or (rokit if os.path.isfile(rokit) else None)
    lune = find_lune()
    studio = bool(probe.find_pids("RobloxStudioBeta.exe")) if sys.platform == "win32" else False
    bat = os.path.isfile(os.path.expandvars(SERVER))
    return [
        _item("studio", studio, "rebuild and compare", "running" if studio else "not running",
              "open your own place in Roblox Studio", required=False),
        _item("studio_mcp", bat, "rebuild and compare (engine play)", "installed, not contacted" if bat else "no mcp.bat",
              "update Roblox Studio and turn on its MCP server", required=False),
        _item("rojo", bool(rojo), "rebuild", rojo or "", "install rojo (for example with rokit)", required=False),
        _item("lune", bool(lune), "check, compare", lune or "", "install lune (for example with rokit)",
              required=False),
    ]


def _room(need: int | None) -> list[dict]:
    from ..places.watch import free_ram
    size = need or GUESS
    basis = "the running client" if need else "an assumed client size"
    disk = shutil.disk_usage(os.getcwd()).free
    out = [_item("disk", disk >= size + DISK_SPARE, "capture",
                 f"{disk / GIB:.1f} GiB free here, {(size + DISK_SPARE) / GIB:.1f} needed ({basis} plus 5 spare)",
                 "free space, or keep the project on another disk")]
    if sys.platform == "win32":
        ram = free_ram()
        out.append(_item("ram", ram >= size + RAM_SPARE, "catching short visits (capture still works, slower)",
                         f"{ram / GIB:.1f} GiB free, {(size + RAM_SPARE) / GIB:.1f} wanted ({basis} plus 3)",
                         "close other programs", required=False))
    return out


def checks() -> list[dict]:
    py = sys.version_info
    items = [_item("python", py >= (3, 11), "everything", f"{py.major}.{py.minor}.{py.micro}", "install Python 3.11+"),
             _item("windows", sys.platform == "win32", "reading a live client", sys.platform, "use Windows")]
    for module, need, required, fix in (
            ("numpy", "everything", True, "pip install -e ."), ("zstandard", "everything", True, "pip install -e ."),
            ("mcp", "the MCP server and driving Studio", False, "pip install -e .[mcp]"),
            ("psutil", "faster process lookup (optional)", False, "pip install -e .[probe]")):
        items.append(_item(module, find_spec(module) is not None, need, "", fix, required))
    client, need = _client()
    return items + client + _tools() + _room(need)


def cli_doctor(args) -> int:
    items = checks()
    ready = all(i["status"] == "ok" for i in items if i["required"])
    home = os.path.expanduser("~")
    for i in items:
        i["detail"] = i["detail"].replace(home, "~")  # the account name is nobody's business
    if args.json:
        print(json.dumps({"ready_to_capture": ready, "checks": items}))
    else:
        for i in items:
            print(f"{i['status']:7} {i['name']:11} {i['detail']}")
            if i["status"] != "ok":
                print(f"        needed for: {i['needed_for']}\n        fix: {i['fix']}")
        print("ready to capture" if ready else "not ready to capture")
    return 0 if ready else 1
