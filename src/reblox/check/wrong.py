"""A check is worth something only if a wrong rule fails it.

Give the rule as a function of its numbers and the case, and the measured value per case. `survivors` scales each
number up and down by itself and names the wrong versions the measurements would have let through."""
from __future__ import annotations


def failing(rule, numbers: dict, measured: dict, tolerance: float = 0.01) -> list:
    """Cases whose measured value is further from the rule than the tolerance (relative)."""
    out = []
    for case, got in measured.items():
        want = rule(numbers, case)
        if abs(got - want) > tolerance * max(abs(want), 1e-9):
            out.append(case)
    return out


def survivors(rule, numbers: dict, measured: dict, tolerance: float = 0.01, factors=(0.9, 1.1)) -> list[tuple[str, float]]:
    """(number, factor) of every wrong version that no case catches; empty when each number is really checked."""
    return [(k, f) for k in numbers for f in factors
            if not failing(rule, {**numbers, k: numbers[k] * f}, measured, tolerance)]


def top_speed(rows, span: int = 6, axes=(1, 3)) -> float:
    """Steady speed in a recorded walk: rows of (seconds, x, y, z), over the given axes (ground plane by default)."""
    v = sorted(sum((b[i] - a[i]) ** 2 for i in axes) ** 0.5 / (b[0] - a[0]) for a, b in zip(rows, rows[span:]) if b[0] > a[0])
    if not v:
        raise ValueError("too few frames")
    top = [x for x in v if x > 0.95 * v[int(len(v) * 0.9)]]
    return top[len(top) // 2]
