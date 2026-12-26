"""The check that compares what two builds of a program do, on small made-up programs."""
import json
import subprocess

import pytest

from reblox import cli
from reblox.bytecode.decompile import check_sources, decompile_one
from reblox.bytecode.reader import read
from reblox.bytecode.same import compare
from reblox.check import find_lune

LUNE = find_lune()
pytestmark = pytest.mark.skipif(not LUNE, reason="needs lune (it holds the Luau compiler)")

BASE = """
local limit = tick() + 5
while limit > tick() do task.wait() end
local function hit(who, power)
	if who.Health <= 0 then return false end
	who:TakeDamage(power * 2)
	print(who.Name, power)
	return true
end
return hit"""
# what a wrong decompiler could have written
WRONG = {
    "value moved into a loop": ("local limit = tick() + 5\nwhile limit > tick()", "while tick() + 5 > tick()"),
    "other constant": ("power * 2", "power * 3"),
    "test turned round": ("who.Health <= 0", "who.Health > 0"),
    "calls swapped": ("who:TakeDamage(power * 2)\n\tprint(who.Name, power)", "print(who.Name, power)\n\twho:TakeDamage(power * 2)"),
    "call left out": ("\tprint(who.Name, power)\n", ""),
    "arguments swapped": ("print(who.Name, power)", "print(power, who.Name)"),
    "other result": ("return true", "return who"),
    "other field": ("who.Name", "who.Title"),
}
# other ways to write the same
ALIKE = {
    "names and a local": ("who:TakeDamage(power * 2)", "local twice = power * 2\n\twho:TakeDamage(twice)"),
    "nested instead of early return": (
        "if who.Health <= 0 then return false end\n\twho:TakeDamage(power * 2)\n\tprint(who.Name, power)\n\treturn true",
        "if not (who.Health <= 0) then who:TakeDamage(power * 2) print(who.Name, power) return true end return false"),
}


@pytest.fixture(scope="module")
def build(tmp_path_factory):
    from reblox.bytecode import decompile
    folder = tmp_path_factory.mktemp("same")
    texts = {"base": BASE}
    for group in (WRONG, ALIKE):
        for name, (old, new) in group.items():
            assert BASE.count(old) == 1, name
            texts[name.replace(" ", "_")] = BASE.replace(old, new)
    for name, text in texts.items():
        (folder / f"{name}.luau").write_text(text, encoding="utf-8", newline="\n")
    script = decompile.__file__.replace("decompile.py", "compile.luau")
    for level in "12":
        subprocess.run([LUNE, "run", script, folder.as_posix(), level], check=True, capture_output=True)
    return lambda name, level=1: (folder / f"{name.replace(' ', '_')}.{level}.luac").read_bytes()


@pytest.mark.parametrize("name", WRONG)
def test_a_wrong_version_is_told_apart(build, name):
    for level in (1, 2):
        assert not all(r.same for r in compare(read(build("base", level), False), read(build(name, level), False)))


@pytest.mark.parametrize("name", ["base", *ALIKE])
def test_another_way_to_write_it_is_the_same(build, name):
    for left, right in ((1, 1), (1, 2), (2, 1)):
        found = compare(read(build("base", left), False), read(build(name, right), False))
        assert [(r.path, r.why) for r in found if not r.same] == []
        assert min(r.reached for r in found) > 0.9


def test_a_closed_variable_is_not_the_register_it_was_in(tmp_path):
    """After its block ends a closure keeps the variable; what takes over the register is something else."""
    from reblox.bytecode import decompile
    text = """
local function make(a)
	local keep
	do
		local count = a.Start
		keep = function() count += 1 return count end
		count = a.Next
	end
	%s
	return keep
end
return make"""
    for name, line in (("reused", "local other = a.Other print(other)"), ("direct", "print(a.Other)")):
        (tmp_path / f"{name}.luau").write_text(text % line, encoding="utf-8", newline="\n")
    script = decompile.__file__.replace("decompile.py", "compile.luau")
    subprocess.run([LUNE, "run", script, tmp_path.as_posix(), "1"], check=True, capture_output=True)
    left, right = (read((tmp_path / f"{n}.1.luac").read_bytes(), False) for n in ("reused", "direct"))
    assert [(r.path, r.why) for r in compare(left, right) if not r.same] == []


# (one way to write it, the same another way, something else)
PAIRS = {
    "constant strings joined": (
        'return function(a) error("only " .. "in tests" .. a.Name) end',
        'return function(a) error("only in tests" .. a.Name) end',
        'return function(a) error("only in test" .. a.Name) end'),
    "constant held by code that seldom runs": tuple(
        "return function(a)\n" + first + "".join(f"if a.A{n} == {n} then " for n in range(60)) +
        f"a.run(function(x) x[{key}] = 1 end) " + "end " * 60 + "\nend"
        for first, key in (('local key = "price"\n', "key"), ("", '"price"'), ("", '"prize"'))),
}


@pytest.mark.parametrize("name", PAIRS)
def test_constants_worked_out_early(tmp_path, name):
    from reblox.bytecode import decompile
    for which, text in zip(("left", "right", "wrong"), PAIRS[name]):
        (tmp_path / f"{which}.luau").write_text(text, encoding="utf-8", newline="\n")
    script = decompile.__file__.replace("decompile.py", "compile.luau")
    subprocess.run([LUNE, "run", script, tmp_path.as_posix(), "0"], check=True, capture_output=True)
    left, right, wrong = (read((tmp_path / f"{n}.0.luac").read_bytes(), False) for n in ("left", "right", "wrong"))
    for a, b in ((left, right), (right, left)):
        assert [(r.path, r.why) for r in compare(a, b) if not r.same] == []
    assert not all(r.same for r in compare(left, wrong))


def test_functions_that_hold_each_other(tmp_path):
    """What a closure holds counts, whether it goes straight into a variable others hold or through another."""
    from reblox.bytecode import decompile
    text = """
return function(a)
	local first, second
	local b, c = a.One, a.Two
	first = function() return second, b end
	%s
	a.run(first)
end"""
    for name, line in (("left", "second = function() return first, b end"),
                       ("right", "local made = function() return first, b end second = made"),
                       ("wrong", "second = function() return first, c end")):
        (tmp_path / f"{name}.luau").write_text(text % line, encoding="utf-8", newline="\n")
    script = decompile.__file__.replace("decompile.py", "compile.luau")
    subprocess.run([LUNE, "run", script, tmp_path.as_posix(), "0"], check=True, capture_output=True)
    left, right, wrong = (read((tmp_path / f"{n}.0.luac").read_bytes(), False) for n in ("left", "right", "wrong"))
    assert [(r.path, r.why) for r in compare(left, right) if not r.same] == []
    assert not all(r.same for r in compare(left, wrong))


def test_check_sources(build):
    data = build("base")
    ok, text = decompile_one(data, "raw")
    assert ok, text
    out = check_sources({"good": (data, text), "wrong": (data, BASE.replace("* 2", "* 3")), "broken": (data, "local =")},
                        LUNE, "raw")
    assert out["good"]["same"] == out["good"]["functions"] == 2 and out["good"]["differ"] == []
    assert [d["path"] for d in out["wrong"]["differ"]] == [[0]]
    assert "does not compile" in out["broken"]["error"]


def test_command_line(build, tmp_path, capsys):
    (tmp_path / "chunks").mkdir()
    (tmp_path / "chunks" / "a.luac").write_bytes(build("base"))
    assert cli.main(["decompile", "--out", str(tmp_path), "--raw", "--check"]) == 0
    assert "2/2 functions do the same" in capsys.readouterr().out
    assert json.loads((tmp_path / "check.json").read_text())["a"]["same"] == 2


def test_a_value_only_dead_code_uses_does_not_count(tmp_path):
    """A constant switch turns a branch off; one build still hands the branch its variables, another drops them."""
    from reblox.bytecode import decompile
    text = """
local far = tick()
return function(run, a)
	local switch
	run(function()
		print(a.Name)
		if %s then print(far) end
	end)
end"""
    for name, line in (("off", "switch"), ("on", "a.Far")):
        (tmp_path / f"{name}.luau").write_text(text % line, encoding="utf-8", newline="\n")
    script = decompile.__file__.replace("decompile.py", "compile.luau")
    for level in "02":
        subprocess.run([LUNE, "run", script, tmp_path.as_posix(), level], check=True, capture_output=True)
    kept, dropped, needed = (read((tmp_path / n).read_bytes(), False) for n in ("off.0.luac", "off.2.luac", "on.2.luac"))
    ups = [[f.ups for f in c.functions] for c in (kept, dropped)]
    assert sum(ups[0]) > sum(ups[1])                     # else this tests nothing
    assert [(r.path, r.why) for r in compare(kept, dropped) if not r.same] == []
    assert not all(r.same for r in compare(kept, needed))
