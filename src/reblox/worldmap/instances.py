"""`engine export`: write any part of a game's instance tree as a Studio model, with the properties it really has.

Works for every class the ruler measured: interface screens, sounds, effects, models with their materials,
pictures, joints and lights. A property without a measured place is left out and counted, never filled in.
Pictures, meshes and sounds stay references by asset id. Players' names are replaced everywhere."""
from __future__ import annotations

import json
import os
import re
from collections import Counter
from xml.sax.saxutils import escape

from ..engine.model import Reader, is_ptr, qat, read_msvc_string, vec_elems
from ..engine.ruler import OBJECT, Properties, _text, sane
from ..terrain.unions import Shapes
from .parts import PART_CLASSES

SCRIPTS = {"Script", "LocalScript", "ModuleScript"}
# not kept in a model file, or a second name for a property that is written already
DROP = {"LocalTransparencyModifier", "Shiny", "Specular", "ExtentsSize", "Locked", "Massless", "TextWrap", "Transform",
        "BackgroundColor", "BorderColor", "TextColor", "TextStrokeColor", "IsPlaying", "Playing", "TimePosition",
        "Orientation", "Rotation3D", "CursorPosition", "SelectionStart", "ReceiveAge", "Velocity", "RotVelocity",
        "AssemblyLinearVelocity", "AssemblyAngularVelocity", "EditorRect", "LocalizationMatchIdentifier"}
PART = PART_CLASSES  # what is a BasePart: its size and colour go by other names in a file
LEGACY = re.compile(r"(Top|Bottom|Left|Right|Front|Back)(ParamA|ParamB|SurfaceInput)$")  # unused since surfaces lost motors
ENGINE_WORDS = {"Enabled", "Disabled", "Default", "None", "Player", "Members", "Unknown"}  # engine texts, not names
HAS_ASSET = 5  # the byte 8 before an asset reference says what kind it is; 5 is one that holds a text
STYLES = {0: "Normal", 1: "Italic"}


class Index:
    """Every object of a source: {address: (class, name, parent)} and the children of each in stored order."""

    def __init__(self, objects: dict, src=None, children: int | None = None, names: dict | None = None):
        self.obj, self.names = objects, names or {}
        self.kids: dict[int, list[int]] = {}
        for a, (_c, _n, p) in objects.items():
            self.kids.setdefault(p, []).append(a)
        self.src, self.children = src, children

    @classmethod
    def scan(cls, src, offs: dict, names: dict[int, str] | None = None) -> "Index":
        """`names` maps class descriptors (as distances into the client's module, so they fit every session of the
        same build) to class names; a live client gives them itself, a snapshot cannot."""
        from ..engine.reflect import Meta
        from ..engine.scan import main_module_range, scan_self_candidates
        lo, hi, *_ = main_module_range(src)
        rd, cache, meta, names = Reader(src), {}, Meta(src, 8), {lo + int(k): v for k, v in (names or {}).items()}
        out = {}
        for a in map(int, scan_self_candidates(src, lo, hi, offsets=(offs["self"],))[offs["self"]]):
            b = rd.block(a)
            d = qat(b, offs["class_desc"]) if b else 0
            if not lo <= d < hi:
                continue
            if d not in names:
                names[d] = meta.dname(d)
            out[a] = (names[d], read_msvc_string(src, qat(b, offs["name"]), cache=cache), qat(b, offs["parent"]))
        return cls(out, src, offs.get("children"), {d - lo: n for d, n in names.items() if n})

    def save(self, path: str) -> None:
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"children": self.children, "names": self.names, "objects": [[a, *v] for a, v in self.obj.items()]}, f)

    @classmethod
    def load(cls, path: str, src=None) -> "Index":
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict) or "objects" not in d:
            raise ValueError(f"{path} is no object list")
        return cls({r[0]: tuple(r[1:]) for r in d["objects"]}, src, d["children"], d.get("names"))

    def children_of(self, a: int) -> list[int]:
        """Children in the order the engine keeps them, which decides how equal layout entries line up."""
        ks = self.kids.get(a, [])
        if self.src and self.children is not None and len(ks) > 1:
            b = self.src.read(a + self.children, 8)
            order = {e[0]: i for i, e in enumerate(vec_elems(self.src, qat(b, 0)) or [])} if b and is_ptr(qat(b, 0)) else {}
            ks = sorted(ks, key=lambda k: order.get(k, len(order)))
        return ks

    def path(self, a: int) -> str:
        out = []
        while a in self.obj and len(out) < 64:
            out.append(self.obj[a][1] or self.obj[a][0] or "?")
            a = self.obj[a][2]
        return ".".join(reversed(out))

    def find(self, path: str) -> list[int]:
        """Objects whose path ends with the given dotted one, for example `PlayerGui.HudScreenGui`.
        An owner may be given by class, since a game can rename its services: `ReplicatedStorage.Effects`.
        `@123` is the object at that address, for one that has no owner."""
        if path.startswith("@"):
            return [a for a in [int(path[1:], 0)] if a in self.obj]
        want = path.split(".")
        hit = [a for a, v in self.obj.items() if v[1] == want[-1]]
        for w in reversed(want[:-1]):
            hit = [(a, p) for a, p in hit] if hit and isinstance(hit[0], tuple) else [(a, self.obj[a][2]) for a in hit]
            hit = [(a, self.obj[p][2]) for a, p in hit if p in self.obj and w in self.obj[p][:2]]
        return [h[0] if isinstance(h, tuple) else h for h in hit]


def player_names(src, idx: Index) -> set[str]:
    """Every name-like text held by the Player objects: account and display names, wherever the engine keeps them."""
    out = set()
    for a, (c, n, _p) in idx.obj.items():
        if c != "Player":
            continue
        out.add(n)
        for o in range(0, OBJECT, 8):
            s = _text(src, a + o)
            if s and re.fullmatch(r"\w{3,20}", s) and not s.isdigit():
                out.add(s)
    words = {v[0] for v in idx.obj.values()} | ENGINE_WORDS
    return {x for x in out if x and len(x) >= 3 and x not in words}


def redactor(names: set[str]):
    """A function that swaps players' names for numbered stand-ins, also inside longer text."""
    order = {n: f"Player{i + 1}" for i, n in enumerate(sorted(names, key=lambda x: (-len(x), x)))}
    if not order:
        return lambda s: s
    # an underscore also ends a name: games name things `Stats_<player>`
    pat = re.compile(r"(?<![^\W_])(" + "|".join(map(re.escape, order)) + r")(?![^\W_])")
    return lambda s: pat.sub(lambda m: order[m[1]], s)


def _num(x: float) -> str:
    return repr(float(x)) if abs(x) < 1e30 else ("INF" if x > 0 else "-INF")


def _axes(tags: str, v) -> str:
    return "".join(f"<{k}>{_num(x) if isinstance(x, float) else x}</{k}>" for k, x in zip(tags, v))


class Exporter:
    def __init__(self, src, idx: Index, layout: dict, clean=lambda s: s, anchor: bool = False,
                 private: set[int] = frozenset(), mark: bool = True):
        self.src, self.idx, self.lay, self.clean, self.anchor = src, idx, layout["classes"], clean, anchor
        self.props = Properties(src, layout, layout["shift"])
        self.lay_shift = layout["shift"]
        # asset and account numbers take 8 bytes; a layout measured on small numbers has the lower 4
        self.wide = {c: w for c, e in self.lay.items() if (w := {
            k: {**p, "at": p["at"] + 4} for k, p in e.items()
            if p["as"] == "i32" and p["type"] == "int" and p.get("declared") in ("int64", "ContentId")})}
        self.upper = Properties(src, {"classes": self.wide}, layout["shift"])
        self.private = private  # objects whose texts other people wrote: left empty
        self.wrote, self.bad, self.unmeasured, self.assets = Counter(), Counter(), Counter(), set()
        self.shapes = Shapes(src, mark=mark)    # unions no asset holds: their own data, or a marked block

    def values(self, a: int, cls: str) -> dict:
        """The decoded properties of one object that belong in a model file."""
        lay = self.lay.get(cls)
        if lay is None:
            self.unmeasured[cls] += 1
            return {}
        got, out = self.props.read(a, cls) or {}, {}
        for k, high in ((self.upper.read(a, cls) or {}) if cls in self.wide else {}).items():
            if high is None or got.get(k) is None or abs(high) >= 1 << 21:      # beyond what a number in Lua holds
                got[k] = None
            else:
                got[k] = high * (1 << 32) + (got[k] & 0xFFFFFFFF)
        for k, v in got.items():
            p = lay[k]
            if k in DROP or LEGACY.match(k) or cls in PART and k in ("Position", "Orientation", "Rotation") or p.get("read_only") and k != "MeshSize" or p["type"] in ("BrickColor", "nil") or k.endswith("Content"):
                continue
            if v is None and p.get("declared") == "ContentId" and p["via"] is None:
                tag = self.src.read(a + p["at"] + self.lay_shift - 8, 1)
                if tag and tag[0] != HAS_ASSET:
                    continue  # never set: the bytes behind it are leftovers
            if not sane(p, v):
                self.bad[f"{cls}.{k}"] += 1
                continue
            out[k] = v
        if cls == "Attachment" and {"Axis", "SecondaryAxis", "Position"} <= out.keys():
            # stored as two directions and a place; a model file wants one CFrame
            x, y, at = out["Axis"], out["SecondaryAxis"], out["Position"]
            z = (x[1] * y[2] - x[2] * y[1], x[2] * y[0] - x[0] * y[2], x[0] * y[1] - x[1] * y[0])
            out = {"Visible": out.get("Visible", False),
                   "CFrame": (x[0], y[0], z[0], x[1], y[1], z[1], x[2], y[2], z[2], *at)}
        return out

    def _tag(self, cls: str, k: str, v, inside: set[int]) -> str:
        p, n = self.lay[cls].get(k) or {"type": "CFrame"}, k
        t = p["type"]
        if t == "Instance":
            return f'<Ref name="{n}">R{v:x}</Ref>' if v in inside else ""
        if t == "bool":
            return f'<bool name="{n}">{str(v).lower()}</bool>'
        if t == "EnumItem":
            return f'<token name="{"shape" if k == "Shape" else n}">{v}</token>'
        if t in ("int", "float"):
            kind = {"f64": "double", "i32": "int64" if p.get("declared") in ("int64", "ContentId") else "int"}.get(p["as"], "float")
            return f'<{kind} name="{n}">{v if isinstance(v, int) else _num(v)}</{kind}>'
        if t == "str":
            if p.get("declared") == "ContentId":
                v = self.clean(v)
                if v:
                    self.assets.add((k, v))
                body = f"<url>{escape(v)}</url>" if v else "<null></null>"
                return f'<Content name="{n}">{body}</Content>'
            text = "".join(ch for ch in self.clean(v) if ch >= " " or ch in "\n\t")
            return f'<string name="{n}">{escape(text)}</string>'
        if t == "Color3":
            if cls in PART and k == "Color":
                r, g, b = (round(x * 255) for x in v)
                return f'<Color3uint8 name="Color3uint8">{0xFF000000 | r << 16 | g << 8 | b}</Color3uint8>'
            return f'<Color3 name="{n}">{_axes("RGB", v)}</Color3>'
        if t in ("Vector3", "Vector2"):
            n = {"Size": "size", "MeshSize": "InitialSize"}.get(k, n) if cls in PART else n
            return f'<{t} name="{n}">{_axes("XYZ", v)}</{t}>'
        if t == "UDim":
            return f'<UDim name="{n}"><S>{_num(v[0])}</S><O>{v[1]}</O></UDim>'
        if t == "UDim2":
            return f'<UDim2 name="{n}"><XS>{_num(v[0])}</XS><XO>{v[1]}</XO><YS>{_num(v[2])}</YS><YO>{v[3]}</YO></UDim2>'
        if t == "Rect":
            return f'<Rect2D name="{n}"><min>{_axes("XY", v[:2])}</min><max>{_axes("XY", v[2:])}</max></Rect2D>'
        if t == "NumberRange":
            return f'<NumberRange name="{n}">{_num(v[0])} {_num(v[1])} </NumberRange>'
        if t in ("NumberSequence", "ColorSequence"):
            keys = " ".join(" ".join(_num(x) for x in (*r, *([0.0] if t[0] == "C" else []))) for r in v)
            return f'<{t} name="{n}">{keys} </{t}>'
        if t == "CFrame":
            rot = "".join(f"<R{i // 3}{i % 3}>{_num(x)}</R{i // 3}{i % 3}>" for i, x in enumerate(v[:9]))
            return f'<CoordinateFrame name="{n}">{_axes("XYZ", v[9:])}{rot}</CoordinateFrame>'
        if t == "Font":
            return (f'<Font name="{n}"><Family><url>{escape(v[0])}</url></Family><Weight>{v[1]}</Weight>'
                    f'<Style>{STYLES[v[2]]}</Style></Font>')
        self.bad[f"{cls}.{k}: no writer for {t}"] += 1
        return ""

    def model(self, root: int, keep=lambda a: True, scripts: bool = False, source=None) -> str:
        """One root and everything under it as .rbxmx text; `keep` false leaves an object and its children out.
        `source` gives the text a ModuleScript gets in place of its own, by address; one it gives None for is left out."""
        text: dict[int, str] = {}
        todo, order = [root], []
        while todo:
            a = todo.pop()
            if source and self.idx.obj[a][0] == "ModuleScript" and (t := source(a)) is not None:
                text[a] = t
            if keep(a) and (scripts or a in text or self.idx.obj[a][0] not in SCRIPTS):
                order.append(a)
                todo += self.idx.children_of(a)
        inside = set(order)

        def more(a, tags):
            tags = [f'<ProtectedString name="Source">{escape(text[a])}</ProtectedString>'] if a in text else tags
            return tags + (['<bool name="Anchored">true</bool>'] if self.anchor and self.idx.obj[a][0] in PART else [])
        return "\n".join(['<roblox version="4">', *self.items(root, self.idx.children_of, inside, more),
                          self.shapes.section(), "</roblox>", ""])

    def items(self, root: int, kids, inside: set[int], more=lambda a, tags: tags) -> list[str]:
        """The XML lines of one root and everything below it that is `inside`; `kids` gives an object's children and
        `more` may change the property tags of an object. References reach everything `inside`."""
        out, stack = [], [(root, False)]
        while stack:
            a, close = stack.pop()
            if close:
                out.append("</Item>")
                continue
            if a not in inside:
                continue
            cls, name, _ = self.idx.obj[a]
            cls = cls or "Folder"
            self.wrote[cls] += 1
            name = "".join(ch for ch in self.clean(name or cls) if ch >= " ")
            values = self.values(a, cls)
            if a in self.private:
                name = name if re.fullmatch(r"[A-Z]\w*", name) and name == self.idx.obj[a][1] else cls
                values = {k: "" if k in ("Text", "ContentText", "Value") and isinstance(v, str) else v
                          for k, v in values.items()}
            cls, tags = self.shapes.fill(a, cls, [self._tag(cls, k, v, inside) for k, v in values.items()])
            tags = more(a, tags)
            out.append(f'<Item class="{cls}" referent="R{a:x}"><Properties><string name="Name">{escape(name)}</string>'
                       + "".join(tags) + "</Properties>")
            stack.append((a, True))
            stack += [(k, False) for k in reversed(kids(a))]
        return out


def below(idx: Index, roots: list[int]) -> set[int]:
    out, todo = set(), list(roots)
    while todo:
        a = todo.pop()
        if a not in out:
            out.add(a)
            todo += idx.kids.get(a, [])
    return out


def returning(held: dict):
    """Text for ModuleScripts outside the registry: ask the rebuilt runtime for what the recorded one returned."""
    known = {int(a) for a in held.get("returned", {})} | {a for m, a in held["scripts"].items() if m in held["modules"]}
    ask = 'require(game:GetService("ReplicatedFirst"):WaitForChild("Held"))'
    return lambda a: (f'return {ask}.returned("{a}")\n' if a in known else
                      'error("not loaded in the recorded session, so what it returns is not known")\n')


def cli_engine_export(args) -> int:
    from ..proc.source import open_source
    src = open_source(pid=args.pid, name=args.name, dump=args.source)
    with open(args.layout, encoding="utf-8") as f:
        layout = json.load(f)
    if args.index and os.path.isfile(args.index):
        idx = Index.load(args.index, src)
    elif not args.offsets:
        raise ValueError("without an object list (--index) this needs --offsets")
    else:
        with open(args.offsets, encoding="utf-8") as f:
            offs = json.load(f)["offsets"]
        names = None
        if args.names:
            with open(args.names, encoding="utf-8") as f:
                names = json.load(f)["names"]
        idx = Index.scan(src, offs, names)
        if args.index:
            idx.save(args.index)
    if not any(v[0] for v in idx.obj.values()):
        print("no class names: a snapshot does not hold them. Make an index from a live client of the same build first (--pid), and give it as --names.")
        return 1
    if "shift" not in layout:
        from ..engine.ruler import client_shift, settle
        by: dict = {}
        for a, v in idx.obj.items():
            by.setdefault(v[0], []).append(a)
        r = client_shift(src, layout, by)
        if r["disagree"]:
            print(f"  these classes point to another distance than {r['shift']}: {', '.join(r['disagree'])}")
        layout["shift"] = r["shift"]
        if moved := settle(src, layout, by):
            print(f"  read from another place than in Studio: {', '.join(moved)}")
    ex = Exporter(src, idx, layout, redactor(player_names(src, idx)), args.anchor,
                  below(idx, [a for p in args.blank for a in idx.find(p)]))
    source = None
    if args.held:
        with open(args.held, encoding="utf-8") as f:
            source = returning(json.load(f))
    os.makedirs(args.out, exist_ok=True)
    used, missing = set(), []
    for path in args.roots:
        found = idx.find(path)
        if not found:
            missing.append(path)
            print(f"  not found: {path}")
        for a in found:
            # numbered over all roots, ignoring case: two roots can end alike and must not share a file
            base = name = path.split(".")[-1].lstrip("@")
            n = 1
            while name.lower() in used:
                n += 1
                name = f"{base}_{n}"
            used.add(name.lower())
            with open(os.path.join(args.out, name + ".rbxmx"), "w", encoding="utf-8") as f:
                f.write(ex.model(a, source=source))
            print(f"  {ex.clean(idx.path(a))}: {name}.rbxmx")
    with open(os.path.join(args.out, "export.json"), "w", encoding="utf-8") as f:
        json.dump({"roots_not_found": missing, "objects": ex.wrote, "unreadable_values": ex.bad, "classes_without_layout": ex.unmeasured,
                   "unions": ex.shapes.count,
                   "assets": sorted(map(list, ex.assets))}, f, indent=1)
    print(f"  {sum(ex.wrote.values())} objects, {len(ex.assets)} asset references, "
          f"{sum(ex.bad.values())} values unreadable, not measured: {dict(ex.unmeasured)}")
    if n := ex.shapes.count["stand_in"]:
        print(f"  {n} unions had neither an asset nor data in the capture: blocks tagged RebuildStandIn take their place")
    if n := sum(c for k, c in ex.unmeasured.items() if k in ("Motor6D", "Motor", "Weld", "Bone", "Attachment")):
        print(f"  WARNING: {n} joints or attachments were written without their ends or frames; what hangs on them "
              "will not move. `motion` lists them.")
    return 0 if ex.wrote and not missing else 1
