"""Objects the code destroys after reading them: which are put back, and which are only listed."""
import pytest

from reblox.rebuild import removed
from reblox.worldmap.instances import Index
from synth.engine import HeapSource

GAME, STORE, BOX, CODE, GONE, INNER, OTHER = (0x10000 * i for i in range(1, 8))


TREE = {GAME: ("DataModel", "Game", 0), STORE: ("ReplicatedStorage", "ReplicatedStorage", GAME),
        BOX: ("Folder", "Box", STORE), CODE: ("LocalScript", "Main", STORE)}
LOOSE = {GONE: ("Frame", "Template", 0), INNER: ("TextLabel", "Title", GONE)}
TEXT = 'local t = game:GetService("ReplicatedStorage").Box.Template\nlocal c = t:Clone()\nc.Parent = script\nt:Destroy()\n'


def run(tree, whole=None, text=TEXT):
    idx = Index(dict(tree))
    return idx, removed.restore(HeapSource(), idx, GAME, None, {CODE: text}, {}, Index(dict(whole)) if whole else None)


def test_a_destroyed_object_comes_back_with_what_is_below_it():
    idx, got = run(TREE, {**TREE, **LOOSE})
    assert idx.obj[GONE] == ("Frame", "Template", BOX) and idx.children_of(BOX) == [GONE]
    assert idx.children_of(GONE) == [INNER] and got["objects"] == {GONE, INNER} and not got["missing"]


def test_the_games_tree_alone_does_not_show_it():
    idx, got = run(TREE)
    assert not idx.children_of(BOX) and got["missing"][0]["why"] == "no trace of it is left"


def test_two_of_the_same_name_are_not_guessed_between():
    _, got = run(TREE, {**TREE, **LOOSE, OTHER: ("Frame", "Template", 0)})
    assert not got["restored"] and got["missing"][0]["why"].startswith("2 destroyed objects")


def test_an_object_still_there_or_never_destroyed_is_left_alone():
    assert not run({**TREE, OTHER: ("Frame", "Template", BOX)}, {**TREE, **LOOSE})[1]["restored"]
    assert not run(TREE, {**TREE, **LOOSE}, TEXT.replace("t:Destroy()", ""))[1]["restored"]


@pytest.mark.parametrize("second", ["Frame", "TextButton"])
def test_a_copy_serves_only_where_all_copies_are_alike(second):
    one, two = 0x90000, 0xa0000
    whole = {**TREE, one: ("Frame", "First", CODE), two: ("Frame", "Second", CODE), 0xb0000: (second, "x", two),
             0xc0000: ("Frame", "x", one), GONE: ("Frame", "Template", 0)}
    idx, got = run({k: v for k, v in whole.items() if k != GONE}, whole)
    assert bool(got["restored"]) is (second == "Frame")
    if got["restored"]:
        assert idx.obj[one] == ("Frame", "Template", BOX) and got["removed"] == {two}


@pytest.mark.parametrize("body, files", [("\tt[v.Name] = { v.Color }\n", True), ("\tlocal Name = v.Name\n\tlocal r = { v.Color }\n\tt[Name] = r\n", True),
                                         ("\tlocal Name = v.Name\n\tprint(Name, v.Color)\n", False)])
def test_a_table_of_the_children_by_name_is_seen_however_the_name_is_written(body, files):
    text = f'local t = {{}}\nlocal b = game.ReplicatedStorage.Box.Template\nfor _, v in b:GetChildren() do\n{body}end\nb:Destroy()\n'
    want, = removed.wanted(removed.Paths(Index(dict(TREE)), GAME, None), {CODE: text})
    assert want["filed"] is files and want["reads"] == {"Color"}
