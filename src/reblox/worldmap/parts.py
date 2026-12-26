"""Engine parts: placement, size and look of every part, with field offsets derived by shape.

No offset is stored here. Each one is accepted only if the values of the whole sample have the shape
of that field, and a field that no single place fits is reported as unknown, never guessed.
"""
from __future__ import annotations

import re
import struct
from collections import Counter
from xml.sax.saxutils import escape

import numpy as np

from ..engine.model import BIG_BLOCK, Reader, is_ptr, qat, read_msvc_string

PART_CLASSES = frozenset("Part WedgePart CornerWedgePart TrussPart MeshPart SpawnLocation Seat VehicleSeat "
                         "UnionOperation NegateOperation IntersectOperation PartOperation".split())
PLAIN = {"Part", "WedgePart", "CornerWedgePart", "TrussPart", "SpawnLocation", "Seat", "VehicleSeat"}  # no shape data
MATERIALS = dict(
    Plastic=256, SmoothPlastic=272, Neon=288, Wood=512, WoodPlanks=528, Marble=784, Basalt=788, Slate=800,
    CrackedLava=804, Concrete=816, Limestone=820, Granite=832, Pavement=836, Brick=848, Pebble=864, Cobblestone=880,
    Rock=896, Sandstone=912, CorrodedMetal=1040, DiamondPlate=1056, Foil=1072, Metal=1088, Grass=1280,
    LeafyGrass=1284, Sand=1296, Fabric=1312, Snow=1328, Mud=1344, Ground=1360, Asphalt=1376, Salt=1392, Ice=1536,
    Glacier=1552, Glass=1568, ForceField=1584, Air=1792, Water=2048, Cardboard=2304, Carpet=2305, CeramicTiles=2306,
    ClayRoofTiles=2307, RoofShingles=2308, Leather=2309, Plaster=2310, Rubber=2311)
MATERIAL_NAMES = {v: k for k, v in MATERIALS.items()}
# The public BrickColor palette, RGB hex.
PALETTE = (
    "f2f3f3a1a5a2f9e999d7c59ac2dab8e8bac880bbdbcb8442cc8e69c4281cc470a00d69acf5cd306247321b2a356d6e6c287f47a1c48cf3cf9b"
    "4b974ba05f35c1cadeecececcd544bc1dff07bb6e8f7f18db4d2e4d9856c84b68df8f184ece8deeec4b6da867a6e99cac7c1b76b327ce29b40"
    "da8541008f9c685c43435493bfb7b16874ace5adc8c7d23c55a5afb7d7d5a4bd47d9e4a7e7ac58d36f4c923978eab892a5a5cbdcbc81ae7a59"
    "9ca3a8d5733dd8dd5674869d877c90e09864958a73203a5627462dcfe2f77988a1958ea3938767575857161d32abadac7890829579777b2e2f"
    "fff67be1a4c2756c6297695bb48455898788d7a94bf9d62ee8ab2d694028cf6024a3a2a54667a423478b8e4285635f62828a5de5e4dfb08e44"
    "70957879b5b59fc3e96c81b7904c2a7c5c4696709f6b629ba7a9cecd6298e4adc8dc9095f0d5a0ebb87ffdea8d7dbbdd342b75506d545b5d69"
    "0010b02c651d527cae335882102adc3d1585348e405b9a4c9fa1ac5922591f801d9fadc00989cf7b007b7c9c6b8aab85b9c4b1cacbd1a75e9b"
    "7b2f7b94be81a8bd99dfdfde970000b1e5a698c2dbff98dcff5959750000efb838f8d96de7e7ecc7d4e4ff9494be6862562424f1e7c7fef3bb"
    "e0b2d0d490bd9655558f4c2ad3be96e2dcbcedeaeae9dada883e3ebc9b5dc7ac78cabfa3bbb3b26c584ba0844f958988aba89eaf9483966766"
    "5642367e683f69665c5a4c426a3909f8f8f8cdcdcd111111ff0000ffb000b480ffa34b4bc1be42ffff000000ff0020602154b904afecaa5500"
    "aa00aaff66ccffaf0012eed400ffff00ff003a7d157f8e648c5b9fafddffffc9c9b1a7ff9ff3e9ccffccffffccffcc996225d1ff00bf")
ASSET = re.compile(r"(?:rbxassetid://|roblox\.com/asset/?\?id=)(\d+)")
MIN_PARTS, SAMPLE = 20, 2000
ASSET_SAMPLE, ASSET_BLOCK = 60, 0x600


def _blocks(rd: Reader, addrs, n: int = BIG_BLOCK) -> np.ndarray:
    return np.frombuffer(b"".join(rd.block(int(a), n) or bytes(n) for a in addrs), np.uint8).reshape(len(addrs), n)


def _frames(m: np.ndarray) -> list[int]:
    """Byte offsets where nearly every row holds a rotation matrix followed by a finite position."""
    out = []
    with np.errstate(all="ignore"):
        f = m.view("<f4").astype(float)
        for i in range(f.shape[1] - 11):
            r = f[:, i:i + 9].reshape(-1, 3, 3)
            good = (np.abs(r @ r.transpose(0, 2, 1) - np.eye(3)).max((1, 2)) < 1e-3) & (np.linalg.det(r) > 0)
            if good.mean() > .99 and np.isfinite(f[:, i + 9:i + 12]).all(1).mean() > .99:
                out.append(i * 4)
    return out


def _sizes(m: np.ndarray) -> list[int]:
    """Byte offsets of three positive lengths in the range the engine allows, varied between parts."""
    f = m.view("<f4")
    with np.errstate(all="ignore"):
        ok = np.isfinite(f) & (f >= 0.0004) & (f <= 2049)
    hit = (ok[:, :-2] & ok[:, 1:-1] & ok[:, 2:]).mean(0) > .99
    need = max(3, min(20, len(m) // 20))
    return [int(i) * 4 for i in np.nonzero(hit)[0] if len(np.unique(f[:, i:i + 3], axis=0)) >= need]


def _pick_size(found: list[dict], held: dict) -> tuple[dict, int, int, str] | None:
    """(place, size offset, places agreeing, proof).

    Two proofs, strongest first. "radius": the number stored right after the triple is the radius of its
    bounding sphere: never below half the triple's own diagonal, equal to it on most parts (the engine rounds
    very thin sides up first). "half": the engine also keeps the half extents of the
    collision shape; they equal half the size for blocks and never exceed it for round shapes, so the size is
    the triple that bounds twice another triple on every part and equals it on most.
    Where several pass, one must bound the rest."""
    trip = [(f, o, held[f["via"]].view("<f4")[:, o // 4:o // 4 + 3]) for f in found for o in f["size"]]
    full, how = [], "radius"
    with np.errstate(all="ignore"):
        for t in trip:
            after = held[t[0]["via"]].view("<f4")[:, t[1] // 4 + 3:t[1] // 4 + 4]
            half = np.linalg.norm(t[2].astype(float), axis=1) / 2
            if after.shape[1]:
                over = after[:, 0] - half
                if (over >= -1e-4 * half).mean() > .99 and (np.abs(over) <= 1e-4 * half).mean() > .5:
                    full.append(t)
        for t in trip if not full else ():
            how = "half"
            slack = 1e-5 * t[2]
            for h in trip:
                over = 2 * h[2] - t[2]
                if (over <= slack).all(1).mean() > .99 and (np.abs(over) <= slack).all(1).mean() > .5:
                    full.append(t)
                    break
        top = [t for t in full if all((u[2] - t[2] <= 1e-5 * t[2]).all(1).mean() > .99 for u in full)]
    return (top[0][0], top[0][1], len(top), how) if top else None


def _colour(ob: np.ndarray) -> tuple[int, str] | None:
    """(offset, how). The colour is three varied bytes followed by a flag byte, after a 0..1 number.
    Where several columns look like that, the one holding most colours of the public palette wins."""
    v, t, q = ob.view("<u4"), ob.view("<f4"), ob.view("<u8")
    ptr = ((q > 0xFFFFFFFF) & (q < 1 << 47) & (q % 8 == 0)).mean(0) > .99
    look = []
    for j in range(1, v.shape[1]):
        if ptr[j // 2]:
            continue
        b = ob[:, j * 4:j * 4 + 4]
        with np.errstate(all="ignore"):
            unit = ((t[:, j - 1] == 0) | (t[:, j - 1] > 1e-6) & (t[:, j - 1] <= 1)).all()
        if unit and b[:, 3].max() <= 1 and min(len(np.unique(b[:, c])) for c in range(3)) >= 4:
            look.append(j)
    if len(look) == 1:
        return look[0] * 4, "shape"
    pal = np.frombuffer(bytes.fromhex(PALETTE), np.uint8).reshape(-1, 3).astype(np.uint32)
    pal = pal[~np.isin(pal, (0, 255)).all(1)]
    code = np.unique(pal[:, 0] | pal[:, 1] << 8 | pal[:, 2] << 16)
    score = []
    for j in look or range(v.shape[1]):
        w = v[:, j] & 0xFFFFFF
        hit = w[np.isin(w, code)]
        if len(np.unique(hit)) >= 4:
            score.append((len(hit), j * 4))
    score.sort(reverse=True)
    if not score or len(score) > 1 and score[1][0] == score[0][0]:
        return None
    return score[0][1], "palette"


def _material(blocks: dict) -> tuple | None:
    known, best = np.array(sorted(MATERIAL_NAMES), np.uint16), []
    for where, m in blocks.items():
        for lead in (0, 1):
            v = m[:, lead:m.shape[1] - lead].copy().view("<u2") if lead else m.view("<u2")
            for j in np.nonzero(np.isin(v, known).mean(0) > .999)[0]:
                best.append((len(np.unique(v[:, j])), where, int(j) * 2 + lead))
    best = [b for b in best if b[0] >= 3]
    if not best:
        return None
    top = max(b[0] for b in best)
    best = [b for b in best if b[0] == top]
    return best[0][1:] if len(best) == 1 else None


def derive(rd: Reader, addrs: list[int]) -> dict:
    """Offsets of the part fields. `ok` is false without a single placement and size."""
    doc = {"ok": False, "parts": len(addrs), "reason": "", "unknown": []}
    if len(addrs) < MIN_PARTS:
        doc["reason"] = f"only {len(addrs)} parts; {MIN_PARTS} are needed to derive the layout"
        return doc
    pick = np.unique(np.linspace(0, len(addrs) - 1, min(len(addrs), SAMPLE)).astype(int))
    ob = _blocks(rd, [addrs[i] for i in pick])
    q = ob.view("<u8")
    found, held = [], {}
    for j in range(1, q.shape[1]):
        c = q[:, j]
        ok = (c > 0x10000) & (c < 1 << 47) & (c % 8 == 0)
        if ok.mean() < .99 or len(np.unique(c)) < .8 * len(c):
            continue
        m = _blocks(rd, c)
        fr, sz = _frames(m), _sizes(m)
        if fr and sz:
            found.append({"via": j * 8, "frame": fr, "size": sz})
            held[j * 8] = m
    fr, sz = _frames(ob), _sizes(ob)
    if fr and sz:
        found.append({"via": None, "frame": fr, "size": sz})
        held[None] = ob
    doc["placement_candidates"] = found
    chosen = _pick_size(found, held)
    if chosen is None:
        doc["reason"] = "no place holds a placement and a size confirmed by its stored radius or half"
        return doc
    place, size, doc["size_copies"], doc["size_proof"] = chosen
    via = place["via"]
    doc.update(ok=True, via=via, frame=place["frame"][0], size=size)
    # A second copy of the placement must agree, or the first is not the settled one.
    m = held[via].view("<f4")
    a = m[:, doc["frame"] // 4:][:, :12]
    doc["copies_agree"] = [round(float((np.abs(a - m[:, k // 4:][:, :12]).max(1) < 1e-3).mean()), 4)
                           for k in place["frame"][1:]]
    # A part freed since the walk reads as rubbish; the look is judged on the parts that still have a body.
    with np.errstate(all="ignore"):
        rot, sz = a[:, :9].reshape(-1, 3, 3).astype(float), m[:, size // 4:size // 4 + 3]
        live = (np.abs(rot @ rot.transpose(0, 2, 1) - np.eye(3)).max((1, 2)) < 1e-3) & (sz > 0).all(1)
    ob, held[via] = ob[live], held[via][live]
    doc["colour"], doc["colour_by"] = _colour(ob) or (None, None)
    doc["material"] = _material({"part": ob, "via": held[via]} if via is not None else {"part": ob})
    doc["transparency"] = None
    if doc["colour"]:
        # Not separable from reflectance by shape: taken from its place right before the colour.
        t = ob.view("<f4")[:, doc["colour"] // 4 - 1]
        if ((t >= 0) & (t <= 1) & ((t == 0) | (t > 1e-6))).all() and len(np.unique(t)) >= 3:
            doc["transparency"] = doc["colour"] - 4
    doc["unknown"] = [k for k in ("colour", "material", "transparency") if doc[k] is None] + [
        "shape", "anchored", "can_collide"]
    return doc


def read_part(rd: Reader, a: int, lay: dict) -> dict | None:
    ob = rd.block(a, BIG_BLOCK)
    if ob is None:
        return None
    pb = ob
    if lay["via"] is not None:
        p = qat(ob, lay["via"])
        pb = rd.block(p, BIG_BLOCK) if is_ptr(p) else None
        if pb is None:
            return None
    v = struct.unpack_from("<12f", pb, lay["frame"])
    size = struct.unpack_from("<3f", pb, lay["size"])
    if not np.isfinite(v + size).all() or min(size) <= 0:
        return None
    rot = np.array(v[:9]).reshape(3, 3)     # a part freed since the walk can hold finite rubbish
    with np.errstate(all="ignore"):
        if not np.abs(rot @ rot.T - np.eye(3)).max() < 1e-3:
            return None
    r = {"position": v[9:], "rotation": v[:9], "size": size}
    if lay["colour"] is not None:
        r["colour"] = tuple(ob[lay["colour"]:lay["colour"] + 3])
    if lay["transparency"] is not None:
        r["transparency"] = struct.unpack_from("<f", ob, lay["transparency"])[0]
    if lay["material"] is not None:
        where, off = lay["material"]
        n = struct.unpack_from("<H", ob if where == "part" else pb, off)[0]
        r["material"] = MATERIAL_NAMES.get(n, n)
    return r


def _asset_at(src, b: bytes, off: int, addr: int, cache: dict) -> str | None:
    for p in (qat(b, off), addr + off):
        s = read_msvc_string(src, p, cache=cache) if is_ptr(p) else None
        if s and ASSET.search(s):
            return s
    return None


def assets_by_object(rd: Reader, nodes: list[tuple[int, str]]) -> dict[int, dict[str, str]]:
    """{address: {offset: asset text}}. Offsets are found on a sample of each class, then read on all."""
    by: dict[str, list[int]] = {}
    for a, c in nodes:
        by.setdefault(c, []).append(a)
    out: dict[int, dict[str, str]] = {}
    for addrs in by.values():
        cache: dict = {}
        step = max(1, len(addrs) // ASSET_SAMPLE)
        offs = set()
        for a in addrs[::step]:
            b = rd.block(a, ASSET_BLOCK)
            if b:
                offs |= {o for o in range(8, ASSET_BLOCK - 32, 8) if o not in offs and _asset_at(rd.src, b, o, a, cache)}
        for a in addrs if offs else ():
            b = rd.block(a, ASSET_BLOCK)
            got = {hex(o): s for o in sorted(offs) if b and (s := _asset_at(rd.src, b, o, a, cache))}
            if got:
                out[a] = got
    return out


def model_xml(rows: list[dict]) -> str:
    """A Studio model (.rbxmx) of the parts, inside the folders and models that held them.

    Shapes this reader cannot recover (meshes, unions) become plain blocks of the right size, tagged as stand-ins."""
    from ..terrain.unions import TAG
    kids: dict = {}
    byid = {r["id"]: r for r in rows}
    for r in rows:
        kids.setdefault(r["parent"] if r["parent"] in byid else None, []).append(r["id"])
    out = ['<roblox version="4">', '<Item class="Model" referent="map"><Properties><string name="Name">Map</string>'
           '</Properties>']
    stack = [("open", i) for i in reversed(kids.get(None, []))]
    while stack:
        what, i = stack.pop()
        if what == "close":
            out.append("</Item>")
            continue
        r = byid[i]
        part = "position" in r
        cls = (r["class"] if r["class"] in PLAIN else "Part") if part else ("Folder" if r["class"] == "Folder" else "Model")
        name = "".join(ch for ch in r["name"] or r["class"] or "" if ch >= " ")
        out.append(f'<Item class="{cls}" referent="r{i}"><Properties><string name="Name">{escape(name)}</string>')
        if part:
            xyz = "".join(f"<{k}>{v!r}</{k}>" for k, v in zip("XYZ", r["position"]))
            rot = "".join(f"<R{n // 3}{n % 3}>{v!r}</R{n // 3}{n % 3}>" for n, v in enumerate(r["rotation"]))
            size = "".join(f"<{k}>{v!r}</{k}>" for k, v in zip("XYZ", r["size"]))
            out.append(f'<CoordinateFrame name="CFrame">{xyz}{rot}</CoordinateFrame><Vector3 name="size">{size}</Vector3>'
                       '<bool name="Anchored">true</bool>')
            for face in ("TopSurface", "BottomSurface"):
                out.append(f'<token name="{face}">0</token>')
            if "colour" in r:
                c = r["colour"]
                out.append(f'<Color3uint8 name="Color3uint8">{0xFF000000 | c[0] << 16 | c[1] << 8 | c[2]}</Color3uint8>')
            if "transparency" in r:
                out.append(f'<float name="Transparency">{r["transparency"]!r}</float>')
            if r.get("material") in MATERIALS:
                out.append(f'<token name="Material">{MATERIALS[r["material"]]}</token>')
            if r["class"] not in PLAIN:
                out.append(TAG)
        out.append("</Properties>")
        stack.append(("close", i))
        stack += [("open", k) for k in reversed(kids.get(i, []))]
    return "\n".join(out + ["</Item>", "</roblox>", ""])


def extract(src, lay: dict) -> tuple[list[dict], dict]:
    """(rows, report). Rows are the parts, their ancestors and everything under Workspace naming an asset."""
    from ..engine.tree import acquire, describe, redact_players
    got = acquire(src, lay)
    if got is None:
        return [], {"ok": False, "reason": "no game tree found with the calibrated offsets"}
    rd, w, _root = got
    classes, names = describe(rd, w, lay)
    names, _n = redact_players(classes, names, w.parent)
    inside, avatar = [False] * len(names), [False] * len(names)
    for i, p in enumerate(w.parent):  # parents come first
        inside[i] = p >= 0 and (inside[p] or classes[p] == "Workspace" and w.depth[p] == 1)
        avatar[i] = p >= 0 and avatar[p] or inside[i] and names[i] == "<player>"
    use = [i for i in range(len(names)) if inside[i] and not avatar[i] and classes[i]]
    parts = [i for i in use if classes[i] in PART_CLASSES]
    rep = derive(rd, [w.addrs[i] for i in parts])
    rep["classes"] = dict(Counter(classes[i] for i in use).most_common())
    rep["terrain"] = "see the terrain command" if rep["classes"].get("Terrain") else "none"
    if not rep["ok"]:
        return [], rep
    rows, unread = {}, 0
    for i in parts:
        r = read_part(rd, w.addrs[i], rep)
        if r is None:
            unread += 1
        else:
            rows[i] = r
    index = {w.addrs[i]: i for i in use}
    for a, found in assets_by_object(rd, [(w.addrs[i], classes[i]) for i in use]).items():
        rows.setdefault(index[a], {})["assets"] = found
    for i in list(rows):
        p = w.parent[i]
        while p >= 0 and inside[p] and p not in rows:
            rows[p] = {}
            p = w.parent[p]
    rep.update(read=len(parts) - unread, unread=unread, with_assets=sum("assets" in r for r in rows.values()),
               stand_ins=dict(Counter(classes[i] for i, r in rows.items() if "position" in r and classes[i] not in PLAIN)))
    return [{"id": i, "parent": w.parent[i] if w.parent[i] in rows else None, "class": classes[i], "name": names[i],
             **rows[i]} for i in sorted(rows)], rep
