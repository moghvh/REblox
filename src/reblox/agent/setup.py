"""Register the MCP server and the skill with coding agents found on this computer.

Every change is planned first and only written with --apply. A file that exists is copied beside itself before
it changes, other entries are kept, and running it again changes nothing."""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import time
import tomllib

NAME = "reblox"
CLIENTS = ("claude", "cursor", "codex")
SKILL = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "skills", NAME, "SKILL.md"))
# our own section of a Codex config, with any sub-table of it
_OURS = re.compile(r"""^\s*\[\s*mcp_servers\s*\.\s*(?:reblox|"reblox"|'reblox')\s*(?:\.[^\]]*)?\]""")


def paths(client: str, home: str | None = None) -> tuple[str, str]:
    """(config file, installed skill file). The clients' own directory variables count unless `home` is given."""
    env = {} if home else os.environ
    home = home or os.path.expanduser("~")
    if client == "claude":
        root = env.get("CLAUDE_CONFIG_DIR")
        config = os.path.join(root or home, ".claude.json")
        skills = os.path.join(root or os.path.join(home, ".claude"), "skills")
    elif client == "cursor":
        config = os.path.join(home, ".cursor", "mcp.json")
        skills = os.path.join(home, ".cursor", "skills")
    else:
        config = os.path.join(env.get("CODEX_HOME") or os.path.join(home, ".codex"), "config.toml")
        skills = os.path.join(home, ".agents", "skills")
    return config, os.path.join(skills, NAME, "SKILL.md")


def installed(client: str, home: str | None = None) -> bool:
    config = paths(client, home)[0]
    folder = os.path.join(home or os.path.expanduser("~"), f".{client}")
    if client == "codex":
        folder = os.path.dirname(config)
    return os.path.isfile(config) or os.path.isdir(folder) or (not home and shutil.which(client) is not None)


def entry(client: str) -> dict:
    """What gets registered. The interpreter is this one, so the package and its parts are found."""
    e = {"command": sys.executable, "args": ["-m", "reblox.mcp_server"]}
    if client == "codex":
        return {**e, "tool_timeout_sec": 900}  # its default of 60 s is shorter than a first search
    return {"type": "stdio", **e}


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8-sig", newline="") as f:
            return f.read()
    except FileNotFoundError:
        return None


def _json_config(old: str | None, ours: dict, remove: bool) -> tuple[str, str | None]:
    """(action, new file text). ValueError when the file is not what it should be."""
    data = json.loads(old) if old and old.strip() else {}
    if not isinstance(data, dict) or not isinstance(data.get("mcpServers", {}), dict):
        raise ValueError("not an object with an mcpServers object")
    have = data.get("mcpServers", {}).get(NAME)
    if remove:
        if have is None:
            return "unchanged", None
        del data["mcpServers"][NAME]
    else:
        if isinstance(have, dict) and all(have.get(k) == v for k, v in ours.items()):
            return "unchanged", None
        data.setdefault("mcpServers", {})[NAME] = {**(have if isinstance(have, dict) else {}), **ours}
    action = "remove" if remove else "update" if have is not None else "add"
    return action, json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def _toml_value(v) -> str:
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{json.dumps(k)} = {_toml_value(x)}" for k, x in v.items()) + " }"
    if isinstance(v, list):
        return "[" + ", ".join(map(_toml_value, v)) + "]"
    return json.dumps(v, ensure_ascii=False)


def _toml_block(e: dict) -> str:
    return "\n".join([f"[mcp_servers.{NAME}]", *(f"{k} = {_toml_value(v)}" for k, v in e.items())])


def _toml_config(old: str | None, ours: dict, remove: bool) -> tuple[str, str | None]:
    """Edit only our own section; the result must parse to the old data with just that entry changed."""
    old = old or ""
    data = tomllib.loads(old)
    have = data.get("mcp_servers", {}).get(NAME)
    if remove and have is None:
        return "unchanged", None
    if not remove and have is not None and all(have.get(k) == v for k, v in ours.items()):
        return "unchanged", None
    eol = "\r\n" if "\r\n" in old else "\n"
    kept, inside, at, notes = [], False, None, []
    for line in old.splitlines(keepends=True):
        if line.lstrip().startswith("["):
            kept += notes       # comments after our last setting belong to what follows
            notes = []
            inside = bool(_OURS.match(line))
            if inside and at is None:
                at = len(kept)
        if not inside:
            kept.append(line)
        elif not line.strip() or line.lstrip().startswith("#"):
            notes.append(line)
        else:
            notes = []
    kept += notes if any(n.strip() for n in notes) else []
    want = None if remove else {**(have or {}), **ours}
    head, tail = "".join(kept[:at]), "".join(kept[at:]) if at is not None else ""
    if want is not None:
        if head and not head.endswith("\n"):
            head += eol
        if head.strip() and not head.endswith(eol * 2):
            head += eol
        head += _toml_block(want).replace("\n", eol) + eol + (eol if tail else "")
    elif not tail:
        head = head.rstrip("\r\n") + eol if head.strip() else ""
    new = head + tail

    def others(d: dict) -> dict:
        servers = {k: v for k, v in d.get("mcp_servers", {}).items() if k != NAME}
        return {**{k: v for k, v in d.items() if k != "mcp_servers"}, "mcp_servers": servers}
    after = tomllib.loads(new)
    if others(after) != others(data) or after.get("mcp_servers", {}).get(NAME) != want:
        raise ValueError("this file cannot be edited safely")
    return "remove" if remove else "update" if have is not None else "add", new


def plan(client: str, home: str | None = None, remove: bool = False) -> list[dict]:
    """The changes for one client: the config file, then the skill."""
    config, skill = paths(client, home)
    config = os.path.realpath(config)
    ours = entry(client)
    block = _toml_block(ours) if client == "codex" else json.dumps({"mcpServers": {NAME: ours}})
    steps = []
    step = {"client": client, "file": config, "what": f"MCP server {NAME}" if remove else block}
    try:
        edit = _toml_config if client == "codex" else _json_config
        step["action"], step["new"] = edit(_read(config), ours, remove)
    except (OSError, ValueError, TypeError) as e:  # decode errors are ValueError
        step.update(action="error", new=None, what=f"{type(e).__name__}: {e}; edit it by hand: {block}")
    steps.append(step)
    source, have = _read(SKILL), _read(skill)
    step = {"client": client, "file": skill, "what": f"skill {NAME}", "new": None, "action": "unchanged"}
    linked = have is not None and source is not None and os.path.samefile(skill, SKILL)
    if remove:
        if have is not None and not linked:
            step.update(action="remove", delete=True, changed=have != source)
    elif source is None:
        step.update(action="error", what=f"no {SKILL}: install from a checkout with `pip install -e .`")
    elif have != source:
        step.update(action="add" if have is None else "update", new=source)
    steps.append(step)
    return steps


def _backup(path: str) -> str:
    stem = f"{path}.bak-{time.strftime('%Y%m%d-%H%M%S')}"
    target, n = stem, 1
    while os.path.exists(target):
        target, n = f"{stem}-{n}", n + 1
    shutil.copy2(path, target)
    return target


def apply(step: dict) -> None:
    """Carry out one planned change."""
    path = step["file"]
    if step["action"] in ("unchanged", "error"):
        return
    if step.get("delete"):
        if step["changed"]:  # edited by hand since it was installed
            step["backup"] = _backup(path)
        os.remove(path)
        try:
            os.rmdir(os.path.dirname(path))
        except OSError:
            pass  # something else is in there
        return
    if os.path.exists(path):
        step["backup"] = _backup(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".part", "w", encoding="utf-8", newline="") as f:
        f.write(step["new"])
    os.replace(path + ".part", path)


def catalog() -> str:
    """The MCP tools as a table, read from the server itself."""
    from ..mcp_server import mcp
    rows = ["| Tool | What it does |", "|---|---|"]
    for t in asyncio.run(mcp.list_tools()):
        first = " ".join((t.description or "").split())
        first = re.split(r"(?<=[.!?])\s", first, maxsplit=1)[0]
        rows.append(f"| `{t.name}` | {first.replace('|', '/')} |")
    return "\n".join(rows)


def cli_setup(args) -> int:
    if args.catalog:
        print(catalog())
        return 0
    home = os.path.abspath(args.home) if args.home else None
    clients = list(dict.fromkeys(args.client or [c for c in CLIENTS if installed(c, home)]))
    if not clients:
        print(f"error: no coding agent found; name one with --client {'|'.join(CLIENTS)}", file=sys.stderr)
        return 1
    steps = [s for c in clients for s in plan(c, home, args.remove)]
    if args.apply:
        for s in steps:
            try:
                apply(s)
            except OSError as e:
                s.update(action="error", what=f"{type(e).__name__}: {e}")
    for s in steps:
        s.pop("new", None)
    bad = any(s["action"] == "error" for s in steps)
    if args.json:
        print(json.dumps({"applied": args.apply, "clients": clients, "steps": steps}, indent=2))
        return 1 if bad else 0
    for s in steps:
        print(f"{s['client']}: {s['action']:9} {s['file']}")
        if s["action"] != "unchanged":
            print("    " + s["what"].replace("\n", "\n    "))
        if s.get("backup"):
            print(f"    backup: {s['backup']}")
    if not all(s["action"] == "unchanged" for s in steps):
        if not args.apply:
            print("Nothing was written. Add --apply to make these changes.")
        else:
            print("Restart the agent so it reads the change.")
    mcp_missing = not args.remove and _lacks("mcp")
    if mcp_missing:
        print("note: the `mcp` package is missing; run `pip install -e .[mcp]` or the server cannot start")
    return 1 if bad else 0


def _lacks(module: str) -> bool:
    from importlib.util import find_spec
    return find_spec(module) is None
