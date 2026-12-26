"""Other places of a game, as far as the recovered client code names them."""
import types

from test_live_functions import Heap

from reblox.places import discover


def dump(tmp_path, scripts, name="d"):
    d = tmp_path / name
    for path, text in scripts.items():
        p = d / "scripts" / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return str(d)


def ids(found):
    return [c["place_id"] for c in found]


def test_teleport_calls_and_placeid_comparisons_are_candidates(tmp_path):
    d = dump(tmp_path, {"RS/T.luau": "\n".join([
        "TeleportService:Teleport(1000001, player)",
        "TeleportService:TeleportToPlaceInstance(1000002, job, player)",
        "v.TeleportAsync(1000003, {player})",
        "if game.PlaceId == 1000004 then",
        "elseif 1000005 ~= game.PlaceId then",
    ])})
    found = discover.from_code(d)
    assert ids(found) == [1000001, 1000002, 1000003, 1000004, 1000005]
    assert found[0] == {"place_id": 1000001, "status": "candidate",
                        "evidence": [{"file": "RS/T.luau", "line": 1, "kind": "teleport call"}]}
    assert found[3]["evidence"][0] == {"file": "RS/T.luau", "line": 4, "kind": "compared with game.PlaceId"}


def test_numbers_under_names_with_place_are_candidates(tmp_path):
    d = dump(tmp_path, {"P.luau": "\n".join([
        "-- LobbyPlaceId = 2000001",
        "local RaidPlace = 2000002",
        "if placeId == 2000003 then end",
        "local Places = {",
        "\tHub = 2000004,",
        "\t[\"Arena\"] = { id = 2000005 },",
        "}",
        "local other = 9999999",
        "local t = { places = { 2000006, 2000007 }, coins = 5000000 }",
    ])})
    assert ids(discover.from_code(d)) == [2000001, 2000002, 2000003, 2000004, 2000005, 2000006, 2000007]


def test_braces_in_any_string_do_not_end_a_table(tmp_path):
    d = dump(tmp_path, {"S.luau": "\n".join([
        "local places = { [[", "}}", "]], `{\"}\"} \\{`, \"}\", 2000001 }", "local other = { 9999999 }"])})
    assert ids(discover.from_code(d)) == [2000001]


def test_a_large_number_without_context_is_not_a_place(tmp_path):
    d = dump(tmp_path, {"N.luau": "\n".join([
        "local max = 2147483647",
        "label.FontFace = Font.fromId(12000000001)",
        "local placementId = 3000001",
        "local replaced = 3000002",
        "local placeholder = 3000003",
        "local placeIndex = 3",
        "character:Teleport(5000)",
        "root:Teleport(Vector3.new(100000, 0, 0))",
        "local placedAt = 1.5e+09",
        "print(\"place 3000004\")",
    ])})
    assert discover.from_code(d) == []


def test_roblox_core_scripts_are_skipped(tmp_path):
    line = "local placeId = 4000001"
    d = dump(tmp_path, {p: line for p in ("CoreGui/A.luau", "CorePackages/B.luau", "Connection.luau",
                                          "Script Context/StarterScript.luau")})
    assert discover.from_code(d) == []


def stamp(value):
    return {"place_id": {"value": value} if value else {"value": None, "unread": "no log"}}


def test_a_visited_place_is_not_listed_as_unvisited():
    found = [{"place_id": 1}, {"place_id": 2}]
    assert ids(discover.unvisited(found, [stamp(2), stamp(None), None])) == [1]


def test_cli_says_an_empty_list_proves_nothing(tmp_path, capsys):
    a = dump(tmp_path, {"A.luau": "return nil"})
    assert discover.cli_candidates(types.SimpleNamespace(dumps=[a], json=False)) == 0
    assert "does not prove there are no other worlds" in capsys.readouterr().out
    b = dump(tmp_path, {"B.luau": "local placeId = 7000001"}, "e")
    assert discover.cli_candidates(types.SimpleNamespace(dumps=[b], json=True)) == 0
    assert '"place_id": 7000001' in capsys.readouterr().out
    assert discover.cli_candidates(types.SimpleNamespace(dumps=[str(tmp_path / "no")], json=False)) == 1


def test_ids_kept_in_live_tables_are_candidates(tmp_path):
    h = Heap()
    h.table([(b"RAID_PLACE_ID", 3000001.0), (b"placeId", 3000002.0), (b"PLACE_COUNT", 12.0)])
    h.table([(b"replaceAfter", 3000003.0), (b"ownerId", 3000004.0), (b"placeScale", 3000005.5)])
    h.table([(b"Places", h.table([(b"Somebody", 3000006.0), (b"x", b"3000007")]))])
    d = dump(tmp_path, {"RS/T.luau": "local a\nreturn C.RAID_PLACE_ID"})
    src = h.source()
    assert set(discover.table_entries(src)) == {("RAID_PLACE_ID", 3000001), ("placeId", 3000002), ("Places", 3000006)}
    discover.write_tables(src, d)
    found = discover.from_dump(d)
    assert ids(found) == [3000001, 3000002, 3000006]
    assert found[0]["evidence"] == [dict(name="RAID_PLACE_ID", kind="in a live table", used_by_game=True,
                                         file="RS/T.luau", line=2)]
    assert found[1]["evidence"] == [dict(name="placeId", kind="in a live table", used_by_game=False)]
    assert "Somebody" not in str(found)
    assert ids(discover.from_code(d)) == []
