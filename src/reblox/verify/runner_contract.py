"""Run a port over cases and compare with measured-noise tolerance.

Port protocol: stdin = case JSON without `trace`; stdout = {"trace":[...],"tapeUsed":N}
(first line starting with "{" onward).
"""
from __future__ import annotations

import copy
import json
import math
import os
import subprocess
from typing import Iterable

import numpy as np

from .cases import case_label
from .model import predict_positions


def run_port(cmd: list[str], case: dict, cwd: str | None = None, timeout: float = 120.0) -> dict:
    stdin = {k: v for k, v in case.items() if k != "trace"}
    try:
        r = subprocess.run(cmd, input=json.dumps(stdin), capture_output=True, text=True,
                           cwd=cwd, timeout=timeout)
    except FileNotFoundError:
        return {"error": f"{cmd[0]} not found"}
    except subprocess.TimeoutExpired:
        return {"error": f"port did not finish within {timeout} s"}
    if r.returncode != 0:
        tail = " | ".join(r.stderr.strip().splitlines()[-2:])
        return {"error": f"port exited {r.returncode}: {tail}"}
    lines = r.stdout.split("\n")
    start = next((i for i, ln in enumerate(lines) if ln.startswith("{")), -1)
    tries = [r.stdout] if start < 0 else [lines[start], "\n".join(lines[start:])]
    for text in tries:
        try:
            out = json.loads(text)
        except ValueError:
            continue
        if not isinstance(out, dict) or not isinstance(out.get("trace"), list):
            return {"error": 'port output has no "trace" array'}
        t = out.get("tapeUsed")
        if not isinstance(t, int) or isinstance(t, bool) or t < 0:
            return {"error": 'port output has no valid "tapeUsed"'}
        return out
    return {"error": "port printed something that is not JSON"}


def _gap(x, y) -> float:
    """|x - y|, infinite when it cannot be measured: NaN compares False with every tolerance."""
    if not (isinstance(x, (int, float)) and isinstance(y, (int, float))):
        return math.inf
    d = abs(x - y)
    return d if math.isfinite(d) else math.inf


def _diff(a, b) -> float | None:
    if isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool):
        return _gap(a, b)
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        return max((_gap(x, y) for x, y in zip(a, b)), default=0.0)
    return None


def compare_trace(expected: list[dict], actual: list[dict], tolerance: dict) -> dict:
    """Per-field check. Fields without a tolerance entry must match exactly (not time axis `t`)."""
    if len(expected) != len(actual):
        return {"passed": False, "max_error": {}, "first_fail": min(len(expected), len(actual)),
                "reason": f"trace length {len(actual)} != {len(expected)}"}
    max_err: dict[str, float] = {}
    first = None
    reason = None
    for i, (e, a) in enumerate(zip(expected, actual)):
        for k, ev in e.items():
            tol = tolerance.get(k, {}).get("abs", 0.0 if k != "t" else 1e-9)
            d = _diff(ev, a.get(k))
            if d is None:
                bad = ev != a.get(k)
                d = float("inf") if bad else 0.0
            max_err[k] = max(max_err.get(k, 0.0), d)
            if d > tol and first is None:
                first, reason = i, f"{k} off by {d:.6g} > {tol:.6g}"
    return {"passed": first is None, "max_error": max_err, "first_fail": first, "reason": reason}


def verify_cases(cmd: list[str], cases: Iterable[tuple[str, dict]], cwd: str | None = None,
                 timeout: float = 120.0) -> dict:
    results = []
    for name, case in cases:
        label = case_label(case)[0]
        dropped = len((case.get("provenance") or {}).get("dropped_outlier_indices") or ())
        out = run_port(cmd, case, cwd, timeout)
        if "error" in out:
            results.append({"case": name, "label": label, "dropped": dropped, "passed": False, "error": out["error"],
                            "max_error": {}, "first_fail": None})
            continue
        cmp_ = compare_trace(case["trace"], out["trace"], case.get("tolerance", {}))
        results.append({"case": name, "label": label, "dropped": dropped, **cmp_})
    return {"passed": sum(r["passed"] for r in results), "total": len(results),
            "n_verified": sum(r["label"] == "verified" for r in results),
            "n_insample": sum(r["label"] == "in-sample" for r in results),
            "n_unverified": sum(r["label"] == "unverified" for r in results),
            "n_dropped_samples": sum(r["dropped"] for r in results),
            "ok": all(r["passed"] for r in results) and bool(results), "results": results}


def frame_of(case: dict) -> float:
    """Median sample dt of the case's time axis. No fallback: error if it cannot be measured."""
    ts = case.get("scenario", {}).get("times", [])
    d = sorted(b - a for a, b in zip(ts, ts[1:]) if b > a)
    if not d:
        raise ValueError("cannot derive frame time: case has fewer than 2 increasing sample times")
    return d[len(d) // 2]


def _case_tol(case: dict) -> float:
    pf = case.get("scenario", {}).get("pos_field", "pos")
    return float(case.get("tolerance", {}).get(pf, {}).get("abs", 0.0))


def _model_displacement(cases, base_specs, mspecs, base_orig, new_orig) -> float:
    """Max |component| change of the reference model's predicted positions (any case)."""
    worst = 0.0
    for (_n, c), bs, ms, bo, no in zip(cases, base_specs, mspecs, base_orig, new_orig):
        sc = c["scenario"]
        ts, ax = sc["times"], sc.get("axes", [0, 1])
        inst = sc.get("instance")
        a = predict_positions(bs, bo, ts, ax, inst)
        b = predict_positions(ms, no, ts, ax, inst)
        worst = max(worst, float(np.abs(a - b).max()))
    return worst


def _initial_delta(key: str, spec: dict, tol: float, max_t: float) -> float:
    """First guess of a perturbation whose predicted displacement is ~2 tol."""
    sp = abs(float(spec.get("speed", 0.0))) or 1.0
    amp = abs(float(spec.get("amplitude", 0.0)))
    mt = max(max_t, 1e-9)
    if key == "speed":
        return 2 * tol / mt
    if key == "t0":
        return 2 * tol / sp
    if key in ("angle", "angle_offset"):
        return 2 * tol / (sp * mt)
    if key == "amplitude":
        return 2 * tol
    if key == "freq_hz":
        return (2 * tol / (amp * mt) / (2 * math.pi)) if amp else 2 * tol
    if key == "phi":
        return (2 * tol / amp) if amp else 2 * tol
    return max(0.1 * abs(float(spec.get(key, 0.0))), 2 * tol)


def _plan_mutations(cases, tol: float) -> list[dict]:
    """Every numeric spec param and every origin component, with a delta sized from the model so
    the predicted displacement change is >= 2 tol. `scenario.instance` (per-instance inputs such as
    the heading read from memory at spawn) is data and is never mutated; the shared `angle_offset`
    is what makes the heading mutable."""
    spec0 = cases[0][1]["scenario"].get("spec", {})
    max_t = 0.0
    for _n, c in cases:
        ts = c["scenario"]["times"]
        t0 = c["scenario"].get("spec", {}).get("t0", 0.0) or 0.0
        max_t = max(max_t, max(ts) - t0)
    base_specs = [dict(c["scenario"].get("spec", {})) for _n, c in cases]
    base_orig = [list(c["scenario"].get("origin") or []) for _n, c in cases]
    targets = []
    for k, v in spec0.items():
        if isinstance(v, bool):
            continue
        if isinstance(v, (int, float)):
            targets.append(("spec", k, None, float(v)))
        elif isinstance(v, list) and v and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in v):
            targets += [("spec", k, i, float(x)) for i, x in enumerate(v)]
    for i in range(len(base_orig[0])):
        targets.append(("origin", "origin", i, float(base_orig[0][i])))
    plan = []
    for kind, key, idx, val in targets:
        delta = _initial_delta(key, spec0, tol, max_t)
        disp = 0.0
        for _ in range(25):
            ms, no = [], []
            for s, o in zip(base_specs, base_orig):
                s2, o2 = copy.deepcopy(s), list(o)
                if kind == "spec" and key in s2:
                    if idx is None:
                        s2[key] = s2[key] + delta
                    else:
                        s2[key][idx] = s2[key][idx] + delta
                elif kind == "origin" and idx < len(o2):
                    o2[idx] = o2[idx] + delta
                ms.append(s2); no.append(o2)
            disp = _model_displacement(cases, base_specs, ms, base_orig, no)
            if disp >= 2 * tol:
                break
            if disp <= 1e-12:
                delta *= 4
                if abs(delta) > 1e9:
                    break
            else:
                delta *= min(8.0, 1.05 * 2 * tol / disp)
        plan.append({"kind": kind, "key": key, "idx": idx, "base": val, "delta": float(delta),
                     "predicted_displacement": float(disp), "sensitive": disp >= 2 * tol})
    return plan


def _label(m: dict) -> str:
    nm = m["key"] if m["idx"] is None else f"{m['key']}[{m['idx']}]"
    return f"{nm}{m['delta']:+.6g}"


def mutate_verify(cmd: list[str], cases: list[tuple[str, dict]], cwd: str | None = None,
                  frame: float | None = None, spec_file: str | None = None,
                  timeout: float = 120.0) -> dict:
    """Every perturbation must make at least one case FAIL by comparison; otherwise the cases
    cannot tell a correct spec from a wrong one (tolerance too loose / cases too weak).

    The baseline (unmutated) runs first: if it does not pass, nothing is concluded (ok=False).
    A mutant is "killed" only if the port ran cleanly on every case and a comparison failed; a
    crash/timeout is status "error", never a kill. Each numeric spec param and each origin / vector
    component is perturbed by an amount sized so the model-predicted displacement change is
    >= 2x the case tolerance; that amount is reported as the minimum detectable perturbation.

    By default the perturbed spec is passed in each case's scenario.spec (what the port reads on
    stdin). With spec_file, a {name: value} JSON file the port reads from disk is rewritten for
    each scalar mutant and restored afterwards.
    """
    base = verify_cases(cmd, cases, cwd, timeout)
    if not base["ok"]:
        return {"ok": False, "reason": "baseline failed", "baseline": base, "mutations": [],
                "survivors": [], "errors": [], "min_detectable": {}}
    try:
        fr = frame if frame is not None else frame_of(cases[0][1])
    except ValueError as e:
        return {"ok": False, "reason": str(e), "mutations": [], "survivors": [], "errors": [],
                "min_detectable": {}}
    tol = max(_case_tol(c) for _n, c in cases)
    if tol <= 0:
        return {"ok": False, "reason": "cases carry no positive tolerance", "mutations": [],
                "survivors": [], "errors": [], "min_detectable": {}}
    plan = _plan_mutations(cases, tol)
    out = []
    original = None
    if spec_file:
        with open(spec_file, encoding="utf8") as f:
            original = f.read()
    try:
        for m in plan:
            mcases = []
            for n, c in cases:
                c2 = copy.deepcopy(c)
                sc = c2["scenario"]
                if m["kind"] == "spec":
                    if m["idx"] is None:
                        sc["spec"][m["key"]] += m["delta"]
                    else:
                        sc["spec"][m["key"]][m["idx"]] += m["delta"]
                else:
                    sc["origin"][m["idx"]] += m["delta"]
                mcases.append((n, c2))
            if spec_file and m["kind"] == "spec" and m["idx"] is None:
                cur = json.loads(original)
                if m["key"] in cur:
                    cur[m["key"]] = cur[m["key"]] + m["delta"]
                with open(spec_file, "w", encoding="utf8") as f:
                    json.dump(cur, f)
            rep = verify_cases(cmd, mcases, cwd, timeout)
            errs = [r["error"] for r in rep["results"] if "error" in r]
            if errs:
                status = "error"
            elif rep["ok"]:
                status = "survived"
            else:
                status = "killed"
            out.append({"mutation": _label(m), "param": m["key"] if m["idx"] is None else f"{m['key']}[{m['idx']}]", "delta": m["delta"],
                        "relative": (m["delta"] / m["base"]) if m["base"] else None,
                        "predicted_displacement": m["predicted_displacement"],
                        "model_sensitive": m["sensitive"], "status": status,
                        "killed": status == "killed",
                        "failed_cases": rep["total"] - rep["passed"], "total": rep["total"],
                        "error": errs[0] if errs else None})
    finally:
        if spec_file and original is not None:
            with open(spec_file, "w", encoding="utf8") as f:
                f.write(original)
    survivors = [m["mutation"] for m in out if m["status"] == "survived"]
    errors = [m["mutation"] for m in out if m["status"] == "error"]
    return {"mutations": out, "survivors": survivors, "errors": errors, "frame": fr,
            "tolerance": tol, "min_detectable": {m["param"]: m["delta"] for m in out},
            "ok": bool(out) and all(m["killed"] for m in out)}


def load_cases(path: str) -> list[tuple[str, dict]]:
    if os.path.isdir(path):
        files = sorted(os.path.join(path, f) for f in os.listdir(path) if f.endswith(".json"))
    else:
        files = [path]
    cases = []
    for f in files:
        with open(f, encoding="utf8") as fh:
            cases.append((os.path.basename(f), json.load(fh)))
    return cases


def split_command(text: str, windows: bool | None = None) -> list[str]:
    """--port-cmd into arguments. On Windows a backslash is a path separator, never an escape."""
    import shlex
    lex = shlex.shlex(text, posix=True)
    lex.whitespace_split, lex.commenters = True, ""
    if os.name == "nt" if windows is None else windows:
        lex.escape = ""
    return list(lex)


def cli_verify(args) -> int:
    g = lambda n, d=None: getattr(args, n, d) if getattr(args, n, None) is not None else d
    path = g("cases") or g("source")
    cmd = g("port_cmd")
    if isinstance(cmd, str):
        cmd = split_command(cmd)
    if not path or not cmd:
        print("verify: need --cases PATH and --port-cmd 'CMD ARGS'")
        return 2
    cases = load_cases(path)
    bad = [(n, case_label(c)[1]) for n, c in cases if case_label(c)[0] != "verified"]
    if bad and not g("allow_insample"):
        print("verify: refusing cases that are not held-out evidence "
              "(use --allow-insample to run them labelled 'in-sample' or 'unverified'):")
        for n, why in bad:
            print(f"  {n}: {why}")
        return 2
    cwd = g("cwd")
    rep = verify_cases(cmd, cases, cwd)
    code = 0 if rep["ok"] else 1
    mrep = None
    if g("mutate"):
        mrep = mutate_verify(cmd, cases, cwd, frame=g("frame"), spec_file=g("spec_file"))
        if not mrep["ok"]:
            code = 1
    if g("json"):
        print(json.dumps({"verify": rep, "mutate": mrep}))
    else:
        for r in rep["results"]:
            tag = "PASS" if r["passed"] else "FAIL"
            extra = r.get("error") or r.get("reason") or ""
            if r["dropped"]:
                extra = f"(not scored: {r['dropped']} dropped sample(s)) {extra}"
            print(f"  {tag} [{r['label']}] {r['case']} max_error={r['max_error']} "
                  f"first_fail={r['first_fail']} {extra}")
        print(f"{rep['passed']}/{rep['total']} cases pass "
              f"({rep['n_verified']} verified held-out, {rep['n_insample']} in-sample, "
              f"{rep['n_unverified']} unverified; {rep['n_dropped_samples']} dropped sample(s) not scored)")
        if mrep:
            if mrep.get("reason"):
                print(f"  mutate: {mrep['reason']}")
            for m in mrep["mutations"]:
                print(f"  mutant {m['mutation']}: {m['status'].upper()} "
                      f"(predicted displacement {m['predicted_displacement']:.4g})")
            if mrep.get("min_detectable"):
                print("  min detectable perturbation: "
                      + ", ".join(f"{k}={v:.4g}" for k, v in mrep["min_detectable"].items()))
    return code
