"""Attributes and CollectionService tags: read from the engine's own side table of an object, written for a model file.

An object that has either points at a list of (value, key) pairs. Where that pointer sits and which key means what is
found per capture by asking which place holds the words the game's own code uses (`SetAttribute("Speed")`,
`HasTag("Door")`). It counts only when nearly every entry found there decodes; otherwise both stay unread."""
from __future__ import annotations

import base64
import re
import struct
from collections import Counter, defaultdict

from ..engine.model import is_ptr, qat, read_msvc_string
from ..engine.ruler import _text

SPAN = 0x100            # bytes of an object searched for the pointer
ENTRY = 0x58            # one attribute: name, type, holder, value
MOST = 512              # attributes or list entries one object may hold
MIN_WORDS, MIN_SHARE = 3, 0.98
ATTRIBUTE = re.compile(r':(?:[GS]etAttribute|GetAttributeChangedSignal)\(\s*"([^"\\]+)"')
TAG = re.compile(r':(?:HasTag|AddTag|RemoveTag|GetTagged|GetInstance(?:Added|Removed)Signal)\([^()"]*"([^"\\]+)"')
# engine type name: (type number in a model file, struct format)
PLAIN = {"bool": (0x03, "<?"), "float": (0x05, "<f"), "double": (0x06, "<d"), "Color3": (0x0F, "<3f"),
         "Vector2": (0x10, "<2f"), "Vector3": (0x11, "<3f")}


def words(texts) -> tuple[set[str], set[str]]:
    """The attribute names and the tag names a game's code uses."""
    texts = list(texts)
    return {w for t in texts for w in ATTRIBUTE.findall(t)}, {w for t in texts for w in TAG.findall(t)}


def _list(src, a: int, off: int) -> dict[int, int]:
    """{key: value address} of the side table at `off` of an object."""
    p = src.read(a + off, 8)
    head = src.read(qat(p, 0), 24) if p and is_ptr(qat(p, 0)) else None
    if not head:
        return {}
    lo, hi, cap = struct.unpack("<QQQ", head)
    if not is_ptr(lo) or (hi - lo) % 16 or not 0 < hi - lo <= 16 * MOST or cap < hi:
        return {}
    b = src.read(lo, hi - lo) or b""
    return {qat(b, o + 8) & 0xFFFF: qat(b, o) for o in range(0, len(b) - 15, 16)}


def _tags(src, p: int) -> list[str]:
    return [t for t in (_text(src, p) or "").split("\0") if t] if is_ptr(p) else []


def _entries(src, p: int):
    """[(name, type name or None, address of the value)] of an attribute table; None when it is not one."""
    h = src.read(p, 0x30) if is_ptr(p) else None
    if not h:
        return None
    if qat(h, 0) == 0:
        at, n, cap = qat(h, 8), *struct.unpack_from("<II", h, 16)
    elif qat(h, 0) == 1:                        # many attributes: an index in front, the entries still in one block
        at, (n, cap) = qat(h, 0x28), struct.unpack_from("<II", h, 8)
    else:
        return None
    if n > cap or cap > MOST or n and not is_ptr(at):
        return None
    out = []
    for e in range(at, at + n * ENTRY, ENTRY):
        b = src.read(e, 16)
        name = _text(src, qat(b, 0)) if b and is_ptr(qat(b, 0)) else None
        if not name or not name.isprintable():
            return None
        d = src.read(qat(b, 8) + 8, 8) if is_ptr(qat(b, 8)) else None
        out.append((name, read_msvc_string(src, qat(d, 0)) if d and is_ptr(qat(d, 0)) else None, e + 0x18))
    return out


def find(src, objects: list[int], attributes: set[str], tags: set[str], sample: int = 3000) -> dict:
    """{offset, tag_key, attribute_key, checks}. A key without proof is None and its data stays unread."""
    votes, use = defaultdict(set), objects[::max(1, len(objects) // sample)]
    for a in use:
        for off in range(0, SPAN, 8):
            for key, p in _list(src, a, off).items():
                votes["tag", off, key] |= tags & set(_tags(src, p))
                votes["attribute", off, key] |= attributes & {e[0] for e in _entries(src, p) or ()}
    out = {"offset": None, "tag_key": None, "attribute_key": None, "checks": {}}
    ranked = Counter({k: len(v) for k, v in votes.items()}).most_common()
    for kind, read in (("tag", lambda p: bool(_tags(src, p))), ("attribute", lambda p: _entries(src, p) is not None)):
        mine = [(k, n) for k, n in ranked if k[0] == kind]
        if not mine or mine[0][1] < MIN_WORDS or len(mine) > 1 and mine[1][1] * 2 > mine[0][1]:
            out["checks"][kind] = "no single place holds the words the code uses"
            continue
        (_, off, key), n = mine[0]
        if out["offset"] not in (None, off):
            out["checks"][kind] = "found in another place than the other kind"
            continue
        have = [t[key] for a in objects if key in (t := _list(src, a, off))]
        good = sum(map(read, have))
        out["checks"][kind] = {"words_from_code_seen": n, "objects": len(have), "decoded": good}
        if good >= MIN_SHARE * len(have):
            out["offset"], out[f"{kind}_key"] = off, key
    return out


def set_by_client(texts) -> set[str]:
    """The attributes the game's own client code writes on its player. They tell what already happened in the captured
    session (`SeenIntro`), so a player who starts fresh must not begin with them."""
    out = set()
    for t in texts:
        names = {"LocalPlayer", *re.findall(r"^\s*local (\w+) = [^\n]*\.LocalPlayer$", t, re.M)}
        out |= set(re.findall(rf'(?<![\w.])(?:[\w.:()"]*\.)?(?:{"|".join(names)}):SetAttribute\(\s*"([^"\\]+)"', t))
    return out


def value(src, kind: str | None, at: int):
    """The bytes a model file stores for one attribute, type number first, or None."""
    if kind in PLAIN:
        number, form = PLAIN[kind]
        b = src.read(at, struct.calcsize(form))
        return bytes([number]) + b if b else None
    if kind == "string":
        s = _text(src, at)
        return None if s is None else b"\x02" + _counted(s)
    if kind == "CoordinateFrame":
        b = src.read(at, 48)
        return b"\x14" + b[36:] + b"\0" + b[:36] if b else None
    return None


def _counted(s: str) -> bytes:
    b = s.encode("utf-8")
    return struct.pack("<I", len(b)) + b


class Extras:
    """Reads and writes both for one capture. `clean` takes players' names out of every text."""

    def __init__(self, src, found: dict, clean=lambda s: s, private: set[int] = frozenset()):
        self.src, self.at, self.clean, self.private = src, found, clean, private    # private: players' account numbers
        self.count, self.unread, self.dropped = Counter(), Counter(), []

    def read(self, a: int) -> tuple[list[str], dict[str, bytes]]:
        if self.at["offset"] is None:
            return [], {}
        t, out = _list(self.src, a, self.at["offset"]), {}
        tags = [self.clean(x) for x in _tags(self.src, t.get(self.at["tag_key"], 0))]
        for name, kind, at in _entries(self.src, t.get(self.at["attribute_key"], 0)) or ():
            v = value(self.src, kind, at)
            if v is None:
                self.unread[kind or "?"] += 1
                continue
            if kind == "string":
                v = b"\x02" + _counted(self.clean(_text(self.src, at)))
            elif kind == "double" and struct.unpack("<d", v[1:])[0] in self.private:
                v = v[:1] + struct.pack("<d", 1)
            out[self.clean(name)] = v
        self.count["tags"] += len(tags)
        self.count["attributes"] += len(out)
        return tags, out

    def xml(self, a: int, more: tuple = (), without: set[str] = frozenset()) -> list[str]:
        """The property tags of one object; `more` are tags to add, `without` names attributes to leave out."""
        tags, attributes = self.read(a)
        gone = sorted(without & attributes.keys())
        self.dropped += gone
        self.count["attributes"] -= len(gone)
        attributes = {k: v for k, v in attributes.items() if k not in without}
        out = []
        if tags or more:
            out.append(_binary("Tags", "\0".join([*tags, *more]).encode("utf-8")))
        if attributes:
            body = b"".join(_counted(k) + v for k, v in sorted(attributes.items()))
            out.append(_binary("AttributesSerialize", struct.pack("<I", len(attributes)) + body))
        return out


def _binary(name: str, b: bytes) -> str:
    return f'<BinaryString name="{name}">{base64.b64encode(b).decode()}</BinaryString>'
