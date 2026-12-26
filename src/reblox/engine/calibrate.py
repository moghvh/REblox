"""`engine calibrate`: derive the engine object-tree layout from invariants, record the evidence,
and refuse to bless it without an external truth check. Mirrors graph/layout.py (identity of the
measured process, truth_checked, ok flag) for the engine side.

Derivation order (thresholds in THRESHOLDS below, all recorded in layout.json):
  a  main module range; self offset S = most addresses a with q(a+S)==a and q(a) in the module
  b  children offset C and parent offset P maximising verified round trips (child.P == parent)
  c  root = parent-less object with the largest verified subtree
  d  name offset N: pointer to a valid std::string on >= 95 % of nodes, many distinct values
  e  class descriptor D (shared pointer) + inner E with a valid std::string on >= 99 % of nodes
  f  tree checks: round trip >= 0.99, >= 1000 nodes, every class name and >= 95 % names decode
  g  truth: share of the root's direct-child class names present in the carved bytecode constants
  h  per-class transform (P2, K) with an orthonormal 3x3 + finite position on >= 95 % of instances
"""
from __future__ import annotations

import datetime
import json
import os
import sys

from ..graph.layout import identity_mismatch, source_identity
from .model import Reader, is_instance_block, qat, read_msvc_string
from .scan import (SELF_OFFSETS, block_matrix, class_of, decimate, derive_children_parent,
                   derive_class, derive_name, main_module_range, pick_root, scan_self_candidates)
from .transform import MIN_HIT, MIN_INSTANCES, ROT_TOL, DET_TOL, derive_transforms

THRESHOLDS = {"min_nodes": 1000, "min_round_trip": 0.99, "min_name_valid": 0.95,
              "min_class_valid": 0.99, "max_freed": 0.05, "min_truth_hit": 0.6, "min_service_hit": 0.8, "min_services": 5, "sample": 200000,
              "transform_min_instances": MIN_INSTANCES, "transform_min_hit": MIN_HIT,
              "rotation_tol": ROT_TOL, "det_tol": DET_TOL}
LAYOUT_REL = os.path.join("engine", "layout.json")


def chunk_constants(path: str) -> set[str]:
    from ..bytecode.chunks import load_index
    names: set[str] = set()
    for ci in load_index(path):
        names.update(x for x in ci.strings if x)
    return names


def calibrate(src, truth: set[str] | None = None, services: set[str] | None = None, **over) -> dict:
    """`truth`: names found in the client's bytecode, Roblox's own included. `services`: the service names
    the game's recovered source asks for, which must then exist under the root; either can be the check."""
    T = {**THRESHOLDS, **{k: v for k, v in over.items() if v is not None}}
    doc: dict = {"kind": "engine_layout", "schema": 1, "ok": False, "reason": "", "truth_checked": False,
                 "truth_given": truth is not None or services is not None, "thresholds": T, "source": source_identity(src),
                 "calibrated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                 "offsets": None, "evidence": {}, "checks": {}, "transform": {}}
    ev = doc["evidence"]

    def fail(why: str) -> dict:
        doc["reason"] = why
        return doc

    # a -------------------------------------------------------------- module + self offset
    try:
        lo, hi, mname, how = main_module_range(src)
    except ValueError as e:
        return fail(str(e))
    ev["module"] = {"how": how, "size": hi - lo}
    cands = scan_self_candidates(src, lo, hi)
    counts = {s: int(len(a)) for s, a in cands.items()}
    S = max(SELF_OFFSETS, key=lambda s: (counts[s], -s))
    ev["self"] = {"counts": {hex(s): c for s, c in counts.items()}, "best": S, "count": counts[S]}
    if counts[S] < T["min_nodes"]:
        return fail(f"self-pointer candidates: best offset +0x{S:x} has only {counts[S]} objects "
                    f"(< {T['min_nodes']})")
    cand = cands[S]
    sample = decimate(cand, int(T["sample"]))
    rd = Reader(src)

    # b -------------------------------------------------------------- children + parent
    cp = derive_children_parent(rd, cand, sample, S)
    ev["children_parent"] = cp
    if not cp["ok"]:
        return fail("children/parent: " + cp["reason"])
    C, P = cp["children_off"], cp["parent_off"]

    # c -------------------------------------------------------------- root
    root, w, rinfo = pick_root(rd, sample, S, P, C, lo, hi, 2_000_000)
    ev["root"] = {"tops_walked": rinfo}
    if root is None or not w or len(w.addrs) < 2:
        return fail("no root: no parent-less object with a verified subtree")
    n = len(w.addrs)
    ev["root"].update({"nodes": n, "links": w.links, "ok_links": w.ok_links, "bad_vectors": w.bad_vectors,
                       "max_depth": max(w.depth), "truncated": w.truncated})
    nodes = w.addrs
    step = max(1, n // 100000)
    B, bok = block_matrix(rd, nodes[::step])
    base_skip = {0, S // 8, P // 8, C // 8}

    # d -------------------------------------------------------------- name
    nm = derive_name(rd, B, base_skip, min_valid=T["min_name_valid"])
    ev["name"] = nm
    if not nm["ok"]:
        doc["offsets"] = {"self": S, "parent": P, "children": C}
        return fail("name: " + nm["reason"])
    N = nm["offset"]

    # e -------------------------------------------------------------- class descriptor
    cl = derive_class(rd, B, base_skip | {N // 8}, min_valid=T["min_class_valid"])
    ev["class"] = cl
    if not cl["ok"]:
        doc["offsets"] = {"self": S, "parent": P, "children": C, "name": N}
        return fail("class: " + cl["reason"])
    D, E = cl["desc_off"], cl["inner_off"]
    doc["offsets"] = {"self": S, "parent": P, "children": C, "name": N, "class_desc": D,
                      "class_name_in_desc": E}
    doc["structs"] = {"child_element_size": 16, "string": "msvc_x64_32B_sso15", "vector": "begin,end,cap"}

    # f -------------------------------------------------------------- tree checks (all nodes)
    cc, dc, nc = {}, {}, {}
    # A running game frees objects between the walk and this pass. A node whose block no longer holds
    # an object at its own address says nothing about the layout: it is counted, not judged.
    classes, names_ok, class_ok, gone = [], 0, 0, 0
    for a in nodes:
        b = rd.block(a)
        if not is_instance_block(b, a, S, lo, hi):
            gone += 1
            classes.append(None)
            continue
        classes.append(class_of(rd, b, D, E, cc, dc))
        class_ok += classes[-1] is not None
        names_ok += read_msvc_string(src, qat(b, N), cache=nc) is not None
    held = n - gone
    root_children = {classes[i] for i, p in enumerate(w.parent) if p == 0 and classes[i]}
    chk = {"nodes": n, "round_trip_ratio": round(w.ratio, 6), "class_decode_frac": round(class_ok / max(1, held), 6),
           "name_decode_frac": round(names_ok / max(1, held), 6), "freed_during_run": gone,
           "distinct_classes": len({c for c in classes if c}),
           "root_class": classes[0], "root_children_classes": sorted(root_children)}
    chk["pass"] = {"min_nodes": n >= T["min_nodes"], "round_trip": w.ratio >= T["min_round_trip"],
                   "few_freed": gone / n <= T["max_freed"], "class_decode": held > 0 and class_ok == held,
                   "name_decode": names_ok / max(1, held) >= T["min_name_valid"]}
    doc["checks"] = chk
    tree_ok = all(chk["pass"].values())

    # h -------------------------------------------------------------- transform
    by_class: dict[str, list[int]] = {}
    for a, c in zip(nodes, classes):
        if c:
            by_class.setdefault(c, []).append(a)
    doc["transform"] = {"classes": derive_transforms(rd, by_class, base_skip | {N // 8, D // 8},
                                                     min_instances=T["transform_min_instances"])}

    # g -------------------------------------------------------------- external truth
    if truth is not None:
        hit = (len(root_children & truth) / len(root_children)) if root_children else 0.0
        doc["truth"] = {"truth_size": len(truth), "root_child_classes": len(root_children),
                        "truth_hit": round(hit, 4), "min_truth_hit": T["min_truth_hit"],
                        "missing": sorted(root_children - truth)}
        doc["truth_checked"] = bool(tree_ok and hit >= T["min_truth_hit"])
    elif services is not None:
        found = root_children & services
        hit = len(found) / len(services) if services else 0.0
        doc["truth"] = {"services_asked_for": len(services), "services_found": len(found),
                        "truth_hit": round(hit, 4), "min_truth_hit": T["min_service_hit"],
                        "missing": sorted(services - root_children)}
        doc["truth_checked"] = bool(tree_ok and len(services) >= T["min_services"] and hit >= T["min_service_hit"])
    doc["ok"] = tree_ok
    if not tree_ok:
        doc["reason"] = "tree checks failed: " + ", ".join(k for k, v in chk["pass"].items() if not v)
    elif doc["truth_given"] and not doc["truth_checked"]:
        doc["reason"] = (f"truth check failed: truth_hit {doc['truth']['truth_hit']} < "
                         f"{doc['truth']['min_truth_hit']}")
        if truth is None and len(services) < T["min_services"]:
            doc["reason"] = f"truth check failed: the source asks for only {len(services)} services"
    return doc


# ---------------------------------------------------------------- persistence / enforcement
def default_layout_path(*hints: str | None) -> str | None:
    for h in hints:
        if not h:
            continue
        for c in (os.path.join(h, LAYOUT_REL), os.path.join(h, "layout.json")):
            if os.path.isfile(c):
                return c
    return None


def resolve_engine_layout(args, src, *hints: str | None) -> dict | None:
    """Calibrated engine layout for tree/sample, or None after printing why we refuse (caller exits 2)."""
    path = getattr(args, "calibration", None) or default_layout_path(getattr(args, "out", None), *hints)
    if not path:
        print("error: no engine calibration: run `engine calibrate --out DIR` and pass --calibration FILE "
              "(or --out DIR containing engine/layout.json)", file=sys.stderr)
        return None
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError) as e:
        print(f"error: cannot read engine calibration {path}: {e}", file=sys.stderr)
        return None
    if doc.get("kind") != "engine_layout" or not doc.get("offsets"):
        print(f"error: {path} is not an engine layout", file=sys.stderr)
        return None
    if not doc.get("ok"):
        print(f"error: engine calibration {path} did not pass (ok=false: {doc.get('reason') or 'no reason'}); "
              "re-run `engine calibrate`", file=sys.stderr)
        return None
    why = identity_mismatch(doc.get("source"), source_identity(src))
    if why:
        print(f"error: engine calibration {path} does not match this source: {why}; "
              "re-run `engine calibrate`", file=sys.stderr)
        return None
    if not doc.get("truth_checked", False):
        if not getattr(args, "allow_unchecked", False):
            print(f"error: engine calibration {path} was NOT checked against ground truth "
                  f"(truth_checked=false{': ' + doc['reason'] if doc.get('reason') else ''}); re-run "
                  "`engine calibrate --chunks CHUNKS`, or pass --allow-unchecked (debug only)",
                  file=sys.stderr)
            return None
        print("warning: --allow-unchecked: engine calibration was NOT checked against ground truth "
              "(truth_checked=false)", file=sys.stderr)
    return doc


def cli_engine_calibrate(args) -> int:
    from ..proc.source import open_source
    out = getattr(args, "out", None)
    if not out:
        print("engine calibrate: --out DIR required", file=sys.stderr)
        return 2
    try:
        src = open_source(pid=getattr(args, "pid", None), name=getattr(args, "name", None),
                          dump=getattr(args, "source", None))
    except (LookupError, OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    truth = None
    ch = getattr(args, "chunks", None)
    if ch:
        try:
            truth = chunk_constants(ch)
        except (OSError, ValueError, KeyError, TypeError) as e:
            print(f"engine calibrate: cannot read --chunks {ch}: {e}", file=sys.stderr)
            return 2
    doc = calibrate(src, truth, min_truth_hit=getattr(args, "min_truth_hit", None),
                    min_nodes=getattr(args, "min_nodes", None))
    d = os.path.join(out, "engine")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "layout.json"), "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=1)
    if getattr(args, "json", False):
        print(json.dumps({k: doc[k] for k in ("ok", "reason", "truth_checked", "offsets", "checks")}))
    else:
        print("engine calibrate:", "OK" if doc["ok"] else f"FAIL ({doc['reason']})")
        o = doc.get("offsets") or {}
        if o:
            print("  offsets:", ", ".join(f"{k}=+0x{v:x}" for k, v in o.items()))
        if doc.get("checks"):
            c = doc["checks"]
            print(f"  nodes={c['nodes']} round_trip={c['round_trip_ratio']} class_decode={c['class_decode_frac']} "
                  f"name_decode={c['name_decode_frac']}")
        if "truth" in doc:
            print(f"  truth_hit={doc['truth']['truth_hit']} (need {doc['truth']['min_truth_hit']}) "
                  f"truth_checked={doc['truth_checked']}")
        elif doc["ok"]:
            print("  warning: truth_checked=false (no --chunks); later commands will refuse this layout "
                  "unless --allow-unchecked")
        tcl = doc.get("transform", {}).get("classes", {})
        for cls, t in tcl.items():
            if t.get("derived"):
                parts = [f"+0x{v['offset']:x}->k " + ",".join(f"+0x{k['k']:x}" for k in v["k"]) for v in t["via_pointer"]]
                parts += [f"direct +0x{k['k']:x}" for k in t["direct"]]
                print(f"  transform {cls}: " + "; ".join(parts))
    if not doc["ok"]:
        return 1
    if doc["truth_given"] and not doc["truth_checked"]:
        return 1
    return 0
