"""Animation clips the client holds in memory, read from there: Roblox refuses many clips to everybody but their owner's
places, while the client that plays them has them whole.

A KeyframeSequence object keeps its clip in one of two forms: the keyframes as they were authored ("keys"), or evenly
spaced frames with packed rotations and positions ("frames"). Which clip belongs to which asset id is taken from the
client's own cache of loaded clips. Every size, index and time must fit before a clip counts as read."""
from __future__ import annotations

import base64
import json
import re
import struct
from collections import Counter

import numpy as np
import zstandard

from ..engine.model import is_ptr
from ..proc.mem import scan_qwords

KEY = re.compile(r"(?:[?&]id=|rbxassetid://)(\d+)")
NODE = 0x38                     # a cache node: next, previous, key text at 0x10, clip at 0x38
LOOK = range(0x80, 0x180, 8)    # where in the object the pointer to its clip may be; builds differ
KEYS, FRAMES = "keys", "frames"
NAMED = "NamedKeyframeEvent"    # how the packed form writes a keyframe's own name: as a marker with this value
PRIORITY, LOOP = -0x30, -0x1c   # from the pointer to the authored form; measured in Studio on 29 clips
PRIORITIES = (0, 1, 2, 3, 4, 5, 1000)
MOST = 1 << 20


class Bad(ValueError):
    """The bytes are not a clip of this form."""


def _q(src, a: int) -> int:
    b = src.read(a, 8)
    return struct.unpack("<Q", b)[0] if b else 0


def _vec(src, a: int, size: int) -> bytes:
    b = src.read(a, 24)
    if not b:
        raise Bad("unreadable list")
    lo, hi, cap = struct.unpack("<3Q", b)
    n = hi - lo
    if not n:
        return b""
    if not is_ptr(lo) or not 0 < n <= size * MOST or n % size or cap < hi:
        raise Bad("no list")
    got = src.read(lo, n)
    if got is None:
        raise Bad("unreadable list")
    return got


def _text(src, b: bytes) -> str:
    n, room = struct.unpack_from("<2Q", b, 16)
    if n > 1000 or room < n or room < 15:
        raise Bad("no text")
    raw = b[:n] if room == 15 else src.read(struct.unpack_from("<Q", b)[0], n)
    try:
        return (raw if raw is not None else b"\xff").decode("utf-8")
    except UnicodeDecodeError:
        raise Bad("no text") from None


def _names(src, a: int) -> list[str]:
    b = _vec(src, a, 32)
    return [_text(src, b[i:i + 32]) for i in range(0, len(b), 32)]


def _pairs(src, a: int, bones: int) -> np.ndarray:
    p = np.frombuffer(_vec(src, a, 16), "<u8").reshape(-1, 2)
    if len(p) and int(p.max()) >= bones or len(set(p[:, 1].tolist())) != len(p):
        raise Bad("the bones are no tree")
    return p.astype(int)


def turned(v: np.ndarray) -> np.ndarray:
    """Quaternions (x, y, z, w) of rotation vectors: axis times angle."""
    angle = np.linalg.norm(v, axis=-1, keepdims=True)
    k = np.where(angle > 1e-9, np.sin(angle / 2) / np.where(angle > 1e-9, angle, 1), .5)
    return np.concatenate([v * k, np.cos(angle / 2)], -1)


def unpacked(raw: bytes) -> np.ndarray:
    """Quaternions (x, y, z, w) of 48-bit ones: two bits say which component is left out, 15 bits hold each other one.
    The place of the one left out holds w."""
    u = np.frombuffer(raw, "<u2").reshape(-1, 3).astype(np.int64)
    w = u[:, 0] | u[:, 1] << 16 | u[:, 2] << 32
    if (w >> 15 & 1).any():
        raise Bad("the spare bit of a rotation is set")
    c = np.stack([w & 0x7fff, w >> 16 & 0x7fff, w >> 31 & 0x7fff], 1) / 32767 * 2 - 1
    c /= 2 ** .5
    rest = np.sqrt(np.clip(1 - (c * c).sum(1), 0, 1))
    out, k, rows = np.column_stack([c, rest]), w >> 46, np.arange(len(w))
    out[rows, 3] = np.where(k < 3, c[rows, np.minimum(k, 2)], rest)
    out[rows[k < 3], k[k < 3]] = rest[k < 3]
    return out


def _markers(src, b: bytes) -> list[list[str]]:
    return [[_text(src, b[m:m + 32]), _text(src, b[m + 32:m + 64])] for m in range(0, len(b), 64)]


def _said(src, p: int, n: int) -> dict[int, tuple[str, list]]:
    """{frame: (its name, its markers)} of the packed form: one number per frame into a list of marker lists."""
    which = np.frombuffer(_vec(src, p + 0x120, 2), "<u2")
    lists = _vec(src, p + 0x138, 24)
    if len(which) not in (0, n):
        raise Bad("the markers do not fit the frames")
    out = {}
    for i in np.flatnonzero(which != 0xffff).tolist():
        if which[i] >= len(lists) // 24:
            raise Bad("a marker outside the list")
        got = _markers(src, _vec(src, _q(src, p + 0x138) + 24 * int(which[i]), 64))
        name = next((m[0] for m in got if m[1] == NAMED), "Keyframe")
        out[i] = name, [m for m in got if m[1] != NAMED]
    return out


def _keys(src, p: int) -> dict:
    head = src.read(p, 0xb0)
    if not head:
        raise Bad("unreadable")
    length = struct.unpack_from("<f", head)[0]
    if not 0 <= length < 3600:
        raise Bad("no length")
    bones = _names(src, p + 8)
    pairs = _pairs(src, p + 0x48, len(bones))
    pool, base = _vec(src, p + 0x78, 32), struct.unpack_from("<Q", head, 0x78)[0]
    raw = _vec(src, p + 0x98, 112)
    if not raw or not bones:
        raise Bad("empty")
    n = len(pool) // 32
    f = np.frombuffer(pool, "<f4").reshape(n, 8)
    ease = np.frombuffer(pool, "u1").reshape(n, 32)[:, 28:]
    if not np.isfinite(f[:, :7]).all():
        raise Bad("a pose is no number")
    spin, frames = turned(f[:, 3:6].astype(float)), []
    for i in range(0, len(raw), 112):
        e = raw[i:i + 112]
        at = np.frombuffer(_vec(src, _q(src, p + 0x98) + i + 0x28, 8), "<u8")
        if len(at) != len(pairs):
            raise Bad("a keyframe does not fit the bones")
        poses = []
        for j, x in enumerate(at.tolist()):
            if not x:
                continue
            k, off = divmod(x - base, 32)
            if off or not 0 <= k < n:
                raise Bad("a pose outside the list")
            poses.append({"joint": j, "position": f[k, :3].tolist(), "rotation": spin[k].tolist(), "weight": float(f[k, 6]),
                          "style": int(ease[k, 0]), "direction": int(ease[k, 1])})
        said = _vec(src, _q(src, p + 0x98) + i + 0x58, 64)
        frames.append({"time": struct.unpack_from("<f", e)[0], "name": _text(src, e[8:40]), "poses": poses,
                       "markers": _markers(src, said)})
    times = [k["time"] for k in frames]
    if times != sorted(times) or abs(times[-1] - length) > 1e-3:
        raise Bad("the times do not fit the length")
    return {"form": KEYS, "length": length, "bones": bones, "joints": pairs.tolist(), "keyframes": frames}


def _frames(src, p: int) -> dict:
    head = src.read(p, 0x150)
    if not head:
        raise Bad("unreadable")
    length, _rate, n = struct.unpack_from("<2fI", head)
    if not 0 <= length < 3600 or not 0 < n < MOST:
        raise Bad("no length")
    bones = _names(src, p + 0x10)
    pairs = _pairs(src, p + 0x50, len(bones))
    scale = np.frombuffer(_vec(src, p + 0x80, 4), "<f4")
    spin, move = _vec(src, p + 0xa8, 6), _vec(src, p + 0xc0, 6)
    if not bones or len(scale) != len(pairs) or not len(spin) == len(move) == n * len(pairs) * 6 or not np.isfinite(scale).all():
        raise Bad("the frames do not fit the bones")
    q = unpacked(spin).reshape(n, len(pairs), 4)
    at = (np.frombuffer(move, "<u2").reshape(n, len(pairs), 3) / 65535 * 2 - 1) * scale[None, :, None]
    said = _said(src, p, n)
    return {"form": FRAMES, "length": length, "bones": bones, "joints": pairs.tolist(),
            "faces": len(_vec(src, p + 0xd8, 32)) // 32,
            "keyframes": [{"time": length * i / max(n - 1, 1), "name": said.get(i, ("Keyframe",))[0],
                           "markers": said[i][1] if i in said else [], "poses": [
                {"joint": j, "position": at[i, j].tolist(), "rotation": q[i, j].tolist(), "weight": 1.0, "style": 0, "direction": 0}
                for j in range(len(pairs))]} for i in range(n)]}


READ = {KEYS: _keys, FRAMES: _frames}


def places(src, objects: list[int]) -> dict[str, int]:
    """Where the objects keep a pointer to a clip of each form: the offset at which most of them have a proper one."""
    seen = Counter()
    for a in objects:
        for off in LOOK:
            if not is_ptr(p := _q(src, a + off)):
                continue
            for form, read in READ.items():
                try:
                    read(src, p)
                except Bad:
                    continue
                seen[form, off] += 1
    return {form: max((o for f, o in seen if f == form), key=lambda o: seen[form, o]) for form in {f for f, _ in seen}}


def _settings(src, a: int, at: dict[str, int]) -> dict:
    """Loop and priority, or nothing where the bytes cannot be them."""
    if KEYS not in at:
        return {}
    b, on = src.read(a + at[KEYS] + PRIORITY, 4), src.read(a + at[KEYS] + LOOP, 1)
    first = struct.unpack("<I", b)[0] if b else None
    return {"loop": bool(on[0]), "priority": first} if on and on[0] < 2 and first in PRIORITIES else {}


def clip(src, a: int, at: dict[str, int]) -> dict:
    """The clip of one KeyframeSequence."""
    why = []
    for form, off in at.items():
        if is_ptr(p := _q(src, a + off)):
            try:
                return {**READ[form](src, p), **_settings(src, a, at)}
            except Bad as e:
                why.append(f"{form}: {e}")
    raise Bad("; ".join(why) or "it holds no clip")


def named(src, objects: list[int]) -> dict[str, set[int]]:
    """{asset id: the clips the client's cache keeps under it}."""
    out: dict[str, set[int]] = {}
    for a, found in scan_qwords(src, objects).items():
        for x in found:
            b = src.read(x - NODE + 0x10, 32)
            try:
                m = KEY.search(_text(src, b)) if b else None
            except Bad:
                continue
            if m:
                out.setdefault(m[1], set()).add(a)
    return out


def recover(src, objects: list[int], clean=lambda s: s) -> tuple[dict[str, dict], dict]:
    """({asset id: its clip}, counts): the clips in this capture that the client's cache has under an asset id."""
    at, out, bad = places(src, objects), {}, Counter()
    names = named(src, objects) if at else {}
    for i, held in names.items():
        for a in sorted(held):
            try:
                c = out[i] = clip(src, a, at)
            except Bad as e:
                bad[str(e)] += 1
                continue
            c["bones"] = [clean(b) for b in c["bones"]]
            for k in c["keyframes"]:
                k["name"], k["markers"] = clean(k["name"]), [[clean(t) for t in m] for m in k["markers"]]
            break
    return out, {"objects": len(objects), "with_id": len(names), "read": len(out), "unread": dict(bad), "places": at,
                 "loop_and_priority_unknown": sum("loop" not in c for c in out.values())}


ROW = np.dtype([("joint", "<u2"), ("style", "u1"), ("direction", "u1"), ("weight", "<f4"), ("at", "<f4", 3), ("spin", "<i2", 4)])


def module(i: str, c: dict) -> str:
    """One clip as the text of a module `clips.luau` builds a KeyframeSequence from. A pose that repeats the ones
    before and after it is left out: what plays is the same. Loop and priority the capture did not show are written as
    no loop and Action; `recover` counts such clips."""
    rows, frames = [], []
    lanes: dict[int, list] = {}
    for f, k in enumerate(c["keyframes"]):
        for p in k["poses"]:
            r = np.zeros(1, ROW)
            r["joint"], r["style"], r["direction"], r["weight"] = p["joint"], p["style"], p["direction"], p["weight"]
            r["at"], r["spin"] = p["position"], np.rint(np.array(p["rotation"]) * 32767)
            lanes.setdefault(p["joint"], []).append((f, r.tobytes()))
    keep: dict[int, list[bytes]] = {}
    for lane in lanes.values():
        for n, (f, b) in enumerate(lane):
            if not (0 < n < len(lane) - 1 and lane[n - 1][1] == b == lane[n + 1][1]):
                keep.setdefault(f, []).append(b)
    for f, k in enumerate(c["keyframes"]):
        own = keep.get(f, [])
        if not own and not k["markers"] and k["name"] == "Keyframe" and 0 < f < len(c["keyframes"]) - 1:
            continue
        rows += own
        frames.append([round(k["time"], 6), k["name"], len(own), k["markers"]])
    head = {"id": i, "loop": c.get("loop", False), "priority": c.get("priority", 2), "bones": c["bones"], "joints": c["joints"],
            "keyframes": frames}
    packed = base64.b64encode(zstandard.ZstdCompressor(level=19).compress(b"".join(rows))).decode()
    said = json.dumps(head, separators=(",", ":")).replace("]==]", "]\\u003d=]")
    return f'return {{ head = [==[{said}]==], poses = "{packed}" }}\n'
