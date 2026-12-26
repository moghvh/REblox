"""Traces -> case JSON.

A case is {inputs:[], tape:[], trace:[...], tolerance, provenance, scenario}. `case_problem`
needs inputs/tape/trace arrays and a non-empty trace. The runner hands the port the case minus
`trace`, so `scenario` carries what the port needs to produce a prediction: the time axis
(`times`), the origin, the shared model spec and, optionally, `instance` (per-instance inputs read
from memory at spawn, e.g. the heading angle; data for the port, never fitted or mutated). The recorded trace is only ever the answer key.
"""
from __future__ import annotations

import os
import random

from ..trace.bundle import sha256_file


def case_problem(c) -> str | None:
    """Why this is not a usable case, or None."""
    if not isinstance(c, dict):
        return 'it is not an object with "inputs", "tape" and "trace"'
    for k in ("inputs", "tape", "trace"):
        if not isinstance(c.get(k), list):
            return f'no "{k}" array'
    if not c["trace"]:
        return '"trace" is empty'
    return None


def tolerance_from_noise(noise_rms: float, fields: list[str], k: float = 4.0) -> dict:
    """Per-field absolute tolerance = k * measured noise RMS. Derived, never hand-loosened."""
    if not noise_rms or noise_rms <= 0:
        raise ValueError("noise floor must be > 0 (measure it; do not guess)")
    return {f: {"abs": float(k * noise_rms), "metric": "max_abs_component",
                "noise_rms": float(noise_rms), "k": float(k)} for f in fields}


def trace_to_case(samples: list[dict], pos_field: str, t_field: str, tolerance: dict,
                  spec: dict | None = None, origin=None, trace_file: str | None = None,
                  object_id: str = "", header: dict | None = None, axes=(0, 1),
                  provenance_extra: dict | None = None, instance: dict | None = None) -> dict:
    """One object instance's samples -> one case. Trace rows: {t, <pos_field>} only."""
    if not samples:
        raise ValueError("no samples")
    rows = [{"t": float(s[t_field]), pos_field: list(s[pos_field])} for s in samples]
    prov = {"trace_file": os.path.basename(trace_file) if trace_file else None,
            "sha256": sha256_file(trace_file) if trace_file and os.path.exists(trace_file) else None,
            "object": object_id, "n_samples": len(rows), "pos_field": pos_field, "t_field": t_field}
    if header:
        prov["capture"] = header.get("capture", {})
    if provenance_extra:
        prov.update(provenance_extra)
    case = {"inputs": [], "tape": [], "trace": rows, "tolerance": tolerance,
            "scenario": {"times": [r["t"] for r in rows], "pos_field": pos_field,
                         "axes": list(axes),
                         "origin": list(origin) if origin is not None else None,
                         "spec": dict(spec or {})},
            "provenance": prov}
    if instance:
        case["scenario"]["instance"] = instance
    p = case_problem(case)
    if p:
        raise ValueError(p)
    return case


def heldout_split(objects, frac: float = 0.3, seed: int = 0):
    """Deterministic split by object instance -> (train, heldout). Sorted then seeded shuffle."""
    objs = sorted(objects, key=str)
    if len(objs) < 2:
        return objs, []
    rnd = random.Random(seed)
    idx = list(range(len(objs)))
    rnd.shuffle(idx)
    n_held = min(len(objs) - 1, max(1, round(frac * len(objs))))
    held = sorted(idx[:n_held])
    train = sorted(idx[n_held:])
    return [objs[i] for i in train], [objs[i] for i in held]


# A glitch is a sample or two. More in a row, or more than a few and a tenth of the life, is behaviour that the
# held-out trace's own fit removed, and the spec was never scored on it.
GLITCH_RUN, GLITCH_FREE, GLITCH_FRAC = 2, 3, 0.1


def drop_problem(dropped, n_scored: int) -> str | None:
    """Why the dropped sample indices are too much to call glitches, or None."""
    idx = sorted(dropped or ())
    run = longest = 0
    for i, j in enumerate(idx):
        run = run + 1 if i and j == idx[i - 1] + 1 else 1
        longest = max(longest, run)
    if longest > GLITCH_RUN:
        return f"{longest} consecutive samples were dropped by the case's own fit and never scored"
    if len(idx) > GLITCH_FREE and len(idx) > GLITCH_FRAC * (len(idx) + n_scored):
        return f"{len(idx)} of {len(idx) + n_scored} samples were dropped by the case's own fit and never scored"
    return None


def case_label(case: dict) -> tuple[str, str | None]:
    """("verified", None) only for a held-out case whose trace was never used to fit the spec and was scored but
    for isolated glitches. Otherwise ("in-sample", reason) or ("unverified", reason)."""
    p = case.get("provenance") or {}
    if p.get("split") != "heldout":
        return "in-sample", f"provenance.split is {p.get('split')!r}, not 'heldout'"
    sha = p.get("case_trace_sha256")
    if not sha:
        return "in-sample", "provenance has no case_trace_sha256"
    fits = p.get("fit_trace_sha256s")
    if not isinstance(fits, list):
        return "in-sample", "provenance has no fit_trace_sha256s list"
    if sha in fits:
        return "in-sample", "case trace sha256 is among the traces the spec was fitted on (circular)"
    why = drop_problem(p.get("dropped_outlier_indices"), len(case.get("trace") or ()))
    if why:
        return "unverified", why
    return "verified", None
