"""`cases import-capture` and `cases build`: held-out case construction with provenance.

build: split objects -> fit on TRAIN only (model_select per object, spec = median of params per
chosen model) -> measure noise independently of that fit -> write a case ONLY for each held-out
object, carrying provenance {split, fit_trace_sha256s, case_trace_sha256, spec_source, ...}.
"""
from __future__ import annotations

import json
import math
import os
import re
import statistics

from ..trace.bundle import (angle_of, contiguous_runs, life_filter, read_trace, sha256_file, with_pos,
                            write_spec, write_trace)
from ..trace.fit import _parse_floats, model_select, noise_report, origin_vec
from .cases import drop_problem, heldout_split, tolerance_from_noise, trace_to_case

LINEAR_PARAMS = ("speed", "t0", "angle")
SINE_PARAMS = ("speed", "t0", "angle", "amplitude", "freq_hz", "phi")
CIRCULAR = ("angle", "phi")


def _oid(x) -> str:
    if isinstance(x, float) and x == int(x):
        return str(int(x))
    return str(x)


def import_capture(path: str, out_dir: str, pos_field: str = "pos", t_field: str = "elapsed") -> list[str]:
    """Legacy capture json {trace:[{projectileId, origin, samples:[{elapsed,x,y,z,...}]}]} ->
    one trace jsonl per object. Returns the written file paths."""
    with open(path, encoding="utf8") as f:
        d = json.load(f)
    objs = d.get("trace")
    if not isinstance(objs, list) or not objs:
        raise ValueError(f"{path}: no 'trace' list of objects")
    os.makedirs(out_dir, exist_ok=True)
    written, seen = [], set()
    for i, o in enumerate(objs):
        sm = o.get("samples") or []
        if not sm:
            continue
        oid = _oid(o.get("projectileId", i))
        if oid in seen:
            oid = f"{oid}_{i}"
        seen.add(oid)
        rows = [{**s, pos_field: [float(s["x"]), float(s["y"]), float(s.get("z", 0.0))]} for s in sm]
        hdr = {"object": oid, "origin": o.get("origin"), "t_field": t_field, "pos_field": pos_field,
               "capture": {"source": os.path.basename(path), "kind": d.get("kind")}}
        fp = os.path.join(out_dir, f"obj_{oid}.jsonl")
        write_trace(fp, hdr, rows)
        written.append(fp)
    return written


def _circ_median(vals: list[float]) -> float:
    m = math.atan2(statistics.fmean(math.sin(v) for v in vals), statistics.fmean(math.cos(v) for v in vals))
    dev = [((v - m + math.pi) % (2 * math.pi)) - math.pi for v in vals]
    return float(m + statistics.median(dev))


def _mad(vals: list[float], circ: bool, centre: float) -> float:
    dev = [(((v - centre + math.pi) % (2 * math.pi)) - math.pi) if circ else v - centre for v in vals]
    return float(statistics.median(abs(x - statistics.median(dev)) for x in dev) * 1.4826)


def _wrap(x: float) -> float:
    return ((x + math.pi) % (2 * math.pi)) - math.pi


def aggregate_spec(fits: list[dict], drop: tuple = ()) -> tuple[dict, dict]:
    """Median of params per the most common chosen model. Returns (spec, info).
    `drop` names params that are per-instance inputs and so are not part of the shared spec."""
    counts: dict[str, int] = {}
    for f in fits:
        counts[f["model"]] = counts.get(f["model"], 0) + 1
    model = "sine" if counts.get("sine", 0) > counts.get("linear", 0) else "linear"
    chosen = [f for f in fits if f["model"] == model]
    spec: dict = {"model": model}
    spread: dict = {}
    for k in (SINE_PARAMS if model == "sine" else LINEAR_PARAMS):
        if k in drop:
            continue
        vals = [float(f[k]) for f in chosen if f.get(k) is not None]
        if not vals:
            raise ValueError(f"no train fit produced {k}")
        v = _circ_median(vals) if k in CIRCULAR else float(statistics.median(vals))
        spec[k] = v
        spread[k] = _mad(vals, k in CIRCULAR, v)
    return spec, {"model_counts": counts, "n_agree": len(chosen), "spread_mad": spread, "chosen": chosen}


def angle_clusters(angles: list[float], resolution: float) -> list[dict]:
    """Single-linkage clusters of circular angles; two angles are one cluster when they are closer
    than `resolution` rad (the angle at which a heading error moves the far end of a life by one
    tolerance). Used only to WARN that traces fly in discrete directions; it never splits cases."""
    if not angles or resolution <= 0:
        return []
    a = sorted(x % (2 * math.pi) for x in angles)
    groups, cur = [], [a[0]]
    for x in a[1:]:
        if x - cur[-1] <= resolution:
            cur.append(x)
        else:
            groups.append(cur)
            cur = [x]
    groups.append(cur)
    if len(groups) > 1 and (a[0] + 2 * math.pi - a[-1]) <= resolution:
        groups[0] = groups.pop() + groups[0]
    return [{"angle": _circ_median(g), "n": len(g)} for g in groups]


def _load_objects(path: str, out_dir: str, pos_field, t_field, x, y, z, origin, axes=(0, 1),
                  input_static=(), angle_from=None, trim_ends=0, regular_tol=None, min_kept=6):
    """Read the traces. Returns (objects, excluded). Per-instance inputs come ONLY from the trace
    header `static` dict (values the tracker read from memory at spawn). The sample rule
    (trim_ends / regular_tol) is decided from each life's time axis alone."""
    if os.path.isdir(path):
        files = sorted(os.path.join(path, f) for f in os.listdir(path) if f.endswith(".jsonl"))
    elif path.endswith(".json"):
        files = import_capture(path, os.path.join(out_dir, "traces"), pos_field, t_field)
    else:
        files = [path]
    names = list(input_static)
    if angle_from and angle_from not in names:
        names.append(angle_from)
    objs, excluded, seen = [], [], set()
    for n_file, fp in enumerate(files):
        h, samples = read_trace(fp)
        samples = with_pos(samples, pos_field, x, y, z)
        o = origin if origin is not None else h.get("origin")
        if o is None:
            raise ValueError(f"{fp}: no origin in trace header and no --origin given")
        oid = str(h.get("object", os.path.splitext(os.path.basename(fp))[0]))
        renamed = None                  # track labels repeat across runs: two files are two objects, never one
        if oid in seen:
            renamed, oid = oid, f"{oid}_{n_file}"
        seen.add(oid)
        inst = None
        o = [float(v) for v in o]
        if len(o) == 2:                 # given in `axes` order; the case's readers index a 3D origin by axis
            full = [0.0] * max(3, max(axes) + 1)
            full[axes[0]], full[axes[1]] = o
            o = full
        if names:
            st = h.get("static")
            if not isinstance(st, dict):
                raise ValueError(f"{fp}: header has no 'static' dict (record it with track --static {' '.join(names)})")
            miss = [n for n in names if n not in st]
            if miss:
                raise ValueError(f"{fp}: static field(s) {miss} not in header static {sorted(st)}")
            if h.get("static_consistent") is False:
                excluded.append({"object": oid, "reason": "static start != end (table recycled mid-life)"})
                continue
            inst = {"inputs": {n: st[n] for n in names}, "static_consistent": h.get("static_consistent")}
            if angle_from:
                try:
                    inst["angle"] = angle_of(st[angle_from], axes)
                except ValueError as e:
                    raise ValueError(f"{fp}: {e}") from None
                inst["angle_from"] = angle_from
        info = None
        runs = None
        if trim_ends or regular_tol is not None:
            kept, info = life_filter([float(r[t_field]) for r in samples], trim_ends, regular_tol)
            if len(kept) < min_kept:
                excluded.append({"object": oid, "reason": f"{len(kept)} samples left after the sample rule (< {min_kept})"})
                continue
            runs = [[samples[i] for i in r] for r in contiguous_runs(kept)]
            samples = [samples[i] for i in kept]
        objs.append({"id": oid, "file": fp, "sha": sha256_file(fp), "origin": o,
                     "samples": samples, "runs": runs if runs is not None else [samples],
                     "instance": inst, "rule": info, "renamed_from": renamed})
    return objs, excluded


def _clear_earlier_cases(cdir: str, writing: set[str]) -> None:
    """An earlier build's case still carries its old spec, and `verify` would score it with the new ones. Cases this
    command wrote as case_<digits>.json are removed; any other left over one stops the build (nothing removed)."""
    old, left = [], []
    for name in sorted(os.listdir(cdir)):
        if not (name.startswith("case_") and name.endswith(".json")) or name in writing:
            continue
        fp = os.path.join(cdir, name)
        try:
            with open(fp, encoding="utf8") as f:
                ours = json.load(f)["provenance"]["spec_source"] == "train-fit"
        except (OSError, ValueError, KeyError, TypeError):
            ours = False
        if ours and re.fullmatch(r"case_\d+\.json", name):
            old.append(fp)
        else:
            left.append(name)
    if left:
        raise ValueError(f"{cdir} holds {len(left)} case(s) that this build does not write ({', '.join(left[:3])}"
                         f"{', ...' if len(left) > 3 else ''}); `verify` would run them too: move them away or use a "
                         "new --out")
    for fp in old:
        os.remove(fp)


def build_cases(path: str, out_dir: str, heldout_frac=0.3, seed=0, pos_field="pos", t_field="elapsed",
                x_field=None, y_field=None, z_field=None, axes=(0, 1), origin=None, freq_range=None,
                k=4.0, game="", input_static=(), angle_from=None, trim_ends=0, regular_tol=None) -> dict:
    """input_static / angle_from: header static fields that are per-instance INPUTS (read from memory
    at spawn by `track --static`, never fitted). angle_from names the direction field; the spec then
    holds only shared dynamics plus `angle_offset`. trim_ends / regular_tol: sample rule (see
    trace.bundle.life_filter), applied identically to train, noise estimate and held-out cases."""
    objs, excluded = _load_objects(path, out_dir, pos_field, t_field, x_field, y_field, z_field, origin,
                                   axes, input_static, angle_from, trim_ends, regular_tol)
    if len(objs) < 2:
        raise ValueError("need at least 2 objects to split train/held-out")
    by_id = {o["id"]: o for o in objs}
    train_ids, held_ids = heldout_split(list(by_id), heldout_frac, seed)
    warnings = []
    for e in excluded:
        warnings.append(f"excluded {e['object']}: {e['reason']}")
    renamed = [o for o in objs if o["renamed_from"]]
    if renamed:
        warnings.append(f"{len(renamed)} trace file(s) repeat an object id and are kept as separate objects "
                        f"({', '.join(o['id'] for o in renamed[:3])}{', ...' if len(renamed) > 3 else ''}); "
                        "check that the folder does not mix captures")
    if len(held_ids) < 3:
        warnings.append(f"only {len(held_ids)} held-out objects (<3): weak held-out evidence")
    fits, skipped = [], []
    for i in train_ids:
        o = by_id[i]
        try:
            m = model_select(o["samples"], pos_field, t_field, origin=o["origin"], axes=axes,
                             freq_range=freq_range)
        except (ValueError, KeyError, IndexError) as e:
            skipped.append({"object": i, "error": str(e)})
            continue
        f = m["fits"][m["best"]]
        f["object"] = i
        fits.append(f)
    if not fits:
        raise ValueError("no train object could be fitted")
    for f in fits:
        for w in f["warnings"]:
            warnings.append(f"train {f['object']}: {w}")
    spec, info = aggregate_spec(fits, drop=("angle",) if angle_from else ())
    offset_info = None
    if angle_from:
        offs = [_wrap(f["angle"] - by_id[f["object"]]["instance"]["angle"]) for f in info["chosen"]
                if f.get("angle") is not None]
        if not offs:
            raise ValueError("no train fit produced an angle to compare with the static direction")
        c = _circ_median(offs)
        spec["angle_offset"] = c
        offset_info = {"spread_mad": _mad(offs, True, c), "n": len(offs), "min": min(_wrap(x - c) for x in offs),
                       "max": max(_wrap(x - c) for x in offs)}
        info["spread_mad"]["angle_offset"] = offset_info["spread_mad"]
    runs = lambda ids: [r for i in ids for r in by_id[i]["runs"]]
    noise = noise_report(runs(held_ids), runs(train_ids), fits, pos_field, axes, t_field)
    warnings += noise["warnings"]
    tol = tolerance_from_noise(noise["tolerance_noise"], [pos_field], k=k)
    max_t = max(float(s[t_field]) - (spec.get("t0") or 0.0) for i in by_id for s in by_id[i]["samples"])
    reach = abs(float(spec.get("speed", 0.0))) * max(max_t, 0.0)  # distance covered by the longest life
    if angle_from and reach > 0 and offset_info["spread_mad"] * reach > tol[pos_field]["abs"]:
        warnings.append(f"static direction '{angle_from}' explains the fitted heading only to "
                        f"{offset_info['spread_mad']:.3g} rad (scaled MAD) -> {offset_info['spread_mad'] * reach:.3g} "
                        f"units over {reach:.4g} units of travel > tolerance {tol[pos_field]['abs']:.4g}: "
                        "wrong field, wrong axes, or a heading that is not this field")
    clusters = []
    if not angle_from and reach > 0:
        clusters = angle_clusters([f["angle"] for f in fits if f.get("angle") is not None],
                                  tol[pos_field]["abs"] / reach)
        if len(clusters) > 1:
            warnings.append(f"{len(clusters)} discrete heading clusters among train fits "
                            f"({', '.join('%.4f rad x%s' % (c_['angle'], c_['n']) for c_ in clusters)}): one spec angle "
                            "cannot fit them all. Record a direction static (track --static NAME) and pass "
                            "--angle-from NAME; cases are NOT split automatically")
    for i in held_ids:  # glitch samples = outliers of the held-out trace's OWN robust fit
        o = by_id[i]
        try:
            m = model_select(o["samples"], pos_field, t_field, origin=o["origin"], axes=axes,
                             freq_range=freq_range)
            o["dropped"] = list(m["fits"][m["best"]]["outlier_indices"])
        except (ValueError, KeyError, IndexError):
            o["dropped"] = []
        if o["dropped"]:
            warnings.append(f"held-out {i}: dropped {len(o['dropped'])} glitch sample(s) {o['dropped']}")
        why = drop_problem(o["dropped"], len(o["samples"]) - len(o["dropped"]))
        if why:
            warnings.append(f"held-out {i}: {why}; its case will not count as verified")
    fit_shas = sorted(by_id[i]["sha"] for i in train_ids)
    rule_prov = {"trim_ends": trim_ends, "regular_tol": regular_tol, "time_field": t_field,
                 "applied_to": "train fits, noise estimate and held-out cases alike; uses the time axis only"}
    n_tr, n_he = len(train_ids), len(held_ids)
    cdir = os.path.join(out_dir, "cases")
    os.makedirs(cdir, exist_ok=True)
    _clear_earlier_cases(cdir, {f"case_{i}.json" for i in held_ids})
    written = []
    for i in held_ids:
        o = by_id[i]
        prov = {"split": "heldout", "fit_trace_sha256s": fit_shas, "case_trace_sha256": o["sha"],
                "spec_source": "train-fit", "n_train": n_tr, "n_heldout": n_he, "seed": seed}
        samples, dropped = o["samples"], o["dropped"]
        if dropped:
            samples = [s for j, s in enumerate(samples) if j not in set(dropped)]
        prov["dropped_outlier_indices"] = dropped
        prov["dropped_by"] = "own-trace robust fit (4.5 scaled MAD), independent of the train fit"
        if o["rule"]:
            prov["sample_rule"] = {**rule_prov, "dropped_original_indices": o["rule"]["dropped"],
                                   "n_original": o["rule"]["n"], "median_step": o["rule"]["median_step"]}
        inst = None
        if o["instance"]:
            inst = {"inputs": o["instance"]["inputs"]}
            if angle_from:
                inst["angle"] = o["instance"]["angle"]
            prov["instance_inputs"] = {
                "fields": sorted(o["instance"]["inputs"]), "angle_from": angle_from,
                "source": "trace header static: read from process memory by the tracker at life start/end; "
                          "not fitted and not taken from this case's positions",
                "static_consistent": o["instance"]["static_consistent"],
                "mutated": False}
        c = trace_to_case(samples, pos_field, t_field, tol, spec=spec, origin=o["origin"],
                          trace_file=o["file"], object_id=i, axes=axes, provenance_extra=prov, instance=inst)
        fp = os.path.join(cdir, f"case_{i}.json")
        with open(fp, "w", encoding="utf8", newline="\n") as fh:
            json.dump(c, fh, sort_keys=True)
        written.append(fp)
    src = f"train-fit: median over {info['n_agree']}/{n_tr} train objects, model_select -> {spec['model']}"
    ev_base = {"fit_trace_sha256s": fit_shas, "n_train": n_tr, "n_heldout": n_he, "seed": seed,
               "model_counts": info["model_counts"]}
    claims = [{"name": "model", "value": spec["model"], "source": src, "evidence": ev_base}]
    for key, v in spec.items():
        if key != "model":
            claims.append({"name": key, "value": v, "source": src,
                           "evidence": {**ev_base, "spread_mad": info["spread_mad"][key]}})
    if angle_from:
        claims.append({"name": "instance_angle_from", "value": angle_from,
                       "source": "per-instance input: static header field read from memory at spawn (not fitted)",
                       "evidence": {"fields": sorted(set(input_static) | {angle_from}), "angle_offset": offset_info}})
    if trim_ends or regular_tol is not None:
        claims.append({"name": "sample_rule", "value": rule_prov,
                       "source": "recorded rule; chosen by the user, applied identically to train and held-out",
                       "evidence": {"n_objects_excluded": len(excluded),
                                    "dropped_total": sum(len(o["rule"]["dropped"]) for o in objs if o["rule"]),
                                    "samples_total": sum(o["rule"]["n"] for o in objs if o["rule"])}})
    claims.append({"name": "noise_floor", "value": noise["tolerance_noise"],
                   "source": noise["tolerance_noise_source"], "evidence": noise})
    claims.append({"name": "tolerance_abs", "value": tol[pos_field]["abs"],
                   "source": f"{k} x noise_floor", "evidence": {"k": k, "noise": noise["tolerance_noise"]}})
    write_spec(os.path.join(out_dir, "spec.json"), claims, game)
    return {"spec": spec, "noise": noise, "tolerance": tol[pos_field]["abs"], "cases": written,
            "train": train_ids, "heldout": held_ids, "n_train": n_tr, "n_heldout": n_he,
            "skipped": skipped, "excluded": excluded, "clusters": clusters, "angle_offset": offset_info,
            "warnings": warnings, "model_counts": info["model_counts"],
            "spec_file": os.path.join(out_dir, "spec.json")}


def cli_cases_import_capture(args) -> int:
    path = getattr(args, "file", None)
    out = getattr(args, "out", None)
    if not path or not out:
        print("cases import-capture: need FILE and --out DIR")
        return 2
    try:
        files = import_capture(path, out, getattr(args, "pos_field", None) or "pos",
                               getattr(args, "t_field", None) or "elapsed")
    except (OSError, ValueError, KeyError) as e:
        print(f"cases import-capture: {e}")
        return 2
    print(json.dumps({"written": files}) if getattr(args, "json", False)
          else f"wrote {len(files)} trace files to {out}")
    return 0


def cli_cases_build(args) -> int:
    g = lambda n, d=None: getattr(args, n, d) if getattr(args, n, None) is not None else d
    if not g("traces") or not g("out"):
        print("cases build: need --traces PATH and --out DIR")
        return 2
    try:
        axes = tuple(int(v) for v in _parse_floats(g("axes", "0,1")))
        origin = _parse_floats(g("origin"))
        if origin is not None:
            origin = list(origin_vec(origin, axes)) if len(origin) == 2 else origin
        fr = _parse_floats(g("freq_range"))
        freq_range = (2 * math.pi * fr[0], 2 * math.pi * fr[1]) if fr else None
        r = build_cases(g("traces"), g("out"), g("heldout_frac", 0.3), g("seed", 0), g("pos_field", "pos"),
                        g("t_field", "elapsed"), g("x_field"), g("y_field"), g("z_field"), axes, origin,
                        freq_range, g("k", 4.0), input_static=tuple(g("input_static", []) or []),
                        angle_from=g("angle_from"), trim_ends=int(g("trim_ends", 0)),
                        regular_tol=g("regular_tol"))
    except (OSError, ValueError, KeyError, IndexError) as e:
        print(f"cases build: {e}")
        return 2
    if g("json"):
        print(json.dumps(r))
        return 0
    n = r["noise"]
    print(f"split: {r['n_train']} train / {r['n_heldout']} held-out; model counts {r['model_counts']}")
    print("spec: " + ", ".join(f"{k}={v:.6g}" if isinstance(v, float) else f"{k}={v}" for k, v in r["spec"].items()))
    print(f"noise: diff2_heldout mad={n['diff2_heldout']['rms']:.4g}/clipped-rms={n['diff2_heldout']['rms_clipped']:.4g} "
          f"diff2_train mad={n['diff2_train']['rms']:.4g}/clipped-rms={n['diff2_train']['rms_clipped']:.4g} "
          f"fit_residual={n['fit_residual']['rms']:.4g} -> tolerance noise {n['tolerance_noise']:.4g} "
          f"(max of independent diff2 estimates), tolerance abs {r['tolerance']:.4g}")
    if r.get("angle_offset"):
        ao = r["angle_offset"]
        print(f"per-instance heading from static field; shared angle_offset spread (scaled MAD) {ao['spread_mad']:.3g} rad over {ao['n']} train objects")
    for w in r["warnings"]:
        print(f"warning: {w}")
    print(f"wrote {len(r['cases'])} held-out cases to {os.path.join(g('out'), 'cases')} and {r['spec_file']}")
    return 0
