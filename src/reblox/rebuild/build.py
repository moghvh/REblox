"""`rebuild`: a captured place as a Studio project whose own client code starts by itself.

    PROJECT/rebuild/<place id>/default.project.json, place.rbxl, report.json, scripts.json, messages.json
    PROJECT/rebuild/<place id>/generated/    made anew on every run
    PROJECT/rebuild/<place id>/ours/         hand work, never touched again: server/ and scripts/<path>.luau"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import struct
import subprocess
import xml.etree.ElementTree as ET
from collections import Counter
from xml.sax.saxutils import escape

from ..check import find_lune
from ..engine.ruler import MAPS, OBJECT, UPLOADS, Properties, client_shift, sane, settle
from ..motion import held
from ..motion.rigs import turned
from ..project.model import emptied
from ..terrain.unions import STAND_IN
from ..worldmap.instances import SCRIPTS, Exporter, Index, below, player_names, redactor
from . import code, extras, messages, plan, removed, standin

EXTRA_STAGES = ("terrain", "motion")
PLAY_CLIPS = 'require(game:GetService("ReplicatedFirst"):WaitForChild("RebuildClips")).start()\n'
# Studio packs the maps of these into new assets and uploads them under the signed-in account as soon as it opens a place,
# so no built place holds them
UPLOADED = tuple(sorted(UPLOADS))
MAPPED = ("Decal", "Texture")      # these stay, without the maps that would make Studio pack them
CLIENT = 2              # Enum.RunContext.Client
READ_BACK = """local fs, roblox, serde, process = require("@lune/fs"), require("@lune/roblox"), require("@lune/serde"), require("@lune/process")
local packed, maps = { @PACKED@ }, { @MAPS@ }
local n = { objects = 0, scripts = 0, tagged = 0, uploaded = 0, with_attributes = 0 }
for _, d in roblox.deserializePlace(fs.readFile(process.args[1])):GetDescendants() do
	n.objects += 1
	if table.find(packed, d.ClassName) then n.uploaded += 1 end
	if d.ClassName == "Decal" or d.ClassName == "Texture" then
		for _, m in maps do
			local ok, v = pcall(function() return (d :: any)[m] end)
			if ok and type(v) == "string" and v ~= "" then n.uploaded += 1 break end
		end
	end
	if d.ClassName == "Script" or d.ClassName == "LocalScript" or d.ClassName == "ModuleScript" then n.scripts += 1 end
	if #d:GetTags() > 0 then n.tagged += 1 end
	if next(d:GetAttributes()) then n.with_attributes += 1 end
end
print(serde.encode("json", n))
""".replace("@PACKED@", ", ".join(f'"{c}"' for c in UPLOADED)).replace("@MAPS@", ", ".join(f'"{m}"' for m in sorted(MAPS)))


def find_rojo() -> str | None:
    home = os.path.expanduser("~/.rokit/tool-storage/rojo-rbx/rojo")
    for v in sorted(os.listdir(home), key=lambda s: [int(x) for x in re.findall(r"\d+", s)], reverse=True) if os.path.isdir(home) else ():
        for exe in ("rojo.exe", "rojo"):
            if os.path.isfile(p := os.path.join(home, v, exe)):
                return p
    return shutil.which("rojo")


def load_layout(place, given: str | None, src, idx) -> tuple[dict, dict]:
    """(property places, what was checked about them). The distance to the client's fields is measured on this
    capture every time, whatever the file says."""
    own = place.path("properties", "layout.json")
    path = given or (own if os.path.isfile(own) and not place.unusable("properties") else os.path.join(place.project.dir, "properties", "layout.json"))
    if not os.path.isfile(path):
        if given:
            raise LookupError(f"no such file: {given}")
        return {"classes": {}, "shift": 0}, {"layout": None}
    with open(path, encoding="utf-8") as f:
        layout = json.load(f)
    by: dict = {}
    for a, (c, _n, _p) in idx.obj.items():
        by.setdefault(c, []).append(a)
    said = layout.pop("shift", None)
    r = client_shift(src, layout, by)
    asked = [c for c, e in r["classes"].items() if e["decides"]]
    layout["shift"] = r["shift"]
    if not asked and not r["disagree"]:
        return {"classes": {}, "shift": 0}, {"layout": None, "reason": "no class of this capture could prove the property places"}
    if len(r["disagree"]) * 2 >= max(1, len(asked)):
        raise ValueError(f"the property places do not fit this client: {len(r['disagree'])} of {len(asked)} classes disagree")
    return layout, {"layout": os.path.basename(path), "shift": r["shift"], "shift_in_file": said, "classes_asked": len(asked),
                    "disagree": r["disagree"], "read_elsewhere": settle(src, layout, by), "mended": mend(layout, src, by)}


def user_ids(src, idx) -> set[int]:
    """Whole numbers in the Player objects that can be an account number; only used to take them out of texts."""
    out = set()
    for a, (c, _n, _p) in idx.obj.items():
        b = src.read(a, OBJECT) if c == "Player" else None
        out |= {v for v in struct.unpack(f"<{len(b) // 8}q", b) if 100_000 < v < 1 << 40} if b else set()
    return out


def cleaner(names: set[str], ids: set[int]):
    """Names and account numbers of players out of any text."""
    swap, digits = redactor(names), {str(i) for i in ids}
    return lambda s: re.sub(r"\d{6,13}", lambda m: "1" if m[0] in digits else m[0], swap(s))


def graft(path: str, mark: str) -> list[ET.Element]:
    """The top items of a model file, with referents that cannot meet those of another file."""
    top = ET.parse(path).getroot()
    for e in top.iter():
        if e.tag == "Item" and e.get("referent"):
            e.set("referent", mark + e.get("referent"))
        elif e.tag == "Ref" and e.text and e.text != "null":
            e.text = mark + e.text
    return top.findall("Item")


def take_out(items: list[ET.Element]) -> list[dict]:
    """Remove what Studio would upload from the items of a model file; what was removed, with its maps."""
    gone = [i for i in items if i.get("class") in UPLOADED]
    for e in [e for i in items for e in i.iter("Item")]:
        if e.get("class") in MAPPED and (values := e.find("Properties")) is not None:
            for t in [t for t in values if t.get("name") in MAPS]:
                values.remove(t)
        for k in [k for k in e.findall("Item") if k.get("class") in UPLOADED]:
            e.remove(k)
            gone.append(k)
    items[:] = [i for i in items if i.get("class") not in UPLOADED]
    return [{"class": k.get("class"), "maps": {t.get("name"): v for t in k.findall("Properties/*")
             if "Map" in t.get("name") and (v := "".join(t.itertext()).strip())}} for k in gone]


def mend(layout: dict, src, by: dict) -> dict[str, str]:
    """Property places the file lacks or has too wide, put right where this capture proves it: {class.property: why}."""
    lay, said = layout["classes"], {}

    def seen(cls, trial):
        props = Properties(src, {"classes": {cls: trial}}, layout["shift"])
        return [props.read(a, cls) or {} for a in by.get(cls, ())]
    # joints share one base: C1 stands where the other joints have it, if most joints then rest where their parts are
    for cls in ("Motor6D", "Motor"):
        for other in ("Weld", "ManualWeld"):
            own, weld = lay.get(cls, {}), lay.get(other, {})
            if "C1" in own or "C1" not in weld or not {"C0", "Part0", "Part1"} <= own.keys() or own["C0"]["at"] != weld["C0"]["at"]:
                continue
            frames = Properties(src, layout, layout["shift"])
            kind = {a: c for c, addrs in by.items() for a in addrs}

            def frame(a):
                return (frames.read(a, kind[a]) or {}).get("CFrame") if kind.get(a) in lay else None
            n = rest = 0
            for v in seen(cls, own | {"C1": weld["C1"]}):
                ends = frame(v.get("Part0")), frame(v.get("Part1"))
                if None in ends or not v.get("C0"):
                    continue
                n += 1
                if v.get("C1") and sane(weld["C1"], v["C1"]):
                    studs, radians = turned(*ends, v["C0"], v["C1"])
                    rest += studs < 0.01 and radians < 0.02
            if n >= 4 and rest * 2 > n:
                own["C1"] = dict(weld["C1"])
                said[f"{cls}.C1"] = f"at the place {other} has it: {rest} of {n} joints then fit their parts exactly"
    # a small number kept in one byte, read together with the three bytes behind it
    for cls, props in lay.items():
        p = props.get("RootPriority")
        got = [v["RootPriority"] for v in seen(cls, {"RootPriority": p}) if v.get("RootPriority") is not None] if p else []
        if any(not -127 <= v <= 127 for v in got):
            if all(v & 255 < 128 for v in got):
                props["RootPriority"] = {**p, "as": "u8"}
                said[f"{cls}.RootPriority"] = "one byte, not four"
            else:
                del props["RootPriority"]
                said[f"{cls}.RootPriority"] = "left out: neither one byte nor four fit"
    return said


def _write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def _dump(path: str, value) -> None:
    _write(path, json.dumps(value, indent=1, ensure_ascii=False))


def rebuild(place, *, scripts: str | None = None, layout: str | None = None, roblox_scripts: bool = True) -> dict:
    """Everything `rebuild` does; {ok, counts, checks, limits, files} as `Place.record` takes it."""
    rojo, lune = find_rojo(), find_lune()
    if not rojo or not lune:
        raise LookupError(f"{'rojo' if not rojo else 'lune'} not found (install it, for example with rokit)")
    for stage in ("objects",) if scripts else ("objects", "scripts"):
        if why := place.unusable(stage):
            raise LookupError(f"the {stage} stage cannot be used, {why}; run it again")
    left = {s: "not run" if s not in place.evidence() else place.unusable(s) for s in EXTRA_STAGES}
    stages = [s for s in EXTRA_STAGES if not left[s]]
    folder = scripts or place.path("scripts")
    if not os.path.isfile(os.path.join(folder, "containers.jsonl")):
        raise LookupError(f"no recovered scripts in {folder}; run the scripts stage first")
    src, out = place.open(), place.rebuild
    with open(place.layout, encoding="utf-8") as f:
        idx, game = plan.index(src, json.load(f))
    real = dict(idx.obj)
    names, ids = player_names(src, idx), user_ids(src, idx)
    clean = cleaner(names, ids)
    checks: dict = {}

    # scripts: which object holds which code
    by = {}
    for a, (c, _n, _p) in real.items():
        if c in SCRIPTS:
            by.setdefault(c, []).append(a)
    codes, way = code.bytecode(src, by)
    checks["script_routes"] = {c: [hex(o), hex(u)] for c, (o, u) in way.items()}
    files = code.recovered(folder)
    lay, checks["properties"] = load_layout(place, layout, src, idx)
    every = place.path("engine", "index.json")
    back = removed.restore(src, idx, game, _player(idx), code.sources(codes, files), lay["classes"],
                           Index.load(every, src) if os.path.isfile(every) else None)
    real = dict(idx.obj)
    p = plan.Plan(idx, game, codes.__contains__, roblox_scripts, UPLOADED)
    order = _order(p)

    def path(a):
        return clean(idx.path(a)).split(".", 1)[-1]
    mine = [a for a in order if idx.obj[a][0] in SCRIPTS]
    paths = [path(a) for a in mine]
    keys = code.file_names(paths)
    got = code.collect([(a, q, idx.obj[a][0], k) for a, q, k in zip(mine, paths, keys)], codes, files,
                       os.path.join(out, "ours", "scripts"), lune, clean)

    # properties, attributes, tags
    texts = []
    for f in files.values():
        with open(f, encoding="utf-8") as h:
            texts.append(h.read())
    found = extras.find(src, [a for a in order if a in real], *extras.words(texts))
    checks["attributes_and_tags"] = found
    past = extras.set_by_client(texts)
    side, ex = extras.Extras(src, found, clean, ids), Exporter(src, idx, lay, clean, mark=False)
    grafts = {s: [(f, graft(f, f"{s[0]}{i}_")) for i, f in enumerate(sorted(glob.glob(place.path(s, "*.rbxmx"))) if s in stages else ())]
              for s in EXTRA_STAGES}
    soil = next((e for _, items in grafts["terrain"] for e in items if e.get("class") == "Terrain"), None)
    materials = [{"path": path(a), "class": idx.obj[a][0], "maps": {
        k: v for k, v in ex.values(a, idx.obj[a][0]).items() if isinstance(v, str) and "Map" in k and v}} for a in p.without]
    for stage, of in grafts.items():
        for f, items in of:
            materials += [{"path": f"{stage}/{os.path.basename(f)}", **m} for m in take_out(items)]
    on_character = below(idx, [k for a in order if idx.obj[a][1] in (plan.CHARACTER, plan.INSIDE) for k in p.kids(a)])
    numbers = re.compile(r">(\d{6,13})<")

    def more(a, tags):
        cls, name, _ = idx.obj[a]
        tags = [numbers.sub(lambda m: ">1<" if int(m[1]) in ids else m[0], t) for t in tags if t]
        if cls == "Terrain" and soil is not None:
            ours = {e.get("name"): ET.tostring(e, encoding="unicode") for e in soil.find("Properties") if e.get("name") != "Name"}
            tags = [t for t in tags if not any(f' name="{k}"' in t for k in ours)] + list(ours.values())
        if cls in MAPPED:
            tags = [t for t in tags if not any(f' name="{m}"' in t for m in MAPS)]
        if s := got.get(a):
            tags = [t for t in tags if ' name="Source"' not in t and ' name="LinkedSource"' not in t]
            if s.client:
                tags = [t for t in tags if ' name="RunContext"' not in t] + [f'<token name="RunContext">{CLIENT}</token>']
            tags.append(f'<ProtectedString name="Source">{escape(s.text)}</ProtectedString>')
        named = (standin.NAMED,) if name and clean(name) != name else ()
        named += (STAND_IN,) if a in ex.shapes.lost else ()
        named += (removed.RESTORED,) if a in back["objects"] else ()
        if a in on_character:
            named += tuple(f"{standin.WORN}{k}={p.worn[v]}" for k, v in ex.values(a, cls).items()
                           if type(v) is int and v in p.worn and lay["classes"][cls][k]["type"] == "Instance")
        if p.root and a == p.root[0]:
            part = idx.obj[p.root[1]][0]
            if stood := ex.values(p.root[1], part).get("CFrame"):
                tags = [*tags, ex._tag(part, "CFrame", stood, p.inside).replace('name="CFrame"', 'name="Value"')]
            return tags
        return tags + side.xml(p.source_of.get(a, a), named, past if name == plan.PLAYER and a in p.source_of else frozenset())

    clips = _clips(place) if "motion" in stages else []
    lines = ['<roblox version="4">', '<Item class="DataModel" referent="RG"><Properties><string name="Name">Game</string></Properties>']
    for r in p.roots:
        part = ex.items(r, p.kids, p.inside, more)
        extra = [e for _, items in grafts["terrain"] for e in items if e is not soil] if idx.obj[r][0] == "Workspace" else []
        extra += [e for _, items in grafts["motion"] for e in items] if idx.obj[r][0] == "ServerStorage" else []
        extra += _played(clips) if clips and idx.obj[r][0] == "ReplicatedFirst" else []
        lines += [*part[:-1], *(ET.tostring(e, encoding="unicode") for e in extra), part[-1]]
    checks["unions"] = dict(ex.shapes.count)
    text = "\n".join([*lines, "</Item>", ex.shapes.section(), "</roblox>", ""])
    whole, text = text, re.sub(r'poses = "[^"]*"', "", text)       # packed numbers spell anything
    # a name of letters only can be a word of the engine or the game (Shadow in CastShadow): told, not refused
    part = {n: text.lower().count(n.lower()) for n in names if len(n) >= 5}
    checks["player_names_inside_words"] = sum(c for n, c in part.items() if n.isalpha())
    leaks = sum(c for n, c in part.items() if not n.isalpha())
    values = re.sub(r"<[^>]*>", "\n", text)
    if names:
        leaks += len(re.findall(r"(?<![^\W_])(?:" + "|".join(map(re.escape, names)) + r")(?![^\W_])", values))
    if ids:
        leaks += len(re.findall(r"(?<!\w)(?<!\d\.)(?:" + "|".join(map(str, ids)) + r")(?!\w)", values))
    checks["player_names_left"] = leaks
    if leaks:
        raise ValueError(f"{leaks} places still hold a player's name or account number; nothing was written")

    # the messages, the server stand-in, the project
    emptied(os.path.join(out, "generated"))
    _write(os.path.join(out, "generated", "game.rbxmx"), whole)
    talk, in_body = [], below(idx, idx.children_of(p.body)) if p.body else set()
    for a in order:
        if idx.obj[a][0] in messages.REMOTES | messages.LOCAL and a in real:
            parts = [clean(n or "?") for n in _names(idx, a)]
            talk.append((idx.obj[a][0], ".".join(parts), parts, len(_names(idx, p.body)) if a in in_body else 0))
    heard = messages.scan([t[:2] for t in talk], {s.path: s.text for s in got.values() if s.state in ("whole", "ours")})
    for m, t in zip(heard["messages"], talk):
        m["parts"], m["character"] = t[2], t[3]
    remote = standin.reachable(heard["messages"])
    server = os.path.join(out, "generated", "server")
    _write(os.path.join(server, "StandIn.server.luau"), standin.STAND_IN)
    _write(os.path.join(server, "Messages.luau"), standin.message_list(remote))
    if clips:
        _write(os.path.join(server, "Clips.server.luau"), PLAY_CLIPS)
    for s in stages:
        for f in glob.glob(place.path(s, "*.luau")):
            os.makedirs(os.path.join(server, s), exist_ok=True)
            shutil.copy(f, os.path.join(server, s))
    hand = os.path.join(out, "ours", "server", "Handlers.luau")
    first = standin.handlers(remote)
    if not os.path.isfile(hand):
        _write(hand, first)
    with open(hand, encoding="utf-8") as f:
        text = f.read()
    new = [m["path"] for m in remote if f"Handlers[{standin.lua(m['path'])}] =" in first
           and standin.lua(m["path"]) not in text]
    os.makedirs(os.path.join(out, "ours", "scripts"), exist_ok=True)
    if not os.path.isfile(project := os.path.join(out, "default.project.json")):
        _dump(project, {"name": f"rebuild-{place.id}", "tree": {"$path": "generated/game.rbxmx", "ServerScriptService": {
            "$className": "ServerScriptService", "Rebuild": {"$path": "generated/server"}, "Ours": {"$path": "ours/server"}}}})
    built = os.path.join(out, "place.rbxl")
    if os.path.isfile(built):       # a failed build must not leave an older place behind
        os.remove(built)
    r = subprocess.run([rojo, "build", out, "--output", built], capture_output=True, text=True, encoding="utf-8", errors="replace")
    checks["rojo"] = "built" if r.returncode == 0 else r.stderr.strip()[-600:]
    if r.returncode == 0:
        seen = checks["read_back"] = read_back(lune, built)
        checks["written_objects"] = sum(ex.wrote.values())
        ok = seen["objects"] >= sum(ex.wrote.values()) and not seen["uploaded"]
        if seen["uploaded"]:
            os.remove(built)            # nobody should open it by accident
    else:
        ok = False

    restored = {k: [{"path": f"{path(w['parent'])}.{clean(w['name'])}", "script": path(w["script"]), "how": clean(w.get("how") or w["why"])}
                    for w in back[k]] for k in ("restored", "missing")}
    states = Counter(s.state for s in got.values())
    uses = [u["way"] for m in heard["messages"] for u in m["uses"]]
    props = {k: v for k, v in ex.unmeasured.items() if k not in ("Folder", "DataModel")}
    counts = {"objects": sum(ex.wrote.values()), "scripts": len(got), **{f"scripts_{k}": states[k] for k in ("whole", "ours", "stub", "missing")},
              "scripts_run_as_client": sum(s.client for s in got.values()), "tags": side.count["tags"], "attributes": side.count["attributes"],
              "attributes_unread": sum(side.unread.values()), "restored": len(back["objects"]), "clips": len(clips), "assets": len(ex.assets), "values_unread": sum(ex.bad.values()),
              "classes_without_properties": len(props), "remotes": len(remote),
              "remotes_used_in_code": sum(bool(m["uses"]) for m in remote), "remote_uses_unresolved": len(heard["unresolved"])}
    limits = ["the server's own scripts never reach a client: every reply in ours/server is hand work",
              "the tree is that of a running client: what its scripts had made or changed by then is in it",
              "the avatar's own parts and the camera are left out; Studio gives its player a new character, and StandIn puts on it what the captured one had been given"]
    if not checks["properties"].get("layout"):
        limits.append("no property places for this client: only structure, names, attributes, tags and code are in")
    elif props:
        limits.append(f"{sum(props.values())} objects of {len(props)} classes keep Studio's default properties (see report.json)")
    for s in EXTRA_STAGES:
        if s not in stages:
            limits.append(f"nothing of the {s} stage is in: {left[s]}")
    soil_facts = place.evidence().get("terrain", {}).get("checks", {})
    if soil_facts.get("partial") and "terrain" in stages:
        limits.append(f"terrain is partial: {soil_facts.get('reason') or 'some of its cubes could not be read'}")
    if checks["player_names_inside_words"]:
        limits.append(f"a player's name, a plain word, stands {checks['player_names_inside_words']} times inside longer words and was "
                      "left there: look before you give this copy to anyone")
    if found["offset"] is None:
        limits.append("attributes and tags could not be located in this capture: none are in")
    if side.dropped:
        limits.append("attributes of the captured player that the game's own client code sets were left out, so a new player starts "
                      f"fresh: {', '.join(side.dropped)}")
    if side.unread:
        limits.append(f"attributes left out, type not decoded: {dict(side.unread)}")
    if not any("Enabled" in lay["classes"].get(c, {}) or "Disabled" in lay["classes"].get(c, {}) for c in ("LocalScript", "Script")):
        limits.append("whether a script was switched off is not known: all are on")
    if back["restored"]:
        limits.append(f"{len(back['objects'])} objects the game's code had destroyed after reading them are put back, tagged "
                      f"{removed.RESTORED} (see report.json)")
    if back["missing"]:
        limits.append(f"{len(back['missing'])} objects the code reads and then destroys could not be put back: "
                      + ", ".join(w["path"] for w in restored["missing"][:10]))
    if clips:
        limits.append(f"{len(clips)} animations Roblox does not serve play from the clips the client held, registered in the running "
                      "copy only: in Studio, not in a published place")
    if materials:
        limits.append(f"{len(materials)} material objects are left out ({', '.join(sorted({m['class'] for m in materials}))}; listed "
                      "in report.json): Studio would upload texture packs made from them to the signed-in account")
    if new:
        limits.append(f"{len(new)} messages have no handler in ours/server/Handlers.luau: {', '.join(new[:10])}")
    _dump(os.path.join(out, "scripts.json"), [{"path": s.path, "class": s.cls, "state": s.state, "reason": s.reason,
          "runs_as_client": s.client, "file": k} for s, k in zip((got[a] for a in mine), keys)])
    _dump(os.path.join(out, "messages.json"), heard)
    _dump(os.path.join(out, "report.json"), {
        "place": place.id, "ok": ok, "counts": counts, "checks": checks, "limits": limits,
        "classes": dict(ex.wrote.most_common()), "classes_without_properties": dict(Counter(props).most_common()),
        "values_unread": dict(ex.bad.most_common()), "attributes_unread": dict(side.unread), "moved": dict(p.moved),
        "left_out": {k: v for k, v in p.left_out.items() if v}, "services_not_in_a_place_file": p.other_services,
        "stubs": [f"{s.path}: {s.reason}" for s in got.values() if s.state == "stub"],
        "restored": restored["restored"], "not_restored": restored["missing"],
        "missing": [s.path for s in got.values() if s.state == "missing"], "message_ways": Counter(uses),
        "extra_files": [os.path.relpath(f, place.dir).replace(os.sep, "/") for s in EXTRA_STAGES for f, _ in grafts[s]],
        "messages_without_handler": new, "materials_left_out": materials, "assets": sorted(map(list, ex.assets))})
    return dict(ok=ok, counts=counts, checks={k: v for k, v in checks.items() if k != "attributes_and_tags"} | {
        "attributes_and_tags": found["checks"]}, limits=limits, files=[built, os.path.join(out, "report.json")])


def _clips(place) -> list[str]:
    """The recovered clips a copy needs: those Roblox refused, or all of them where it was not asked."""
    with open(place.path("motion", "animations.json"), encoding="utf-8") as f:
        missing = json.load(f)["missing"]
    files = sorted(glob.glob(place.path("motion", "clips", "*.luau")))
    return [f for f in files if missing is None or os.path.basename(f)[:-5] in missing]


def _played(clips: list[str]) -> list[ET.Element]:
    """The module that registers the clips, with one child each, and the client script that starts it."""
    def item(cls, name, source):
        e = ET.Element("Item", {"class": cls, "referent": f"clip_{name}"})
        values = ET.SubElement(e, "Properties")
        ET.SubElement(values, "string", name="Name").text = name
        ET.SubElement(values, "ProtectedString", name="Source").text = source
        return e
    with open(os.path.join(os.path.dirname(held.__file__), "clips.luau"), encoding="utf-8") as f:
        top = item("ModuleScript", "RebuildClips", f.read())
    for c in clips:
        with open(c, encoding="utf-8") as f:
            top.append(item("ModuleScript", os.path.basename(c)[:-5], f.read()))
    return [top, item("LocalScript", "RebuildClipsStart", 'require(script.Parent:WaitForChild("RebuildClips")).start()\n')]


def _player(idx) -> int | None:
    """The player this client belongs to: the only one whose PlayerGui is here."""
    found = {p for _a, (c, _n, p) in idx.obj.items() if c == "PlayerGui" and p in idx.obj}
    return found.pop() if len(found) == 1 else None


def _order(p) -> list[int]:
    """Every object that is written, in tree order."""
    out, todo = [], list(reversed(p.roots))
    while todo:
        a = todo.pop()
        out.append(a)
        todo += reversed(p.kids(a))
    return out


def _names(idx, a: int) -> list[str]:
    out = []
    while a in idx.obj and idx.obj[a][2] in idx.obj:            # the game itself has no place in a path
        out.append(idx.obj[a][1])
        a = idx.obj[a][2]
    return out[::-1]


def read_back(lune: str, built: str) -> dict:
    """What another reader finds in the built file."""
    run = built + ".luau"
    _write(run, READ_BACK)
    try:
        r = subprocess.run([lune, "run", run, built], capture_output=True, text=True, encoding="utf-8", errors="replace")
    finally:
        os.remove(run)
    if r.returncode:
        raise RuntimeError(f"the built place cannot be read back: {r.stderr.strip()[-400:]}")
    return json.loads(r.stdout)
