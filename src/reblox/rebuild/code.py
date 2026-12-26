"""The recovered source of every script in the tree, matched by address and checked by a Luau compiler."""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass

from ..bytecode.containers import OBJECT, decode, find, ident, routes, stored
from ..engine.model import is_ptr, qat

LIMIT = 200_000         # characters Studio accepts for one script
COMPILE = """local fs, luau, serde, process = require("@lune/fs"), require("@lune/luau"), require("@lune/serde"), require("@lune/process")
local out = {}
for _, name in serde.decode("json", fs.readFile(process.args[1])) do
	local ok, err = pcall(luau.compile, fs.readFile(process.args[2] .. "/" .. name))
	if not ok then table.insert(out, { name, tostring(err) }) end
end
fs.writeFile(process.args[3], serde.encode("json", out))
"""


class Containers:
    """Asks whether an address holds a script container; decodes only what is asked for."""

    def __init__(self, src):
        self.src, self.seen = src, {}

    def __contains__(self, a: int) -> bool:
        return self.get(a) is not None

    def get(self, a: int) -> bytes | None:
        if a not in self.seen:
            head = self.src.read(a, 32) if is_ptr(a) else None
            key = next((k for o, k in find(head) if o == 0), False) if head else False
            n = 0 if key is False else stored(head[:8], key)
            b = next((b for m in (n, n // 2, n // 4, n // 8, n // 16) if (b := self.src.read(a, m))), None) if n else None
            self.seen[a] = decode(b, 0, key) if b else None
        return self.seen[a]


@dataclass
class Script:
    path: str
    cls: str
    state: str                  # whole, ours, stub, or missing (never sent to a client)
    text: str
    reason: str = ""
    client: bool = False        # a Script whose code reached a client: it runs there


def bytecode(src, by_class: dict[str, list[int]]) -> tuple[dict[int, str], dict]:
    """({script address: name of its bytecode}, the routes that led there)."""
    blobs = Containers(src)
    way, out = routes(src, by_class, blobs), {}
    for cls, addrs in by_class.items():
        # a class with too few scripts to vote may use a route proven for another
        tries = [way[cls]] if cls in way else list(dict.fromkeys(way.values()))
        for a in addrs:
            b = src.read(a, OBJECT)
            for o, u in tries if b else ():
                p = src.read(qat(b, o) + u, 8) if is_ptr(qat(b, o)) else None
                if p and (d := blobs.get(qat(p, 0))):
                    out[a] = ident(d)
                    break
    return out, way


def recovered(folder: str) -> dict[str, str]:
    """{name of bytecode: source file} from a `containers` folder."""
    out = {}
    with open(os.path.join(folder, "containers.jsonl"), encoding="utf-8") as f:
        for r in map(json.loads, f):
            if r.get("file") and r["bytecode"]:
                out.setdefault(r["bytecode"], os.path.join(folder, r["file"]))
    return out


def sources(codes: dict[int, str], files: dict[str, str]) -> dict[int, str]:
    """{script address: recovered text}."""
    text = {}
    for name in set(codes.values()) & files.keys():
        with open(files[name], encoding="utf-8") as f:
            text[name] = f.read()
    return {a: text[name] for a, name in codes.items() if name in text}


def file_names(paths: list[str]) -> list[str]:
    """One relative file name per tree path; equal paths are numbered in tree order."""
    used, out = set(), []
    for p in paths:
        base = "/".join(re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", s).rstrip(". ") or "_" for s in p.split("."))[:180].rstrip(". /")
        name, n = base, 1
        while name.lower() in used:         # a path can itself end in a number
            n += 1
            name = f"{base}_{n}"
        used.add(name.lower())
        out.append(name + ".luau")
    return out


def shorten(text: str) -> str:
    """Without comment lines and indentation, unless a long string could hold them."""
    if re.search(r"\[=*\[", text):
        return text
    return "\n".join(s for line in text.split("\n") if (s := line.strip()) and not s.startswith("--")) + "\n"


def lua(s: str) -> str:
    """A Luau string literal."""
    named = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r"}
    return '"' + "".join(named.get(c) or (f"\\{ord(c):03d}" if ord(c) < 32 or ord(c) == 127 else c) for c in s) + '"'


def stub(path: str, reason: str) -> str:
    return f"-- OURS: stand-in, the recovered source cannot run\nerror({lua(f'rebuild: no source for {path}: {reason}')})\n"


def compile_errors(lune: str, texts: dict[str, str]) -> dict[str, str]:
    """{key: first error} for every text a Luau compiler refuses."""
    keys = list(texts)
    with tempfile.TemporaryDirectory() as d:
        for i, k in enumerate(keys):
            with open(os.path.join(d, f"{i}.luau"), "w", encoding="utf-8", newline="\n") as f:
                f.write(texts[k])
        run, names, out = (os.path.join(d, n) for n in ("compile.luau", "names.json", "out.json"))
        with open(run, "w", encoding="utf-8") as f:
            f.write(COMPILE)
        with open(names, "w", encoding="utf-8") as f:
            json.dump([f"{i}.luau" for i in range(len(keys))], f)
        p = subprocess.run([lune, "run", run, names, d.replace("\\", "/"), out], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=600)
        if p.returncode:
            raise RuntimeError(f"compile check failed to run: {(p.stderr or p.stdout).strip()[-400:]}")
        with open(out, encoding="utf-8") as f:
            bad = json.load(f)
    return {keys[int(n.split(".")[0])]: _first(e) for n, e in bad}


def _first(e: str) -> str:
    m = re.match(r"syntax error: (\d+): *([^\n]+)", e)
    return f"line {m[1]}: {m[2].strip()}" if m else e.strip().split("\n")[0][:200]


def collect(scripts: list[tuple[int, str, str, str]], codes: dict[int, str], files: dict[str, str], own: str,
            lune: str | None, clean=lambda s: s) -> dict[int, Script]:
    """{address: Script} for (address, path, class, file name). A file of that name in `own` wins over the recovered
    source. What does not compile, or is too long even without comments and indentation, becomes a stub."""
    out, check = {}, {}
    for a, path, cls, name in scripts:
        mine = os.path.join(own, name)
        s = out[a] = Script(path, cls, "whole", "", client=cls == "Script" and a in codes)
        if os.path.isfile(mine):
            s.state, file = "ours", mine
        elif a not in codes:
            s.state = "missing"
            s.reason = ("server script: its code is never sent to a client" if cls == "Script" else
                        "the client held no code for it")
            s.text = f"-- {s.reason}\n" if cls == "Script" else stub(path, s.reason)
            continue
        elif codes[a] not in files:
            s.state, s.reason = "stub", "the decompiler gave no source"
            s.text = stub(path, s.reason)
            continue
        else:
            file = files[codes[a]]
        with open(file, encoding="utf-8") as f:
            s.text = clean(f.read())
        if len(s.text) > LIMIT:
            s.text = shorten(s.text)
        if len(s.text) > LIMIT:
            s.state, s.reason = "stub", f"{len(s.text)} characters, Studio accepts {LIMIT}"
            s.text = stub(path, s.reason)
            continue
        check[a] = s.text
    for a, e in (compile_errors(lune, check) if lune and check else {}).items():
        out[a].state, out[a].reason = "stub", f"does not compile, {e}"
        out[a].text = stub(out[a].path, out[a].reason)
    return out
