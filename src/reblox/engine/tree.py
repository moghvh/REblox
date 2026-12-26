"""`engine tree`: dump the live Instance hierarchy (class, name, parent, depth, child count) as
offline jsonl using a calibrated layout. Ids are sequential; no addresses are written."""
from __future__ import annotations

import json
import os
import sys

from .model import Reader, Walk, qat, read_msvc_string, walk
from .scan import class_of, decimate, find_roots, main_module_range, pick_root, scan_self_candidates

PLAYER_TOKEN = "<player>"
DM_SPAN = 0x1000        # bytes of a DataModel searched for its place or job id


def _holds(rd: Reader, obj: int, want) -> bool:
    """Is the id in the object's own memory, as an int64 or as a std::string member?"""
    b = rd.block(obj, DM_SPAN)
    if b is None:
        return False
    text = str(want)
    number = int(text) if text.isdigit() else None
    for off in range(0, len(b) - 31, 8):
        if number is not None and qat(b, off) == number:
            return True
        if qat(b, off + 16) == len(text) and read_msvc_string(rd.src, obj + off) == text:
            return True
    return False


def _pick_game(rd: Reader, sample: list, lay: dict, lo: int, hi: int, max_nodes: int, prefer=None):
    """The DataModel with the most objects under its Workspace. Size alone is no guide: Studio keeps
    parent-less script trees far larger than the open place. With `prefer` (a place id or job id),
    a DataModel holding it beats any that does not: a left-over world can be the larger one."""
    o = lay["offsets"]
    S, P, C, D, E = o["self"], o["parent"], o["children"], o["class_desc"], o["class_name_in_desc"]
    cc, dc = {}, {}

    def cls(a):
        return class_of(rd, rd.block(a), D, E, cc, dc)

    best = ((False, -1), None, None)
    for top in find_roots(rd, sample, S, P, lo, hi):
        if cls(top) != "DataModel":
            continue
        w = walk(rd, top, S, P, C, lo, hi, max_nodes)
        spaces = [i for i, d in enumerate(w.depth) if d == 1 and cls(w.addrs[i]) == "Workspace"]
        if spaces:
            at = spaces[0]
            end = next((i for i in range(at + 1, len(w.depth)) if w.depth[i] <= 1), len(w.depth))
            rank = (prefer is not None and _holds(rd, top, prefer), end - at)
            if rank > best[0]:
                best = (rank, top, w)
    return best[1], best[2]


def _stamped_place(src) -> int | None:
    """The place a snapshot's own stamp names; None for a live process or an unstamped snapshot."""
    from ..places import stamp
    path = getattr(src, "path", None)
    s = stamp.read_beside(path) if isinstance(path, str) else None
    return ((s or {}).get("place_id") or {}).get("value")


def acquire(src, lay: dict, max_nodes: int = 1_000_000, prefer=None):
    """(Reader, Walk, root) using the calibrated offsets, or None. `prefer`: see `_pick_game`; by
    default the place in the snapshot's stamp."""
    if prefer is None:
        prefer = _stamped_place(src)
    o = lay["offsets"]
    S, P, C = o["self"], o["parent"], o["children"]
    lo, hi, _n, _how = main_module_range(src)
    cands = scan_self_candidates(src, lo, hi, offsets=(S,))[S]
    sample = decimate(cands, 50000)
    rd = Reader(src)
    root, w = _pick_game(rd, sample, lay, lo, hi, max_nodes, prefer)
    if root is None:
        root, w, _info = pick_root(rd, sample, S, P, C, lo, hi, max_nodes)
    if root is None or w is None:
        return None
    return rd, w, root


def describe(rd: Reader, w: Walk, lay: dict) -> tuple[list, list]:
    """(classes, names) per node; None where a string does not decode."""
    o = lay["offsets"]
    N, D, E = o["name"], o["class_desc"], o["class_name_in_desc"]
    cc, dc, nc = {}, {}, {}
    classes, names = [], []
    for a in w.addrs:
        b = rd.block(a)
        classes.append(class_of(rd, b, D, E, cc, dc))
        names.append(read_msvc_string(rd.src, qat(b, N), cache=nc) if b is not None else None)
    return classes, names


def redact_players(classes: list, names: list, parent: list) -> tuple[list, int]:
    """Replace Player instance names, and names of Models directly under Workspace that equal a
    Player's name, with <player>."""
    pn = {n for c, n in zip(classes, names) if c == "Player" and n}
    out, cnt = list(names), 0
    for i, (c, n) in enumerate(zip(classes, names)):
        hit = c == "Player" or (n in pn and c == "Model" and parent[i] >= 0
                                and classes[parent[i]] == "Workspace")
        if hit and n is not None:
            out[i] = PLAYER_TOKEN
            cnt += 1
    return out, cnt


def cli_engine_tree(args) -> int:
    from ..proc.source import open_source
    from .calibrate import resolve_engine_layout
    out = getattr(args, "out", None)
    if not out:
        print("engine tree: --out DIR required", file=sys.stderr)
        return 2
    mx = getattr(args, "max_nodes", None) or 1_000_000
    if mx < 1:
        print("engine tree: --max-nodes must be >= 1", file=sys.stderr)
        return 2
    try:
        src = open_source(pid=getattr(args, "pid", None), name=getattr(args, "name", None),
                          dump=getattr(args, "source", None))
    except (LookupError, OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    lay = resolve_engine_layout(args, src)
    if lay is None:
        return 2
    try:
        got = acquire(src, lay, mx)
    except ValueError as e:
        print(f"engine tree: {e}", file=sys.stderr)
        return 1
    if got is None:
        print("engine tree: no root found with the calibrated offsets (is the client in a game?)",
              file=sys.stderr)
        return 1
    rd, w, _root = got
    classes, names = describe(rd, w, lay)
    redacted = 0
    if not getattr(args, "no_redact", False):
        names, redacted = redact_players(classes, names, w.parent)
    d = os.path.join(out, "engine")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "tree.jsonl")
    with open(path, "w", encoding="utf-8") as f:
        for i in range(len(w.addrs)):
            f.write(json.dumps({"id": i, "parent": None if w.parent[i] < 0 else w.parent[i],
                                "depth": w.depth[i], "class": classes[i], "name": names[i],
                                "children": w.nchild[i]}) + "\n")
    summ = {"nodes": len(w.addrs), "round_trip_ratio": round(w.ratio, 6), "truncated": w.truncated,
            "redacted": redacted, "file": path}
    if getattr(args, "json", False):
        print(json.dumps(summ))
    else:
        print(f"engine tree: {summ['nodes']} nodes, round trip {summ['round_trip_ratio']}, "
              f"{redacted} names redacted -> {path}")
        if w.truncated:
            print(f"  warning: stopped at --max-nodes {mx}; the tree is incomplete")
    return 0
