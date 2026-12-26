"""Asset listing on the synthetic heap from test_live_functions."""
import json
import os
import struct

from test_dump import closure
from test_live_functions import GET, Heap

from reblox.assets.refs import list_assets, summary
from reblox.bytecode.dump import Values
from reblox.bytecode.live import find_functions
from reblox.cli import main
from reblox.proc.source import DumpFile


def game():
    h = Heap()
    get = closure(h, h.function(b"getImage", GET, [b"x"], source=b"=ReplicatedStorage.Assets"))
    images = h.table([(b"HERO", b"rbxassetid://111"), (b"UNUSED", b"rbxassetid://222")])
    h.table([(b"getImage", get), (b"Images", images)])
    h.table([(b"textureID", b"rbxassetid://111"), (b"imageRectOffset", (4, (16.0, 8.0, 0.0))),
             (b"ownerName", b"Somebody"), (b"health", 5.0)])
    h.put(b"\0" * 8 + b"http://www.roblox.com/asset/?id=333\0")  # engine memory, not a Luau string
    return h


def scripts(tmp_path):
    d = tmp_path / "scripts" / "RS"
    d.mkdir(parents=True)
    (d / "Hero.luau").write_text('-- "rbxassetid://999"\nlocal a = Assets.Images.HERO\nx.SoundId = "rbxassetid://444"\n')
    return str(tmp_path / "scripts")


def test_lists_owner_path_sheet_position_and_script_uses(tmp_path):
    src = game().source()
    got = {a["id"]: a for a in list_assets(src, Values(src, find_functions(src)).script_of, scripts(tmp_path))}
    assert set(got) == {111, 222, 333, 444}
    named, sprite = sorted(got[111]["tables"], key=lambda t: t["script"] is None)
    assert (named["script"], named["path"], named["sheet"]) == ("ReplicatedStorage.Assets", "Images.HERO", {})
    assert (sprite["path"], sprite["sheet"]) == ("textureID", {"imageRectOffset": [16.0, 8.0, 0.0]})
    assert got[111]["scripts"] == [dict(file="RS/Hero.luau", line=2, via="Images.HERO")]
    assert got[222]["tables"] and not got[222]["scripts"]
    assert got[333]["copies"] == 1 and not got[333]["tables"]
    assert got[444] == dict(id=444, copies=0, tables=[], tables_not_listed=0,
                            scripts=[dict(file="RS/Hero.luau", line=3, set_as="SoundId")])
    assert summary(list(got.values())) == dict(asset_ids=4, in_tables=2, in_scripts=2, owner_unknown=1)
    assert "Somebody" not in json.dumps(got)


def test_reference_in_a_list_is_found_through_the_array_part():
    h = Heap()
    items = h.put(h.tv(b"rbxassetid://5") + h.tv(b"rbxassetid://6"))
    nodes = h.put(bytes(32))
    frames = 6, h.put(bytes([6, 0, 0, 0, 0, 0, 0, 0]) + struct.pack("<i", 2) + bytes(20) + struct.pack("<QQ", nodes, items))
    h.table([(b"frames", frames)])
    got = {a["id"]: a["tables"][0]["path"] for a in list_assets(h.source())}
    assert got == {5: "frames[1]", 6: "frames[2]"}


def test_a_freed_or_misaligned_slot_is_not_credited_to_a_table():
    h = Heap()
    h.put(h.tv(b"rbxassetid://7"))  # a stack slot: right tag, no table around it
    a, = list_assets(h.source())
    assert (a["id"], a["copies"], a["tables"]) == (7, 1, [])


def test_command_writes_the_list(tmp_path, capsys):
    snap, out = str(tmp_path / "s.readump"), str(tmp_path / "out")
    DumpFile.write(snap, game().source())
    assert main(["assets", "--ids", "--source", snap, "--json"]) == 2
    capsys.readouterr()
    assert main(["assets", "--ids", "--source", snap, "--out", out, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["asset_ids"] == 3
    with open(os.path.join(out, "assets.jsonl"), encoding="utf-8") as f:
        assert [json.loads(x)["id"] for x in f] == [111, 222, 333]
