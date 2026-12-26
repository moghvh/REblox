"""Shapes of unions that no asset holds.

A union published with the place carries its geometry as data of its own (property MeshData2, a shared string), and a
model file that leaves it out shows nothing at all, not even a box. The client keeps these bytes as they came, so they
can be written back as they are; Studio then builds the same number of triangles. A union that names an asset stays a
reference to that asset. What has neither becomes a plain block of its size, marked and counted.

Limit, seen in Studio: without PhysicalConfigData such a union collides as its box."""
from __future__ import annotations

import base64
import hashlib

from ..engine.model import is_ptr, qat

UNIONS = {"UnionOperation", "IntersectOperation", "PartOperation"}
KEY = bytes.fromhex("562e6e58312030043469")     # the first bytes of the data are stored xor these
MAGIC = b"CSGMDL"
SPAN, MAX_DATA = 0x600, 64 << 20
STAND_IN = "RebuildStandIn"  # tag of a block in place of a shape that could not be read
TAG = f'<BinaryString name="Tags">{base64.b64encode(STAND_IN.encode()).decode()}</BinaryString>'


def is_geometry(b: bytes | None) -> bool:
    return bool(b) and bytes(x ^ k for x, k in zip(b, KEY)).startswith(MAGIC)


def geometry(src, addr: int) -> bytes | None:
    """The MeshData2 bytes of one union, found by their head: no place in the object is assumed."""
    n = SPAN
    while n > 0x100 and not (ob := src.read(addr, n)):
        n //= 2
    for at in range(0, len(ob or b"") - 7, 8):
        p = qat(ob, at)
        # a shared string: 16 bytes of hash, then a pointer to the data at +0x18 and its size at +0x28
        s = src.read(p, 0x30) if is_ptr(p) and p % 8 == 0 else None
        if not s or not is_ptr(q := qat(s, 0x18)) or not 16 <= (size := qat(s, 0x28)) <= MAX_DATA:
            continue
        if is_geometry(src.read(q, len(KEY))) and (b := src.read(q, size)):
            return b
    return None


class Shapes:
    """Collects the geometry of one model file. For each union: `cls, tags = shapes.fill(addr, cls, tags)`; before
    `</roblox>`: `shapes.section()`. `count` says what became of the unions, `lost` holds the addresses of the blocks.
    `mark` false leaves the tag to the caller (an object can have only one Tags property)."""

    def __init__(self, src, mark: bool = True):
        self.src, self.mark, self.data = src, mark, {}
        self.count, self.lost = {"by_asset": 0, "own_data": 0, "stand_in": 0}, set()

    def fill(self, addr: int, cls: str, tags: list[str]) -> tuple[str, list[str]]:
        if cls not in UNIONS:
            return cls, tags
        if any(' name="AssetId"' in t and "<url>" in t for t in tags):
            self.count["by_asset"] += 1
            return cls, tags
        if b := geometry(self.src, addr):
            key = base64.b64encode(hashlib.md5(b).digest()).decode()
            self.data[key] = b
            self.count["own_data"] += 1
            return cls, [*tags, f'<SharedString name="MeshData2">{key}</SharedString>']
        self.count["stand_in"] += 1
        self.lost.add(addr)
        keep = [t for t in tags if not any(f' name="{k}"' in t for k in (
            "AssetId", "InitialSize", "UsePartColor", "SmoothingAngle", "CollisionFidelity", "RenderFidelity",
            "FluidFidelity", "TriangleCount"))]
        return "Part", [*keep, TAG] if self.mark else keep

    def section(self) -> str:
        """The <SharedStrings> of the file, or nothing."""
        if not self.data:
            return ""
        rows = (f'<SharedString md5="{k}">{base64.b64encode(b).decode()}</SharedString>' for k, b in self.data.items())
        return "<SharedStrings>" + "".join(rows) + "</SharedStrings>"
