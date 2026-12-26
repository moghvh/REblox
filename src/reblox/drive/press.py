"""`drive press BUTTON...`: click the game's own on-screen buttons, found by their path in the object tree.

Where a button is on screen is read from memory. The places of the fields are solved on the spot from Roblox's
documented layout rule (size = scale x parent size + offset; position = parent position + scale x parent size +
offset - anchor x size), which must hold for many live objects at one combination of places and at no other.

Nothing is clicked blind: the pointer is first moved onto the button, and unless the button itself reacts in
memory to the pointer being there (it is visible and nothing covers it), the click is not sent."""
from __future__ import annotations

import json
import os
import sys
import time

import numpy as np

GUI = {"Frame", "TextButton", "TextLabel", "ImageLabel", "ImageButton", "ScrollingFrame", "TextBox", "CanvasGroup",
       "ViewportFrame"}
BUTTONS = {"TextButton", "ImageButton"}
SPAN = 0x400                        # bytes of an object looked at
SAMPLE = 1500                       # parent/child pairs asked
MIN_PAIRS, MIN_HIT, LEAD = 20, 0.1, 3.0     # layout rule: pairs needed, share that must obey it, lead over the runner-up
STEPS, AWAY = 13, 0.25              # small moves onto the button / how far off the pointer waits first


class PressError(RuntimeError):
    pass


def _pairs(src, pairs):
    got = [(a, b) for x, y in pairs if (a := src.read(x, SPAN)) and (b := src.read(y, SPAN))]
    return [np.frombuffer(b"".join(g[k] for g in got), np.uint8).reshape(-1, SPAN) for k in (0, 1)]


def _f(m, o, kind="<f4"):
    with np.errstate(invalid="ignore"):
        return np.frombuffer(m[:, o:o + 4].tobytes(), kind).astype(float)


def _winner(scores: dict, what: str):
    """Best key, provided enough pairs obey the rule there and clearly fewer do anywhere else."""
    order = sorted(scores, key=scores.get, reverse=True)
    if not order or scores[order[0]] < MIN_HIT or len(order) > 1 and scores[order[0]] < LEAD * scores[order[1]]:
        top = [(k, round(float(scores[k]), 3)) for k in order[:2]]
        raise PressError(f"no clear place for the {what} of on-screen objects: {top}")
    return order[0], round(float(scores[order[0]]), 3)


def solve(src, inner: list[tuple[int, int]], outer: list[tuple[int, int]]) -> dict:
    """Field places. `inner`: (object, parent) with both on-screen objects; `outer`: parent is a ScreenGui."""
    if len(inner) < MIN_PAIRS or len(outer) < 3:
        raise PressError(f"too few on-screen objects to work out the layout ({len(inner)}, {len(outer)})")
    with np.errstate(all="ignore"):
        c, p = _pairs(src, inner[::max(1, len(inner) // SAMPLE)])
        at = range(0x20, SPAN - 16, 4)
        C, P, I = ({o: _f(m, o, k) for o in range(0, SPAN, 4)} for m, k in ((c, "<f4"), (p, "<f4"), (c, "<i4")))
        near = lambda a, b: np.abs(a - b) < 1
        rule = lambda U, k, W, H: C[U + 8 * k] * (W, H)[k] + I[U + 8 * k + 4]
        sizes = {}
        for A in at:
            use = (C[A] > 1) & (C[A + 4] > 1) & (P[A] > 1) & (C[A] < 1e5) & (P[A] < 1e5)
            use &= ~(near(C[A], P[A]) & near(C[A + 4], P[A + 4]))       # as big as its parent: true by chance
            if use.sum() >= MIN_PAIRS:
                for U in at:
                    ok = near(rule(U, 0, P[A], P[A + 4]), C[A]) & near(rule(U, 1, P[A], P[A + 4]), C[A + 4]) & use
                    sizes[A, U] = ok.sum() / len(c)
        (size, size_rule), s1 = _winner(sizes, "size")
        W, H, w, h = P[size], P[size + 4], C[size], C[size + 4]
        # positions: objects anchored in a corner first, then the anchor as what explains the others.
        # Objects whose rule moves them nowhere say nothing.
        places = {}
        moved = {U: (np.abs(rule(U, 0, W, H)) > 1) & (np.abs(rule(U, 1, W, H)) > 1) for U in at if U != size_rule}
        for X in at:
            dx, dy = C[X] - P[X], C[X + 4] - P[X + 4]
            for U, use in moved.items():
                if use.sum() >= MIN_PAIRS and X != size:
                    places[X, U] = (near(rule(U, 0, W, H), dx) & near(rule(U, 1, W, H), dy) & use).sum() / len(c)
        order = sorted(places, key=places.get, reverse=True)
        best = {}
        for X, U in order[:20]:
            ex, ey = P[X] + rule(U, 0, W, H) - C[X], P[X + 4] + rule(U, 1, W, H) - C[X + 4]
            use = (w > 1) & (h > 1) & moved[U]
            best[X, U] = max((near(C[N] * w, ex) & near(C[N + 4] * h, ey) & use).sum() / use.sum() for N in at)
        (pos, pos_rule), s2 = _winner(best, "position")
        # the same rules one level up give the two fields of the ScreenGui itself
        c, p = _pairs(src, outer)
        C, P, I = ({o: _f(m, o, k) for o in range(0, SPAN, 4)} for m, k in ((c, "<f4"), (p, "<f4"), (c, "<i4")))
        use = (C[size_rule] > 0) & (C[size_rule + 8] > 0) & (C[size] > 1)
        if not use.any():
            raise PressError("no object is sized relative to the screen")
        gui = {G: (near(rule(size_rule, 0, P[G], P[G + 4]), C[size]) & near(rule(size_rule, 1, P[G], P[G + 4]), C[size + 4])
                   & use).sum() / use.sum() for G in at}
        gui_size, s3 = max(gui.items(), key=lambda x: x[1])
        if s3 < MIN_HIT:
            raise PressError("no clear place for the size of the screen")
    return dict(size=size, position=pos, gui_size=gui_size, gui_position=gui_size - (size - pos),
                obey=dict(size=s1, position=s2, screen=round(float(s3), 3)), pairs=len(inner))


class Screen:
    """The on-screen objects of the running game."""

    def __init__(self, src, lay: dict):
        from ..engine import tree
        got = tree.acquire(src, lay)
        if got is None:
            raise PressError("no object tree found (is the client in a game?)")
        rd, w, _ = got
        self.src, self.addrs, self.parent = src, w.addrs, w.parent
        self.classes, names = tree.describe(rd, w, lay)
        people = sorted({n for c, n in zip(self.classes, names) if c == "Player" and n}, key=len, reverse=True)
        self.names = []
        for n in names:                         # buttons made per player carry the player's name
            for q in people:
                n = n and n.replace(q, tree.PLAYER_TOKEN)
            self.names.append(n or "?")
        inner, outer = [], []
        for i, c in enumerate(self.classes):
            j = self.parent[i]
            if c in GUI and j >= 0:
                if self.classes[j] in GUI:
                    inner.append((self.addrs[i], self.addrs[j]))
                elif self.classes[j] == "ScreenGui":
                    outer.append((self.addrs[i], self.addrs[j]))
        self.at = solve(src, inner, outer)

    def path(self, i: int) -> str:
        parts = []
        while i >= 0:
            parts.append(self.names[i])
            i = self.parent[i]
        return "/".join(parts[::-1][1:])

    def buttons(self) -> list[int]:
        return [i for i, c in enumerate(self.classes) if c in BUTTONS and self.screen_of(i) is not None
                and self.path(i).startswith("Players/")]

    def screen_of(self, i: int) -> int | None:
        while i >= 0 and self.classes[i] != "ScreenGui":
            i = self.parent[i]
        return i if i >= 0 else None

    def find(self, want: str) -> int:
        """The one button whose path is, or ends in, `want`."""
        hit = [i for i in self.buttons() if ("/" + self.path(i)).endswith("/" + want.strip("/"))]
        if len(hit) != 1:
            some = "; ".join(self.path(i) for i in hit[:5])
            raise PressError(f"{len(hit)} buttons end in {want!r}" + (f": {some}" if some else ""))
        return hit[0]

    def _pair(self, a: int, o: int) -> tuple[float, float]:
        b = self.src.read(a + o, 8)
        if b is None:
            raise PressError("the button is gone")
        x, y = np.frombuffer(b, "<f4").tolist()
        return x, y

    def window(self) -> tuple[float, float]:
        """The whole window in the units of the interface: what the ScreenGuis reach at most. Positions count from
        the window's corner, so a top bar needs no correction."""
        at = [(self._pair(a, self.at["gui_position"]), self._pair(a, self.at["gui_size"]))
              for a, c in zip(self.addrs, self.classes) if c == "ScreenGui"]
        return max(p[0] + s[0] for p, s in at), max(p[1] + s[1] for p, s in at)

    def middle(self, i: int, client: tuple[float, float]) -> tuple[float, float]:
        """The button's centre as fractions of the window's inside."""
        (x, y), (w, h) = (self._pair(self.addrs[i], self.at[k]) for k in ("position", "size"))
        if not (w > 1 and h > 1):
            raise PressError("the button has no size on screen")
        W, H = self.window()
        if abs(W * client[1] / client[0] - H) > 3:
            raise PressError(f"the interface ({W:.0f} x {H:.0f}) and the window ({client[0]} x {client[1]}) differ in shape")
        fx, fy = (x + w / 2) / W, (y + h / 2) / H
        if not (0 < fx < 1 and 0 < fy < 1):
            raise PressError("the button is outside the window")
        return fx, fy


def glide(fx: float, fy: float, start: float = 0.1) -> list[dict]:
    """Small moves: a pointer that jumps onto a button in one move is not noticed by the game."""
    return [dict(t=round(start + 0.03 * k, 3), action="move", x=min(1.0, max(0.0, fx - (STEPS - 1 - k) * 0.004)),
                 y=min(1.0, max(0.0, fy - (STEPS - 1 - k) * 0.002))) for k in range(STEPS)]


def press(screen: Screen, want: str, send, client, wait: float = 5.0, clock=time.monotonic, sleep=time.sleep) -> dict:
    """Click one button. `send(steps)` plays a schedule; `client()` gives the window's inner (width, height)."""
    i = screen.find(want)
    a, until, why = screen.addrs[i], clock() + wait, ""
    seen = lambda: np.frombuffer(screen.src.read(a, SPAN) or bytes(SPAN), np.uint8)
    while True:
        try:
            fx, fy = screen.middle(i, client())
            sleep(0.15)
            if max(abs(p - q) for p, q in zip(screen.middle(i, client()), (fx, fy))) > 0.002:
                raise PressError("the button is still moving")
            off = (fx + AWAY if fx < 0.5 else fx - AWAY, fy + AWAY if fy < 0.5 else fy - AWAY)
            send([dict(t=0.05, action="move", x=off[0], y=off[1]), dict(t=0.3, action="wait")])
            still = [seen()]
            for _ in range(5):
                sleep(0.05)
                still.append(seen())
            quiet = np.all([s == still[0] for s in still], axis=0)
            send([*glide(fx, fy), dict(t=0.75, action="wait")])
            if (quiet & (seen() != still[0])).any():
                break
            raise PressError("the button does not react to the pointer (hidden, covered or switched off)")
        except PressError as e:
            why = e
        if clock() > until:
            raise PressError(f"{want}: not clicked: {why}")
        sleep(0.2)
    send([*glide(fx, fy), dict(t=0.8, action="down", key="MouseLeft"), dict(t=1.0, action="up", key="MouseLeft"),
          dict(t=1.05, action="wait")])
    return {"button": screen.path(i), "x": round(fx, 4), "y": round(fy, 4), "clicked_at": round(time.time(), 2)}


def layout_for(args, src) -> dict | None:
    """The engine layout given or saved in OUT/engine for this client run; else derived from the client's scripts."""
    from ..bytecode import containers
    from ..engine.calibrate import LAYOUT_REL, resolve_engine_layout
    if not args.out and not args.calibration:
        print("error: --out DIR (or --calibration FILE) is required", file=sys.stderr)
        return None
    if not args.calibration and os.path.isfile(os.path.join(args.out, LAYOUT_REL)):
        if lay := resolve_engine_layout(args, src):
            return lay
        print("note: the saved engine layout is not of this client run; deriving it again", file=sys.stderr)
    if args.calibration:
        return resolve_engine_layout(args, src)
    blobs, _ = containers.scan(src)
    return containers.layout(src, args, containers.decompile(blobs.values()))


def cli_drive_press(args) -> int:
    from ..proc.source import open_source
    from .cli import _allow, _backend, _check_image, _no_source, _resolve_pid
    from .runner import run_schedule, wait_for_focus
    if not _no_source(args) or (pid := _resolve_pid(args, False)) is None:
        return 2
    if args.buttons and "MouseLeft" not in _allow(args):
        print("error: clicking needs --allow-keys MouseLeft", file=sys.stderr)
        return 2
    if not _check_image(pid):
        return 2
    try:
        src = open_source(pid=pid)
        lay = layout_for(args, src)
        if lay is None:
            return 2
        screen = Screen(src, lay)
        if not args.buttons:
            paths = sorted({screen.path(i) for i in screen.buttons()})
            print(json.dumps(paths) if args.json else "\n".join(paths))
            return 0
        for b in args.buttons:
            screen.find(b)                      # nothing is clicked unless every button exists
        backend = _backend(args)
        if backend is None:
            return 2

        def send(steps):
            r = run_schedule({"steps": steps}, pid, backend, allow_keys=("MouseLeft",))
            if r["status"] != "completed":
                raise RuntimeError(f"input stopped: {r['status']}: {r.get('error')}")

        def client():
            r = backend.client_rect(pid)
            if r is None or r[2] < 1 or r[3] < 1:
                raise PressError("the Roblox window is not in front")
            return r[2], r[3]

        backend.bring_to_front(pid)
        if not wait_for_focus(backend, pid, 5.0):
            raise RuntimeError("the Roblox window is not in front")
        for b in args.buttons:
            print(json.dumps(press(screen, b, send, client, args.wait)), flush=True)
    except (PressError, RuntimeError, LookupError, OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0
