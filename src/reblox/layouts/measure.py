"""Measure every wanted class with marker objects in a Studio of our own: `engine ruler` for all classes at once.

Objects that can be made are measured from many marker objects. Services and the terrain exist once, so theirs
are written many times over and the memory is copied after each time, one copy standing for one marker. Some
markers, or copies, are never used for solving: they are read back afterwards, per property."""
from __future__ import annotations

import json
import os
import random
import re
import struct
import time

from ..engine import ruler
from ..engine.model import is_ptr, qat
from ..proc.source import MemorySource
from .studio import NO_ANSWER

MARKERS, TRAIN = 32, 24
ROUNDS, ROUND_TRAIN = 28, 22
FAKE, SLOT = 0x300000000000, 0x2000       # made-up addresses for the copies of services
SEEDED = ("MeshPart", "UnionOperation")   # their mesh can only be set by a place file
NOT_MADE = "not measured: Studio would upload a texture pack for a marker of this class"
# a second set of objects with some property left alone: what it stands for is stored only without the other
VARIANTS = {"Model_pivot": ("Model", {"PrimaryPart"}, ("WorldPivot",))}
DERIVED = re.compile(r"^(Absolute\w+|World(CFrame|Orientation|Position|Rotation|Axis|SecondaryAxis)|Orientation|Rotation|"
                     r"ExtentsSize|Assembly\w*(Mass|CenterOfMass)|Mass|CenterOfMass|TextBounds|TextFits|IsLoaded)$")

SINGLES = r'''
local R = game:GetService("HttpService")
local names, props, round = {%s}, R:JSONDecode([==[%s]==]), %d
local r = Random.new(round * 7919 + 13)
%s
%s
local out = {}
for _, cls in names do
  local x = one(cls)
  if x then
    local row, wrote, enums = {}, {}, {}
    for _, d in props[cls] do
      local p, ty = d[1], d[2]
      local got, v = pcall(function() return x[p] end)
      if got then
        local tries = {}
        if typeof(v) == "EnumItem" then
          local e = v.EnumType:GetEnumItems() local all = {} for _, q in e do table.insert(all, q.Value) end enums[p] = all
          table.insert(tries, e[i(1, #e)])
        elseif fresh[ty] then table.insert(tries, fresh[ty]()) end
        for _, w in tries do if pcall(function() x[p] = w end) then wrote[p] = true end end
      end
    end
    for _, d in props[cls] do local got, v = pcall(function() return x[d[1]] end) if got then row[d[1]] = enc(v) end end
    out[cls] = {row = row, wrote = wrote, enums = enums}
    if cls == "Terrain" then
      local colors = {}
      for _, m in Enum.Material:GetEnumItems() do
        local c = Color3.fromRGB(i(1, 254), i(1, 254), i(1, 254))
        if pcall(function() x:SetMaterialColor(m, c) end) then colors[m.Name] = {c.R * 255, c.G * 255, c.B * 255} end
      end
      out[cls].colors = colors
    end
  end
end
return "ONE" .. R:JSONEncode(out)
'''
# the encoder and the random values are those of the marker code, so both halves agree on them
ONE = r'''local function one(cls)
  local ok, x = pcall(function()
    if cls == "Terrain" then return workspace.Terrain end
    if cls == "Workspace" then return workspace end
    return game:GetService(cls)
  end)
  return ok and x and x.ClassName == cls and x or nil
end
'''
# a value object per service: its Value, once its place is known, gives the service's address
POINT = ('local names = {%s} ' + ONE + 'local home = game.ServerStorage:FindFirstChild("ReaMarks") '
         'for _, cls in names do local x = one(cls) if x then local v = Instance.new("ObjectValue") '
         'v.Name = "rea_point" .. cls v.Value = x v.Parent = home end end return "ok"')
HELPERS = ruler.LUA[ruler.LUA.index("local function enc"):ruler.LUA.index("local refs =")]


def seed_place(path: str, tag: str, wanted: list[str], count: int = MARKERS) -> None:
    """Our own place file: empty but for the markers that need values no script may set."""
    items = []
    r = random.Random(int(tag))
    for cls in SEEDED:
        if cls not in wanted:
            continue
        for n in range(1, count + 1):
            size = "".join(f"<{k}>{r.uniform(.1, 9):.6f}</{k}>" for k in "XYZ")
            url = f"<url>rbxassetid://{r.randrange(10**8, 9 * 10**8)}</url>"
            mesh = "MeshId" if cls == "MeshPart" else "AssetId"
            items.append(
                f'<Item class="{cls}" referent="S{cls}{n}"><Properties><string name="Name">rea{tag}_{cls}_{n}</string>'
                f'<Content name="{mesh}">{url}</Content><Vector3 name="InitialSize">{size}</Vector3>'
                f'<token name="CollisionFidelity">{r.randrange(4)}</token></Properties></Item>')
    body = ('<Item class="ServerStorage" referent="SS"><Properties><string name="Name">ServerStorage</string></Properties>'
            '<Item class="Folder" referent="SF"><Properties><string name="Name">ReaSeeds</string></Properties>'
            + "".join(items) + "</Item></Item>") if items else ""
    with open(path, "w", encoding="utf-8") as f:
        f.write(f'<roblox version="4">{body}</roblox>\n')


class Copies(MemorySource):
    """Copies of objects, taken at different times, at made-up addresses; anything else is read from the process."""

    def __init__(self, live):
        self.live, self.blocks = live, []

    def regions(self):
        return self.live.regions()

    def read(self, a: int, n: int):
        if a < FAKE:
            return self.live.read(a, n)
        i, off = divmod(a - FAKE, SLOT)
        if i >= len(self.blocks) or off + n > len(self.blocks[i]):
            return None
        return bytes(self.blocks[i][off:off + n])

    def _keep(self, block: bytes) -> int:
        self.blocks.append(bytearray(block))
        return FAKE + (len(self.blocks) - 1) * SLOT

    def take(self, a: int, keep: set[int]) -> int:
        """Copy an object and what it points at; returns the copy's address. Pointers in `keep` stay as they are."""
        def grab(at, n):
            return next((b for m in range(n, 0, -64) if (b := self.live.read(at, m))), b"")
        obj = bytearray(grab(a, ruler.OBJECT).ljust(ruler.OBJECT + 0x40, b"\0"))
        for o in range(24, ruler.OBJECT, 8):
            p = qat(obj, o)
            if is_ptr(p) and p < FAKE and p not in keep and (b := grab(p, ruler.BEHIND)):
                struct.pack_into("<Q", obj, o, self._keep(b))
        return self._keep(obj)


def terrain_colors(src, ads: list[int], colors: list[dict], train: int) -> tuple[dict | None, str]:
    """Where each material's colour is: one region of the terrain object, an offset per material. Copies after
    `train` check what the first ones found."""
    if len(ads) <= train:
        return None, f"only {len(ads)} copies, none left to check the places on"
    base, _ = ruler._grab(src, ads, ruler.OBJECT)
    regions = {None: base}
    q = ruler._col(base, "<u8")
    for j in range(3, ruler.OBJECT // 8):
        p = [int(x) for x in q[:, j]]
        if all(map(is_ptr, p)):
            m, ok = ruler._grab(src, p, ruler.BEHIND)
            if ok[:64].all():
                regions[j * 8] = m
    names = [n for n in colors[0] if all(n in c for c in colors)]
    best = (0, None, {})
    for via, m in regions.items():
        found = {}
        for n in names:
            want = [[round(x) for x in c[n]] for c in colors[:train]]
            if len({tuple(w) for w in want}) < 2:
                continue
            hit = ruler._runs(m[:train], want, "u1")
            if len(hit) == 1:
                found[n] = hit[0]
        if len(found) > best[0]:
            best = (len(found), via, found)
    if not best[0]:
        return None, "no place holds the colours"
    _n, via, found = best
    m = regions[via]
    wrong = sum([int(x) for x in m[i, at:at + 3]] != [round(x) for x in colors[i][n]]
                for n, at in found.items() for i in range(train, len(ads)))
    if wrong > 0.02 * len(found) * (len(ads) - train):
        return None, f"held-out copies read wrong ({wrong} of {len(found) * (len(ads) - train)})"
    return {"via": via, "materials": dict(sorted(found.items(), key=lambda x: x[1])), "as": "rgb8",
            "of": len(names), "held_right": len(found) * (len(ads) - train) - wrong, "held_wrong": wrong}, ""


def measure(studio, src, classes: dict, wanted: list[str], tag: str, say=print) -> dict:
    """Studio's layout of the wanted classes: classes, unread, check (held-out [right, wrong] per property),
    terrain. `studio` runs Luau, `src` reads that Studio's memory."""
    failed, text = studio.run("return 1")
    if failed:
        raise RuntimeError(f"Studio refused to run code: {text[:200]}")
    props = {c: ruler.class_props(classes, c) for c in wanted if c in classes}
    unread = {c: {"*": "no properties of its own"} for c, p in props.items() if not p}
    unread.update({c: {"*": "not in the client's class table"} for c in wanted if c not in classes})
    unread.update({c: {"*": NOT_MADE} for c in wanted if c in ruler.UPLOADS})
    order = [c for c in ruler.REF_CLASSES if c in classes]
    order += [c for c, p in props.items() if p and c not in order and c not in ruler.UPLOADS]
    if "ObjectValue" in classes and "ObjectValue" not in order:
        order.append("ObjectValue")      # needed to find the services
    jobs = [(c, c, ()) for c in order] + [(k, v[0], v[1]) for k, v in VARIANTS.items() if v[0] in order]
    marks, singles, unanswered = {}, [], set()
    started = time.time()
    for key, cls, without in jobs:
        failed, text = studio.run(ruler.marker_code(classes, key, cls, tag, count=MARKERS, without=set(without)))
        m = re.search(r"MARK(\w+) (\{.*\})", text, re.S)
        if failed or not m:
            if re.search(r"Unable to create|cannot create|not creatable|lacking capability", text, re.I):
                singles.append(cls)
            else:
                if text.startswith(NO_ANSWER):
                    unanswered.add(cls)
                unread[key] = {"*": "no markers: " + re.sub(r"rea\d+_", "rea_", text)[:120]}
            continue
        marks[key] = json.loads(m[2].replace(f"rea{tag}_", "rea_"))
    say(f"  markers of {len(marks)} classes made ({time.time() - started:.0f} s); {len(singles)} cannot be made")

    where = ruler.find(src, tag)
    say(f"  {len(where)} markers found in memory ({time.time() - started:.0f} s)")
    # markers that memory did not show say nothing about the class: not tried, so that a later run measures it again
    for key, cls, _without in jobs:
        if key in marks and sum(f"rea_{key}_{i + 1}" in where for i in range(TRAIN)) < TRAIN // 2:
            unanswered.add(cls)
    lay = ruler.solve(src, marks, where, TRAIN)
    held = ruler.check(src, lay, marks, where, TRAIN)
    say(f"  markers solved ({time.time() - started:.0f} s)")

    # services and the terrain: one object, written again and again
    copies, rows, colors, spot = Copies(src), {}, [], {}
    listing = json.dumps({c: list(props[c].items()) for c in singles})
    names = ",".join(f'"{c}"' for c in singles)
    value = lay["classes"].get("ObjectValue", {}).get("Value")
    if singles and value:
        studio.run((POINT % names).replace("rea_", f"rea{tag}_"))
        pointers = ruler.find(src, tag)
        P = ruler.Properties(src, {"classes": {"ObjectValue": {"Value": value}}}, 0)
        for c in singles:
            if a := pointers.get(f"rea_point{c}"):
                spot[c] = (P.read(a, "ObjectValue") or {}).get("Value")
        spot = {c: a for c, a in spot.items() if a}
    if singles and not spot:
        unanswered.update(singles)
    for n in range(1, ROUNDS + 1) if singles else ():
        code = SINGLES % (names, listing, n, HELPERS, ONE)
        failed, text = studio.run(code.replace("rea_", f"rea{tag}_"))
        m = re.search(r"ONE(\{.*\})", text, re.S)
        if failed or not m:
            if text.startswith(NO_ANSWER):
                unanswered.update(c for c in singles if c not in rows)
            say(f"  services could not be written: {re.sub(chr(114) + 'ea' + tag, 'rea', text)[:160]}")
            break
        got = json.loads(m[1].replace(f"rea{tag}_", "rea_"))
        for c, d in got.items():
            if c not in spot:
                continue
            e = rows.setdefault(c, {"rows": [], "wrote": {}, "enums": {}, "ads": []})
            e["rows"].append(d["row"])
            e["wrote"].update(d["wrote"] or {})
            e["enums"].update(d["enums"] or {})
            e["ads"].append(copies.take(spot[c], set(where.values())))
            if "colors" in d:
                colors.append(d["colors"])
    # rounds that stopped early leave no copy to check with
    unanswered.update(c for c, e in rows.items() if len(e["ads"]) <= ROUND_TRAIN)
    there = dict(where)
    for c, e in rows.items():
        there.update({f"rea_{c}_{i + 1}": a for i, a in enumerate(e["ads"])})
    one = ruler.solve(copies, rows, there, ROUND_TRAIN)
    held.update(ruler.check(copies, one, rows, there, ROUND_TRAIN))
    lay["classes"].update(one["classes"])
    lay["unread"].update(one["unread"])
    for c in singles:
        if c not in rows:
            lay["unread"][c] = {"*": "one of its kind and could not be reached in Studio"}
    terrain = None
    if colors and len(colors) == len(rows["Terrain"]["ads"]):
        terrain, why = terrain_colors(copies, rows["Terrain"]["ads"], colors, ROUND_TRAIN)
        if why:
            lay["unread"].setdefault("Terrain", {})["MaterialColors"] = why
    say(f"  {len(rows)} services solved ({time.time() - started:.0f} s)")

    for key, (cls, _without, take) in VARIANTS.items():
        got, checks = lay["classes"].pop(key, {}), held.pop(key, {})
        lay["unread"].pop(key, None)
        marks.pop(key, None)
        for k in take:
            if k in got and cls in lay["classes"]:
                lay["classes"][cls][k] = got[k]
                held.setdefault(cls, {})[k] = checks.get(k, [0, 0])
                lay["unread"].get(cls, {}).pop(k, None)
    # a place that reads held-out markers wrong is no place, and one that none of them read is not checked
    for c, ps in lay["classes"].items():
        for k in list(ps):
            right, wrong = held.get(c, {}).get(k, [0, 0])
            if not right + wrong:
                why = "not checked on held-out markers"
            elif wrong > 0.02 * (right + wrong):
                why = f"held-out markers read wrong ({wrong} of {right + wrong})"
            else:
                continue
            del ps[k]
            lay["unread"].setdefault(c, {})[k] = why
    ruler.finish(lay, classes)       # after the check: unions borrow only what passed it
    for c, p in props.items():
        for k in p:
            seen = (marks.get(c) or rows.get(c) or {}).get("rows")
            if seen and k not in lay["classes"].get(c, {}) and not any(k in r for r in seen):
                lay["unread"].setdefault(c, {})[k] = "no script in Studio may read it"
    for c, ps in lay["unread"].items():
        for k in ruler.MAPS.intersection(ps):
            ps[k] = "not written on markers: Studio would upload a texture pack"
        for k in ps:
            if DERIVED.match(k) and not ps[k].startswith("computed"):
                ps[k] = f"computed by the engine from other properties (inference); {ps[k]}"
    lay["unread"] = {c: v for c, v in {**unread, **lay["unread"]}.items() if v}
    return {"classes": lay["classes"], "unread": lay["unread"], "check": held, "terrain": terrain,
            "unanswered": sorted(unanswered)}
