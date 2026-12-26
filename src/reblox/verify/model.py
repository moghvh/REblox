"""Reference evaluator for the motion spec (used only to size mutation perturbations).

pos(t) = origin + f * speed * (t - t0) + rot90(f) * amplitude * sin(2 pi freq_hz (t - t0) + phi)
with f = (cos angle, sin angle) in the plane `axes`. A spec without amplitude is linear.

Shared dynamics live in `spec`. Per-instance initial conditions live in `instance` (and `origin`):
when the spec has no `angle`, the heading is instance["angle"] + spec["angle_offset"] (the angle
comes from a static field read from memory at spawn, the offset is shared and fitted on train).
"""
from __future__ import annotations

import math

import numpy as np


def effective_angle(spec: dict, instance: dict | None = None) -> float:
    if "angle" in spec:
        return float(spec["angle"])
    if instance is None or instance.get("angle") is None:
        raise ValueError("spec has no angle and the case carries no instance angle")
    return float(instance["angle"]) + float(spec.get("angle_offset", 0.0) or 0.0)


def predict_positions(spec: dict, origin, times, axes=(0, 1), instance: dict | None = None) -> np.ndarray:
    """(n, 3) positions; components outside `axes` stay at the origin value."""
    o = [float(x) for x in origin] + [0.0] * (3 - len(origin))
    t = np.asarray(times, dtype=float)
    t0 = float(spec.get("t0") or 0.0)
    ang = effective_angle(spec, instance) if ("angle" in spec or instance) else 0.0
    fx, fy = math.cos(ang), math.sin(ang)
    a = float(spec.get("speed", 0.0)) * (t - t0)
    amp = float(spec.get("amplitude", 0.0) or 0.0)
    p = amp * np.sin(2 * math.pi * float(spec.get("freq_hz", 0.0) or 0.0) * (t - t0)
                     + float(spec.get("phi", 0.0) or 0.0))
    out = np.tile(np.array(o[:3], dtype=float), (len(t), 1))
    out[:, axes[0]] += fx * a - fy * p
    out[:, axes[1]] += fy * a + fx * p
    return out
