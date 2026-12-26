"""`engine ruler`: find where the engine keeps each property, by measuring marker objects of our own.

In an open Studio place this makes a set of objects per class and gives every property a different random
value in each. The markers are then found in Studio's memory, and a property's place is the offset that
holds the right value in all of them. The client is a sibling build of the same engine: its objects have the
same fields a constant number of bytes away, and `client_shift` finds that number from the client's objects.
Nothing is assumed from published offset lists, and a property without exactly matching evidence is
reported as unread. Studio and client memory are only read."""
from __future__ import annotations

import json
import math
import re
import struct
import sys
import time
from collections import Counter

import numpy as np

from .model import Reader, is_ptr, qat, read_msvc_string

MARKERS = 24
# never made as markers: Studio tries to upload a TexturePack for such an object under the signed-in account
UPLOADS = {"MaterialVariant", "SurfaceAppearance", "TerrainDetail"}
# nor are these written on any object: with them a decal or texture gets a TexturePack too
MAPS = {m + end for m in ("ColorMap", "MetalnessMap", "NormalMap", "RoughnessMap", "TexturePack") for end in ("", "Content")}
OBJECT, BEHIND = 0x1400, 0x400      # bytes looked at in the object, and behind each pointer it holds
SKIP = {"Name", "Parent", "Archivable", "ClassName", "RobloxLocked", "Capabilities", "Sandboxed", "UniqueId",
        "HistoryId", "DefinesCapabilities", "SourceAssetId", "PredictionMode"}
REF_CLASSES = ("Part", "Attachment", "Frame", "SoundGroup", "Camera")
LUA = r'''
local cls, props, N, meshes, class = "%s", {%s}, %d, {%s}, "%s"
local seeds = game.ServerStorage:FindFirstChild("ReaSeeds")
local home = game.ServerStorage:FindFirstChild("ReaMarks") or Instance.new("Folder")
home.Name = "ReaMarks" home.Parent = game.ServerStorage
local r = Random.new(#cls * 977 + #props)

local function enc(v)
  local t = typeof(v)
  if t == "number" or t == "boolean" or t == "string" then return v end
  if t == "EnumItem" then return {t, v.Value} end
  if t == "Color3" then return {t, v.R, v.G, v.B} end
  if t == "Vector3" then return {t, v.X, v.Y, v.Z} end
  if t == "Vector2" then return {t, v.X, v.Y} end
  if t == "NumberRange" then return {t, v.Min, v.Max} end
  if t == "UDim" then return {t, v.Scale, v.Offset} end
  if t == "UDim2" then return {t, v.X.Scale, v.X.Offset, v.Y.Scale, v.Y.Offset} end
  if t == "Rect" then return {t, v.Min.X, v.Min.Y, v.Max.X, v.Max.Y} end
  if t == "Font" then return {t, v.Family, v.Weight.Value, v.Style.Value} end
  if t == "CFrame" then local x, y, z, a, b, c, d, e, f, g, h, i = v:GetComponents() return {t, a, b, c, d, e, f, g, h, i, x, y, z} end
  if t == "Instance" then return {t, v.Name} end
  if t == "NumberSequence" then local o = {t} for _, k in v.Keypoints do table.insert(o, k.Time) table.insert(o, k.Value) table.insert(o, k.Envelope) end return o end
  if t == "ColorSequence" then local o = {t} for _, k in v.Keypoints do table.insert(o, k.Time) table.insert(o, k.Value.R) table.insert(o, k.Value.G) table.insert(o, k.Value.B) end return o end
  return nil
end
local function f(a, b) return r:NextNumber(a, b) end
local function i(a, b) return r:NextInteger(a, b) end
local families = {"SourceSansPro", "Roboto", "Ubuntu", "Oswald", "Arimo", "Nunito", "Jura", "Balthazar", "Michroma", "Inconsolata", "Merriweather", "TitilliumWeb"}
local fresh = {
  bool = function() return i(0, 1) == 1 end,
  float = function() return f(.05, .95) end, double = function() return f(.05, .95) end,
  int = function() return i(2, 60) end, int64 = function() return i(2, 60000) end,
  string = function() return "rea" .. i(1e6, 9e6) end,
  ContentId = function() return "rbxassetid://" .. i(1e8, 9e8) end,
  Color3 = function() return Color3.fromRGB(i(1, 254), i(1, 254), i(1, 254)) end,
  Vector3 = function() return Vector3.new(f(.1, 9), f(.1, 9), f(.1, 9)) end,
  Vector2 = function() return Vector2.new(f(.1, .9), f(.1, .9)) end,
  NumberRange = function() return NumberRange.new(f(.1, 4), f(4, 9)) end,
  UDim = function() return UDim.new(f(.1, .9), i(1, 200)) end,
  UDim2 = function() return UDim2.new(f(.1, .9), i(1, 200), f(.1, .9), i(1, 200)) end,
  Rect2D = function() return Rect.new(i(1, 40), i(1, 40), i(41, 99), i(41, 99)) end,
  CoordinateFrame = function() return CFrame.fromEulerAnglesXYZ(f(-1, 1), f(-1, 1), f(-1, 1)) + Vector3.new(f(1, 9), f(1, 9), f(1, 9)) end,
  NumberSequence = function() return NumberSequence.new({NumberSequenceKeypoint.new(0, f(0, 1)), NumberSequenceKeypoint.new(f(.2, .8), f(0, 1)), NumberSequenceKeypoint.new(1, f(0, 1))}) end,
  ColorSequence = function() return ColorSequence.new({ColorSequenceKeypoint.new(0, Color3.fromRGB(i(1, 254), 9, 8)), ColorSequenceKeypoint.new(f(.2, .8), Color3.fromRGB(7, i(1, 254), 5)), ColorSequenceKeypoint.new(1, Color3.fromRGB(7, 3, i(1, 254)))}) end,
}
fresh.Color3uint8 = fresh.Color3
local refs = {BasePart = {"Part"}, Attachment = {"Attachment"}, GuiObject = {"Frame"}, SoundGroup = {"SoundGroup"}, Camera = {"Camera"}, Instance = {"Part", "Attachment", "Frame"}, PVInstance = {"Part"}}
local out, wrote, enums = {}, {}, {}
local function write(x, d)
  local p, ty = d[1], d[2]
  local ok, v = pcall(function() return x[p] end)
  if not ok then return end
  local tries = {}
  if typeof(v) == "EnumItem" then
    local e = v.EnumType:GetEnumItems() local all = {} for _, q in e do table.insert(all, q.Value) end enums[p] = all
    for _ = 1, 3 do table.insert(tries, e[i(1, #e)]) end
  elseif typeof(v) == "Font" then table.insert(tries, Font.new("rbxasset://fonts/families/" .. families[i(1, #families)] .. ".json", i(0, 1) == 1 and Enum.FontWeight.Bold or Enum.FontWeight.Regular, i(0, 1) == 1 and Enum.FontStyle.Italic or Enum.FontStyle.Normal))
  elseif refs[ty] then for _, k in refs[ty] do table.insert(tries, home:FindFirstChild("rea_" .. k .. "_" .. i(1, N))) end
  elseif fresh[ty] then table.insert(tries, fresh[ty]()) end
  if ty == "float" or ty == "double" then table.insert(tries, f(2, 60)) end
  for _, w in tries do
    if pcall(function() x[p] = w end) then
      wrote[p] = true
      -- a number the engine clamped would be the same in every marker: try the next range
      if type(w) ~= "number" or math.abs(x[p] - w) < 1e-3 then break end
    end
  end
end
for n = 1, N do
  -- an object the place file already holds, with values only a file can set
  local x = seeds and seeds:FindFirstChild("rea_" .. cls .. "_" .. n)
  if x then for _, p in {"MeshId", "AssetId", "MeshSize", "CollisionFidelity"} do wrote[p] = true end end
  if class == "MeshPart" and #meshes > 0 and not x then
    -- scripts cannot set a mesh, but Studio can make a part from one
    local kinds = Enum.CollisionFidelity:GetEnumItems()
    pcall(function() x = game:GetService("InsertService"):CreateMeshPartAsync(meshes[(n - 1) %% #meshes + 1], kinds[n %% #kinds + 1], Enum.RenderFidelity.Precise) end)
    enums.CollisionFidelity = {} for _, k in kinds do table.insert(enums.CollisionFidelity, k.Value) end
    if x then wrote.MeshId, wrote.CollisionFidelity = true, true end
  end
  x = x or Instance.new(class) x.Name = "rea_" .. cls .. "_" .. n
  for _, d in props do write(x, d) end
  if n == 1 then
    -- one property can overwrite several others (Transparency sets a label's background and its text alike):
    -- find those once and write them first, so that every property ends up with a value of its own
    local others = {}
    local function all() local t = {} for _, d in props do local ok, v = pcall(function() return x[d[1]] end) t[d[1]] = ok and v end return t end
    for at, d in props do
      local was, count = all(), 0
      write(x, d)
      for p, v in all() do if p ~= d[1] and v ~= was[p] then count += 1 end end
      others[d] = {count, at}
    end
    table.sort(props, function(a, b) local p, q = others[a], others[b] if p[1] ~= q[1] then return p[1] > q[1] end return p[2] < q[2] end)
    for _, d in props do write(x, d) end
  end
  -- setting one property may change an enum set earlier (a picture turns a mesh into a file mesh)
  for p, all in enums do if wrote[p] and p ~= "CollisionFidelity" then pcall(function() local e = x[p].EnumType:GetEnumItems() x[p] = e[i(1, #e)] end) end end
  x.Parent = home out[n] = x
end
local rows, types = {}, {}
for n, x in out do
  local row = {}
  -- some references only last on an object inside this one (a model's PrimaryPart)
  for _, d in props do
    local ok, v = pcall(function() return x[d[1]] end)
    if ok and v == nil and refs[d[2]] then
      local k = Instance.new(refs[d[2]][1]) k.Name = "rea_" .. cls .. d[1] .. "_" .. n k.Parent = x
      if pcall(function() x[d[1]] = k end) and x[d[1]] == k then wrote[d[1]] = true else k:Destroy() end
    end
  end
  for _, d in props do local ok, v = pcall(function() return x[d[1]] end) if ok then row[d[1]] = enc(v) end end
  rows[n] = row
end
return "MARK" .. cls .. " " .. game:GetService("HttpService"):JSONEncode({rows = rows, wrote = wrote, enums = enums})
'''


def class_props(classes: dict, cls: str) -> dict[str, str]:
    """Every property of a class with its declared type, inherited ones included."""
    p: dict = {}
    k = cls
    while k and k != "Instance":
        for n, t in classes[k]["properties"]:
            p.setdefault(n, t)
        k = classes[k]["base"]
    # FontFace says everything Font and FontSize say, and writing those would overwrite it
    drop = SKIP | ({"Font", "FontSize"} if "FontFace" in p else set())
    return {n: t for n, t in sorted(p.items()) if re.fullmatch(r"[A-Z]\w+", n) and n not in drop}


def marker_code(classes: dict, key: str, cls: str, tag: str, meshes: list[str] = (), count: int = MARKERS,
                without: set[str] = frozenset()) -> str:
    """Luau that makes `count` objects of a class under the name `key`; `without`: properties left untouched."""
    props = ",".join('{"%s","%s"}' % kv for kv in class_props(classes, cls).items() if kv[0] not in without | MAPS)
    code = LUA % (key, props, count, ",".join(f'"{m}"' for m in meshes), cls)
    return code.replace("rea_", f"rea{tag}_")


def make(classes: dict, wanted: list[str], tag: str, say=print, meshes: list[str] = ()) -> dict:
    """Create the markers in the open Studio place; returns what Studio says each one holds. The tag goes into
    the names, because destroyed markers of an earlier run stay readable in memory under theirs."""
    from ..studio import edit_code, run
    steps = [edit_code('local f=game.ServerStorage:FindFirstChild("ReaMarks") if f then f:Destroy() end return "cleared"')]
    order = [c for c in REF_CLASSES if c in classes] + [c for c in wanted if c not in REF_CLASSES and c not in UPLOADS]
    for c in UPLOADS.intersection(wanted):
        say(f"  {c}: left out, Studio would upload a texture pack for a marker")
    for c in order:
        if c not in classes:
            say(f"  {c}: not in the class table")
            continue
        steps.append(edit_code(marker_code(classes, c, c, tag, meshes)))
    doc = {}
    for (_n, bad, texts), c in zip(run(steps)[1:], [c for c in order if c in classes]):
        m = re.search(r"MARK(\w+) (\{.*\})", "\n".join(texts), re.S)
        if bad or not m:
            say(f"  {c}: no markers: {' '.join(texts)[:160]}")
            continue
        doc[c] = json.loads(m[2].replace(f"rea{tag}_", "rea_"))
    return doc


def remove() -> None:
    from ..studio import edit_code, run
    run([edit_code('local f=game.ServerStorage:FindFirstChild("ReaMarks") if f then f:Destroy() end return "cleared"')])


def find(src, tag: str) -> dict[str, int]:
    """Addresses of this run's marker objects, by name without the tag."""
    from .scan import main_module_range, scan_self_candidates
    lo, hi, *_ = main_module_range(src)
    cache, hit, out = {}, Counter(), {}
    for a in map(int, scan_self_candidates(src, lo, hi, offsets=(8,))[8]):
        b = src.read(a, 0xA0)
        if not b:
            continue
        sure = hit and hit.most_common(1)[0][1] >= 20
        for o in ((hit.most_common(1)[0][0],) if sure else range(0x20, 0xA0, 8)):
            s = read_msvc_string(src, qat(b, o), cache=cache)
            if s and s.startswith(f"rea{tag}_"):
                hit[o] += 1
                out[s.replace(tag, "", 1)] = a
    return out


def _grab(src, ads: list[int], n: int) -> tuple[np.ndarray, np.ndarray]:
    out, ok = np.zeros((len(ads), n), np.uint8), np.zeros((len(ads), n), bool)
    for i, a in enumerate(ads):
        for m in range(n, 0, -64):
            b = src.read(a, m)
            if b:
                out[i, :len(b)] = np.frombuffer(b, np.uint8)
                ok[i, :len(b)] = True
                break
    return out, ok.all(0)


def _col(m: np.ndarray, dt: str) -> np.ndarray:
    w = np.dtype(dt).itemsize
    return m[:, :m.shape[1] // w * w].copy().view(dt)


def _runs(m: np.ndarray, want, dts, tol: float = 2e-5) -> list[int]:
    """Offsets where consecutive 4-byte (or equal-width) fields hold the wanted columns in every row."""
    want = np.asarray(want, float)
    dts = [dts] * want.shape[1] if isinstance(dts, str) else dts
    w = np.dtype(dts[0]).itemsize
    with np.errstate(all="ignore"):
        cols = {d: _col(m, d).astype(float) for d in set(dts)}
    n = m.shape[1] // w - want.shape[1] + 1
    good = np.ones(max(n, 0), bool)
    with np.errstate(all="ignore"):
        for j, d in enumerate(dts):
            t = tol * max(1.0, float(np.abs(want[:, j]).max())) if "f" in d or d == "<i8" else 0
            good &= (np.abs(cols[d][:, j:j + n] - want[:, j:j + 1]) <= t).all(0)
    return [int(x) * w for x in np.nonzero(good)[0]]


SHAPES = {"UDim": ("<f4", "<i4"), "UDim2": ("<f4", "<i4", "<f4", "<i4")}


def _places(src, v: list, m: np.ndarray, ads: list[int], where: dict) -> list[tuple[int, str]]:
    t = v[0]
    if isinstance(t, bool):
        w = np.array(v)[:, None]
        whole = [(int(o), "bool") for o in np.nonzero((m == w).all(0))[0]]
        for neg in ("", "!"):      # a property can be kept as its opposite (Enabled as "disabled")
            want = w != bool(neg)
            whole = whole if not neg else [(int(o), "!bool") for o in np.nonzero((m == want).all(0))[0]]
            hit = whole or [(int(o), f"{neg}bit{b}") for b in range(8)
                            for o in np.nonzero((((m >> b) & 1) == want).all(0))[0]]
            if hit:
                return hit
        return []
    if isinstance(t, (int, float)):
        w = np.array(v, float)[:, None]
        hit = [(o, "f32") for o in _runs(m, w, "<f4")] + [(o, "f64") for o in _runs(m, w, "<f8", 1e-7)]
        if (w % 1 == 0).all():
            hit += [(o, "i32") for o in _runs(m, w, "<i4")]
        hit = hit or [(o, "rad") for o in _runs(m, np.radians(w), "<f4")]
        # an hour count (the time of day) is kept in seconds or in microseconds
        return (hit or [(o, "f64h") for o in _runs(m, w * 3600, "<f8", 1e-7)]
                or [(o, "us") for o in _runs(m, np.round(w * 3.6e9), "<i8", 1e-6)])
    if isinstance(t, str):
        return [(o, "str") for o in range(0, m.shape[1] - 32, 8)
                if all(read_msvc_string(src, a + o) == x for a, x in zip(ads, v))]
    kind = t[0]
    if kind == "Font":
        out = []
        for o, _ in _places(src, [x[1] for x in v], m, ads, where):
            tail = m[:, o + 32:o + 96]
            wt = [(p, k) for k, dt in (("i32", "<i4"), ("u16", "<u2")) for p in _runs(tail, [[x[2]] for x in v], dt)]
            st = _runs(tail, [[x[3]] for x in v], "u1")
            if wt and st:
                out.append((o, f"font:{wt[0][1]}:{32 + wt[0][0]}:{32 + st[0]}"))
        return out
    if kind == "Instance":
        w = np.array([where.get(x[1], 1) for x in v], np.uint64)[:, None]
        return [(int(o) * 8, "ref") for o in np.nonzero((_col(m, "<u8") == w).all(0))[0]]
    w = np.array([x[1:] for x in v], float)
    if kind == "EnumItem":
        for dt, k in (("<i4", "i32"), ("<u2", "u16"), ("u1", "u8")):
            hit = _runs(m, w, dt)
            if hit:
                return [(o, k) for o in hit]
        return []
    if kind in ("NumberSequence", "ColorSequence"):
        q, n, out = _col(m, "<u8"), w.shape[1], []
        for j in range(q.shape[1]):
            if all(is_ptr(int(p)) for p in q[:, j]):
                b = [src.read(int(p), n * 4) for p in q[:, j]]
                if all(b) and np.allclose(np.array([np.frombuffer(x, "<f4") for x in b]), w, atol=1e-4):
                    out.append((j * 8, "seq%d" % (3 if kind[0] == "N" else 5)))
        return out
    if kind in SHAPES:
        return [(o, kind) for o in _runs(m, w, SHAPES[kind])]
    hit = [(o, "f32x%d" % w.shape[1]) for o in _runs(m, w, "<f4")]
    if kind == "Color3" and not hit:
        hit = [(o, "rgb8") for o in _runs(m, np.round(w * 255), "u1")]
    return hit


def _sequence_rows(v: list) -> list:
    """Colour keys are stored with a spare number after each key: time, r, g, b, spare."""
    if isinstance(v[0], list) and v[0][0] == "ColorSequence":
        return [[x[0], *(y for i in range(1, len(x), 4) for y in (*x[i:i + 4], 0.0))] for x in v]
    return v


def _second(src, regions: dict):
    """What the objects behind an object point at, one region for every pointer all markers have their own of."""
    for first, (m, _p) in regions.items():
        if first is None:
            continue
        q = _col(m[:, :0x200], "<u8")
        for j in range(q.shape[1]):
            p = [int(x) for x in q[:, j]]
            if all(map(is_ptr, p)) and len(set(p)) == len(p):
                m2, ok = _grab(src, p, BEHIND)
                if ok[:64].all():
                    yield (first, j * 8), m2, p


def solve(src, marks: dict, where: dict, train: int = MARKERS) -> dict:
    """Place of every property: {"classes": {class: {property: {...}}}, "unread": {class: {property: why}}}.
    Only the first `train` markers of a class are used; `check` reads the others back."""
    out, unread = {}, {}
    for cls, doc in marks.items():
        idx = [i for i in range(min(train, len(doc["rows"]))) if f"rea_{cls}_{i + 1}" in where]
        rows, ads = [doc["rows"][i] for i in idx], [where[f"rea_{cls}_{i + 1}"] for i in idx]
        no = unread.setdefault(cls, {})
        if len(rows) < train // 2:
            no["*"] = f"only {len(rows)} markers found in memory"
            continue
        base, _ = _grab(src, ads, OBJECT)
        q = _col(base, "<u8")
        regions, shared = {None: (base, ads)}, {}
        for j in range(3, OBJECT // 8):
            p = [int(x) for x in q[:, j]]
            if all(map(is_ptr, p)) and 3 <= len(set(p)) < len(ads):
                shared[j * 8] = (_grab(src, p, 0x80)[0], p)      # one object per distinct value, as fonts are
            if all(map(is_ptr, p)) and len(set(p)) == len(ads):
                m, ok = _grab(src, p, BEHIND)
                if ok[:64].all():
                    regions[j * 8] = (m, p)
        found, deeper = {}, {}
        for prop in sorted({k for r in rows for k in r}):
            v = [r.get(prop) for r in rows]
            use = [i for i, x in enumerate(v) if x is not None]
            seen = len({json.dumps(x) for x in v})
            if len(use) < len(v) or seen < 2:
                no[prop] = "marker values do not differ"
                continue
            v = _sequence_rows(v)
            look = {**regions, **shared} if isinstance(v[0], list) and v[0][0] == "Font" else regions
            found[prop] = [(via, o, k) for via, (m, p) in look.items() for o, k in _places(src, v, m, p, where)]
            if not found[prop] and not isinstance(v[0], bool):
                deeper[prop] = v
        if deeper:
            for via, m, p in _second(src, regions):
                for prop, v in deeper.items():
                    found[prop] += [(via, o, k) for o, k in _places(src, v, m, p, where)]
        for prop, f in found.items():
            if not f:
                no[prop] = "no place holds the marker values"
        common = Counter(via for f in found.values() for via in {x[0] for x in f} if via is not None)
        res = out.setdefault(cls, {})
        for prop, f in found.items():
            best = ([x for x in f if x[0] is None and x[2][:3] != "bit"] or [x for x in f if x[0] is None]
                    or sorted((x for x in f if x[0] is not None),
                              key=lambda x: (isinstance(x[0], tuple), -common[x[0]], x[1])))
            if not best:
                continue
            via, at, kind = best[0]
            t = next(r[prop] for r in rows)
            ty = t[0] if isinstance(t, list) else type(t).__name__
            res[prop] = {"via": via, "at": at, "as": kind, "type": ty, "places": len(f)}
            others = [list(x) for x in f if x != best[0] and x[2] == kind and kind[:3] != "bit"]
            if others:
                res[prop]["others"] = others[:8]
            if isinstance(doc["enums"], dict) and prop in doc["enums"]:
                res[prop]["enum"] = sorted(doc["enums"][prop])
            if not isinstance(doc["wrote"], dict) or prop not in doc["wrote"]:  # Luau writes an empty table as []
                res[prop]["read_only"] = True
    return {"classes": out, "unread": {k: v for k, v in unread.items() if v}}


def finish(lay: dict, classes: dict) -> None:
    """Add declared types, and the mesh fields that unions share with mesh parts through their base class."""
    got = lay["classes"]
    mesh, union = got.get("MeshPart", {}), got.get("UnionOperation")
    if union is not None and "MeshId" in mesh:
        union.setdefault("AssetId", {**mesh["MeshId"], "from": "MeshPart.MeshId"})
        for k in ("MeshSize", "CollisionFidelity"):
            if k in mesh:
                union.setdefault(k, {**mesh[k], "from": f"MeshPart.{k}"})
    for c, props in got.items():
        types = class_props(classes, c)
        for k, p in props.items():
            p["declared"] = "ContentId" if k == "AssetId" else types.get(k)


def _text(src, a: int) -> str | None:
    b = src.read(a, 32)
    if not b:
        return None
    n, cap = struct.unpack_from("<QQ", b, 16)
    if n > cap or cap < 15 or n > 1 << 20:
        return None
    if cap == 15:
        raw = b[:n]
    else:
        p = qat(b, 0)
        raw = src.read(p, n) if is_ptr(p) and n else b""
    try:
        return raw.decode("utf-8") if raw is not None else None
    except UnicodeDecodeError:
        return None


FIXED = {"f32": "<f", "f64": "<d", "i32": "<i", "u16": "<H", "u8": "<B", "UDim": "<fi", "UDim2": "<fifi"}


def decode(src, block: bytes, addr: int, off: int, kind: str):
    """One stored value, or None when the memory cannot hold one."""
    if off < 0 or off + 16 > len(block):
        return None
    if kind in FIXED:
        if off + struct.calcsize(FIXED[kind]) > len(block):
            return None
        v = struct.unpack_from(FIXED[kind], block, off)
        return v[0] if len(v) == 1 else v
    if kind.startswith("!"):
        v = decode(src, block, addr, off, kind[1:])
        return None if v is None else not v
    if kind == "f64h":
        return struct.unpack_from("<d", block, off)[0] / 3600
    if kind == "us":
        return struct.unpack_from("<q", block, off)[0] / 3.6e9
    if kind == "rad":
        return math.degrees(struct.unpack_from("<f", block, off)[0])
    if kind == "bool":
        return bool(block[off]) if block[off] < 2 else None
    if kind.startswith("bit"):
        return bool(block[off] >> int(kind[3:]) & 1)
    if kind.startswith("f32x"):
        n = int(kind[4:])
        return struct.unpack_from("<%df" % n, block, off) if off + 4 * n <= len(block) else None
    if kind == "rgb8":
        return tuple(x / 255 for x in block[off:off + 3])
    if kind == "str":
        return _text(src, addr + off)
    if kind == "ref":
        return qat(block, off)
    if kind.startswith("font"):
        _, wk, wo, so = kind.split(":")
        s = _text(src, addr + off)
        if s is None or off + 96 > len(block):
            return None
        return s, struct.unpack_from(FIXED[wk], block, off + int(wo))[0], block[off + int(so)]
    if kind.startswith("seq"):
        w = int(kind[3:])
        p, n = struct.unpack_from("<Qi", block, off)
        b = src.read(p, n * w * 4) if is_ptr(p) and 2 <= n <= 20 else None
        if not b:
            return None
        ks = [struct.unpack_from("<%df" % w, b, i * w * 4)[:4] for i in range(n)]
        return ks if ks[0][0] == 0 and abs(ks[-1][0] - 1) < 1e-6 else None
    return None


def sane(p: dict, v) -> bool:
    """Whether a decoded value is one this property could hold."""
    if v is None:
        return False
    if "enum" in p:
        return v in p["enum"]
    if p["as"] == "ref":
        return v == 0 or is_ptr(v)
    if isinstance(v, str):
        return v.isprintable() or "\n" in v or "\t" in v
    if p["as"].startswith("font"):
        return v[0].startswith(("rbxasset", "http")) and v[1] in range(100, 1000, 100) and v[2] in (0, 1)
    flat = [x for x in (v if isinstance(v, (tuple, list)) else (v,)) if isinstance(x, float)]
    # a whole number this large with an empty low end is a round float read as an integer (1.0 is 0x3F800000)
    if p["as"] == "i32" and p["type"] == "int" and abs(v) >= 1 << 24 and not v & 0xFFF:
        return not 1e-6 <= abs(struct.unpack("<f", struct.pack("<i", v))[0]) <= 1e9      # the int limits pass
    # infinite limits and colours brighter than 1 are real values
    if any(math.isnan(x) or 1e16 < abs(x) < math.inf for x in flat):
        return False
    if p["as"] == "f32x12":      # a proven rotation is evidence enough, whatever is left over in the position
        return all(abs(sum(v[i + k] * v[j + k] for k in range(3)) - (i == j)) < 0.01
                   for i in (0, 3, 6) for j in (0, 3, 6))
    # rounding left-overs such as 1e-20 only occur beside a number of ordinary size, as in a vector
    residue = [x for x in flat if 0 < abs(x) < 1e-9]
    if residue and (min(map(abs, residue)) < 1e-30 or not any(1e-3 <= abs(x) < math.inf for x in flat)):
        return False
    return p["type"] != "Color3" or all(-1e-4 <= x <= 100 for x in flat)


def same(p: dict, got, want, where: dict) -> bool:
    """Whether a decoded value is the one Studio said the object holds (`want` as the marker code encodes it)."""
    def near(a, b, t=1e-4):
        return isinstance(a, (int, float)) and abs(a - b) <= t * max(1.0, abs(b))
    if got is None:
        return False
    if not isinstance(want, list):
        return got == want if isinstance(want, (bool, str)) else near(got, want)
    kind, w = want[0], want[1:]
    if kind == "Instance":
        return got == where.get(w[0])
    if kind == "Font":
        return tuple(got) == tuple(w)
    if kind == "EnumItem":
        return got == w[0]
    if kind in ("NumberSequence", "ColorSequence"):
        n = 3 if kind[0] == "N" else 4
        flat = [x for k in got for x in k[:n]]
        return len(flat) == len(w) and all(map(near, flat, w))
    tol = 0.5 / 255 + 1e-6 if p["as"] == "rgb8" else 1e-4
    return len(got) == len(w) and all(near(a, b, tol) for a, b in zip(got, w))


def check(src, lay: dict, marks: dict, where: dict, train: int) -> dict:
    """Read the markers that took no part in solving: {class: {property: [right, wrong]}}."""
    P, out = Properties(src, lay, 0), {}
    for cls, doc in marks.items():
        for i in range(train, len(doc["rows"])):
            a = where.get(f"rea_{cls}_{i + 1}")
            got = P.read(a, cls) if a else None
            for k, v in (got or {}).items():
                if (want := doc["rows"][i].get(k)) is not None:
                    n = out.setdefault(cls, {}).setdefault(k, [0, 0])
                    n[not same(lay["classes"][cls][k], v, want, where)] += 1
    return out


class Properties:
    """Reads properties of client objects with a solved layout."""

    def __init__(self, src, layout: dict, shift: int):
        self.src, self.classes, self.shift = src, layout["classes"], shift

    def read(self, a: int, cls: str, shift: int | None = None) -> dict | None:
        lay, sh = self.classes.get(cls), self.shift if shift is None else shift
        b = next((b for n in (OBJECT + 0x40, 0x400, 0x280, 0x180, 0x100) if (b := self.src.read(a, n))), None)
        if lay is None or b is None:
            return None
        behind, out = {}, {}
        for k, p in lay.items():
            if p["via"] is None:
                out[k] = decode(self.src, b, a, p["at"] + sh, p["as"])
                continue
            first, *then = p["via"] if isinstance(p["via"], (list, tuple)) else [p["via"]]
            key = (first, *then)
            if key not in behind:
                q = qat(b, first + sh) if 0 <= first + sh <= len(b) - 8 else 0
                for o in then:
                    x = self.src.read(q + o, 8) if is_ptr(q) else None
                    q = qat(x, 0) if x else 0
                behind[key] = (q, (self.src.read(q, BEHIND) or self.src.read(q, 0x200) or b"") if is_ptr(q) else b"")
            q, m = behind[key]
            out[k] = decode(self.src, m, q, p["at"], p["as"])
        return out


def client_shift(src, layout: dict, by_class: dict[str, list[int]], per_class: int = 40) -> dict:
    """The byte distance between Studio's fields and the client's: the one at which decoded values make sense."""
    P, total, each = Properties(src, layout, 0), Counter(), {}
    for cls, ads in by_class.items():
        lay = layout["classes"].get(cls)
        use = ads[::max(1, len(ads) // per_class)][:per_class]
        if not lay or not use:
            continue
        score = {}
        for sh in range(-0x60, 0x68, 8):
            got = [sane(lay[k], v) for a in use for k, v in (P.read(a, cls, sh) or {}).items() if "bit" not in lay[k]["as"]]
            score[sh] = sum(got) / len(got) if got else 0
            total[sh] += score[sh]
        top = sorted(score.items(), key=lambda x: -x[1])[:2]
        each[cls] = {"best": top[0][0], "score": round(top[0][1], 4), "next": round(top[1][1], 4), "objects": len(ads),
                     "decides": top[0][1] - top[1][1] > 0.01}
    best = total.most_common(1)[0][0] if total else 0
    return {"shift": best, "classes": each, "disagree": sorted(c for c, e in each.items() if e["decides"] and e["best"] != best)}


def settle(src, layout: dict, by_class: dict[str, list[int]], per_class: int = 60) -> list[str]:
    """Where Studio showed a value in several places, keep the one the client fills in.

    A cached copy can be right in Studio and stay at its default in the client. If the chosen place holds one
    value on every sampled object and another place holds sane, differing values, the other place is the live one.
    A copy can also lag on some objects only: if nine disagreements in ten have the chosen place at its commonest value and
    the other place in the same object holding something else, the other place is the live one. Only a place whose
    value varies can be that: a dead copy at a constant also "holds something else" wherever the true value is usual."""
    changed = []
    for cls, ads in by_class.items():
        lay = layout["classes"].get(cls) or {}
        use = ads[::max(1, len(ads) // per_class)][:per_class]
        many = {k: p for k, p in lay.items() if p.get("others")}
        if not many or len(use) < 3:
            continue
        for k, p in many.items():
            tries = [{**p, "via": v, "at": at, "as": kind} for v, at, kind in [[p["via"], p["at"], p["as"]], *p["others"]]]
            kinds = []
            P = Properties(src, {"classes": {cls: {str(i): t for i, t in enumerate(tries)}}}, layout["shift"])
            rows = [r for a in use if (r := P.read(a, cls))]
            lag = [0] * len(tries)
            for i, t in enumerate(tries):
                v = [r[str(i)] for r in rows]
                kinds.append(len({repr(x) for x in v}) if v and all(sane(t, x) for x in v) else 0)
                chosen = [r["0"] for r in rows]
                usual = Counter(map(repr, chosen)).most_common(1)[0][0] if rows else ""
                off = [x for x, y in zip(chosen, v) if repr(x) != repr(y)]
                if t["via"] is None and kinds[i] > 1 and sum(repr(x) == usual for x in off) >= 0.9 * len(off):
                    lag[i] = len(off)
            if p["via"] is None:      # memory behind a pointer is often reused, so it never outvotes the object itself
                kinds = [n if t["via"] is None else 0 for n, t in zip(kinds, tries)]
            top = max(range(len(tries)), key=lambda i: kinds[i])
            if kinds[0] > 1 and max(lag):
                top = lag.index(max(lag))
            if kinds[0] <= 1 < kinds[top] or lag[top]:
                lay[k] = {**tries[top], "others": [[t["via"], t["at"], t["as"]] for i, t in enumerate(tries) if i != top]}
                changed.append(f"{cls}.{k}")
    return changed


def cli_engine_ruler(args) -> int:
    from ..proc.source import open_source
    from ..project.model import part_of
    classes = part_of(args.reflect, "classes")
    t = time.time()
    tag = f"{int(t) % 10**6:06d}"
    if args.meshes and not all(re.fullmatch(r"(rbxassetid://)?\d+", m) for m in args.meshes):
        print("--meshes takes asset ids")
        return 1
    src = open_source(pid=args.pid, name=args.name)     # before anything is put in the user's place
    marks = make(classes, args.classes, tag, meshes=["rbxassetid://" + m.split("/")[-1] for m in args.meshes or ()])
    print(f"  {len(marks)} classes of markers made in Studio", flush=True)
    where = find(src, tag)
    lay = solve(src, marks, where)
    finish(lay, classes)
    if not args.keep:
        remove()
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(lay, f, indent=1)
    for c, r in lay["classes"].items():
        print(f"  {c}: {len(r)} properties placed, {len(lay['unread'].get(c, {}))} not")
    print(f"wrote {args.out} ({time.time() - t:.0f} s)")
    return 0 if lay["classes"] else 1


if __name__ == "__main__":
    sys.exit("run it as: reblox engine ruler")
