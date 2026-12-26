"""Other places of a game, as far as the recovered client code and live tables name them. A find is a candidate,
never a fact, and finding none proves nothing."""
from __future__ import annotations

import json
import os
import re
import sys

import numpy as np

from ..bytecode.dump import ENGINE
from ..bytecode.live import T_NUM, T_STR, T_TAB
from ..worldmap.tables import Heap
from . import stamp

NOTE = ("Candidates come from what the client holds: recovered code and live tables. An empty list does not prove there are no other "
        "worlds: teleports often run in server scripts, which never reach the client.")
TABLES = "places.json"
MIN_ID = 100_000  # smaller numbers are indexes, sizes and positions far more often than places
_ROBLOX = frozenset(ENGINE) | {"Connection", "Script Context"}  # Roblox's own, under the names dumps give them
_ID = re.compile(r"(?<![\w.])(\d+)(?![\w.])")
_STRING = re.compile(r'"(?:\\.|[^"\\\n])*"|`(?:\\.|[^`\\\n])*`|\[(=*)\[.*?\]\1\]', re.S)
_PATTERNS = (  # in order: the first kind found on a line is the one reported
    ("teleport call", re.compile(r"[:.]Teleport\w*\(\s*(\d+)(?![\w.])")),
    ("compared with game.PlaceId", re.compile(r"\bgame\.PlaceId\s*[=~]=\s*(\d+)(?![\w.])")),
    ("compared with game.PlaceId", re.compile(r"(?<![\w.])(\d+)\s*[=~]=\s*game\.PlaceId\b")),
)
# a name, then what it is set to or compared with: a number or the start of a table
_NAMED = re.compile(r'(?<!\w)([A-Za-z_]\w*)(?:"\])?\s*(?:[=~]=|=)\s*(\{|\d+(?![\w.]))')
_NAME = re.compile(r"[A-Za-z_]\w{0,63}")
_WORD = re.compile(r"[A-Za-z_]\w*")
_NOT_PLACE = re.compile(r"replace|placeholder|placement|placed")


def _is_place_name(name: str) -> bool:
    return "place" in _NOT_PLACE.sub("", name.lower())


def _table_end(text: str, start: int) -> int:
    depth = 0
    for m in re.compile(r"[{}]").finditer(text, start):
        depth += 1 if m[0] == "{" else -1
        if not depth:
            return m.start()
    return len(text)


def _hits(text: str):
    """(offset, number, kind)"""
    for kind, pattern in _PATTERNS:
        for m in pattern.finditer(text):
            yield m.start(1), int(m[1]), kind
    for m in _NAMED.finditer(text):
        if not _is_place_name(m[1]):
            continue
        end = _table_end(text, m.start(2)) if m[2] == "{" else m.end(2)
        for n in _ID.finditer(text, m.start(2), end):
            yield n.start(1), int(n[1]), "held under a name with 'place'"


def _scripts(dump_dir: str):
    base = os.path.join(dump_dir, "scripts")
    if not os.path.isdir(base):
        raise ValueError(f"{dump_dir} is not a dump folder (no scripts/)")
    for root, dirs, files in os.walk(base):
        dirs.sort()
        for name in sorted(files):
            rel = os.path.relpath(os.path.join(root, name), base).replace("\\", "/")
            if name.endswith(".luau") and rel.split("/")[0].removesuffix(".luau") not in _ROBLOX:
                yield rel, os.path.join(root, name)


def from_code(dump_dir: str) -> list[dict]:
    """[{place_id, status, evidence: [{file, line, kind}]}] by place id."""
    found: dict[int, dict] = {}
    for rel, path in _scripts(dump_dir):
        with open(path, encoding="utf-8", errors="replace") as f:
            # braces inside strings must not open or close a table
            text = _STRING.sub(lambda m: m[0].replace("{", " ").replace("}", " "), f.read())
        for at, number, kind in _hits(text):
            if number >= MIN_ID:
                line = text.count("\n", 0, at) + 1
                found.setdefault(number, {}).setdefault((rel, line), kind)
    return [dict(place_id=n, status="candidate",
                 evidence=[dict(file=f, line=ln, kind=k) for (f, ln), k in sorted(found[n].items())])
            for n in sorted(found)]


def table_entries(src, chunk: int = 32 << 20) -> dict[tuple[str, int], int]:
    """{(key, number): copies} for table entries in memory whose text key speaks of a place and whose
    value is a whole number of place id size, or a table holding such numbers."""
    u, heap, out = np.uint64, Heap(src), {}
    names: dict[int, str | None] = {}
    for base, data in src.iter_readable(chunk=chunk):
        q = np.frombuffer(data, u, len(data) // 8)
        if len(q) < 4 or base % 8:
            continue
        value, kind, key = q[:-3], (q[1:-2] >> u(32)) & u(255), q[2:-1]
        at = np.nonzero((((q[3:] >> u(32)) & u(15)) == u(T_STR)) & ((kind == u(T_NUM)) | (kind == u(T_TAB)))
                        & (key > u(0x10000)) & (key < u(1 << 47)) & (key % u(8) == 0))[0]
        number = value[at].view(np.float64)
        with np.errstate(invalid="ignore"):
            whole = (number >= MIN_ID) & (number < 2.0 ** 53) & (number == np.floor(number))
        for i in at[(kind[at] == u(T_TAB)) | whole]:
            k = int(key[i])
            if k not in names:
                text = heap.text(k)
                names[k] = text if text and _NAME.fullmatch(text) and _is_place_name(text) else None
            if not (name := names[k]):
                continue
            if kind[i] == T_NUM:
                numbers = [int(value[i:i + 1].view(np.float64)[0])]
            else:
                numbers = {int(v) for v in (heap.table(int(value[i]), 1 << 12) or {}).values()
                           if type(v) is float and MIN_ID <= v < 2.0 ** 53 and v == int(v)}
            for n in numbers:
                out[name, n] = out.get((name, n), 0) + 1
    return out


def write_tables(src, dump_dir: str) -> None:
    """places.json: what `table_entries` found, for `from_dump`."""
    rows = [dict(name=k, place_id=n, copies=c) for (k, n), c in sorted(table_entries(src).items())]
    with open(os.path.join(dump_dir, TABLES), "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=1)


def from_dump(dump_dir: str) -> list[dict]:
    """`from_code` plus the live tables of the same capture, where the dump has them. Roblox's own scripts
    keep such tables too, so the evidence says whether the game's code uses the name."""
    found = {c["place_id"]: c for c in from_code(dump_dir)}
    path = os.path.join(dump_dir, TABLES)
    if not os.path.exists(path):
        return list(found.values())
    with open(path, encoding="utf-8") as f:
        rows = json.load(f)
    used, wanted = {}, {r["name"] for r in rows}
    for rel, script in _scripts(dump_dir):
        with open(script, encoding="utf-8", errors="replace") as f:
            for line, text in enumerate(f, 1):
                for name in wanted.intersection(_WORD.findall(text)):
                    used.setdefault(name, (rel, line))
    for r in rows:
        e = dict(name=r["name"], kind="in a live table", used_by_game=r["name"] in used)
        if r["name"] in used:
            e["file"], e["line"] = used[r["name"]]
        found.setdefault(r["place_id"], dict(place_id=r["place_id"], status="candidate", evidence=[]))["evidence"].append(e)
    return [found[n] for n in sorted(found)]


def unvisited(candidates: list[dict], stamps: list[dict | None]) -> list[dict]:
    """Candidates that no stamp says was captured; an unread place id removes nothing."""
    seen = {(s.get("place_id") or {}).get("value") for s in stamps if s}
    return [c for c in candidates if c["place_id"] not in seen]


def merge(per_dump: dict[str, list[dict]]) -> list[dict]:
    """One list from {world name: candidates}; each piece of evidence says which world it is from."""
    out: dict[int, list] = {}
    for world, found in per_dump.items():
        for c in found:
            out.setdefault(c["place_id"], []).extend(dict(world=world, **e) for e in c["evidence"])
    return [dict(place_id=n, status="candidate", evidence=out[n]) for n in sorted(out)]


def read_stamp(dump_dir: str) -> dict | None:
    return stamp.read(os.path.join(dump_dir, "world.json"))


def cli_candidates(args) -> int:
    try:
        found = merge({d: from_dump(d) for d in args.dumps})
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    left = unvisited(found, [read_stamp(d) for d in args.dumps])
    if getattr(args, "json", False):
        print(json.dumps(dict(candidates=found, unvisited=left, note=NOTE)))
        return 0
    new = {c["place_id"] for c in left}
    for c in found:
        e = max(c["evidence"], key=lambda e: (e.get("used_by_game", True), "file" in e))
        where = f"{e['file']}:{e['line']}" if "file" in e else "name not used by the game's code"
        print(f"{c['place_id']}  {'unvisited' if c['place_id'] in new else 'visited'}  {e.get('name', '')} {e['kind']}  "
              f"{e['world']}: {where}" + (f"  (+{len(c['evidence']) - 1})" if len(c["evidence"]) > 1 else ""))
    print(f"{len(found)} candidates, {len(left)} unvisited\n{NOTE}")
    return 0
