"""The decompiler: its text on small programs, and that the text behaves like the program it came from."""
import os
import re
import struct
import subprocess
import sys

import pytest

from reblox.bytecode import decompile
from reblox.bytecode.decompile import check_sources, decompile_one
from reblox.bytecode.live import OPS
from reblox.bytecode.source import comment, component, number
from reblox.check import find_lune
from reblox.cli import main

LUNE = find_lune()
needs_lune = pytest.mark.skipif(not LUNE, reason="needs lune (it holds the Luau compiler)")

COMPILE = """
local fs, luau, process = require("@lune/fs"), require("@lune/luau"), require("@lune/process")
local dir = process.args[1]
for _, f in fs.readDir(dir) do
	local name = f:match("^(.+)%.src$")
	if name then
		for level = 0, 2 do
			fs.writeFile(`{dir}/{name}_{level}.luac`, luau.compile(fs.readFile(`{dir}/{f}`),
				{ optimizationLevel = level, debugLevel = if level == 0 then 2 else 0 }))
		end
	end
end
"""
RUN = """
local fs, luau, process = require("@lune/fs"), require("@lune/luau"), require("@lune/process")
local dir = process.args[1]
local function run(code)
	local log = {}
	local function t(...)
		local line = {}
		for i = 1, select("#", ...) do line[i] = tostring((select(i, ...))) end
		table.insert(log, table.concat(line, " "))
		return ...
	end
	local ok, f = pcall(luau.load, code, { debugName = "x" })
	if not ok then return "does not load: " .. tostring(f) end
	local fine, err = pcall(f, t)
	if not fine then table.insert(log, "error " .. tostring(err):gsub("^.-:%d+: ", "")) end
	return table.concat(log, "\\n")
end
for _, f in fs.readDir(dir) do
	local name = f:match("^(.+)%.luac$")
	if name then
		local a, b = run(fs.readFile(`{dir}/{f}`)), run(fs.readFile(`{dir}/{name}.luau`))
		if a == "" then print(name, "logs nothing") elseif a ~= b then print(name, "expected", a, "got", b) end
	end
end
print("done")
"""

PROGRAMS = {
    # a loop followed by a jump: the compiler folds the loop's exit into that jump
    "for_then_jump": """
for a = 1, 3 do
	if a ~= 2 then for b = 3, 1, -1 do t("in", a, b) end else t("two") end
end
while true do
	for i = 1, 2 do t("w", i) end
	if t(true) then break end
end""",
    # an open call as the last value of a table that is not used on the spot
    "open_table": """
local function many(n) if n == 0 then return end return n, many(n - 1) end
local a = { 9, 8, many(4) }
a[1] = t(#a)
local b = { many(3) }
t(#b, b[3], a[6], select("#", many(5)))""",
    "varargs": """
local function f(first, ...)
	local n = select("#", ...)
	local all = { first, ... }
	return n, #all, ...
end
t(f(1, 2, 3))
t((f(1, 2, 3)))
t(f())""",
    "closures": """
local list, shared = {}, 0
for i = 1, 3 do
	local own = i * 10
	list[i] = function(add) own += add shared += 1 return own, i, shared end
end
for _, f in list do t(f(1)) t(f(2)) end
local function fib(n) return if n < 2 then n else fib(n - 1) + fib(n - 2) end
t(fib(12), shared)""",
    "conditions": """
for _, v in { 0, 1, 2, "a", false, true } do
	local a = v == 1 or v == "a" and "text" or not v
	local b = if v then "yes" elseif v == nil then "none" else "no"
	if (v == 0 or v == 2) and a ~= true then t("both", a, b) elseif v and not (b == "no") then t("one", a, b) else t("rest", a, b) end
end""",
    "loops": """
local n = 0
repeat
	n += 1
	local odd = n % 2 == 1
	if odd then continue end
	t("even", n)
until n >= 7
while n > 0 do
	n -= 2
	if n == 3 then break end
	for k, v in pairs({ n }) do t(k, v) end
	for i, v in ipairs({ "x", "y", "z" }) do if i == 2 then continue end t(i, v) end
end
for x = 0, 1, 0.25 do t(x) end""",
    "tables": """
local o = { name = "o", 1, 2, [10] = "ten", inner = { deep = { 5 } }, ["a b"] = true }
function o.plain(x) return x * 2 end
function o:method(x) return self.name .. x end
o.inner.deep[1] += 3
o["a b"] = nil
t(o.plain(4), o:method("!"), o.inner.deep[1], #o, o[10], o["a b"])
local a, b = 1, 2
a, b = b, a
t(a, b, `{a} and {b}: {o.name}%`)""",
    "arithmetic": """
local a, b = 7, 2
t(a + b, a - b, a * b, a / b, a % b, a // b, a ^ b, -a, #"abc", (a + b) * 2, a - (b - 1), 2 ^ -1, 1 / 0, "a" .. b .. "c")
t(a < b, a <= b, a > b, a >= b, a == b, a ~= b, not (a < b))
t(string.format("%q", "line\\nquote\\" tab\\t"), 1e300, 0.1, -0.5)""",
    "errors": """
t(pcall(function() error("own", 0) end))
t(pcall(string.rep))
local ok, value = pcall(function(...) return ... end, 1, 2)
t(ok, value)
error("end", 0)""",
}


# far more of something than people write by hand, in the shapes generated code has
MANY = {
    "short_locals": "local function f(...) return ... end\n" + "".join(
        f"do local a, b = f({i}, 2) if a then t(b, a) end end\n" for i in range(130)),
    # most of the room is taken for good, and what is left has to be shared by a block that is one group itself
    "crowded": "local function f(...) return ... end\n" + "".join(f"local k{i} = f({i})\n" for i in range(140))
        + "if k1 then\n" + "".join(f"local a{i}, b{i} = f({i}, 2) t(b{i}, a{i})\n" for i in range(25)) + "end\n"
        + "".join(f"t(k{i}, k{i})\n" for i in range(140)),
    "guards": "local o = { x = false }\nfor i = 1, 2 do\n" + "".join(
        f"if i == {i + 5} then continue end if o.x then t(o.x) break end\n" for i in range(400)) + "t(i) end",
    "nested_tables": "local x = " + "{ " * 25 + "7" + " }" * 25 + "\nlocal n = 0\n"
        "while type(x) == \"table\" do x = x[1] n += 1 end t(x, n)",
}
PROGRAMS.update(MANY)
PROGRAMS["order"] = """
local log, at = {}, 0
local function f(x) at += 1 t(at, x) return x end
local o = setmetatable({}, { __index = function(_, k) t("get", k) return k end, __newindex = function(_, k, v) t("set", k, v) end })
local a, b, c = f(1), o.x, f(2)
t(a, b, c, f(3) + f(4) * f(5), ({ f(6), o.y, f(7) })[2])
local list, i = { 1, 2, 3 }, 1
list[i], list[i + 1] = list[i + 1], list[i]
o.p, o.q = f(8), f(9)
i, list[i] = i + 1, 20
t(i, list[1], list[2], list[3])
local up = 1
local function swap(v) up, log.v = v, up return up end
t(swap(5), log.v, swap(6), log.v)"""
PROGRAMS["worked_out_before_a_loop"] = """
local at, n = 0, 0
local function now() at += 1 return at end
local limit = now() + 4
while limit > now() do n += 1 if n > 20 then break end end
t(at, n)
local last = now() + 3
repeat n += 1 until last < now() or n > 40
t(at, n)
local list = { 1, 2, 3 }
local size = #list
while size > n - 6 do n += 1 list[#list + 1] = n if n > 60 then break end end
t(at, n, #list)"""
PROGRAMS["items_made_after_the_table"] = """
local function at(x, v, a) local bent = t(a * 2) or 1 return x + v * 2 + bent end
local function line(x, v) return { at(x, v, 3), v + 1 } end
t(line(1, 2)[1], line(1, 2)[2])
local function pair(a, b) local x = a or 0 local y = b return { x, y } end
local function framed(x, v) return { w = 3, h = x, place = pair(0, 1), deep = v, at(x, v, 4), "end" } end
t(framed(1, 2).deep, framed(1, 2).place[2], framed(1, 2)[1], framed(1, 2)[2], framed(1, 2).h)
local function item(name) local o = { name = name } o.size = #name return o end
local all = { item("a"), item("bcd") }
t(#all, all[2].size, all[1].name)
local function open(...) local first = t(...) return { first or 0, select(2, ...) } end
t(#open(1, 2, 3), open(1, 2, 3)[3])
local make = ({ function(kind, o) t(kind, #o, o.w, o.text()) return o end })[1]
local function panel(x) return make("list", { w = 3, h = 10, text = function() return 0 end, t(1), make("top", { w = 1, h = 2, t(2), t(3), text = function() return 1 end }), make("box", { t(4), w = 30, wrapped = true, h = 16, side = t.none or 2, text = function() local y = x + 1 return y and y * 2 or 0 end }) }) end
t(#panel(5), panel(6)[3].h, panel(7)[3].side)"""
PROGRAMS["register_used_again_after_a_loop"] = """
local function make(...)
	for _, o in { ... } do if type(o) == "table" then t(o.order, o.tag, o.id, o.on, o.chosen, o.C, o.Empty, o.Grid) else t(o) end end
	return select("#", ...)
end
local function empty(text) return make({ order = 1, text = text }) end
local function grid(p)
	local out = {}
	if p.busy then
		for i = 1, 2 do out[("P-%*"):format(i)] = make(i, make({ tag = "x", id = ("Q.%*"):format(i) })) end
	else
		for k, v in p.list do
			out[("C-%*"):format(k)] = make(k, make({ capture = v, on = k <= p.n, chosen = p.chosen(v), id = ("Z.%*"):format(k) }))
		end
	end
	return make("v", { tag = "col" }, {
		Empty = if #p.list == 0 and not p.busy then empty(p.text) else nil,
		Grid = if #p.list > 0 or p.busy then make("v", { o = 1 }, { C = make(#p.list, out["C-1"]) }) else nil,
	})
end
for _, busy in { true, false } do
	for _, list in { {}, { 4, 5 } } do t(grid({ busy = busy, list = list, n = 1, text = "none", chosen = function(v) return v == 5 end })) end
end"""
# a block that ends in `return` and closes a captured variable: that instruction, not the return, comes last
PROGRAMS["return_from_a_block_with_a_captured_variable"] = """
do
	local a = t(1)
	local function set() a = t(2) end
	set()
	return t(a)
end"""
PROGRAMS["global_called_like_an_unused_variable"] = """
_ = 5
for i = 1, 2 do t(_) end
for k in { 1, 2 } do t(_) for j = 1, 2 do t(_) end end"""
PROGRAMS["local_called_select"] = """
local select = t(3)
local function many() return 1, 2, 3 end
local list = { t(1), t(2), t(3), t(4), t(5), t(6), t(7), t(8), t(9), t(10), t(11), t(12), t(13), t(14), t(15), t(16), t(17),
	{ [1] = "one", [2] = "two" }, { [2] = "b", [1] = "a" }, many() }
t(select, #list, list[18][2], list[19][1], list[20], list[22])"""
# `cfg.on` is fetched in one instruction, but the call before it changes what it holds
PROGRAMS["call_that_changes_a_field_of_a_global"] = """
getfenv()["cfg"] = { on = false }
local function bump() getfenv()["cfg"].on = true return 2 end
local a, b = t(1), t(3)
if bump() >= (cfg.on and a or b) then t("yes") else t("no") end
getfenv()["cfg"].on = false
t(bump() > (cfg.on and a or b))"""
PROGRAMS["conditions"] = """
local function range(x, lo, hi) return x >= lo and x <= hi end
local function either(c, x, y) if c then return x end return y end
local function pick(c, x, y) return if c then x else y end
for x = 0, 6 do
	local odd = x % 2 == 1
	if (x >= 1 and x <= 3) or x == 5 then t("in", x) else t("out", x) end
	if not (x > 1 and x < 4) and (odd or x == 0) then t("edge", x) end
	t(range(x, 2, 4), either(odd, nil, x), pick(odd, false, x), odd and nil or x, if x > 3 then "big" elseif odd then "odd" else nil)
end
local function param(a, b) a = a or 1 local g = function() a += b return a end b = 10 return g(), g() end
t(param(nil, 2))
t(math.max(1, 2, math.floor(2.5)), string.byte("a"), bit32.band(6, 3), select("#", nil, nil), type(nil))"""


PROGRAMS["text_with_values_in_it"] = r"""
local o = setmetatable({}, { __tostring = function() return "{o}`" end })
local function two() return 1, 2 end
t(`a {o} \`b\` \{{1 + 2}} "{o}" 100% \\ \n{ ({ 1 })[1] }`, `{two()}`, (`{o}`):upper(), #`{o}{o}`)
t(("%*"):format(two()), ("%s %*"):format(1, 2), ("%*"):format("x"), (pcall(string.format, "%* %*", 1)))
local function said(x) return `<{x}>` end
t(said(two()), said(nil), ({ [`{two()}`] = 1 })["1"])"""
PROGRAMS["text_of_several_lines"] = r"""
local s = "one line of this text\nand another ]] one\n\tand the last of them \"quoted\" ends in ]"
t(s, #s, ({ [s] = 5 })[s])
t("\nstarts with a line break\nand is long enough to be written as it is\n", "short\n\n")
t("a return\r\nin a text of several lines\nthat has to keep it as it was before", ("a\nb\nc is a text a method is called on, of more than sixty"):upper())"""
PROGRAMS["calls_cut_down_to_one_value"] = """
local function one(x) if x then return x end return (t(x)) end
local function deep(x) return one(x) end
local function none(x) if x then return x end end
local function many() return 1, 2 end
local set = function() return 1 end
if t(true) then set = many end
t((one(1))) t((deep())) t((none())) t((many())) t((set())) t((string.byte("ab", 1, 2))) t((table.remove({}))) t((math.floor(2.5)))
t(#{ (none()) }, #{ (many()) }, #{ (type(1)) })
local a, b = 0, (many())
a, b = many(), (many())
t(a, b)"""
PROGRAMS["loop_left_with_or_without_a_value"] = """
local function find(list, want)
	local found
	for i, v in list do if v == want then found = i break end end
	if found == nil then found = "none" end
	return found
end
local function first(list) for _, v in list do if v > 2 then return v end end return 0 end
for _, w in { 1, 3, 9 } do
	local a, b = first({ w, 1 }), first({ 1, w, 4 })
	t(find({ 1, 2, 3 }, w), a, b)
end"""
PROGRAMS["tests_of_one_value"] = """
local function kind(x)
	if x == 1 then return "one" end
	if x == 2 then t("two") return "two" end
	if x == nil then return "nothing" end
	if x == "a" then return "text" else t("other") end
	if type(x) == "table" then return "table" end
	return x
end
t(kind(1), kind(2), kind(), kind("a"), kind({}), kind(7))
for i = 1, 4 do
	if i == 1 then continue end
	if i == 2 then t("second") continue end
	if i == 4 then break end
	t(i)
end"""


def lune(tmp_path, script, folder):
    p = tmp_path / "script.luau"
    p.write_text(script, encoding="utf-8")
    r = subprocess.run([LUNE, "run", str(p), str(folder)], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    return r.stdout


@pytest.fixture(scope="module")
def compiled(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("programs")
    folder = tmp / "chunks"
    folder.mkdir()
    for name, text in {**{k: "local t = ...\n" + v for k, v in PROGRAMS.items()}, "style": STYLE}.items():
        (folder / f"{name}.src").write_text(text, encoding="utf-8")
    lune(tmp, COMPILE, folder)
    return folder


# the shapes that rebuild/messages.py, assets/refs.py and containers.layout look for in decompiled text
STYLE = """
local Replicated = game:GetService("ReplicatedStorage")
local remote = Replicated:WaitForChild("Remotes").Buy
local Module = require(Replicated.Module)
remote.OnClientEvent:Connect(function(item, count)
	Module.show(item, count)
end)
remote.OnClientInvoke = function(x) return x end
remote:FireServer("sword", 2)
return { Icon = "rbxassetid://1" }
"""


@needs_lune
def test_decompiled_programs_behave_like_the_originals(compiled, tmp_path):
    made = [p for p in sorted(compiled.glob("*.luac")) if not p.name.startswith("style")]
    assert len(made) == 3 * len(PROGRAMS)
    for p in made:
        ok, text = decompile_one(p.read_bytes(), "raw")
        assert ok, (p.name, text)
        p.with_suffix(".luau").write_text(text, encoding="utf-8", newline="\n")
    kept = tmp_path / "pairs"
    kept.mkdir()
    for p in made:
        for q in (p, p.with_suffix(".luau")):
            (kept / q.name).write_bytes(q.read_bytes())
    assert lune(tmp_path, RUN, kept).strip() == "done"


@needs_lune
def test_decompiled_programs_do_the_same_in_every_branch(compiled):
    """Also what running cannot show, such as a write to a global the program never had."""
    made = {p.stem: p.read_bytes() for p in compiled.glob("*.luac")}
    out = check_sources({k: (data, decompile_one(data, "raw")[1]) for k, data in made.items()}, LUNE, "raw")
    assert len(out) == len(made)
    assert {k: v.get("error") or v["differ"] for k, v in out.items() if v.get("error") or v["differ"]} == {}


@needs_lune
@pytest.mark.parametrize("level", [0, 1, 2])
def test_text_has_the_shapes_later_steps_look_for(compiled, level):
    ok, text = decompile_one((compiled / f"style_{level}.luac").read_bytes())
    assert ok, text
    assert 'game:GetService("ReplicatedStorage")' in text and ':WaitForChild("Remotes")' in text
    assert re.search(r"\.OnClientEvent:Connect\(function\(\w+, \w+\)", text)
    assert re.search(r"\.OnClientInvoke = function\(\w+\)", text)
    assert re.search(r':FireServer\("sword", 2\)', text) and re.search(r'Icon\W* = "rbxassetid://1"', text)


@needs_lune
@pytest.mark.parametrize("level", (0, 1, 2))
def test_items_stay_in_their_table(compiled, level):
    ok, text = decompile_one((compiled / f"items_made_after_the_table_{level}.luac").read_bytes(), "raw")
    assert ok and "table.move" not in text, text


@needs_lune
def test_text_reads_like_written_code(tmp_path):
    (tmp_path / "x.src").write_text("""
local t, o = ...
o.a, o.b = o.b, o.a
if (o.x >= 1 and o.x <= 3) or o.y then t(1) end
return function(c, x, y) return if c then x else y end
""", encoding="utf-8")
    lune(tmp_path, COMPILE, tmp_path)
    ok, text = decompile_one((tmp_path / "x_1.luac").read_bytes(), "raw")
    assert ok, text
    assert re.search(r"(\w+)\.a, \1\.b = \1\.b, \1\.a", text), text
    assert re.search(r"if (\w+)\.x >= 1 and \1\.x <= 3 or \1\.y then", text), text
    assert re.search(r"return if \w+ then \w+ else \w+", text), text


def _file(version, word=b"print"):
    """`print("hello")` as each version of the format stores it."""
    def op(name, a=0, rest=0):
        return struct.pack("<I", OPS.index(name) | a << 8 | rest << 16)
    code = [op("GETGLOBAL"), struct.pack("<I", 0), op("LOADK", 1, 1), op("CALL", 0, 2 | 1 << 8), op("RETURN", 0, 1)]
    f = bytes([2, 0, 0, 1])                                             # registers, parameters, upvalues, vararg
    f += b"\0\0" if version > 3 else b""                                # flags, size of the types
    f += bytes([len(code)]) + b"".join(code) + b"\2\3\1\3\2"            # two string constants
    f += b"\0" + b"\1\0" + b"\0\0"                                      # functions inside, line, name, no debug data
    f += b"\1\0\3" if version == 11 else b""
    head = bytes([version]) + (b"\1" if version > 3 else b"")
    size = bytes([len(f)]) if version > 11 else b""
    return head + bytes([2, len(word)]) + word + b"\5hello" + b"\1" + size + f + b"\0"


@pytest.mark.parametrize("version", range(3, 15))
def test_every_version_of_the_format(version):
    ok, text = decompile_one(_file(version), "raw")
    assert ok and 'print("hello")' in text, text


@pytest.mark.parametrize("version", [0, 2, 15, 255])
def test_other_versions_are_refused(version):
    data = bytearray(_file(14))
    data[0] = version
    ok, text = decompile_one(bytes(data), "raw")
    assert not ok and "version" in text


def test_a_global_no_source_could_name_is_refused():
    ok, text = decompile_one(_file(14, b"a b"), "raw")
    assert not ok and "not an identifier" in text


def test_one_file_on_the_command_line(tmp_path, capsys):
    (tmp_path / "x.luac").write_bytes(_file(6))
    assert main(["decompile", str(tmp_path / "x.luac")]) == 0
    assert 'print("hello")' in capsys.readouterr().out
    (tmp_path / "x.luac").write_bytes(_file(6).replace(b"hello", "h\u4e16xy"[:3].encode()))
    r = subprocess.run([sys.executable, "-m", "reblox.cli", "decompile", str(tmp_path / "x.luac")],
                       capture_output=True, env={**os.environ, "PYTHONIOENCODING": "cp1252"})
    assert r.returncode == 0 and 'print("h\u4e16x")' in r.stdout.decode("utf-8"), r.stderr
    (tmp_path / "x.luac").write_bytes(_file(6)[:20])
    assert main(["decompile", str(tmp_path / "x.luac")]) == 1
    said = capsys.readouterr()
    assert not said.out and said.err


@needs_lune
def test_damaged_bytecode_is_reported_and_never_escapes(compiled):
    good = (compiled / "closures_1.luac").read_bytes()
    for cut in range(0, len(good) - 1, 7):
        ok, text = decompile_one(good[:cut], "raw")
        assert not ok and text
    for i in range(0, len(good), 5):  # any answer will do, as long as one comes back
        decompile_one(good[:i] + bytes([good[i] ^ 0x15]) + good[i + 1:], "raw")


@needs_lune
def test_a_list_that_holds_numbered_tables_stays_one_table(compiled):
    for level in (0, 1, 2):
        ok, text = decompile_one((compiled / f"local_called_select_{level}.luac").read_bytes(), "raw")
        assert ok and "table.move" not in text and "(...)" not in text, text


@needs_lune
def test_exit_code_tells_whether_the_check_found_a_difference(compiled, tmp_path, monkeypatch, capsys):
    (tmp_path / "chunks").mkdir()
    (tmp_path / "chunks" / "a.luac").write_bytes((compiled / "closures_1.luac").read_bytes())
    command = ["decompile", "--in", str(tmp_path / "chunks"), "--out", str(tmp_path), "--check"]
    assert main(command) == 0
    assert " 0 differ, 0 not compared" in capsys.readouterr().out
    real = decompile.decompile_one
    monkeypatch.setattr(decompile, "decompile_one", lambda *a: (True, real(*a)[1].replace("10", "11")))
    assert main(command) == decompile.DIFFERS
    assert "DIFFERS a function" in capsys.readouterr().out
    monkeypatch.setattr(decompile, "decompile_one", lambda *a: (True, "not luau ("))
    assert main(command) == decompile.DIFFERS
    assert "NOT CHECKED a" in capsys.readouterr().out


def test_a_line_break_in_a_name_does_not_leave_the_comment():
    assert comment("=Workspace.a\nprint(1)\r\0b") == "=Workspace.a\\x0Aprint(1)\\x0D\\x00b"


NAMES = """
local remotes = require("./shared/event-names.luau")
local init = require("../Queue/init")
local Button = base:extend("Button")
local C = {}
C.__index = C
function C.new(speed)
	local o = setmetatable({ _speed = speed }, C)
	return o
end
function C:run(a) print(self._speed, a) self:stop() return function(b) return a, b end end
function C.stop(it) it.on = false end
function C:copy() local other = setmetatable({}, C) other.on = self.on return other end
function C.isC(x) return x.on ~= nil end
function C.Wrap(x) return x.on end
print(C.Wrap(C.new(1)), init, remotes, Button)
local plain = {}
function plain.twice(x) return x.n * 2 end
input.InputBegan:Connect(function(a, b) print(a, b) end)
local good, bad = pcall(print)
print(good, bad)
return C, plain"""


@needs_lune
def test_names_come_from_what_the_script_does(tmp_path):
    (tmp_path / "x.luau").write_text(NAMES, encoding="utf-8", newline="\n")
    script = decompile.__file__.replace("decompile.py", "compile.luau")
    subprocess.run([LUNE, "run", script, tmp_path.as_posix(), "1"], check=True, capture_output=True)
    data = (tmp_path / "x.1.luac").read_bytes()
    ok, text = decompile_one(data, "raw")
    assert ok, text
    for want in ('local eventNames = require("./shared/event-names.luau")', 'local Queue = require("../Queue/init")',
                 'local Button = base:extend("Button")', ".new(speed)", ":run(p1)", "self._speed, p1", ":stop()\n\tself.on = false",
                 "return function(p2)\n\t\treturn p1, p2", "local object = setmetatable({}", "object.on = self.on",
                 "Connect(function(input2, gameProcessed)", "local ok, v"):
        assert want in text, (want, text)
    # called with a dot, or a table that is no class: nothing says the first parameter is `self`
    assert re.search(r"function \w+\.Wrap\(p1\)", text) and re.search(r"function \w+\.twice\(p1\)", text), text
    checked = check_sources({"x": (data, text)}, LUNE, "raw")["x"]
    assert not checked["differ"] and checked["same"] == checked["places"]


@needs_lune
def test_a_script_with_a_global_called_self_keeps_it(tmp_path):
    (tmp_path / "x.luau").write_text("local C = {} C.__index = C\nfunction C.go(a) print(a.b, self) end\nreturn C", encoding="utf-8")
    script = decompile.__file__.replace("decompile.py", "compile.luau")
    subprocess.run([LUNE, "run", script, tmp_path.as_posix(), "1"], check=True, capture_output=True)
    ok, text = decompile_one((tmp_path / "x.1.luac").read_bytes(), "raw")
    assert ok and re.search(r"function \w+\.go\(self2\)\n\tprint\(self2\.b, self\)", text), text


def written(tmp_path, source, level=1):
    """What a script reads like after compiling and decompiling it."""
    (tmp_path / "x.luau").write_text(source, encoding="utf-8", newline="\n")
    script = decompile.__file__.replace("decompile.py", "compile.luau")
    subprocess.run([LUNE, "run", script, tmp_path.as_posix(), str(level)], check=True, capture_output=True)
    ok, text = decompile_one((tmp_path / f"x.{level}.luac").read_bytes(), "raw")
    assert ok, text
    return text


LAYOUT = {
    "values in a string": (r'print(`a {x}: "{y.z}" 5% \{\}`)', r'print(`a {x}: "{y.z}" 5% \{}`)'),
    "a table in a string": ('print(`{ { x } }`)', 'print(`{ {x}}`)'),
    "a method of such a string": ('print((`{x}!`):upper())', 'print((`{x}!`):upper())'),
    "a format that is no such string": ('print(("%d %*"):format(x, y))', 'print(("%d %*"):format(x, y))'),
    "a string of several lines": (f'x = "{"a" * 40}\\n]]\\n{"b" * 20}"', f'x = [=[\n{"a" * 40}\n]]\n{"b" * 20}]=]'),
    "one value for certain": ('print((tostring(x)))', 'print(tostring(x))'),
    "perhaps two values": ('print((x()))', 'print((x()))'),
    "a library function replaced": ('print((tostring(x)))\ngetfenv().tostring = x', 'print((tostring(x)))'),
    "one the script sets": ('print((tostring(x)))\ntostring = x', 'print((tostring(x)))'),
    "numbers": ('print(1e300, 1e-7, 2^60, 123456789, 5e15, 0.1)', 'print(1e300, 1e-7, 1152921504606846976, 123456789, 5e15, 0.1)'),
    "functions apart": ('print(1)\nlocal function f() print(2) end\nprint(f, f)', 'print(1)\n\nlocal function f()\n\tprint(2)\nend\n\nprint('),
    "tests of one value": ('local a = ...\nif a == 1 then return 1 end\nif a == 2 then return 2 end\nreturn 3',
                           'if v1 == 1 then\n\treturn 1\nelseif v1 == 2 then\n\treturn 2\nend\nreturn 3'),
    "a long call": (f'print({", ".join(f"variable{i}" for i in range(12))})', 'print(\n\tvariable0,\n\tvariable1,'),
    "a long test": (f'if {" and ".join(f"variable{i}" for i in range(12))} then print(1) end',
                    'if\n\tvariable0\n\tand variable1\n'),
}


@needs_lune
@pytest.mark.parametrize("case", LAYOUT)
def test_layout(tmp_path, case):
    source, want = LAYOUT[case]
    text = written(tmp_path, source)
    assert want in text, text


@needs_lune
def test_what_a_loop_found_needs_no_flag(tmp_path):
    text = written(tmp_path, """
local function first(list) for _, v in list do if v > 2 then return v end end return 0 end
local x = first(...)
print(x, x)""", 2)
    assert "step" not in text and re.search(r"local (\w+) = 0\nfor .*?\n\t\t\1 = v\n\t\tbreak", text, re.S), text


@needs_lune
def test_types_of_parameters_the_bytecode_kept(tmp_path):
    source = """local m = {}
function m.go(a: number, b: string?, c: (() -> ())?, d, e: { number }, f: boolean, ...: number) print(a, b, c, d, e, f, ...) end
function m.run(self: {}, n: number) print(self.x, n) return `{function(z: number)
	return z
end}` end
return m"""
    text = written(tmp_path, source, 2)
    assert re.search(r"go\((\w+): number, \w+: string\?, \w+: \(\(\.\.\.any\) -> \.\.\.any\)\?, \w+, \w+: \{\}, \w+: boolean, \.\.\.\)", text), text
    checked = check_sources({"x": ((tmp_path / "x.2.luac").read_bytes(), text)}, LUNE, "raw")["x"]
    assert checked["same"] == checked["places"], checked


@needs_lune
def test_a_method_is_written_without_the_type_of_self(tmp_path):
    text = written(tmp_path, """local m = {} m.__index = m
function m.new(n: number) local self = setmetatable({}, m) self.n = n return self end
function m.add(self: {}, n: number) self.n += n return self.n end
return m""", 2)
    assert ": {}" not in text and re.search(r"add\((?:self, |)\w+: number\)", text), text


def test_numbers_of_a_vector_are_as_short_as_32_bits_allow():
    exact = struct.unpack("<f", struct.pack("<f", 0.1))[0]
    assert component(exact) == "0.1" and component(0.1) == "0.1" and component(1 / 3) == number(1 / 3)
    for v in (exact, 1 / 3, 5e-324, 1e15, 1e16, 1.5e300, 123456789012345680000.0, -2.5, 0.0001, 1e-05):
        assert float(number(v)) == v
    assert number(-0.0) == "-0" and component(float("inf")) == "math.huge"


def test_variables_that_only_get_values_together_have_names(tmp_path):
    source = """local function pick(i)
	if i == 1 then return 0, nil, nil end
	return 1, "x", false
end
local a, b, c
if unknown then a, b, c = pick(1) else a, b, c = pick(2) end
print(function() a = 2 b = 3 c = 4 end, a, b, c)
"""
    text = written(tmp_path, source, 2)
    assert re.search(r"(\w+), (\w+), (\w+) = 0, nil, nil\n(?s:.*)print\((?s:.*)end, \1, \2, \3\)", text), text
