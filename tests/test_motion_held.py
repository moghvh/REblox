"""Clips read from made-up memory in both of their forms, packed into modules, and put into a copy."""
import base64
import json
import math
import re
import struct

import numpy as np
import pytest
import zstandard

from reblox.motion import held
from reblox.rebuild import build
from synth.engine import HEAP, HeapSource

HALF = math.pi / 2
KEYS_AT, FRAMES_AT = 0xd0, 0xe0


class Memory(HeapSource):
    def __init__(self):
        super().__init__()
        self.put(b"\0" * 64)

    def put(self, data: bytes) -> int:
        self.heap += b"\0" * (-len(self.heap) % 16)
        at = HEAP + len(self.heap)
        self.heap += data
        return at

    def set(self, at: int, data: bytes) -> None:
        self.heap[at - HEAP:at - HEAP + len(data)] = data

    def text(self, s: str) -> bytes:
        b = s.encode()
        if len(b) < 16:
            return b.ljust(16, b"\0") + struct.pack("<QQ", len(b), 15)
        return struct.pack("<QQQQ", self.put(b + b"\0"), 0, len(b), len(b))

    def vec(self, data: bytes) -> bytes:
        at = self.put(data) if data else 0
        return struct.pack("<3Q", at, at + len(data), at + len(data))

    def marks(self, pairs) -> bytes:
        return self.vec(b"".join(self.text(a) + self.text(b) for a, b in pairs))

    def object(self, off: int, clip: int, asset: str, loop=False, priority=2) -> int:
        a = bytearray(0x200)
        struct.pack_into("<Q", a, off, clip)
        struct.pack_into("<I", a, KEYS_AT + held.PRIORITY, priority)
        a[KEYS_AT + held.LOOP] = loop
        at = self.put(bytes(a))
        key = self.text(f"https://assetdelivery.example/v1/asset?id={asset}&serverplaceid={asset}")
        self.put(b"\0" * 16 + key + b"\0" * 8 + struct.pack("<Q", at))
        return at

    def keys(self, times, poses, name="Keyframe", marks=()) -> int:
        """`poses`: one (position, rotation vector, weight, style, direction) or None per time; one joint."""
        real = [p for p in poses if p]
        pool = self.put(b"".join(struct.pack("<7f4B", *p[0], *p[1], p[2], p[3], p[4], 0, 0) for p in real))
        rows, n = b"", 0
        for i, (t, p) in enumerate(zip(times, poses)):
            at = pool + 32 * n if p else 0
            n += bool(p)
            row = struct.pack("<fI", t, 0) + self.text(name if i == 0 else "Keyframe") + self.vec(struct.pack("<Q", at))
            row = row.ljust(0x58, b"\0") + self.marks(marks if i == 0 else ())
            rows += row.ljust(112, b"\0")
        c = bytearray(0xb0)
        struct.pack_into("<f", c, 0, times[-1])
        c[8:0x20] = self.vec(self.text("Torso") + self.text("An arm with a long name"))
        c[0x48:0x60] = self.vec(struct.pack("<2Q", 0, 1))
        c[0x78:0x90] = struct.pack("<3Q", pool, pool + 32 * n, pool + 32 * n)
        c[0x98:0xb0] = self.vec(rows)
        return self.put(bytes(c))

    def frames(self, length, spins, moves, scale, said=()) -> int:
        """`said`: {frame: [(marker, value)]}; one joint."""
        n = len(spins)
        c = bytearray(0x150)
        struct.pack_into("<2fI", c, 0, length, 30, n)
        c[0x10:0x28] = self.vec(self.text("Torso") + self.text("Arm"))
        c[0x50:0x68] = self.vec(struct.pack("<2Q", 0, 1))
        c[0x80:0x98] = self.vec(struct.pack("<f", scale))
        c[0xa8:0xc0] = self.vec(b"".join(w.to_bytes(6, "little") for w in spins))
        c[0xc0:0xd8] = self.vec(b"".join(struct.pack("<3H", *(round((x / scale + 1) / 2 * 65535) for x in m)) for m in moves))
        if said:
            which = [list(said).index(i) if i in said else 0xffff for i in range(n)]
            c[0x120:0x138] = self.vec(struct.pack(f"<{n}H", *which))
            c[0x138:0x150] = self.vec(b"".join(self.marks(v) for v in said.values()))
        return self.put(bytes(c))


def packed(left_out: int, *three: float) -> int:
    a, b, c = (round((v * 2 ** .5 + 1) / 2 * 32767) for v in three)
    return a | b << 16 | c << 31 | left_out << 46


def authored(m, **more):
    p = ((1, 2, 3), (0, 0, HALF), 1, 3, 1)
    return m.keys([0, .5, 1], [p, None, ((0, 0, 0), (0, 0, 0), .5, 0, 0)], **more)


def test_the_authored_form():
    m = Memory()
    a = m.object(KEYS_AT, authored(m, name="Hit", marks=[("Step", "left")]), "123456", loop=True, priority=1000)
    got, facts = held.recover(m, [a], lambda s: s.replace("Torso", "Body"))
    c = got["123456"]
    assert (c["form"], c["length"], c["loop"], c["priority"]) == ("keys", 1, True, 1000)
    assert c["bones"] == ["Body", "An arm with a long name"] and c["joints"] == [[0, 1]]
    first, middle, last = c["keyframes"]
    assert (first["name"], first["markers"], middle["poses"]) == ("Hit", [["Step", "left"]], [])
    pose, = first["poses"]
    assert pose["position"] == [1, 2, 3] and (pose["style"], pose["direction"]) == (3, 1)
    assert pose["rotation"] == pytest.approx([0, 0, math.sin(HALF / 2), math.cos(HALF / 2)])
    assert last["poses"][0]["weight"] == .5 and facts["read"] == facts["with_id"] == 1
    assert facts["loop_and_priority_unknown"] == 0


def test_the_packed_form_with_every_component_left_out_once():
    s = .5
    spins = [packed(3, 0, 0, 0), packed(0, s, s, s), packed(1, s, s, s), packed(2, s, s, -s)]
    m = Memory()
    a = m.object(FRAMES_AT, m.frames(3, spins, [(0, 0, 0), (2, -2, 1), (0, 0, 0), (0, 0, 0)], 2,
                                     {1: [("Strike", held.NAMED), ("Sound", "7")]}), "77")
    got, facts = held.recover(m, [a])
    c = got["77"]
    assert facts["loop_and_priority_unknown"] == 1 and "loop" not in c       # this form alone does not lead to them
    assert [k["time"] for k in c["keyframes"]] == [0, 1, 2, 3]
    assert c["keyframes"][0]["poses"][0]["rotation"] == pytest.approx([0, 0, 0, 1], abs=1e-4)
    for k in c["keyframes"][1:]:
        assert np.linalg.norm(k["poses"][0]["rotation"]) == pytest.approx(1, abs=1e-4)
    assert c["keyframes"][1]["poses"][0]["position"] == pytest.approx([2, -2, 1], abs=1e-3)
    assert (c["keyframes"][1]["name"], c["keyframes"][1]["markers"]) == ("Strike", [["Sound", "7"]])


@pytest.mark.parametrize("spoil", ["times", "bones", "nothing"])
def test_bytes_that_do_not_fit_are_no_clip(spoil):
    m = Memory()
    clip = authored(m)
    if spoil == "times":
        m.set(clip, struct.pack("<f", 5))
    elif spoil == "bones":
        m.set(clip + 0x48, m.vec(struct.pack("<2Q", 0, 9)))
    a = m.object(KEYS_AT, clip if spoil != "nothing" else 0, "5")
    got, facts = held.recover(m, [a])
    assert not got and facts["objects"] == 1


def unpack(text):
    head = json.loads(re.search(r"\[==\[(.*)\]==\]", text, re.S)[1])
    rows = zstandard.ZstdDecompressor().decompress(base64.b64decode(re.search(r'poses = "([^"]*)"', text)[1]))
    return head, np.frombuffer(rows, held.ROW)


def test_a_module_leaves_out_only_what_repeats():
    pose = {"joint": 0, "position": [1, 0, 0], "rotation": [0, 0, 0, 1], "weight": 1.0, "style": 0, "direction": 0}
    moved = {**pose, "position": [2, 0, 0]}
    frames = [{"time": i / 10, "name": "Keyframe", "markers": [["a", "]==]"]] if i == 2 else [], "poses": [p]}
              for i, p in enumerate([pose, pose, pose, pose, moved])]
    head, rows = unpack(held.module("9", {"bones": ["A", "B"], "joints": [[0, 1]], "keyframes": frames}))
    assert [(k[0], k[2]) for k in head["keyframes"]] == [(0, 1), (.2, 0), (.3, 1), (.4, 1)]
    assert head["keyframes"][1][3] == [["a", "]==]"]] and rows["at"][:, 0].tolist() == [1, 1, 2]
    assert head["id"] == "9" and rows["spin"][0].tolist() == [0, 0, 0, 32767]


class Place:
    def __init__(self, root):
        self.root = root

    def path(self, *parts):
        return str(self.root.joinpath(*parts))


@pytest.mark.parametrize("missing, used", [(["1"], ["1"]), ([], []), (None, ["1", "2"])])
def test_a_copy_gets_the_clips_roblox_refuses(tmp_path, missing, used):
    clips = tmp_path / "motion" / "clips"
    clips.mkdir(parents=True)
    (tmp_path / "motion" / "animations.json").write_text(json.dumps({"missing": missing}))
    for i in "12":
        (clips / f"{i}.luau").write_text("return {}")
    got = build._clips(Place(tmp_path))
    module, start = build._played(got)
    assert [e.findtext("Properties/string") for e in module.findall("Item")] == used
    assert module.get("class") == "ModuleScript" and start.get("class") == "LocalScript"
