"""What a rebuild most likely got wrong, found from the recording before anything runs.

Two things break a rebuilt client silently:
- a recorded table keyed by engine or game objects (a registry of buttons, of sounds playing) belongs to the session
  that was recorded. Its objects are gone and so are their engine connections; the game must fill it again itself.
- a module the live game had started that the rebuild never starts, because the line that asked for it sat in code
  the recording lacks.
Both lists are candidates to look at, not verdicts: a constant list of body parts is keyed by objects too."""
from __future__ import annotations

import json


def keyed_by_objects(tables: dict) -> list[tuple[int, int, str, str]]:
    """(object keys, all keys, table address, where it was found) of tables with such keys, most first."""
    out = []
    for a, t in tables.items():
        rows = t.get("rows") or []
        n = sum(isinstance(k, list) and bool(k) and k[0] in ("i", "t") for k, _ in rows)
        if n:
            out.append((n, len(rows), a, t.get("at", "")))
    return sorted(out, key=lambda x: (-x[0], x[3], x[2]))


def started(tables: dict, cache: str, field: str | None = None) -> set[str]:
    """Names in the loader's own list of modules; with `field`, only entries whose table has that key."""
    at = [t for t in tables.values() if t.get("at") == cache]
    if not at:
        raise ValueError(f"no recorded table found at {cache!r}")
    out = set()
    for k, v in at[0].get("rows") or []:
        if not isinstance(k, str):
            continue
        if field:
            entry = tables.get(str(v[1]), {}) if isinstance(v, list) and len(v) > 1 and v[0] == "t" else {}
            if field not in [x[0] for x in entry.get("rows") or [] if isinstance(x[0], str)]:
                continue
        out.add(k)
    return out


def cli_engine_audit(args) -> int:
    with open(args.held, encoding="utf-8") as f:
        tables = json.load(f)["tables"]
    found = keyed_by_objects(tables)
    print(f"{len(found)} recorded tables keyed by objects; state of the recorded session goes into `empty` of the overrides file:")
    for n, of, a, at in found[:args.top]:
        print(f"  {a}  {n}/{of} keys  {at}")
    if not args.cache:
        return 0
    try:
        live = started(tables, args.cache, args.field)
    except ValueError as e:
        print(f"error: {e}")
        return 2
    if not args.loaded:
        print(f"{len(live)} modules started in the live game")
        return 0
    with open(args.loaded, encoding="utf-8", errors="replace") as f:
        text = f.read()
    ours = {x.strip() for x in text.splitlines()} | set(text.split())
    missing = sorted(live - ours)
    print(f"{len(live)} modules started in the live game, {len(live & ours)} of them in the rebuild, {len(missing)} missing:")
    for m in missing:
        print(f"  {m}")
    return 1 if missing else 0
