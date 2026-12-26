"""compare on a small made-up place: a faithful rebuild has no gap, and each fault put in on purpose is reported."""
from __future__ import annotations

import json
import os
import subprocess

import pytest

from reblox.compare import live, load, run, static

try:
    load.lune()
    LUNE = True
except RuntimeError:
    LUNE = False
needs_lune = pytest.mark.skipif(not LUNE, reason="lune reads the built place")

IDENTITY = [1, 0, 0, 0, 1, 0, 0, 0, 1]
PARTS = {  # name: class, position, size, colour
    "Floor": ("Part", (0, 0, 0), (100, 2, 100), (90, 90, 90)),
    "Spawn": ("SpawnLocation", (10, 1.5, 10), (6, 1, 6), (255, 255, 0)),
    "Wall": ("Part", (20, 6, 0), (2, 10, 20), (200, 10, 10)),
    "HumanoidRootPart": ("Part", (0, 4, 0), (2, 2, 1), (1, 2, 3)),
    "Torso": ("Part", (0, 4, 0), (2, 2, 1), (4, 5, 6)),
}
SOURCE = "local total = 0\nfor step = 1, 10 do\n\ttotal = total + step\nend\nreturn total\n"
ROWS = [  # id, parent, class, name
    (1, 0, "DataModel", "Game"), (2, 1, "Workspace", "Workspace"), (3, 2, "Part", "Floor"),
    (4, 2, "SpawnLocation", "Spawn"), (5, 2, "Part", "Wall"), (6, 2, "Model", "Rig"),
    (7, 6, "Part", "HumanoidRootPart"), (8, 6, "Part", "Torso"), (9, 7, "Motor6D", "RootJoint"),
    (10, 1, "ReplicatedStorage", "Shared"), (11, 10, "ModuleScript", "Sum"), (12, 1, "Players", "Players"),
    (13, 12, "Player", "SomebodyPrivate"), (14, 2, "Model", "SomebodyPrivate"), (15, 14, "Part", "Head"),
]


def captured(tmp_path):
    index = tmp_path / "index.json"
    index.write_text(json.dumps({"objects": [[i, c, n, p] for i, p, c, n in ROWS]}))
    parts = tmp_path / "parts.jsonl"
    rows = [{"id": 100, "parent": None, "class": "Model", "name": "Rig"}]
    for k, (name, (cls, at, size, colour)) in enumerate(PARTS.items()):
        rows.append({"id": k, "parent": 100 if name in ("HumanoidRootPart", "Torso") else None, "class": cls,
                     "name": name, "position": at, "rotation": IDENTITY, "size": size, "colour": colour,
                     "transparency": 0, "material": "Plastic"})
    parts.write_text("\n".join(map(json.dumps, rows)))
    scripts = tmp_path / "scripts"
    (scripts / "whole").mkdir(parents=True)
    (scripts / "whole" / "Sum.luau").write_text("-- Shared.Sum\n\n" + SOURCE)
    (scripts / "containers.jsonl").write_text(json.dumps(
        {"script": "ReplicatedStorage.Sum", "class": "ModuleScript", "bytecode": "a", "file": "whole/Sum.luau"}))
    return dict(index=str(index), parts=str(parts), scripts=str(scripts))


def item(cls, name, props="", inner="", ref=""):
    return (f'<Item class="{cls}" referent="{ref or name}"><Properties><string name="Name">{name}</string>'
            f"{props}</Properties>{inner}</Item>")


def part(name, at=None, colour=None, transparency=0, inner=""):
    cls, p, size, c = PARTS[name]
    at, c = at or p, colour or c
    cf = "".join(f"<{k}>{v}</{k}>" for k, v in zip("XYZ", at))
    cf += "".join(f"<R{i // 3}{i % 3}>{v}</R{i // 3}{i % 3}>" for i, v in enumerate(IDENTITY))
    wide = "".join(f"<{k}>{v}</{k}>" for k, v in zip("XYZ", size))
    return item(cls, name, f'<CoordinateFrame name="CFrame">{cf}</CoordinateFrame><Vector3 name="size">{wide}'
                f'</Vector3><Color3uint8 name="Color3uint8">{0xFF000000 | c[0] << 16 | c[1] << 8 | c[2]}</Color3uint8>'
                f'<token name="Material">256</token><float name="Transparency">{transparency}</float>', inner)


def build(tmp_path, floor=True, linked=True, script=SOURCE, wall=None, colour=None, floor_transparency=0):
    motor = item("Motor6D", "RootJoint", '<Ref name="Part0">HumanoidRootPart</Ref>'
                 + ('<Ref name="Part1">Torso</Ref>' if linked else '<Ref name="Part1">null</Ref>'))
    world = (part("Floor", transparency=floor_transparency) if floor else "") + part("Spawn") \
        + part("Wall", at=wall, colour=colour) \
        + item("Model", "Rig", inner=part("HumanoidRootPart", inner=motor) + part("Torso"))
    shared = item("ModuleScript", "Sum", f'<ProtectedString name="Source">{script}</ProtectedString>') if script else ""
    path = tmp_path / "built.rbxlx"
    path.write_text('<roblox version="4">' + item("Workspace", "Workspace", inner=world)
                    + item("ReplicatedStorage", "ReplicatedStorage", inner=shared) + "</roblox>")
    return str(path)


def report(tmp_path, **fault):
    return run.compare(build(tmp_path, **fault), **captured(tmp_path))


@needs_lune
def test_a_faithful_rebuild_has_no_gap(tmp_path):
    r = report(tmp_path)
    assert r["gaps"] == []
    checks = r["checks"]
    assert checks["objects"]["right"] == checks["objects"]["captured"] > 5
    assert checks["parts"]["right"] == len(PARTS)
    assert checks["scripts"]["whole"] == 1 and checks["joints"]["unknown"] == 1 and checks["ground"]["right"] == 1
    assert checks["run"]["unknown"] == 1 and checks["assets"]["right"] == 0
    assert "SomebodyPrivate" not in json.dumps(r)


@needs_lune
@pytest.mark.parametrize("fault, kind, check", [
    (dict(floor=False), "parts_missing", "parts"),
    (dict(floor_transparency=1), "ground", "parts"),
    (dict(linked=False), "joints", "joints"),
    (dict(script=""), "scripts", "scripts"),
    (dict(script="return nil\n"), "scripts", "scripts"),
    (dict(wall=(23, 6, 0)), "parts_position", "parts"),
    (dict(colour=(10, 200, 10)), "parts_colour", "parts"),
])
def test_each_fault_is_reported(tmp_path, fault, kind, check):
    r = report(tmp_path, **fault)
    assert kind in [g["kind"] for g in r["gaps"]]
    assert r["checks"][check]["wrong"] >= 1


@needs_lune
def test_removed_ground_is_noticed_under_the_spawn(tmp_path):
    files = captured(tmp_path)
    placed = load.parts_rows(files["parts"])
    point = [("spawn", (0, 1.5, 0))]
    there, _ = run.ground(point, placed, load.read_place(build(tmp_path)))
    gone, gaps = run.ground(point, placed, load.read_place(build(tmp_path, floor=False)))
    assert there["right"] == 1 and gone["wrong"] == 1 and gaps[0]["kind"] == "ground"


def test_without_the_terrain_package_ground_is_unknown_not_good():
    got, gaps = run.ground([], [], [])
    assert got["right"] == 0 and gaps == []


def test_gaps_come_worst_first():
    gaps = [static.gap("parts_colour", 9, 10, "c"), static.gap("ground", 1, 100, "g"), static.gap("scripts", 1, 2, "s")]
    assert [g["kind"] for g in static.order(gaps)] == ["ground", "scripts", "parts_colour"]


def test_errors_are_grouped_by_script_and_cause():
    got = live.grouped([["MessageError", "ReplicatedStorage.A:3: no member 5"],
                        ["MessageError", "ReplicatedStorage.A:3: no member 7"], ["MessageWarning", "slow"]])
    assert [(g["script"], g["count"]) for g in got] == [("ReplicatedStorage.A", 2), ("", 1)]


def test_judging_a_run():
    got = {"marked": 2, "server": {"log": [["MessageError", "S.a:1: boom"]], "scripts": 2, "started": [[1, "S.a"]],
                      "ground": ["ground", "none"], "remotes": {"events": 2, "unhandled": {"R.Fire": 3}}},
           "client": {"log": [], "character": {"fell": 40.0, "floor": "Air", "below": False, "anchored": False},
                      "sounds": {"asked": 2, "loaded": 1, "failed": ["x"]}, "screens": [["Hud", True]],
                      "animations": {"rigs": 1, "tried": 2, "tried_moving": 1, "tried_still": ["a"]}},
           "assets": {"sound": {"of": 2, "asked": 2, "loaded": 1, "failed": ["7"]}}}
    checks, gaps = live.judge(got, ["spawn A", "spawn B"])
    assert checks["run_ground"]["wrong"] == 1 and checks["run_character"]["wrong"] == 1
    assert checks["run_animations"]["wrong"] == 1 and checks["run_remotes"]["wrong"] == 1
    assert {"ground", "running", "sounds", "animations", "assets"} <= {g["kind"] for g in gaps}


@needs_lune
def test_the_command_writes_the_report_and_the_record(tmp_path, capsys):
    import argparse
    import shutil

    from reblox.compare import cli
    from reblox.project.model import Project

    files = captured(tmp_path)
    project = Project(str(tmp_path / "project"))
    place = project.add(7)
    for name, to in (("index", ("engine", "index.json")), ("parts", ("map", "parts.jsonl"))):
        target = tmp_path / "project" / "places" / "7" / to[0]
        target.mkdir(parents=True)
        shutil.copy(files[name], target / to[1])
    shutil.copytree(files["scripts"], place.path("scripts"))
    (tmp_path / "project" / "rebuild" / "7").mkdir(parents=True)
    shutil.copy(build(tmp_path, linked=False), tmp_path / "project" / "rebuild" / "7" / "place.rbxlx")

    parser = argparse.ArgumentParser()
    cli.register(parser.add_subparsers())
    args = parser.parse_args(["compare", "--project", project.dir, "--no-studio"])
    assert args.func(args) == 0
    saved = json.loads((tmp_path / "project" / "rebuild" / "7" / "compare.json").read_text())
    assert [g["kind"] for g in saved["gaps"]] == ["joints"]
    assert place.evidence()["compare"]["counts"]["joints"]["wrong"] == 1
    assert "gaps, worst first" in capsys.readouterr().out


def test_rig_faults_the_capture_has_too_are_not_the_rebuilds():
    nodes = [load.Node(1, "Workspace", "Workspace", ("Workspace",)),
             load.Node(2, "Motor6D", "Loose", ("Workspace", "Loose"), {"part0": 0, "part1": 0})]
    known = [{"problem": "joint_unconnected", "class": "Motor6D", "name": "Loose"}] * 2
    assert run.rigs(nodes, known)[0]["wrong"] == 0
    assert run.rigs(nodes, [])[0]["wrong"] == 2
    assert run.rigs(nodes, None)[0]["unknown"] == 2


def test_only_the_game_s_own_tree_is_compared(tmp_path):
    rows = [(1, 0, "DataModel", "Game"), (2, 1, "Workspace", "Workspace"), (3, 2, "Part", "Floor"),
            (4, 2, "Part", "Wall"), (5, 1, "CorePackages", "CorePackages"), (6, 5, "Folder", "Workspace"),
            (7, 6, "ModuleScript", "TheApps"), (8, 0, "DataModel", "Ugc"), (9, 8, "Workspace", "Workspace"),
            (10, 9, "Part", "TheAppsOwn"), (11, 0, "Folder", "Loose"), (12, 11, "Part", "Freed")]
    index = tmp_path / "index.json"
    index.write_text(json.dumps({"objects": [[i, c, n, p] for i, p, c, n in rows]}))
    game, outside = load.game_objects(load.index_nodes(str(index)))
    assert sorted(n.name for n in game) == ["Floor", "Wall"] and outside == len(rows) - 2


def test_a_sampled_value_is_wrong_only_when_no_object_of_that_path_holds_it():
    part = lambda i, size: load.Node(i, "Part", "Wall", ("Workspace", "Wall"), {"x": {"Size": size}})
    sample = [(part(1, None), {"Size": [1, 1, 1]}), (part(2, None), {"Size": [2, 2, 2]})]
    assert run.properties(sample, [part(3, [2, 2, 2]), part(4, [1, 1, 1])])[0]["wrong"] == 0
    assert run.properties(sample, [part(3, [1, 1, 1]), part(4, [5, 5, 5])])[0]["wrong"] == 1


def test_terrain_is_compared_cell_by_cell():
    import numpy as np

    from reblox.compare import run, static
    from reblox.compare.load import Node
    from reblox.terrain.smoothgrid import MATERIALS, encode
    from reblox.terrain.voxels import Voxels

    def cells(n):
        v, m = Voxels(32, MATERIALS), np.zeros((32, 32, 32), np.uint8)
        m[:n, 0, 0] = 1
        v.cubes[0, 0, 0] = (m, np.where(m, 255, 0).astype(np.uint8), np.zeros_like(m))
        return v

    data = encode(cells(5))
    built = [Node(1, "Terrain", "Terrain", ("Workspace", "Terrain"), {"grid": len(data), "cells": data.hex()})]
    now = run._built_voxels(built)
    assert static.terrain(True, 1, built, was=cells(5), now=now)[0]["right"] == 5
    less = static.terrain(True, 1, built, was=cells(8), now=now)
    assert (less[0]["right"], less[0]["wrong"], less[1][0]["kind"]) == (5, 3, "terrain")
    assert static.terrain(True, 0, built, empty=True)[0]["wrong"] == 1
    assert static.terrain(True, 0, [], empty=True)[0]["right"] == 1
    assert static.terrain(True, 0, [])[0]["right"] == 0


def test_values_json_cannot_hold_compare_as_words():
    same = run._same
    assert same(float("inf"), "inf") and same([1.0, float("-inf")], [1.0, "-inf"]) and same(float("nan"), "nan")
    assert not same(float("inf"), "-inf") and not same(1.0, "inf") and same(100000.0, 100001.0)


def test_what_the_probe_did_not_look_at_is_unknown():
    client = {"log": [], "log_dropped": 7, "sounds": {"asked": 150, "of": 200, "loaded": 140, "failed": []},
              "animations": {"rigs": 9, "playing_of": 70, "playing": 60, "moving": 55, "tried_of": 40, "tried": 25,
                             "tried_moving": 25}}
    checks, _ = live.judge({"server": {}, "client": client}, [])
    assert checks["run_log"]["unknown"] == 7
    assert [checks["run_sounds"][k] for k in ("captured", "right", "wrong", "unknown")] == [200, 140, 10, 50]
    assert [checks["run_animations"][k] for k in ("captured", "right", "wrong", "unknown")] == [110, 80, 5, 25]


def test_each_rebuilt_script_answers_for_one_captured_script():
    text = "local value = 1\nlocal other = 2\nprint(value + other)"
    rows = [{"path": f"Workspace.M{i}.Script", "cls": "Script", "text": text} for i in range(3)]
    built = [load.Node(1, "Script", "Script", ("Workspace", "M1", "Script"), {"source": text})]
    got, _ = static.scripts(rows, built)
    assert (got["right"], got["wrong"]) == (1, 2) and "Workspace.M1.Script" not in got["examples"]


def test_a_running_client_s_copy_of_a_script_is_not_counted_twice():
    text = "local value = 1\nprint(value)"
    paths = ["StarterGui.Hud.Show", "Players.X.PlayerGui.Hud.Show", "StarterPlayer.StarterCharacterScripts.Show",
             "Workspace.Somebody.Show"]
    rows = [{"path": p, "cls": "LocalScript", "text": text} for p in paths]
    built = [load.Node(i, "LocalScript", "Show", tuple(p.split(".")), {"source": text})
             for i, p in enumerate(paths[0:3:2])]
    got, _ = static.scripts(rows, built, {"Somebody"})
    assert (got["captured"], got["right"], got["wrong"]) == (2, 2, 0)


def test_recovered_scripts_without_a_name_count_as_unknown(tmp_path):
    rows = [{"script": "Workspace.A", "bytecode": "a"}] + [{"script": f"unnamed.{i}", "bytecode": str(i)} for i in "12"]
    (tmp_path / "containers.jsonl").write_text("\n".join(map(json.dumps, rows)))
    assert load.unnamed_scripts(str(tmp_path)) == 2
    got, _ = static.scripts(load.script_rows(str(tmp_path)), [], unnamed=2)
    assert (got["captured"], got["unknown"], got["unnamed"]) == (3, 2, 2)


def test_an_object_found_only_under_another_service_is_a_gap():
    at = lambda i, *path: load.Node(i, "Part", "Door", path)
    got, gaps = static.objects([at(1, "Workspace", "Map", "Door")], [at(2, "ServerStorage", "Junk", "Door")])
    assert got["elsewhere"] == 1 and [g["kind"] for g in gaps] == ["objects"]
    assert static.objects([at(1, "Workspace", "Map", "Door")], [at(2, "Workspace", "Door")])[1] == []


def test_clones_count_once_and_unseen_animations_are_unknown():
    started = [[1, "Workspace.N1.AI"], [1, "Workspace.N2.AI"], [1, "Workspace.N3.AI"]]
    got = {"marked": 3, "server": {"started": started, "log_own_count": 2}, "client": {
        "started": started[:1], "animations": {"rigs": 1, "playing_of": 3, "playing": 3, "moving": 1, "unsure": 2}}}
    checks, gaps = live.judge(got, [])
    assert checks["run_scripts"]["right"] == 1 and checks["run_log"]["roblox_own"] == 2
    assert [checks["run_animations"][k] for k in ("right", "wrong", "unknown")] == [1, 0, 2]
    assert gaps == []


def command(tmp_path, monkeypatch, *extra, checks=None):
    """`compare` on an empty project, the comparison itself replaced; (exit code, place, what it was given)."""
    import argparse

    from reblox.compare import cli
    from reblox.project.model import Project

    project = Project(str(tmp_path / "project"))
    place = project.add(7)
    os.makedirs(place.dir, exist_ok=True)
    if not os.path.isfile(place.capture):
        with open(place.capture, "wb") as f:
            f.write(b"one")
    given = {}

    def fake(built, **kw):
        given.update(kw)
        zero = dict(captured=1, rebuilt=1, right=1, wrong=0, unknown=0)
        return {"built": built, "checks": {"parts": zero, **(checks or {})}, "gaps": [], "limits": []}

    monkeypatch.setattr(run, "compare", fake)
    parser = argparse.ArgumentParser()
    cli.register(parser.add_subparsers())
    args = parser.parse_args(["compare", "--project", project.dir, *extra])
    return args.func(args), place, given


def test_a_run_that_did_not_happen_is_not_ok(tmp_path, monkeypatch):
    failed = {"run": static.unknown("the place was not run: RuntimeError: no Studio", 1)}
    code, place, _ = command(tmp_path, monkeypatch, "--built", "b.rbxl", checks=failed)
    record = place.evidence()["compare"]
    assert code == 1 and not record["ok"] and "no Studio" in record["checks"]["reason"]


@pytest.mark.parametrize("ok, replaced", [(True, True), (False, False)])
def test_a_stale_or_failed_rebuild_is_not_compared(tmp_path, monkeypatch, ok, replaced):
    code, place, _ = command(tmp_path, monkeypatch, "--built", "b.rbxl", "--no-studio")
    place.record("rebuild", ok=ok)
    if replaced:
        with open(place.capture, "wb") as f:
            f.write(b"another")
    os.makedirs(place.rebuild, exist_ok=True)
    with open(os.path.join(place.rebuild, "place.rbxl"), "wb") as f:
        f.write(b"old")
    code, place, given = command(tmp_path, monkeypatch, "--no-studio")
    assert code == 1 and given == {} and not place.evidence()["compare"]["ok"]


def test_a_compare_that_fails_does_not_keep_the_older_ok(tmp_path, monkeypatch):
    code, place, _ = command(tmp_path, monkeypatch, "--built", "b.rbxl", "--no-studio")
    assert code == 0 and place.done("compare")

    def boom(*_a, **_k):
        raise subprocess.TimeoutExpired("lune", 1)

    monkeypatch.setattr(run, "compare", boom)
    import argparse

    from reblox.compare import cli
    parser = argparse.ArgumentParser()
    cli.register(parser.add_subparsers())
    args = parser.parse_args(["compare", "--project", str(tmp_path / "project"), "--built", "b.rbxl", "--no-studio"])
    assert args.func(args) == 1 and not place.done("compare")


def test_an_unusable_property_layout_is_not_used(tmp_path, monkeypatch):
    _, place, _ = command(tmp_path, monkeypatch, "--built", "b.rbxl", "--no-studio")
    os.makedirs(tmp_path / "project" / "properties")
    (tmp_path / "project" / "properties" / "layout.json").write_text(json.dumps({"classes": {"Part": {}}}))
    place.record("properties", ok=True)
    assert command(tmp_path, monkeypatch, "--built", "b.rbxl", "--no-studio")[2]["layout"]
    with open(place.capture, "wb") as f:
        f.write(b"another")
    assert command(tmp_path, monkeypatch, "--built", "b.rbxl", "--no-studio")[2]["layout"] is None


# A made-up game for probe.luau: an idle that plays, an animation that does not download, a full log.
MOCK = r"""
local luau, serde = require("@lune/luau"), require("@lune/serde")
local fs, process = require("@lune/fs"), require("@lune/process")
local clock, frame = 0, 0
local function make(class, name, more)
	local i = { ClassName = class, Name = name, kids = {} }
	for k, v in more or {} do i[k] = v end
	function i:IsA(c) return c == class or c == "LuaSourceContainer" and class == "Script" end
	function i:GetFullName() return name end
	function i:GetDescendants()
		local out = {}
		local function walk(x) for _, k in x.kids do table.insert(out, k) walk(k) end end
		walk(self)
		return out
	end
	function i:FindFirstChild() return nil end
	function i:FindFirstChildWhichIsA() return nil end
	function i:IsDescendantOf() return true end
	function i:GetAttribute() return self.id end
	return i
end
local function add(to, child) table.insert(to.kids, child) child.Parent = to return child end

local playing = {}
local function track(id, length)
	local t = { Length = length, Animation = { AnimationId = id } }
	function t:Play() table.insert(playing, self) end
	function t:Stop() local at = table.find(playing, self) if at then table.remove(playing, at) end end
	return t
end
local workspace = make("Workspace", "Workspace")
local rig = add(workspace, make("Model", "Rig"))
local animator = add(add(rig, make("Humanoid", "Humanoid")), make("Animator", "Animator", {
	GetPlayingAnimationTracks = function() return table.clone(playing) end,
	LoadAnimation = function(_, x) return track(x.AnimationId, if x.Name == "Broken" then 0 else 1) end,
}))
add(rig, setmetatable(make("Motor6D", "Root"), { __index = function(_, k)
	if k ~= "Transform" then return nil end
	for _, t in playing do
		if t.Length > 0 then frame += 1 break end
	end
	local at = frame
	return { GetComponents = function() return at, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0 end }
end }))
for _, name in { "Idle", "Broken", "Good" } do
	add(rig, make("Animation", name, { AnimationId = name }))
end
track("Idle", 1):Play()
add(workspace, make("Script", "One", { id = 1 }))
add(workspace, make("Script", "Copy", { id = 1 }))

local history = {}
local function say(kind, message) table.insert(history, { messageType = { Name = kind }, message = message }) end
for _ = 1, 500 do say("MessageWarning", "slow") end
say("MessageError", "Workspace.One:1: boom")
say("MessageError", "CorePackages.Packages.Thing:12: boom")

local services = {
	HttpService = { JSONEncode = function(_, v) return serde.encode("json", v) end },
	CollectionService = { HasTag = function() return true end },
	LogService = { GetLogHistory = function() return history end },
	Players = make("Players", "Players", { LocalPlayer = {
		WaitForChild = function() return make("PlayerGui", "PlayerGui", { GetChildren = function() return {} end }) end,
	} }),
	Workspace = workspace,
}
local game = {}
function game:GetService(name) return services[name] or make(name, name) end
local env = { game = game, workspace = workspace, Enum = { AnimationPriority = { Action4 = 1 } },
	task = { wait = function(t) clock += t or 0.03 end }, os = { clock = function() return clock end } }
local chunk = luau.load(fs.readFile(process.args[1]), { environment = env, injectGlobals = true })
print(chunk())
"""


@needs_lune
def test_the_probe_in_a_made_up_game(tmp_path):
    (tmp_path / "mock.luau").write_text(MOCK)
    (tmp_path / "probe.luau").write_text(live.probe_code("client", []))
    r = subprocess.run([load.lune(), "run", str(tmp_path / "mock.luau"), str(tmp_path / "probe.luau")],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    got = live.answer([r.stdout])
    # warnings have a cap of their own, and Roblox's own errors are not the game's
    assert ["MessageError", "Workspace.One:1: boom"] in got["log"] and len(got["log"]) == 401
    assert got["log_own_count"] == 1 and got["log_dropped"] == 100
    assert [i for i, _ in got["started"]] == [1, 1]
    anim = got["animations"]
    assert (anim["tried"], anim["tried_moving"]) == (3, 2) and "Broken did not load" in anim["tried_still"][0]


@needs_lune
def test_the_copy_numbers_its_scripts(tmp_path):
    place = build(tmp_path)
    assert live.instrumented(place, str(tmp_path / "copy.rbxl"), "t") == 1
    got = load.read_place(str(tmp_path / "copy.rbxl"), {"ModuleScript": ["Archivable"]})
    source = next(n.props["source"] for n in got if n.cls == "ModuleScript")
    assert source.startswith('game:GetService("CollectionService"):AddTag(script,"ReaStarted");')
    (tmp_path / "id.luau").write_text(
        'local roblox, fs, process = require("@lune/roblox"), require("@lune/fs"), require("@lune/process")\n'
        'for _, i in roblox.deserializePlace(fs.readFile(process.args[1])):GetDescendants() do\n'
        '\tif i:IsA("LuaSourceContainer") then print(i:GetAttribute("ReaScript")) end\nend\n')
    r = subprocess.run([load.lune(), "run", str(tmp_path / "id.luau"), str(tmp_path / "copy.rbxl")],
                       capture_output=True, text=True, timeout=60)
    assert r.stdout.split() == ["1"], r.stderr
