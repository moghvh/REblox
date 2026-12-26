"""The commands that check and drive a rebuild, without Studio or a client."""
import json
import os
import re
import subprocess
import sys
import types

import pytest

from reblox import cli, playtest, studio
from reblox.check import wrong
from reblox.rebuild.build import find_rojo
from reblox.worldmap import assetcheck, audit, rebuild, scaffold


def test_steps_become_studio_calls(tmp_path):
    f = tmp_path / "a.luau"
    f.write_text("x = 1 ]=] ", encoding="utf-8")
    steps, takes = playtest.parse(["start", "wait:2", "client:return 1", 'keys:[{"action":"wait"}]', "shot", "take:w.json",
                                   "stop", f"push:{f}=game.ReplicatedFirst.Held.Ours"])
    assert [s[0] for s in steps] == ["start_stop_play", "sleep", "execute_luau", "user_keyboard_input", "screen_capture",
                                     "execute_luau", "execute_luau", "start_stop_play", "execute_luau"]
    assert steps[4][1]["datamodel_type"] == "Client" and takes == ["w.json"]
    code = steps[-1][1]["code"]
    assert code.startswith('game:GetService("ReplicatedFirst")["Held"]["Ours"].Source = [==[\nx = 1 ]=] ]==]')


def test_place_already_playing_is_looked_at_as_a_player():
    where = lambda *w: [s[1]["datamodel_type"] for s in playtest.parse(w)[0] if s[0] == "screen_capture"]
    assert where("shot") == ["Edit"] and where("shot:playing") == ["Client"]
    assert where("client:return 1", "shot", "stop", "shot") == ["Client", "Edit"]
    assert where("shot", "start", "shot") == ["Edit", "Client"]


@pytest.mark.parametrize("word", ["dance", "wait", "client", "keys:{", "client:missing.luau", 'log:a"b', "push:x=notapath"])
def test_bad_steps_are_refused(word):
    with pytest.raises((ValueError, OSError)):
        playtest.parse([word])


def test_long_string_survives_any_brackets():
    assert playtest.quote("a]=]b]==]") == "[===[\na]=]b]==]]===]"
    assert playtest.quote("a]=").startswith("[==[")


def test_player_name_is_not_printed(monkeypatch, capsys, tmp_path):
    seen = "Players.Some_One.PlayerGui by some_one (Someone Nice) 123456"
    rows = "rea-rows\n0.0000 1.0000 2.0000 -3.5000\n0.0170 1.1000 2.0000 -3.5000"
    monkeypatch.setattr(studio, "run", lambda *a: [
        ("execute_luau", False, [seen]), ("execute_luau", False, [rows]),
        ("execute_luau", False, ["rea-who\nSome_One\nSomeone Nice\n123456"])])
    out = tmp_path / "w.json"
    assert cli.main(["engine", "play", "client:return 1", f"take:{out}"]) == 0
    text = capsys.readouterr().out
    assert not any(n in text.lower() for n in ("some_one", "someone nice", "123456", "rea-who"))
    assert "2 frames" in text and json.loads(out.read_text())[1] == [0.017, 1.1, 2.0, -3.5]


def test_failed_step_fails_the_command(monkeypatch, capsys):
    monkeypatch.setattr(studio, "run", lambda *a: [("execute_luau", True, ["boom"]), ("execute_luau", False, ["rea-who\n"])])
    assert cli.main(["engine", "play", "client:error()"]) == 1
    assert "FAILED" in capsys.readouterr().out


TABLES = {"1": {"at": "Load.luau:c._cache", "rows": [["A", ["t", 2]], ["B", ["t", 3]], ["C", ["t", 4]]]},
          "2": {"rows": [["module", 1]]}, "3": {"rows": [["module", 1]]}, "4": {"at": "x", "rows": [["asked", 1]]},
          "5": {"at": "Buttons", "rows": [[["i", "loose", 7], 1], [["t", 2], 1], ["n", 1]]}, "6": {"at": "no rows"}}


def test_studio_that_does_not_answer_ends_the_steps_with_a_reason(monkeypatch, tmp_path):
    import asyncio
    import contextlib
    import types
    asked = []

    class Session:
        def __init__(self, *a): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def initialize(self): pass

        async def call_tool(self, name, args):
            asked.append(name)
            await asyncio.sleep(30)

    @contextlib.asynccontextmanager
    async def client(*a, **k):
        yield None, None
    bat = tmp_path / "mcp.bat"
    bat.write_text("")
    for name, part in {"mcp": dict(ClientSession=Session, StdioServerParameters=lambda **k: None),
                       "mcp.client": {}, "mcp.client.stdio": dict(stdio_client=client)}.items():
        monkeypatch.setitem(sys.modules, name, types.SimpleNamespace(**part))
    monkeypatch.setattr(studio, "SERVER", str(bat))
    monkeypatch.setattr(studio, "WARM_UP", 0)
    (name, failed, texts), = studio.run([("execute_luau", {}), ("start_stop_play", {})], timeout=0.05)
    assert failed and "no answer from Studio within 0.05 seconds" in texts[0]
    assert asked == ["execute_luau"]


def test_audit_lists_state_and_modules_never_started(tmp_path, capsys):
    assert audit.keyed_by_objects(TABLES) == [(2, 3, "5", "Buttons")]
    assert audit.started(TABLES, "Load.luau:c._cache", "module") == {"A", "B"}
    held, loaded = tmp_path / "held.json", tmp_path / "loaded.txt"
    held.write_text(json.dumps({"tables": TABLES}))
    loaded.write_text("## execute_luau\nA\nX\n")
    base = ["engine", "audit", "--held", str(held), "--field", "module", "--loaded", str(loaded), "--cache"]
    assert cli.main([*base, "Load.luau:c._cache"]) == 1
    assert "1 missing:\n  B" in capsys.readouterr().out
    loaded.write_text("A B")
    assert cli.main([*base, "Load.luau:c._cache"]) == 0
    assert cli.main([*base, "elsewhere"]) == 2


def test_asset_ids_and_control(monkeypatch, tmp_path, capsys):
    (tmp_path / "a.rbxmx").write_text('<Content name="SoundId"><url>rbxassetid://11</url></Content>'
                                      '<Content name="Image"><url>rbxassetid://12</url></Content>')
    (tmp_path / "b.luau").write_text('x = "rbxassetid://12" y = "rbxassetid://13"')
    assert assetcheck.ids_in(str(tmp_path)) == {"sound": {"11"}, "image": {"12"}, "other": {"13"}}
    assert assetcheck.sample(["10", "9", "8", "7"], 2) == ["7", "9"]
    assert assetcheck.parse("11 Failure no access\nnoise\n12 Success ") == {"11": ("Failure", "no access"), "12": ("Success", "")}
    with pytest.raises(ValueError):
        assetcheck.code("image", ['1") evil('])
    real = lambda kind, ids: {i: ("Failure", "") if i in assetcheck.MADE_UP else ("Success", "") for i in ids}
    monkeypatch.setattr(assetcheck, "ask", real)
    assert cli.main(["engine", "assets", str(tmp_path)]) == 0
    assert "image: 1 ids, 1 asked, 1 load" in capsys.readouterr().out
    monkeypatch.setattr(assetcheck, "ask", lambda kind, ids: {i: ("Success", "") for i in ids})
    assert cli.main(["engine", "assets", str(tmp_path)]) == 1
    assert "proves nothing" in capsys.readouterr().out


def test_scaffold_keeps_what_is_there(tmp_path):
    boot = tmp_path / "client" / "boot.client.luau"
    boot.parent.mkdir()
    boot.write_text("mine")
    new, kept = scaffold.scaffold(str(tmp_path))
    assert kept == [os.path.join("client", "boot.client.luau")] and boot.read_text() == "mine"
    tree = json.loads((tmp_path / "default.project.json").read_text())["tree"]
    assert (tmp_path / tree["ReplicatedFirst"]["$path"]).is_dir() and (tmp_path / "server" / "server.server.luau").is_file()


def test_scaffold_builds(tmp_path):
    rojo = find_rojo()
    if not rojo or subprocess.run([rojo, "--version"], capture_output=True).returncode:
        pytest.skip("rojo not installed")
    scaffold.scaffold(str(tmp_path))
    r = subprocess.run([rojo, "build", str(tmp_path), "--output", str(tmp_path / "p.rbxlx")], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_every_wrong_number_must_be_noticed():
    rule = lambda n, case: n["speed"] * (n["run"] if case == "run" else 1)
    numbers = {"speed": 10, "run": 1.5}
    assert wrong.failing(rule, numbers, {"walk": 10.05, "run": 15}) == []
    assert wrong.survivors(rule, numbers, {"walk": 10.05, "run": 15}) == []
    assert wrong.survivors(rule, numbers, {"walk": 10.05}) == [("run", 0.9), ("run", 1.1)]
    rows = [(i / 60, 0, i % 2, max(0, i - 10) * 0.2) for i in range(60)]
    assert wrong.top_speed(rows) == pytest.approx(12)


HELD = {"files": {"scripts/A.luau": {"cap": ["t", 1]}}, "tables": {"1": {"rows": [["k", 5]]}}, "modules": {}, "returns": {},
        "returned": {}, "scripts": {}}


def test_rebuild_empties_only_named_tables(tmp_path):
    src = tmp_path / "scripts"
    src.mkdir()
    (src / "A.luau").write_text("-- A\n-- cap = table\nfunction go()\n\treturn cap\nend\n")

    def rows(ours, out):
        rebuild.rebuild(HELD, str(src), str(out), ours, {})
        text = "".join(p.read_text() for p in sorted((out / "Held" / "Data").iterdir()))
        return json.loads(text.split("[====[")[1].split("]====]")[0])["tables"]["1"]["rows"]
    assert rows({}, tmp_path / "a") == [["k", 5]]
    assert rows({"empty": [1]}, tmp_path / "b") == []
    with pytest.raises(ValueError):
        rows({"empty": [2]}, tmp_path / "c")
    body = (tmp_path / "a" / "A.luau").read_text()
    assert "cap = __got.cap" in body and 'return __held.done("A"' in body


def test_method_named_like_a_built_in_does_not_hide_it():
    text = rebuild.wrap("M", "-- M\nfunction tick()\nend\n", {}, ["tick"])
    assert "function method_tick(" in text and "tick = method_tick" in text


def test_names_from_a_game_stay_inside_the_output_folder(tmp_path, monkeypatch):
    names = ["../../escape", "..\\\\escape", "a/b", "A:b", "a_b", "..", "", "nul", "CON.x", "init", "x" * 300, "tab\tname"]
    taken = {"init"}
    files = [rebuild.file_name(n, taken) for n in names]
    assert len({f.lower() for f in files}) == len(names)
    for f in files:
        assert not set(f) & set('/\\\\:\t') and f.strip(" .") == f and len(f) < 110 and f.lower() not in ("nul", "con.x", "init")
    assert rebuild.file_name("Config.v2", set()) == "Config.v2"

    held = {**HELD, "files": {}, "scripts": {"../../escape": 1, "Plain": 2}, "returns": {}, "modules": {"../../escape": 1}}
    (tmp_path / "in").mkdir()
    (tmp_path / "in" / "Plain.luau").write_text("-- Plain\n")
    (tmp_path / "held.json").write_text(json.dumps(held))
    (tmp_path / "layout.json").write_text("{}")

    class Index:
        obj = {1: ("ModuleScript", "m", 0), 2: ("ModuleScript", "Plain", 0), 3: ("Folder", "../../../../child", 2), 4: ("Folder", "../../../../child", 2)}
        children_of = staticmethod(lambda a: [3, 4] if a == 2 else [])
        load = classmethod(lambda cls, *a: cls())
    monkeypatch.setattr(rebuild, "Index", Index)
    monkeypatch.setattr(rebuild, "Exporter", lambda *a: types.SimpleNamespace(model=lambda k: f"object {k}"))
    for name in ("player_names", "redactor", "below"):
        monkeypatch.setattr(rebuild, name, lambda *a: None)
    from reblox.proc import source
    monkeypatch.setattr(source, "open_source", lambda **k: None)
    top = tmp_path / "deep" / "deeper"
    args = types.SimpleNamespace(held=str(tmp_path / "held.json"), ours=None, source="x", index="x", layout=str(tmp_path / "layout.json"),
                                 out=str(top / "out"), scripts=str(tmp_path / "in"))
    before = {p for p in tmp_path.rglob("*")}
    assert rebuild.cli_engine_rebuild(args) == 0
    new = [p for p in tmp_path.rglob("*") if p not in before and p.is_file()]
    assert new and all(top in p.parents for p in new)
    assert {p.read_text() for p in (top / "out" / "Plain").glob("*.rbxmx")} == {"object 3", "object 4"}


def test_text_from_a_game_stays_text(tmp_path, monkeypatch):
    bad = 'x"]====]..error("ran")..[====['
    held = {**HELD, "files": {}, "tables": {"1": {"rows": [["k", bad]]}}, "scripts": {bad: 7}, "returned": {"9": ["t", 1]}}
    (tmp_path / "in").mkdir()
    for part in (rebuild.PART, 37, 7, 5, 1):      # small parts put every piece of the brackets at an end
        monkeypatch.setattr(rebuild, "PART", part)
        out = tmp_path / str(part)
        rebuild.rebuild(held, str(tmp_path / "in"), str(out), {}, {})
        folder = out / "Held" / "Data"
        text = ""
        for i in range(1, len(list(folder.iterdir())) + 1):
            m = re.fullmatch(r"return \[(=+)\[\n(.*)\]\1\]\n", (folder / f"Part{i}.luau").read_text(), re.S)
            assert f"]{m[1]}]" not in m[2] + "]" + m[1]
            text += m[2]
        assert bad in json.dumps(json.loads(text), ensure_ascii=False).replace('\\"', '"')
    wrapped = rebuild.wrap(bad, "-- M\n-- cap = module\n", {"cap": ["m", bad + "2"]}, ["go"], (bad, [bad]))
    recorded, = (tmp_path / "1" / "Recorded").iterdir()
    quoted = bad.replace('"', '\\"')
    for code in (wrapped, recorded.read_text()):
        assert quoted in code and bad not in code
