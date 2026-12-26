"""`drive press` on a synthetic interface whose field places differ from the real client's."""
import struct

import numpy as np
import pytest

from reblox.drive import press as P

ABS, SIZE, POS, RULE, ANCHOR = 0xA0, 0xB0, 0x200, 0x230, 0x260
HOVER = 0x300


class Mem:
    def __init__(self):
        self.m = {}

    def read(self, a, n):
        return bytes(self.m[a & ~0xFFFF][a & 0xFFFF:(a & 0xFFFF) + n]) if a & ~0xFFFF in self.m else None


def interface(seed=1, n=300):
    rng = np.random.default_rng(seed)
    mem, addrs, parent, classes, names = Mem(), [], [], [], []

    def add(cls, name, up, abs_, size, pos=(0, 0, 0, 0), rule=(0, 0, 0, 0), anchor=(0, 0)):
        a = 0x100000 * (len(addrs) + 1)
        b = bytearray(rng.integers(0, 256, P.SPAN + 0x10, np.uint8).tobytes())
        struct.pack_into("<2f", b, ABS, *abs_)
        struct.pack_into("<2f", b, SIZE, *size)
        struct.pack_into("<fifi", b, POS, *pos)
        struct.pack_into("<fifi", b, RULE, *rule)
        struct.pack_into("<2f", b, ANCHOR, *anchor)
        b[HOVER] = 0
        mem.m[a] = b
        addrs.append(a), parent.append(up), classes.append(cls), names.append(name)
        return len(addrs) - 1

    top = add("DataModel", "Game", -1, (0, 0), (0, 0))
    pg = add("PlayerGui", "PlayerGui", add("Player", "someone", add("Players", "Players", top, (0, 0), (0, 0)), (0, 0), (0, 0)), (0, 0), (0, 0))
    guis = [add("ScreenGui", "Main", pg, (0, 0), (1600, 900)), add("ScreenGui", "Below", pg, (0, 50), (1600, 850))]
    boxes = {i: ((0, 0), (1600, 900)) if i == guis[0] else ((0, 50), (1600, 850)) for i in guis}
    for k in range(n):
        up = guis[k % 2] if k < 20 else int(rng.choice(list(boxes)[2:]))
        (px, py), (pw, ph) = boxes[up]
        r = (float(rng.uniform(.3, .9)), int(rng.integers(-9, 9)), float(rng.uniform(.3, .9)), int(rng.integers(-9, 9)))
        s = (r[0] * pw + r[1], r[2] * ph + r[3])
        an = [(0, 0), (.5, .5), (1, 0)][k % 3]
        q = (float(rng.uniform(.1, .6)), int(rng.integers(-5, 20)), float(rng.uniform(.1, .6)), int(rng.integers(-5, 20)))
        at = (px + q[0] * pw + q[1] - an[0] * s[0], py + q[2] * ph + q[3] - an[1] * s[1])
        i = add("TextButton" if k % 5 == 0 else "Frame", f"b{k}", up, at, s, q, r, an)
        boxes[i] = (at, s)
    s = P.Screen.__new__(P.Screen)
    s.src, s.addrs, s.parent, s.classes, s.names = mem, addrs, parent, classes, names
    pairs = lambda test: [(addrs[i], addrs[parent[i]]) for i, c in enumerate(classes) if c in P.GUI and test(classes[parent[i]])]
    s.pairs = pairs(lambda c: c in P.GUI), pairs(lambda c: c == "ScreenGui")
    return s


def test_field_places_are_solved():
    s = interface()
    at = P.solve(s.src, *s.pairs)
    assert (at["position"], at["size"], at["gui_position"], at["gui_size"]) == (ABS, SIZE, ABS, SIZE)


def test_no_places_from_noise():
    s, rng = interface(), np.random.default_rng(5)
    for b in s.src.m.values():
        b[:] = rng.integers(0, 256, len(b), np.uint8).tobytes()
    with pytest.raises(P.PressError):
        P.solve(s.src, *s.pairs)


def run(s, reacts=True, wait=2.0):
    s.at = P.solve(s.src, *s.pairs)
    i = s.find("Main/b0")
    fx, fy = s.middle(i, (1600, 900))
    now, sent = [0.0], []

    def send(steps):
        sent.extend(steps)
        last = [x for x in steps if x["action"] == "move"][-1]
        on = abs(last["x"] - fx) < 1e-6 and abs(last["y"] - fy) < 1e-6
        s.src.m[s.addrs[i]][HOVER] = int(on and reacts)

    def sleep(t):
        now[0] += t

    try:
        return P.press(s, "Main/b0", send, lambda: (1600, 900), wait, lambda: now[0], sleep), sent
    except P.PressError as e:
        return e, sent


def test_clicked_only_when_the_button_reacts():
    r, sent = run(interface())
    assert r["button"].endswith("Main/b0") and [x["action"] for x in sent].count("down") == 1
    r, sent = run(interface(), reacts=False)
    assert isinstance(r, P.PressError) and "react" in str(r)
    assert not any(x["action"] in ("down", "up") for x in sent)


def test_window_of_another_shape_is_refused():
    s = interface()
    s.at = P.solve(s.src, *s.pairs)
    with pytest.raises(P.PressError, match="shape"):
        s.middle(s.find("Main/b0"), (1600, 1200))


def test_find_wants_exactly_one():
    s = interface()
    b0, b5 = s.find("Main/b0"), s.find("Below/b5")
    assert s.path(b0) == "Players/someone/PlayerGui/Main/b0"
    s.names[b5] = "b0"
    with pytest.raises(P.PressError, match="2 buttons"):
        s.find("b0")
    with pytest.raises(P.PressError, match="0 buttons"):
        s.find("nothing")


def test_clicking_needs_the_opt_in(monkeypatch, capsys):
    from reblox.cli import main
    from reblox.drive import cli
    monkeypatch.setattr(cli, "_resolve_pid", lambda *a: 1)
    assert main(["drive", "press", "Menu/Play"]) == 2
    assert "MouseLeft" in capsys.readouterr().err
