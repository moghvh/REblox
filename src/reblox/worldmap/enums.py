"""Names of enum items, which a client keeps only as addresses.

Code that says `Enum.KeyCode.E` stores three names, and once the script is loaded the item itself, side by side in
the function's constants. The instruction using them carries both places, so every function in memory, those of
Roblox's own scripts included, names the items it mentions. An item two functions name differently is left out.
"""
from __future__ import annotations

import bisect
import math
import struct

from ..bytecode.live import T_STR, _raw_string, find_functions

T_UD = 8
ENUM_ITEM = 1  # the byte naming the engine type of a userdata


def enum_items(src, functions: list[dict] | None = None) -> dict[int, tuple[str, str]]:
    """{address of an enum item: (enum, item)}"""
    strings: dict[int, str | None] = {}
    items: dict[int, int | None] = {}

    def text(kb: bytes, i: int) -> str | None:
        if 16 * i + 16 > len(kb) or kb[16 * i + 12] != T_STR:
            return None
        a, = struct.unpack_from("<Q", kb, 16 * i)
        if a not in strings:
            s = _raw_string(src, a)
            strings[a] = s.decode("ascii", "replace") if s is not None else None
        return strings[a]

    def item(a: int) -> int | None:
        if a not in items:
            b = src.read(a, 24)
            good = b and b[0] == T_UD and b[3] == ENUM_ITEM and struct.unpack_from("<I", b, 4)[0] == 8
            items[a] = struct.unpack_from("<Q", b, 16)[0] if good else None
        return items[a]

    found: dict[int, set] = {}
    for f in find_functions(src) if functions is None else functions:
        kb = src.read(f["k"], 16 * f["sizek"]) if f["sizek"] else None
        held = {i: at for i in range(f["sizek"]) if kb[16 * i + 12] == T_UD
                and (at := item(struct.unpack_from("<Q", kb, 16 * i)[0]))} if kb else {}
        code = src.read(f["code"], 4 * f["sizecode"]) if held else None
        words = struct.unpack(f"<{len(code) // 4}I", code) if code else ()
        for w, path in zip(words, words[1:]):
            if path >> 30 == 3 and w >> 16 in held and text(kb, path >> 20 & 1023) == "Enum":
                name = text(kb, path >> 10 & 1023), text(kb, path & 1023)
                if all(name):
                    found.setdefault(held[w >> 16], set()).add(name)
    return {a: next(iter(n)) for a, n in found.items() if len(n) == 1}


def spacing(items: dict[int, tuple[str, str]]) -> int:
    """Bytes from one item of an enum to the next: they lie in a row, in the enum's own order."""
    of: dict[str, list[int]] = {}
    for a, (enum, _item) in items.items():
        of.setdefault(enum, []).append(a)
    return math.gcd(*(b - a for at in of.values() for a, b in zip(sorted(at), sorted(at)[1:])))


class Enums:
    """Writes an item as ["enum", enum, item]; one no code names as ["enum", enum, [[item, steps], [item, steps]]],
    counted from two named items of the same enum, so that whoever knows the enum's order can find it both ways."""

    def __init__(self, items: dict[int, tuple[str, str]]):
        self.items, self.step, self.at = items, spacing(items) if items else 0, sorted(items)

    def name(self, a: int) -> list | None:
        if a in self.items:
            return ["enum", *self.items[a]]
        i = bisect.bisect(self.at, a)
        for pair in (self.at[i - 1:i + 1] if i else [], self.at[max(i - 2, 0):i], self.at[i:i + 2]):
            if len(pair) == 2 and self.items[pair[0]][0] == self.items[pair[1]][0] and self.step:
                if any((a - b) % self.step for b in pair):
                    return None
                return ["enum", self.items[pair[0]][0], [[self.items[b][1], (a - b) // self.step] for b in pair]]
        return None
