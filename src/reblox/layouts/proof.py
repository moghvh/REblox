"""What a Studio layout is worth on one capture: the shift to the client's fields, then every property of every
class decoded on the captured objects. A property whose values make no sense there is taken out."""
from __future__ import annotations

from collections import Counter

from ..engine import ruler
from ..engine.model import qat
from ..worldmap.instances import HAS_ASSET

SAMPLE = 200            # objects of a class that are decoded
ENOUGH = 5              # fewer objects than this prove nothing
SANE = 0.98             # share of a property's values that must be ones it could hold


def placed(objects: dict) -> dict[str, list[int]]:
    """{class: addresses} of the objects that sit under another one (the rest are roots and left-overs)."""
    by: dict[str, list[int]] = {}
    for a, (cls, _name, parent) in objects.items():
        if cls and parent in objects:
            by.setdefault(cls, []).append(a)
    return by


def spread(ads: list[int], n: int) -> list[int]:
    return ads[::max(1, len(ads) // n)][:n]


def bake(layout: dict, shift: dict) -> None:
    """Give the classes whose distance differs from the common one offsets that include the difference."""
    for cls, s in shift["classes"].items():
        d = s["best"] - shift["shift"]
        if d and s["decides"] and s["score"] >= SANE and s["objects"] >= 20:
            for p in layout[cls].values():
                for t in [p] if p["via"] is None else []:
                    t["at"] += d
                p["via"] = _moved(p["via"], d)
                p["others"] = [[v, at + d, k] if v is None else [_moved(v, d), at, k] for v, at, k in p.get("others", [])]
            s["own_shift"] = True


def _moved(via, d: int):
    """A way through pointers with its first step, the one inside the object, moved by d."""
    if via is None:
        return None
    return [via[0] + d, *via[1:]] if isinstance(via, (list, tuple)) else via + d


def common(shift: dict) -> tuple[int, int, str]:
    """(classes that tell the distances apart, those of them at the common one, why the shift is not proven)."""
    told = [s for s in shift["classes"].values() if s["decides"] and s["objects"] >= ENOUGH]
    agree = sum(s["best"] == shift["shift"] and s["score"] >= 0.9 for s in told)
    why = "" if len(told) >= 5 and agree >= 0.8 * len(told) else f"only {agree} of {len(told)} classes agree"
    return len(told), agree, why


def doubt(s: dict, used: int, checked: int, can_fail: dict, kept: dict) -> str:
    """Why a class's places are not proven on this capture; "" when they are. A bit is a bool wherever it is read,
    and one value on every object (empty memory) reads well at any distance."""
    if checked < ENOUGH:
        return f"fewer than {ENOUGH} objects"
    if not kept:
        return "no property left"
    if s.get("decides"):
        return "" if s["best"] == used else f"the objects point to another distance ({s['best']})"
    if any(v[2] > 1 for v in can_fail.values()):
        return ""
    return "nothing here tells one distance from another: one value only, or bits"


def decoded(src, P: ruler.Properties, ads: list[int], cls: str, known) -> tuple[dict, int]:
    """Per property [sane, seen, distinct values] over the objects, and how many objects could be read."""
    out: dict[str, list] = {}
    n = 0
    for a in ads:
        got = P.read(a, cls)
        if got is None:
            continue
        n += 1
        for k, v in got.items():
            p = P.classes[cls][k]
            if v is None and p.get("declared") == "ContentId" and p["via"] is None:
                tag = src.read(a + p["at"] + P.shift - 8, 1)
                ok = bool(tag) and tag[0] != HAS_ASSET       # never set: the bytes behind it are left-overs
            elif p["as"] == "ref":
                ok = v == 0 or v in known
            else:
                ok = ruler.sane(p, v)
            e = out.setdefault(k, [0, 0, set()])
            e[0] += ok
            e[1] += 1
            if len(e[2]) < 16:
                e[2].add(repr(v))
    return {k: [a, b, len(c)] for k, (a, b, c) in out.items()}, n


def prove(src, studio: dict, objects: dict) -> dict:
    """The client layout of one capture: {classes, unread, shift, proof, terrain, shift_check}."""
    by = placed(objects)
    layout = {c: {k: dict(p) for k, p in ps.items()} for c, ps in studio["classes"].items() if ps}
    unread = {c: dict(v) for c, v in studio["unread"].items()}
    shift = ruler.client_shift(src, {"classes": layout}, by)
    bake(layout, shift)
    # too few objects to give a class its own distance, but enough to show that the common one is wrong for it
    for cls, s in shift["classes"].items():
        if s["decides"] and s["score"] >= SANE and s["best"] != shift["shift"] and not s.get("own_shift"):
            why = f"points to another distance ({s['best']}), which {s['objects']} objects do not prove"
            unread.setdefault(cls, {}).update(dict.fromkeys(layout[cls], why))
            layout[cls] = {}
    moved = ruler.settle(src, {"classes": layout, "shift": shift["shift"]}, by)
    told, agree, why = common(shift)
    proof = {}
    P = ruler.Properties(src, {"classes": layout}, shift["shift"])
    for cls in sorted(layout):
        ads = by.get(cls, [])
        got, n = decoded(src, P, spread(ads, SAMPLE), cls, objects)
        for k, (ok, seen, _distinct) in got.items():
            if ok < SANE * seen:
                del layout[cls][k]
                unread.setdefault(cls, {})[k] = f"values on the capture make no sense ({seen - ok} of {seen})"
        kept = {k: v for k, v in got.items() if k in layout[cls]}
        held = studio["check"].get(cls, {})
        s = shift["classes"].get(cls, {})
        used = s.get("best") if s.get("own_shift") else shift["shift"]
        why = doubt(s, used, n, {k: v for k, v in kept.items() if "bit" not in layout[cls][k]["as"]}, kept)
        proof[cls] = {"status": "not in the capture" if not ads else "unproven" if why else "proven", "why": why,
                      "objects": len(ads), "checked": n, "properties": len(layout[cls]),
                      # over all that was decoded: what was taken out for making no sense still counts as not sane
                      "values": sum(v[1] for v in got.values()), "sane": sum(v[0] for v in got.values()),
                      "one_value_only": sorted(k for k, v in kept.items() if v[2] == 1 and n >= 20),
                      "held_right": sum(held.get(k, [0, 0])[0] for k in layout[cls]),
                      "held_wrong": sum(held.get(k, [0, 0])[1] for k in layout[cls]),
                      "shift": used,
                      "shift_told_apart": bool(s.get("decides"))}
    terrain = studio.get("terrain")
    if terrain:
        terrain, note = _colours(src, terrain, by.get("Terrain", []), shift["shift"])
        unread.get("Terrain", {}).pop("MaterialColors", None)
        if note:
            unread.setdefault("Terrain", {})["MaterialColors"] = note
    return {"classes": {c: p for c, p in layout.items() if p}, "unread": {c: v for c, v in unread.items() if v},
            "shift": shift["shift"], "proof": proof, "terrain": terrain,
            "shift_check": {"told_apart": told, "agree": agree, "failed": why, "settled": moved,
                            "differ": Counter(s["best"] for c, s in shift["classes"].items()
                                              if c in shift["disagree"])}}


def terrain_colors(src, addr: int, layout: dict) -> dict[str, tuple[int, int, int]] | None:
    """{material: (r, g, b)} of one terrain object, with the file `properties` wrote."""
    t = layout.get("terrain")
    if not t:
        return None
    if t["via"] is not None:
        b = src.read(addr + t["via"] + layout["shift"], 8)
        addr, shift = qat(b, 0) if b else 0, 0
    else:
        shift = layout["shift"]
    out = {m: src.read(addr + at + shift, 3) for m, at in t["materials"].items()}
    return {m: tuple(v) for m, v in out.items()} if all(out.values()) else None


def _colours(src, terrain: dict, ads: list[int], shift: int) -> tuple[dict | None, str]:
    for a in ads:
        got = terrain_colors(src, a, {"terrain": terrain, "shift": shift})
        if got and len(set(got.values())) >= len(got) // 2:
            return {**terrain, "proven_on_capture": len(set(got.values())) > 1}, ""
    return None, "the captured terrain holds no believable colours there"
