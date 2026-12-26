import json
import types

from reblox.assets import (harvest_blocks, harvest_json_templates, tag_census, write_assets)
from reblox.assets.carve import cli_assets
from reblox.worldmap.assetcheck import ids_in
from reblox.proc.source import BytesSource
from synth import blobs


def _src():
    return BytesSource({0x5000: blobs.build_assets_blob()})


def test_census_exact():
    c = tag_census(_src())
    assert c == {"Entity": 4, "Projectile": 2, "Name": 4, "Drop": 1, "Gravity": 2}


def test_harvest_dedupes_and_keeps_fullest():
    ent = harvest_blocks(_src(), "Entity")
    assert ent == [blobs.ENTITY_A_FULL, blobs.ENTITY_B]
    assert harvest_blocks(_src(), "Projectile") == [blobs.PROJ]
    assert len(harvest_blocks(_src(), "Entity", id_attr=None)) == 3
    assert harvest_blocks(_src(), "Orphan") == []


def test_json_templates():
    t = harvest_json_templates(_src())
    assert t == ["Deals {number} Damage", "Heals {number}\nper tick"]


def test_write_assets_and_cli(tmp_path, capsys):
    ns = types.SimpleNamespace(pid=None, name=None, source=None, out=str(tmp_path), json=True,
                               tag=["Entity"], json_key='"source"', census=True)
    # no dump file: write one
    from reblox.proc.source import DumpFile
    DumpFile.write(str(tmp_path / "d"), _src())
    ns.source = str(tmp_path / "d")
    assert cli_assets(ns) == 0
    summ = json.loads(capsys.readouterr().out)
    assert summ["blocks"] == {"Entity": 2} and summ["templates"] == 2
    idx = json.load(open(tmp_path / "assets" / "index.json"))
    assert len(idx["blocks"]["Entity"]) == 2 and len(idx["templates"]) == 2
    for rel in idx["blocks"]["Entity"]:
        assert (tmp_path / "assets" / rel).exists()


def test_half_an_emoji_in_a_template_is_still_written(tmp_path, monkeypatch):
    monkeypatch.setattr("reblox.assets.carve.iter_windows",
                        lambda src, types, overlap: [(0, rb'{"source": "cut \ud83d"}', 100)])
    templates = harvest_json_templates(None)
    assert templates == ["cut ?"]
    write_assets(str(tmp_path), templates=templates)


def test_assets_with_nothing_asked_is_an_error(tmp_path, capsys):
    ns = types.SimpleNamespace(pid=None, name=None, source=None, out=str(tmp_path), json=False)
    assert cli_assets(ns) == 2
    assert "nothing to do" in capsys.readouterr().out and not (tmp_path / "assets").exists()


def test_check_asks_ids_written_as_web_addresses(tmp_path):
    (tmp_path / "m.rbxmx").write_text(
        '<Content name="SoundId"><url>rbxassetid://111</url></Content>'
        '<Content name="Image"><url>http://www.roblox.com/asset/?id=222</url></Content>', encoding="utf-8")
    (tmp_path / "s.luau").write_text('x = "http://www.roblox.com/asset/?id=333"', encoding="utf-8")
    assert ids_in(str(tmp_path)) == {"sound": {"111"}, "image": {"222"}, "other": {"333"}}
