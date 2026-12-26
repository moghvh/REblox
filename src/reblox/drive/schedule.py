"""Key schedules: pure data + validation + a deterministic excitation generator. No OS calls."""
from __future__ import annotations

import hashlib
import json
import math
import random

DEFAULT_ALLOWED = ("W", "A", "S", "D", "Space")
DEFAULT_MAX_DURATION = 300.0
HARD_MAX_DURATION = 900.0

# Keys the Windows backend can send (name -> (scancode, extended)). Anything else is unsupported.
# Mouse buttons are separate (MOUSE_BUTTONS): opt-in only, never in DEFAULT_ALLOWED.
SCANCODES: dict[str, tuple[int, bool]] = {
    **{c: (sc, False) for c, sc in zip("QWERTYUIOP", range(0x10, 0x1A))},
    **{c: (sc, False) for c, sc in zip("ASDFGHJKL", range(0x1E, 0x27))},
    **{c: (sc, False) for c, sc in zip("ZXCVBNM", range(0x2C, 0x33))},
    **{c: (sc, False) for c, sc in zip("1234567890", range(0x02, 0x0C))},
    "Space": (0x39, False), "LShift": (0x2A, False), "LCtrl": (0x1D, False), "Tab": (0x0F, False),
    "Up": (0x48, True), "Down": (0x50, True), "Left": (0x4B, True), "Right": (0x4D, True),
}
MOUSE_BUTTONS = ("MouseLeft", "MouseRight")
ALL_KEYS = (*SCANCODES, *MOUSE_BUTTONS)
_CANON = {k.lower(): k for k in ALL_KEYS}
# Names of unsupported mouse inputs, rejected explicitly (middle/extra buttons, wheel, aliases).
MOUSE_NAMES = {"mouse", "lbutton", "rbutton", "mbutton", "click", "leftclick", "rightclick", "xbutton1", "xbutton2"}
ACTIONS = ("down", "up", "wait", "move")


class ScheduleError(ValueError):
    """A schedule or a guardrail setting is invalid. Raised before any input is sent."""


def canon_key(key) -> str:
    if not isinstance(key, str):
        raise ScheduleError(f"key must be a string, got {key!r}")
    k = key.strip().lower()
    if k not in _CANON and (k.startswith("mouse") or k in MOUSE_NAMES):
        raise ScheduleError(f"unsupported mouse input {key!r} (supported: {', '.join(MOUSE_BUTTONS)})")
    if k not in _CANON:
        raise ScheduleError(f"unsupported key {key!r} (supported: {', '.join(ALL_KEYS)})")
    return _CANON[k]


def allowed_set(allow_keys=()) -> frozenset[str]:
    return frozenset(DEFAULT_ALLOWED) | frozenset(canon_key(k) for k in (allow_keys or ()))


def effective_cap(max_duration: float | None) -> float:
    cap = DEFAULT_MAX_DURATION if max_duration is None else float(max_duration)
    if not math.isfinite(cap) or cap <= 0:
        raise ScheduleError(f"max_duration must be positive, got {max_duration!r}")
    if cap > HARD_MAX_DURATION:
        raise ScheduleError(f"max_duration {cap} exceeds the hard maximum {HARD_MAX_DURATION}")
    return cap


def steps_of(schedule) -> list[dict]:
    return list(schedule["steps"]) if isinstance(schedule, dict) else list(schedule)


def validate_schedule(schedule, allow_keys=(), max_duration: float | None = None) -> list[dict]:
    """Any malformed input (wrong types, huge numbers, missing keys) raises ScheduleError.
    See _validate for the rules."""
    try:
        return _validate(schedule, allow_keys, max_duration)
    except ScheduleError:
        raise
    except (OverflowError, KeyError, TypeError, AttributeError, IndexError, ValueError) as e:
        raise ScheduleError(f"malformed schedule: {type(e).__name__}: {e}") from e


def _validate(schedule, allow_keys=(), max_duration: float | None = None) -> list[dict]:
    """Return the normalised step list (keys canonicalised, floats) or raise ScheduleError.

    Rules: t finite, >= 0, non-decreasing; action in down/up/wait; down/up need an allowed key;
    no double down, no up of a key not held; every down has a later up; last t <= duration cap.
    """
    cap = effective_cap(max_duration)
    allowed = allowed_set(allow_keys)
    raw = steps_of(schedule)
    if not isinstance(raw, list):
        raise ScheduleError("steps must be a list")
    out, held, last_t = [], set(), 0.0
    for i, s in enumerate(raw):
        if not isinstance(s, dict) or "t" not in s or "action" not in s:
            raise ScheduleError(f"step {i}: needs 't' and 'action'")
        t, act = s["t"], s["action"]
        if isinstance(t, bool) or not isinstance(t, (int, float)) or not math.isfinite(t) or t < 0:
            raise ScheduleError(f"step {i}: bad time {t!r}")
        if t < last_t:
            raise ScheduleError(f"step {i}: times must be sorted ({t} < {last_t})")
        if act not in ACTIONS:
            raise ScheduleError(f"step {i}: unknown action {act!r}")
        last_t = float(t)
        if act == "wait":
            out.append({"t": float(t), "action": "wait"})
            continue
        if act == "move":
            if not allowed & set(MOUSE_BUTTONS):
                raise ScheduleError(f"step {i}: mouse moves need a mouse button in allow_keys (opt-in)")
            fx, fy = s.get("x"), s.get("y")
            for v in (fx, fy):
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not 0.0 <= v <= 1.0:
                    raise ScheduleError(f"step {i}: move x/y must be fractions within [0, 1], got {fx!r}, {fy!r}")
            out.append({"t": float(t), "action": "move", "x": float(fx), "y": float(fy)})
            continue
        k = canon_key(s.get("key"))
        if k not in allowed:
            raise ScheduleError(f"step {i}: key {k!r} is not allowed (use allow_keys to permit it)")
        if act == "down":
            if k in held:
                raise ScheduleError(f"step {i}: {k} is already down")
            held.add(k)
        else:
            if k not in held:
                raise ScheduleError(f"step {i}: {k} released but not held")
            held.discard(k)
        out.append({"t": float(t), "action": act, "key": k})
    if held:
        raise ScheduleError(f"keys never released: {sorted(held)}")
    if last_t > cap:
        raise ScheduleError(f"schedule duration {last_t:.1f}s exceeds cap {cap:.1f}s")
    return out


def duration_of(schedule) -> float:
    steps = steps_of(schedule)
    return max((float(s["t"]) for s in steps), default=0.0)


def freeze_steps(steps) -> tuple:
    """Immutable copy of validated steps: the run executes exactly this, nothing can edit it."""
    from types import MappingProxyType
    return tuple(MappingProxyType(dict(x)) for x in steps)


def schedule_hash(schedule) -> str:
    blob = json.dumps([dict(x) for x in steps_of(schedule)], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()


def save_schedule(path: str, schedule: dict) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(schedule, f, indent=1)


def load_schedule(path: str) -> dict:
    """A schedule file is {"seed":..,"duration":..,"steps":[..]} or a bare list of steps."""
    with open(path, encoding="utf-8") as f:
        doc = json.load(f)
    if isinstance(doc, list):
        doc = {"seed": None, "steps": doc}
    if not isinstance(doc, dict) or "steps" not in doc:
        raise ScheduleError(f"{path}: not a schedule (needs a 'steps' list)")
    return doc


_OPPOSITE = {"W": "S", "S": "W", "A": "D", "D": "A"}


def excitation(seed: int, duration: float, keys=("W", "A", "S", "D"), jumps: bool = False,
               max_duration: float | None = None, mouse: bool = False,
               mouse_buttons=("MouseLeft",)) -> dict:
    """Deterministic system-identification schedule: taps, long holds (2-4 s, reaching steady
    state), sudden stops, reversals, diagonals, idle gaps; Space jumps only if jumps=True.
    mouse=True adds open-loop click patterns (single click, held click 0.5-2 s, click bursts) at
    fixed fractional client-area positions (centre + a ring of 8 around it); the schedule is
    fixed up front, never reacting to game state. Every key press is released; last event time <= duration."""
    if not (isinstance(duration, (int, float)) and math.isfinite(duration) and duration > 0):
        raise ScheduleError(f"duration must be positive, got {duration!r}")
    cap = effective_cap(max_duration)  # checked before any generation work
    if duration > cap:
        raise ScheduleError(f"duration {duration} exceeds cap {cap}")
    keys = tuple(canon_key(k) for k in keys)
    if not keys:
        raise ScheduleError("keys must not be empty")
    rng = random.Random(seed)
    move = [k for k in keys if k != "Space"] or list(keys)
    pairs = [(a, _OPPOSITE[a]) for a in move if a in _OPPOSITE and _OPPOSITE[a] in move]
    diag = [(a, b) for a in move for b in move if a < b and _OPPOSITE.get(a) != b]
    r = lambda lo, hi: round(rng.uniform(lo, hi), 3)  # noqa: E731

    def tap():
        k = rng.choice(move)
        d = r(0.05, 0.25)
        return [(0.0, "down", k), (d, "up", k)], d

    def hold():
        k, d = rng.choice(move), r(2.0, 4.0)
        return [(0.0, "down", k), (d, "up", k)], d

    def sudden():
        k, d = rng.choice(move), r(0.4, 1.0)
        return [(0.0, "down", k), (d, "up", k)], d + r(0.8, 1.5)  # then idle: watch the decay

    def reversal():
        a, b = rng.choice(pairs)
        d1, d2 = r(1.0, 2.0), r(1.0, 2.0)
        return [(0.0, "down", a), (d1, "up", a), (d1, "down", b), (d1 + d2, "up", b)], d1 + d2

    def diagonal():
        a, b = rng.choice(diag)
        d = r(1.5, 3.0)
        off = r(0.0, 0.3)
        return [(0.0, "down", a), (off, "down", b), (d, "up", a), (d + off, "up", b)], d + off

    def idle():
        return [], r(0.5, 2.0)

    def jump():
        d = r(0.05, 0.2)
        return [(0.0, "down", "Space"), (d, "up", "Space"), ], d + r(0.8, 1.2)

    centre = (0.5, 0.5)
    ring = [(round(0.5 + 0.3 * math.cos(i * math.pi / 4), 3), round(0.5 + 0.3 * math.sin(i * math.pi / 4), 3))
            for i in range(8)]
    positions = [centre, *ring]
    btns = tuple(canon_key(b) for b in mouse_buttons)
    if mouse and (not btns or any(b not in MOUSE_BUTTONS for b in btns)):
        raise ScheduleError("mouse_buttons must be MouseLeft and/or MouseRight")

    def click():
        pos, b, d = rng.choice(positions), rng.choice(btns), r(0.05, 0.15)
        return [(0.0, "move", pos), (0.15, "down", b), (0.15 + d, "up", b)], 0.15 + d + r(0.3, 0.8)

    def held_click():
        pos, b, d = rng.choice(positions), rng.choice(btns), r(0.5, 2.0)
        return [(0.0, "move", pos), (0.15, "down", b), (0.15 + d, "up", b)], 0.15 + d + r(0.3, 0.8)

    def burst():
        pos, b = rng.choice(positions), rng.choice(btns)
        evs, dt = [(0.0, "move", pos)], 0.15
        for _ in range(rng.randint(3, 6)):
            evs += [(dt, "down", b), (dt + 0.05, "up", b)]
            dt += r(0.15, 0.3)
        return evs, dt + r(0.3, 0.8)

    gens = [(tap, 3), (hold, 3), (sudden, 2), (idle, 2)]
    if mouse:
        gens += [(click, 3), (held_click, 2), (burst, 2)]
    if pairs:
        gens.append((reversal, 2))
    if diag:
        gens.append((diagonal, 2))
    if jumps:
        gens.append((jump, 1))
    fns, ws = zip(*gens)
    steps: list[dict] = []
    t = r(0.3, 0.8)
    while True:
        fn = rng.choices(fns, ws)[0]
        evs, span = fn()
        if t + span > duration - 0.001:
            # pending-only tail; shorter patterns may still fit, otherwise stop
            if t + 0.5 > duration:
                break
            continue_ok = False
            for cand in (tap, idle):
                evs, span = cand()
                if t + span <= duration - 0.001:
                    continue_ok = True
                    break
            if not continue_ok:
                break
        for dt, act, k in evs:
            if act == "move":
                steps.append({"t": round(t + dt, 3), "action": "move", "x": k[0], "y": k[1]})
            else:
                steps.append({"t": round(t + dt, 3), "action": act, "key": k})
        t = round(t + span + r(0.1, 0.6), 3)
    # stable sort keeps up-before-down ordering at equal timestamps (generated in that order)
    steps.sort(key=lambda s: s["t"])
    return {"seed": seed, "duration": duration, "keys": list(keys), "jumps": jumps, "mouse": mouse, "steps": steps}
