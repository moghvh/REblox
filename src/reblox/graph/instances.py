"""Group tables into classes by key-set; query tables by required keys."""
from __future__ import annotations

import hashlib
import json
import os

from .layout import DEFAULT_PROFILE, LayoutProfile
from .strings import find_strings
from .tables import (decode_table, decode_table_ex, find_tables_with_keys, iter_table_headers,
                     jsonable_fields, write_rows)


def class_id(keys) -> str:
    return hashlib.sha1("\0".join(sorted(keys)).encode()).hexdigest()[:12]


def match_keyset(src, required_keys: list[str], layout: LayoutProfile = DEFAULT_PROFILE) -> dict[int, dict]:
    """{table_addr: decoded fields} for tables containing ALL required keys."""
    if not required_keys:
        return {}
    smap = find_strings(src, list(required_keys), layout)
    if any(not v for v in smap.values()):
        return {}
    # start from the key with the fewest string objects
    first = min(required_keys, key=lambda k: len(smap[k]))
    cands = find_tables_with_keys(src, smap[first], layout)
    out = {}
    for t in cands:
        d = decode_table(src, t, layout)
        if d is not None and all(k in d for k in required_keys):
            out[t] = d
    return out


def discover_classes(src, layout: LayoutProfile = DEFAULT_PROFILE, min_count: int = 3,
                     max_tables: int | None = None, min_keys: int = 2,
                     examples: int = 3, return_members: bool = False):
    """Cluster strictly-decodable tables by key set.
    -> {class_id: {keys, count, example_values}} (plus members when return_members).
    max_tables caps the header scan (None = whole heap). A cap silently drops whatever lies past
    it, and game tables load after the Roblox app's, so they sit late in the scan: hitting the cap
    warns on stderr."""
    import sys
    groups: dict[tuple, list] = {}
    cache: dict = {}
    seen = 0
    for addr, _np, _lsz in iter_table_headers(src, layout, limit=max_tables):
        seen += 1
        r = decode_table_ex(src, addr, layout, cache)
        if r is None or not r["strict_ok"] or len(r["fields"]) < min_keys:
            continue
        g = groups.setdefault(tuple(sorted(r["fields"])), [])
        g.append((addr, r["fields"]))
    if max_tables is not None and seen >= max_tables:
        print(f"warning: discover stopped at --max-tables {max_tables}; later tables were not "
              f"scanned", file=sys.stderr)
    out = {}
    members = {}
    for keys, lst in groups.items():
        if len(lst) < min_count:
            continue
        cid = class_id(keys)
        out[cid] = {"keys": list(keys), "count": len(lst),
                    "example_values": [_jsonable(f) for _a, f in lst[:examples]]}
        members[cid] = lst
    return (out, members) if return_members else out


_jsonable = jsonable_fields


def cli_graph_instances(args) -> int:
    from ..proc.source import open_cli
    from .layout import resolve_layout, run_meta
    src = open_cli(args)
    if src is None:
        return 1
    L = resolve_layout(args, src)
    if L is None:
        return 2
    min_count = getattr(args, "min_count", 3) or 3
    keys = [k for k in (getattr(args, "keys", None) or "").split(",") if k]
    outdir = getattr(args, "out", None)
    meta = run_meta(src)
    if keys and not getattr(args, "discover", False):
        res = match_keyset(src, keys, L)
        if outdir:
            d = os.path.join(outdir, "graph", "tables")
            os.makedirs(d, exist_ok=True)
            write_rows(os.path.join(d, "query.jsonl"), sorted(res.items()), meta)
        if getattr(args, "json", False):
            print(json.dumps({"count": len(res), **meta, "addresses": [hex(a) for a in sorted(res)]}))
        else:
            print(f"instances: {len(res)} tables contain {keys}")
        return 0
    classes, members = discover_classes(src, L, min_count, return_members=True,
                                        max_tables=getattr(args, "max_tables", None))
    if outdir:
        d = os.path.join(outdir, "graph")
        os.makedirs(os.path.join(d, "tables"), exist_ok=True)
        with open(os.path.join(d, "classes.json"), "w", encoding="utf-8") as f:
            json.dump(classes, f, indent=1)
        with open(os.path.join(d, "meta.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=1)
        for cid, lst in members.items():  # addresses are volatile: header marks the file so
            write_rows(os.path.join(d, "tables", f"{cid}.jsonl"), lst, {**meta, "class": cid})
    if getattr(args, "json", False):
        print(json.dumps({"classes": len(classes), **meta,
                          "addresses": {cid: [hex(a) for a, _f in lst] for cid, lst in members.items()}}))
    else:
        print(f"classes: {len(classes)}")
        for cid, c in sorted(classes.items(), key=lambda kv: -kv[1]["count"])[:20]:
            print(f"  {cid} n={c['count']} keys={c['keys']}")
    return 0
