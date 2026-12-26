"""Trace / session / spec file formats (json, jsonl). No memory addresses are stored."""
from __future__ import annotations

import hashlib
import json
import os

CLAIM_KEYS = ("name", "value", "source", "evidence")


def write_trace(path: str, header: dict, samples: list[dict]) -> None:
    h = dict(header)
    h.setdefault("kind", "trace_header")
    h.setdefault("schema", 1)
    h["n_samples"] = len(samples)
    with open(path, "w", encoding="utf8", newline="\n") as f:
        f.write(json.dumps(h, sort_keys=True) + "\n")
        for s in samples:
            f.write(json.dumps(s, sort_keys=True) + "\n")


def read_trace(path: str) -> tuple[dict, list[dict]]:
    with open(path, encoding="utf8") as f:
        lines = [ln for ln in f.read().splitlines() if ln.strip()]
    if not lines:
        raise ValueError(f"{path}: empty trace")
    header = json.loads(lines[0])
    if header.get("kind") != "trace_header":
        raise ValueError(f"{path}: first line is not a trace_header")
    return header, [json.loads(ln) for ln in lines[1:]]


def with_pos(samples: list[dict], out_field: str = "pos", x_field=None, y_field=None, z_field=None) -> list[dict]:
    """Return samples with out_field = [x, y, z] built from separate scalar fields.
    Missing fields default to 0.0 only if no name was given for them."""
    if not (x_field or y_field or z_field):
        return samples
    out = []
    for s in samples:
        v = [float(s[f]) if f else 0.0 for f in (x_field, y_field, z_field)]
        out.append({**s, out_field: v})
    return out


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_json(path: str, obj) -> None:
    with open(path, "w", encoding="utf8", newline="\n") as f:
        json.dump(obj, f, indent=2, sort_keys=True)
        f.write("\n")


def write_session(path: str, session: dict) -> None:
    _write_json(path, {"schema": 1, **session})


def read_session(path: str) -> dict:
    with open(path, encoding="utf8") as f:
        return json.load(f)


def check_claims(claims: list[dict]) -> None:
    for i, c in enumerate(claims):
        miss = [k for k in CLAIM_KEYS if k not in c]
        if miss:
            raise ValueError(f"claim {i} missing {miss}")


def write_spec(path: str, claims: list[dict], game: str = "") -> None:
    """spec.json: every claim carries value, source (how obtained) and evidence (trace/fit ref)."""
    check_claims(claims)
    _write_json(path, {"schema": 1, "game": game, "claims": claims})


def read_spec(path: str) -> dict:
    with open(path, encoding="utf8") as f:
        spec = json.load(f)
    check_claims(spec.get("claims", []))
    return spec


def spec_values(spec: dict) -> dict:
    return {c["name"]: c["value"] for c in spec["claims"]}


def ensure_dir(path: str) -> None:
    os.makedirs(path, exist_ok=True)


def angle_of(value, axes=(0, 1)) -> float:
    """Direction angle (rad, [0, 2pi)) from a static header value: a scalar is taken as radians; a
    vector (len == len(axes) in axes order, or indexed by axes) as atan2(second, first)."""
    import math
    if isinstance(value, bool):
        raise ValueError("direction static is a bool")
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise ValueError("direction static is not finite")
        return float(value) % (2 * math.pi)
    if not isinstance(value, list) or not value or not all(isinstance(v, (int, float)) for v in value):
        raise ValueError(f"direction static must be a number or a numeric vector, got {value!r}")
    if len(value) == len(axes):
        a, b = float(value[0]), float(value[1])
    elif len(value) > max(axes):
        a, b = float(value[axes[0]]), float(value[axes[1]])
    else:
        raise ValueError(f"direction vector {value!r} too short for axes {tuple(axes)}")
    if not (math.isfinite(a) and math.isfinite(b)) or math.hypot(a, b) <= 0:
        raise ValueError(f"direction vector {value!r} has no usable direction in axes {tuple(axes)}")
    return math.atan2(b, a) % (2 * math.pi)


def life_filter(times: list[float], trim_ends: int = 0, regular_tol: float | None = None) -> tuple[list[int], dict]:
    """Sample-selection rule for one life, using ONLY the time axis (never positions), so it cannot
    be tuned to a residual and is applied identically to train and held-out lives.

    trim_ends N: drop the first and last N samples (at a life's boundary the position field and the
    time field are not yet / no longer in step).
    regular_tol r: keep a sample only if every adjacent step of the time axis (original neighbours)
    is within r (relative) of the life's own median step, i.e. no frame hitch next to it.
    Returns (kept original indices, info)."""
    n = len(times)
    keep = [True] * n
    for i in range(min(trim_ends, n)):
        keep[i] = False
    for i in range(max(n - trim_ends, 0), n):
        keep[i] = False
    ref = None
    if regular_tol is not None and n >= 3:
        steps = sorted(b - a for a, b in zip(times, times[1:]) if b > a)
        ref = steps[len(steps) // 2] if steps else None
        if ref is None:
            keep = [False] * n
        else:
            for i in range(n):
                nb = []
                if i > 0:
                    nb.append(times[i] - times[i - 1])
                if i < n - 1:
                    nb.append(times[i + 1] - times[i])
                if any(abs(d / ref - 1.0) > regular_tol for d in nb):
                    keep[i] = False
    kept = [i for i, k in enumerate(keep) if k]
    return kept, {"n": n, "n_kept": len(kept), "dropped": [i for i, k in enumerate(keep) if not k],
                  "median_step": ref}


def contiguous_runs(kept: list[int]) -> list[list[int]]:
    """Group sorted original indices into runs of consecutive indices."""
    runs: list[list[int]] = []
    for i in kept:
        if runs and runs[-1][-1] == i - 1:
            runs[-1].append(i)
        else:
            runs.append([i])
    return runs
