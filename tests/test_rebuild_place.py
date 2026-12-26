"""The parts of `rebuild` on made-up data: side tables, what goes where, scripts, messages, the server stand-in."""
import json
import struct
import subprocess
import xml.etree.ElementTree as ET

import pytest

from reblox.check import find_lune
from reblox.rebuild import build, code, extras, messages, plan, standin
from reblox.worldmap.instances import Exporter, Index
from synth.engine import HeapSource
from synth.engine import HEAP

lune = pytest.mark.skipif(not find_lune(), reason="needs lune")


class Memory(HeapSource):
    def put(self, data: bytes) -> int:
        self.heap += b"\0" * (-len(self.heap) % 16)
        at = HEAP + len(self.heap)
        self.heap += data
        return at

    def text(self, s: str) -> bytes:
        b = s.encode()
        if len(b) < 16:
            return b.ljust(16, b"\0") + struct.pack("<QQ", len(b), 15)
        return struct.pack("<QQQQ", self.put(b + b"\0"), 0, len(b), len(b))

    def side(self, attributes: dict, tags: list[str], hashed: bool) -> int:
        """An object with a side table at 0x48: tags under key 4, attributes under key 6."""
        rows = b""
        for name, (kind, value) in attributes.items():
            kind = self.put(struct.pack("<QQ", 0, self.put(self.text(kind))))
            rows += (struct.pack("<QQQ", self.put(self.text(name)), kind, 0) + value).ljust(extras.ENTRY, b"\0")
        at, n = self.put(rows), len(attributes)
        table = struct.pack("<QIIQQQQ", 1, n, n, 0, 0, 0, at) if hashed else struct.pack("<QQII", 0, at, n, n) + b"\0" * 32
        pairs = struct.pack("<QQQQ", self.put(self.text("\0".join(tags))), 4, self.put(table), 6)
        rows = self.put(pairs)
        head = self.put(struct.pack("<QQQ", rows, rows + 32, rows + 32))
        return self.put((b"\0" * 0x48 + struct.pack("<Q", head)).ljust(0x200, b"\0"))


def side_world():
    m = Memory()
    m.put(b"\0" * 64)
    objects = [m.side({"Speed": ("double", struct.pack("<d", 10 + i)), "Open": ("bool", b"\1"),
                       "Label": ("string", m.text("a longer text than fits inside")), "Odd": ("Secret", b"")},
                      ["Door", "Lamp", "Trap"], hashed=i % 2 == 1) for i in range(6)]
    return m, objects


SOURCE = 'x:SetAttribute("Speed", 1) y:GetAttribute("Open") z:GetAttribute("Label") a:HasTag("Door") ' \
         'C:GetTagged("Lamp") C:GetInstanceAddedSignal("Trap")'


def test_attributes_and_tags_are_found_by_the_words_the_code_uses():
    m, objects = side_world()
    found = extras.find(m, objects, *extras.words([SOURCE]))
    assert (found["offset"], found["tag_key"], found["attribute_key"]) == (0x48, 4, 6)
    e = extras.Extras(m, found, lambda s: s.replace("longer", "short"), {11})
    tags, attributes = e.read(objects[0])
    assert tags == ["Door", "Lamp", "Trap"] and attributes["Speed"] == b"\x06" + struct.pack("<d", 10)
    assert b"short text" in attributes["Label"] and "Odd" not in attributes and e.unread == {"Secret": 1}
    assert e.read(objects[1])[1]["Speed"] == b"\x06" + struct.pack("<d", 1)     # a player's account number


def test_what_the_client_marked_on_its_player_does_not_start_a_new_one():
    past = extras.set_by_client(['local me = game:GetService("Players").LocalPlayer\nme:SetAttribute("SeenIntro", true)',
                                 'game.Players.LocalPlayer:SetAttribute("Speed", 1)\nlocal door = x\ndoor:SetAttribute("Open", true)'])
    assert past == {"SeenIntro", "Speed"}
    m, objects = side_world()
    e = extras.Extras(m, extras.find(m, objects, *extras.words([SOURCE])))
    whole, fresh = e.xml(objects[0]), e.xml(objects[0], without=past)
    assert whole != fresh and whole[0] == fresh[0] and e.dropped == ["Speed"] and e.count["attributes"] == 3 + 2


def test_without_proof_attributes_stay_unread():
    m, objects = side_world()
    found = extras.find(m, objects, {"Nothing"}, {"Else"})
    assert found["offset"] is None and extras.Extras(m, found).xml(objects[0]) == []


@lune
def test_another_reader_reads_attributes_and_tags(tmp_path):
    m, objects = side_world()
    e = extras.Extras(m, extras.find(m, objects, *extras.words([SOURCE])))
    f, run = tmp_path / "a.rbxmx", tmp_path / "r.luau"
    f.write_text('<roblox version="4"><Item class="Folder" referent="R1"><Properties>' + "".join(e.xml(objects[0]))
                 + "</Properties></Item></roblox>")
    run.write_text('local r, fs, s, p = require("@lune/roblox"), require("@lune/fs"), require("@lune/serde"), require("@lune/process")\n'
                   'local o = r.deserializeModel(fs.readFile(p.args[1]))[1]\n'
                   'print(s.encode("json", { o:GetAttributes(), o:GetTags() }))')
    p = subprocess.run([find_lune(), "run", str(run), str(f)], capture_output=True, text=True)
    attributes, tags = json.loads(p.stdout)
    assert attributes == {"Speed": 10, "Open": True, "Label": "a longer text than fits inside"}
    assert sorted(tags) == ["Door", "Lamp", "Trap"]


def tree():
    rows = [("DataModel", "Game", 0), ("Workspace", "Workspace", 1), ("Players", "Players", 1), ("StarterGui", "StarterGui", 1),
            ("StarterPlayer", "StarterPlayer", 1), ("CoreGui", "CoreGui", 1), ("ScreenGui", "Fps", 6),           # 1-7
            ("Player", "Some_One", 3), ("PlayerGui", "PlayerGui", 8), ("ScreenGui", "Hud", 9), ("LocalScript", "Main", 10),
            ("PlayerScripts", "PlayerScripts", 8), ("ModuleScript", "PlayerModule", 12), ("LocalScript", "Mine", 12),   # 8-14
            ("Folder", "leaderstats", 8), ("Player", "Other", 3), ("Model", "Some_One", 2), ("Part", "Head", 17),
            ("LocalScript", "Walk", 17), ("LocalScript", "Empty", 17), ("Model", "Other", 2), ("Camera", "Camera", 2),
            ("Part", "Floor", 2)]
    at = lambda i: 0x10000 * i
    return Index({at(i): (c, n, at(p)) for i, (c, n, p) in enumerate(rows, 1)}), at


def test_what_a_player_got_goes_back_to_where_it_was_copied_from():
    idx, at = tree()
    p = plan.Plan(idx, at(1), lambda a: a != at(20))
    names = lambda a: [idx.obj[k][1] for k in p.kids(a)]
    under = lambda a, name: next(k for k in p.kids(a) if idx.obj[k][1] == name)
    assert names(at(2)) == ["Floor"] and names(at(4)) == ["Hud"]
    assert names(under(at(5), "StarterPlayerScripts")) == ["PlayerModule", "Mine"]
    assert names(under(at(5), "StarterCharacterScripts")) == ["Walk"]
    storage = next(r for r in p.roots if idx.obj[r][0] == "ServerStorage")
    held = under(storage, "CapturedPlayer")
    assert names(held) == ["leaderstats"] and p.source_of[held] == at(8)
    assert p.left_out["other players"] == 1 and p.other_services == {"CoreGui": 1}
    assert at(18) not in p.inside and at(11) in p.inside


def test_robloxs_own_player_scripts_can_be_left_to_studio():
    idx, at = tree()
    p = plan.Plan(idx, at(1), roblox_scripts=False)
    assert at(13) not in p.inside and at(14) in p.inside


def test_equal_paths_get_their_own_files():
    assert code.file_names(["A.B", "A.B", "A.b", "A.c?"]) == ["A/B.luau", "A/B_2.luau", "A/b_3.luau", "A/c_.luau"]
    assert code.file_names(["A.B_2", "A.B", "A.B"]) == ["A/B_2.luau", "A/B.luau", "A/B_3.luau"]


@lune
def test_scripts_are_taken_replaced_or_stubbed(tmp_path):
    own, src = tmp_path / "own", tmp_path / "src"
    own.mkdir(), src.mkdir()
    for name, text in {"good": "return 1", "bad": "local = 1", "long": "--" + "x" * code.LIMIT + "\n  return 2",
                       "huge": "return '" + "x" * code.LIMIT + "'"}.items():
        (src / name).write_text(text)
    (own / "e.luau").write_text("return 'mine'")
    files = {n: str(src / n) for n in ("good", "bad", "long", "huge")}
    got = code.collect([(1, "A", "ModuleScript", "a.luau"), (2, "B", "Script", "b.luau"), (3, "C", "LocalScript", "c.luau"),
                        (4, "D", "ModuleScript", "d.luau"), (5, "E", "ModuleScript", "e.luau"),
                        (6, "F", "Script", "f.luau"), (7, "G", "ModuleScript", "g.luau")],
                       {1: "good", 2: "good", 3: "bad", 4: "long", 5: "bad", 7: "huge"}, files, str(own), find_lune())
    assert [got[i].state for i in range(1, 8)] == ["whole", "whole", "stub", "whole", "ours", "missing", "stub"]
    assert got[2].client and not got[6].client and got[4].text == "return 2\n"
    assert "line 1" in got[3].reason and "error(" in got[3].text and "OURS" in got[3].text
    assert "error(" not in got[6].text                      # a server script nobody can recover is no error


CLIENT = '''local v1 = game.ReplicatedStorage
local v2 = v1.Remotes.Hit
v2:FireServer(target, 5, {a = 1}, "x, y", v3 == 2)
local reply = v1:WaitForChild("Ask"):InvokeServer()
v1.Remotes.Say.OnClientEvent:Connect(function(text, p2)
end)
script.Go:FireServer()
signal:FireServer(1)
''' + "local " + "a" * 5000 + " = 1\n"


def heard():
    objects = [("RemoteEvent", "ReplicatedStorage.Remotes.Hit"), ("RemoteFunction", "ReplicatedStorage.Ask"),
               ("RemoteEvent", "ReplicatedStorage.Remotes.Say"), ("RemoteEvent", "ReplicatedStorage.Main.Go"),
               ("RemoteEvent", "ReplicatedStorage.Else.Go"), ("BindableEvent", "ReplicatedStorage.Hit")]
    got = messages.scan(objects, {"ReplicatedStorage.Main": CLIENT})
    for m in got["messages"]:
        m["parts"] = m["path"].split(".")
    return got


def test_messages_are_listed_with_direction_and_arguments():
    hit, ask, say, go, other, bindable = heard()["messages"]
    assert messages.shapes(hit, "client to server") == ["(target, number, table, string, boolean)"]
    assert ask["uses"][0]["way"] == "client to server, answered" and ask["uses"][0]["shape"] == []
    assert messages.shapes(say, "server to client") == ["(text, p2)"]
    assert go["uses"] and not other["uses"] and not bindable["uses"]        # script.Go is the script's own
    assert [u["receiver"] for u in heard()["unresolved"]] == ["signal"]


@lune
def test_written_luau_compiles():
    m = standin.reachable(heard()["messages"])
    text = standin.handlers(m)
    assert text.count("= function(player, ...)") == 3 and "Handlers[\"ReplicatedStorage.Remotes.Say\"]" not in text
    assert code.compile_errors(find_lune(), {"handlers": text, "list": standin.message_list(m), "server": standin.STAND_IN,
                                             "stub": code.stub('A."B', "no\nreason")}) == {}


def test_player_names_and_numbers_leave_every_text():
    clean = build.cleaner({"Some_One"}, {123456789})
    assert clean("Stats_Some_One 123456789 1234567890") == "Stats_Player1 1 1234567890"


def test_referents_of_a_grafted_file_are_its_own(tmp_path):
    f = tmp_path / "t.rbxmx"
    f.write_text('<roblox><Item class="Part" referent="1"><Properties><Ref name="A">1</Ref><Ref name="B">null</Ref>'
                 '</Properties></Item></roblox>')
    [item] = build.graft(str(f), "t0_")
    assert item.get("referent") == "t0_1" and [r.text for r in item.iter("Ref")] == ["t0_1", "null"]


@pytest.mark.skipif(not (find_lune() and build.find_rojo()), reason="needs lune and rojo")
@pytest.mark.parametrize("without, left", [(build.UPLOADED, 0), ((), 2)])
def test_a_built_place_holds_nothing_studio_would_upload(tmp_path, without, left):
    rows = [("DataModel", "Game", 0), ("Workspace", "Workspace", 1), ("MaterialService", "MaterialService", 1),
            ("MaterialVariant", "Brick", 3), ("MeshPart", "Rock", 2), ("SurfaceAppearance", "Look", 5), ("Decal", "Sign", 5)]
    idx = Index({0x10000 * i: (c, n, 0x10000 * p) for i, (c, n, p) in enumerate(rows, 1)})
    p = plan.Plan(idx, 0x10000, without=without)
    assert len(p.without) == 2 - left
    ex = Exporter(None, idx, {"classes": {}, "shift": 0})
    body = "".join(line for r in p.roots for line in ex.items(r, p.kids, p.inside))
    (tmp_path / "game.rbxmx").write_text('<roblox version="4"><Item class="DataModel" referent="RG"><Properties>'
                                         f'<string name="Name">Game</string></Properties>{body}</Item></roblox>')
    (tmp_path / "default.project.json").write_text('{"name": "t", "tree": {"$path": "game.rbxmx"}}')
    built = str(tmp_path / "t.rbxl")
    subprocess.run([build.find_rojo(), "build", str(tmp_path), "--output", built], check=True, capture_output=True)
    back = build.read_back(find_lune(), built)
    assert back["uploaded"] == left and back["objects"] >= 4 + left


def test_materials_of_a_grafted_file_are_taken_out_and_listed():
    top = ET.fromstring('<roblox><Item class="MeshPart"><Properties/><Item class="SurfaceAppearance"><Properties><Content name='
                        '"ColorMap"><url>rbxassetid://1</url></Content></Properties></Item></Item>'
                        '<Item class="MaterialVariant"><Properties/></Item></roblox>')
    items = top.findall("Item")
    assert sorted((m["class"], m["maps"]) for m in build.take_out(items)) == [
        ("MaterialVariant", {}), ("SurfaceAppearance", {"ColorMap": "rbxassetid://1"})]
    assert [i.get("class") for i in items] == ["MeshPart"] and not items[0].findall("Item")


def test_modules_below_a_server_script_in_the_character_are_kept():
    rows = [("DataModel", "Game", 0), ("Workspace", "Workspace", 1), ("Players", "Players", 1), ("Player", "Some_One", 3),
            ("PlayerGui", "PlayerGui", 4), ("Model", "Some_One", 2), ("Script", "Handler", 6), ("ModuleScript", "Effect", 7),
            ("Script", "Health", 6)]
    idx = Index({0x10000 * i: (c, n, 0x10000 * p) for i, (c, n, p) in enumerate(rows, 1)})
    p = plan.Plan(idx, 0x10000, lambda a: a == 0x80000)
    assert {0x70000, 0x80000} <= p.inside and 0x90000 not in p.inside
    assert p.left_out["scripts in the character whose code was never sent"] == 1


def test_what_the_server_added_to_the_character_is_kept_without_the_avatar():
    rows = [("DataModel", "Game", 0), ("Workspace", "Workspace", 1), ("Players", "Players", 1), ("Player", "Some_One", 3),
            ("PlayerGui", "PlayerGui", 4), ("Model", "Some_One", 2), ("Part", "HumanoidRootPart", 6), ("MeshPart", "Head", 6),   # 1-8
            ("Accessory", "Hair", 6), ("Humanoid", "Humanoid", 6), ("NumberValue", "Stamina", 10), ("NumberValue", "HeadScale", 10),
            ("Part", "Hull", 6), ("Weld", "Weld", 13), ("Attachment", "RootAttachment", 7), ("Attachment", "Lamp", 7),   # 9-16
            ("Folder", "Bag", 6), ("Shirt", "Shirt", 6), ("Part", "Left Arm", 6), ("Vector3Value", "OriginalSize", 8),
            ("Motor6D", "BagMotor", 8), ("Motor6D", "Neck", 8)]
    at = lambda i: 0x10000 * i
    idx = Index({at(i): (c, n, at(p)) for i, (c, n, p) in enumerate(rows, 1)})
    p = plan.Plan(idx, at(1))
    storage = next(r for r in p.roots if idx.obj[r][0] == "ServerStorage")
    kids = lambda a: {idx.obj[k][1]: k for k in p.kids(a)}
    held = kids(kids(storage)[plan.CHARACTER])
    assert set(held) == {"Hull", plan.INSIDE}            # the folder went to StarterCharacterScripts
    inside = kids(held[plan.INSIDE])
    assert {n: list(kids(a)) for n, a in inside.items()} == {"HumanoidRootPart": ["Lamp"], "Humanoid": ["Stamina"], "Head": ["BagMotor"]}
    assert p.root == (kids(storage)[plan.ROOT], at(7)) and at(14) in p.inside
    assert p.worn[at(8)] == "Head" and p.worn[at(15)] == "HumanoidRootPart/RootAttachment"
    assert not p.inside & {at(i) for i in (7, 8, 9, 10, 12, 15, 18, 19, 20, 22)}


def test_a_character_in_a_folder_with_a_tool_and_things_in_its_limbs():
    rows = [("DataModel", "Game", 0), ("Workspace", "Workspace", 1), ("Players", "Players", 1), ("Player", "Some_One", 3),
            ("PlayerGui", "PlayerGui", 4), ("Folder", "Alive", 2), ("Model", "Some_One", 6), ("Humanoid", "Humanoid", 7),    # 1-8
            ("Part", "Head", 7), ("Part", "Blade", 9), ("ParticleEmitter", "Smoke", 9), ("Weld", "Root", 9), ("Decal", "face", 9),
            ("Tool", "Torch", 7), ("Part", "Handle", 14), ("Accessory", "Hair", 7), ("Part", "Handle", 16), ("Part", "Crate", 6)]
    at = lambda i: 0x10000 * i
    idx = Index({at(i): (c, n, at(p)) for i, (c, n, p) in enumerate(rows, 1)})
    p = plan.Plan(idx, at(1))
    assert p.body == at(7) and p.kids(at(6)) == [at(18)]
    assert {at(i) for i in (10, 11, 12, 14, 15)} <= p.inside and not p.inside & {at(i) for i in (7, 8, 9, 13, 16, 17)}
    pack = next(r for r in p.roots if idx.obj[r][0] == "StarterPack")
    assert p.kids(pack) == [at(14)]
    assert p.left_out["accessories of the captured character"] == 2
    assert p.left_out["the captured character's own parts"] == 4         # the model, Humanoid, Head, face


MOCK = """
local CFrame = require("@lune/roblox").CFrame
local log = {}
local function new(cls, name, tags, x)
	local data = { ClassName = cls, Name = name, kids = {}, tags = tags or {}, CFrame = x and CFrame.new(x, 0, 0) }
	local o
	local calls = {
		GetChildren = function() return table.clone(data.kids) end,
		GetDescendants = function()
			local out = {}
			local function walk(at)
				for _, c in at:GetChildren() do
					table.insert(out, c)
					walk(c)
				end
			end
			walk(o)
			return out
		end,
		FindFirstChild = function(_, n)
			for _, c in data.kids do
				if c.Name == n then return c end
			end
			return nil
		end,
		IsA = function(_, c) return c == cls or c == "BasePart" and cls == "Part" end,
		GetTags = function() return data.tags end,
		Clone = function() return o end,
		IsDescendantOf = function() return true end,
	}
	calls.WaitForChild = calls.FindFirstChild
	o = setmetatable({}, { __index = function(_, k) return calls[k] or data[k] end, __newindex = function(_, k, v)
		if k == "Parent" then
			if data.up then
				table.remove(data.up.kids, table.find(data.up.kids, o))
			end
			data.up = v
			if v then
				table.insert(v.kids, o)
				table.insert(log, "parent " .. name)
			end
		elseif k == "CFrame" then
			data.CFrame = v
			table.insert(log, "move " .. name .. " " .. v.X)
		else
			data[k] = v
			table.insert(log, "join " .. name .. " " .. v.Name)
		end
	end })
	return o
end
local function kid(p, c)
	c.Parent = p
	return c
end
local tag = { "RebuildOnCharacter:Part1=HumanoidRootPart" }
local added = new("Folder", "CapturedCharacter")
kid(kid(added, new("Part", "Hitbox", nil, 500)), new("WeldConstraint", "Hold", tag))
local limb = kid(kid(added, new("Folder", "CapturedInsideCharacter")), new("Folder", "HumanoidRootPart"))
kid(limb, new("Weld", "Weld", tag))
kid(limb, new("Weld", "Weld", tag))
kid(limb, new("Sound", "Had"))
local workspace = nil
local ServerStorage = { FindFirstChild = function(_, n)
	return n == "CharacterRoot" and { Value = CFrame.new(498, 0, 0) } or n == "CapturedCharacter" and added or nil
end }
local character = new("Model", "Me")
kid(kid(character, new("Part", "HumanoidRootPart", nil, 10)), new("Sound", "Had"))
"""


@lune
def test_what_goes_on_a_new_character_is_moved_before_anything_is_joined(tmp_path):
    text = standin.STAND_IN
    run = tmp_path / "dress.luau"
    run.write_text(MOCK + text[text.index("local function pointed"):text.index("-- every object at a path")]
                   + "\ntable.clear(log)\ndress(character)\nprint(table.concat(log, ', '))\n", encoding="utf-8")
    r = subprocess.run([find_lune(), "run", str(run)], capture_output=True, text=True)
    assert r.stdout.strip() == ("move Hitbox 12, parent Weld, parent Weld, parent Hitbox, join Weld HumanoidRootPart, "
                                "join Weld HumanoidRootPart, join Hold HumanoidRootPart"), r.stderr


def test_a_message_is_found_through_a_local_and_past_a_table_field_of_the_same_name():
    text = """local Sprint = game.ReplicatedStorage.Sprint
local OnClientEvent = game.ReplicatedStorage.Gift.OnClientEvent
OnClientEvent:Connect(function(kind)
end)
local v1 = {
\tSprint = script.Parent.Button,
}
Sprint:FireServer(true)
"""
    got = messages.scan([("RemoteEvent", "ReplicatedStorage.Sprint"), ("RemoteEvent", "ReplicatedStorage.Gift")], {"A": text})
    sprint, gift = got["messages"]
    assert messages.shapes(sprint, "client to server") and messages.shapes(gift, "server to client") == ["(kind)"]
    assert not got["unresolved"]


def test_arguments_are_read_past_every_kind_of_string_and_type():
    text = """remote:FireServer(
\t[=[
a ) , [[ "
b]=],
\t`{f(1, 2)}, )`,
\t{ [ [[
x]] ] = 1 },
\tnames[1]
)
remote.OnClientEvent:Connect(function(id: number, done: ((...any) -> ...any)?, ...)"""
    got = messages.scan([("RemoteEvent", "ReplicatedStorage.remote")], {"A": text.replace("remote", "game.ReplicatedStorage.remote")})
    [remote] = got["messages"]
    assert messages.shapes(remote, "client to server") == ["(string, string, table, names[1])"]
    assert messages.shapes(remote, "server to client") == ["(id, done, ...)"]


def test_messages_in_the_character_are_reached_from_each_players_own():
    m = [{"class": "RemoteEvent", "path": "Workspace.Player1.Gun.Hit", "parts": ["Workspace", "Player1", "Gun", "Hit"], "uses": [],
          "character": 2}]
    assert 'parts = { "Gun", "Hit" }, character = true }' in standin.message_list(standin.reachable(m))
    assert 'player.Character["Gun"]["Hit"]:FireClient' in standin.handlers(m)


def field(at, kind, declared=None, type="int"):
    return {"via": None, "at": at, "as": kind, "type": type, "places": 1, "declared": declared or type}


@pytest.mark.parametrize("off, proven", [(0.0, True), (3.0, False)])
def test_a_missing_joint_frame_is_taken_over_only_when_the_joints_then_fit(off, proven):
    m = Memory()
    m.put(b"\0" * 64)
    turn = (1, 0, 0, 0, 1, 0, 0, 0, 1)
    obj = lambda *parts: m.put(b"".join(parts).ljust(0x400, b"\0"))
    frame = lambda x: struct.pack("<12f", *turn, x, 0, 0)
    by = {"Part": [], "Motor6D": []}
    for i in range(5):
        a, b = obj(b"\0" * 0x40, frame(i)), obj(b"\0" * 0x40, frame(i + 2))
        by["Part"] += [a, b]
        by["Motor6D"].append(obj(b"\0" * 0x40, frame(1), frame(off - 1), struct.pack("<QQ", a, b)))
    c0, c1 = field(0x40, "f32x12", type="CFrame"), field(0x70, "f32x12", type="CFrame")
    ends = {"Part0": field(0xA0, "ref", type="Instance"), "Part1": field(0xA8, "ref", type="Instance")}
    lay = {"shift": 0, "classes": {"Part": {"CFrame": c0}, "Weld": {"C0": c0, "C1": c1, **ends}, "Motor6D": {"C0": c0, **ends}}}
    assert ("Motor6D.C1" in build.mend(lay, m, by)) is proven and ("C1" in lay["classes"]["Motor6D"]) is proven


def test_one_byte_and_eight_byte_numbers():
    m = Memory()
    m.put(b"\0" * 64)
    mesh = [m.put((b"\0" * 0x40 + struct.pack("<I", v)).ljust(0x400, b"\0")) for v in (0x3F800000, 2, 0)]
    big = m.put((b"\0" * 0x40 + struct.pack("<q", 12345678901)).ljust(0x400, b"\0"))
    lay = {"shift": 0, "classes": {"MeshPart": {"RootPriority": field(0x40, "i32")},
                                   "IntValue": {"Value": field(0x40, "i32", "int64")}}}
    assert "MeshPart.RootPriority" in build.mend(lay, m, {"MeshPart": mesh})
    ex = Exporter(m, Index({}), lay)
    assert [ex.values(a, "MeshPart")["RootPriority"] for a in mesh] == [0, 2, 0]
    assert ex.values(big, "IntValue") == {"Value": 12345678901}


def test_maps_of_a_decal_go_and_its_picture_stays():
    top = ET.fromstring('<roblox><Item class="Decal"><Properties><Content name="Texture"><url>rbxassetid://1</url></Content>'
                        '<Content name="NormalMap"><url>rbxassetid://2</url></Content></Properties></Item></roblox>')
    items = top.findall("Item")
    assert build.take_out(items) == [] and [t.get("name") for t in items[0].find("Properties")] == ["Texture"]


@pytest.mark.skipif(not find_lune(), reason="needs lune")
def test_any_text_is_a_luau_literal(tmp_path):
    from reblox.rebuild.code import lua
    texts = ['a"b\\c', "line\nnext\r\ttab", "\x00\x01" + "9", "h\u00e9 \u2028 {x}", "\x7f"]
    f = tmp_path / "t.luau"
    f.write_text("for _, s in {" + ", ".join(map(lua, texts)) + '} do local t = {} for i = 1, #s do t[i] = s:byte(i) end '
                 'print(table.concat(t, " ")) end', encoding="utf-8")
    r = subprocess.run([find_lune(), "run", str(f)], capture_output=True, text=True, check=True)
    assert r.stdout.split("\n")[:-1] == [" ".join(map(str, s.encode())) for s in texts]
