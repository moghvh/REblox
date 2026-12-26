"""`check`: recording live tables, and judging recovered functions against what they did next."""
import json
import math
import random
import struct
import subprocess
import threading
import time
from pathlib import Path

import pytest
from test_dump import closure, variable
from test_live_functions import GET, Heap

from reblox import check
from reblox.check import record as R
from reblox.cli import main
from reblox.proc.source import BytesSource

LUNE = check.find_lune()
needs_lune = pytest.mark.skipif(not LUNE, reason="needs lune")


class Moving(BytesSource):
    """A heap that can change while it is read."""

    def __init__(self, h):
        super().__init__({h.base: b""})
        self._blocks = {h.base: h.b}

    def read(self, addr, n):
        b = super().read(addr, n)
        return bytes(b) if b is not None else None


def node(h, table, key):
    return R.Reader(Moving(h)).slots(table)[key] - h.base


def put(h, table, key, value):
    o = node(h, table, key)
    h.b[o:o + 12] = h.tv(value)[:12]
    h.b[o + 12] = h.tv(value)[12]


def num(v):
    return "n" + struct.pack(">d", v).hex()


SCRIPT = """-- =ReplicatedStorage.Body
-- captured_1_0 = native function
-- Body = =ReplicatedStorage.Body table {__index, new, step}

local captured_1_0 = captured_1_0

function new(speed)
	return setmetatable({ _speed = speed }, Body)
end

local function __index(data, key)
	if key == "double" then
		return data._speed * 2
	end
	return nil
end

function step(state, now)
	state.x = state.x + state.v * (now - state.t)
	state.t = now
end
"""
SPEC = """return {
	name = "Body.step", script = "ReplicatedStorage/Body.luau", functions = { "step" },
	keys = { "bodyX", "bodyV", "bodyT" }, inputs = { "bodyT" }, predicts = { "bodyX" },
	when = function(a, after) return after.bodyT > a.bodyT end,
	run = function(m, a, after)
		local s = { x = a.bodyX, v = a.bodyV, t = a.bodyT }
		m.fn.step(s, after.bodyT)
		return { bodyX = s.x }
	end,
}
"""


@pytest.fixture
def dump(tmp_path):
    d = tmp_path / "dump"
    (d / "scripts" / "ReplicatedStorage").mkdir(parents=True)
    (d / "scripts" / "ReplicatedStorage" / "Body.luau").write_text(SCRIPT, encoding="utf-8")
    row = {"file": "ReplicatedStorage/Body.luau", "script": "=ReplicatedStorage.Body", "name": "step", "line": 5,
           "label": "step", "captured": []}
    (d / "functions.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
    (tmp_path / "body.luau").write_text(SPEC, encoding="utf-8")
    return tmp_path


def states(tmp_path, rule, n=40):
    x, t, rows = 1.0, 0.0, []
    for i in range(n):
        rows.append({"id": "a", "gap": .002, "f": {"bodyX": num(x), "bodyV": num(3.0), "bodyT": num(t)}})
        x, t = rule(x, .25 + i / 64), t + .25 + i / 64
    p = tmp_path / "s.jsonl"
    p.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    return str(p)


def test_finds_tables_by_all_their_keys():
    h = Heap()
    a = h.table([(b"alpha", 1.0), (b"beta", 2.0)])[1]
    h.table([(b"alpha", 1.0)])
    b = h.table([(b"beta", 2.0), (b"gamma", 1.0)])[1]
    assert R.find_tables(h.source(), [("alpha", "beta"), ("gamma",), ("delta",)]) == [[a], [b], []]


def test_data_that_only_starts_like_a_table_is_not_one():
    h = Heap()
    a = h.table([(b"alpha", 1.0), (b"beta", 2.0)])[1]
    # claims 2^18 slots from the real table's slots on, but its mask byte does not say so
    fake = h.put(bytes([6, 0, 0, 0, 18, 0]) + bytes(26) + h.b[a - h.base + 32:a - h.base + 40] + bytes(8))
    assert R.find_tables(h.source(), [("alpha", "beta")]) == [[a]]
    assert R.Reader(h.source()).slots(fake) is None


def test_a_list_is_read_even_when_the_shared_empty_slot_is_not_in_the_snapshot():
    h = Heap()
    t = h.table([(b"alpha", 1.0)])[1]
    array = h.put(struct.pack("<dQdQ", 7.0, 3, 8.0, 3))
    at = t - h.base
    size, node, arr = R._ARRAY_SIZE, R._NODE, R._NODE + 8
    h.b[at + 4:at + 6] = bytes((0, 0))  # one slot, and the mask that says so too
    h.b[at + size:at + size + 4] = struct.pack("<I", 2)
    h.b[at + node:at + node + 8] = struct.pack("<Q", 0x7FF600001000)
    h.b[at + arr:at + arr + 8] = struct.pack("<Q", array)
    assert len(R.Reader(h.source()).slots(t)) == 2
    h.b[at + 4:at + 6] = bytes((1, 1))  # two slots that cannot be read: the table is not whole
    assert R.Reader(h.source()).slots(t) is None


def test_watch_reads_nested_and_shared_fields_and_notices_moved_storage():
    h = Heap()
    inner = h.table([(b"deep", 5.0)])
    t = h.table([(b"plain", 1.0), (b"inner", inner)])[1]
    cell = variable(h, 9.0)[1]
    w = R.Watch(R.Reader(Moving(h)), t, ["plain", "inner.deep", "@shared"], {"shared": cell})
    assert w.plan()
    w.data = w.read()
    assert w.owned() and [struct.unpack_from("<d", v)[0] for v in w.values()] == [1, 5, 9]
    other = h.table([(b"deep", 6.0)])
    put(h, t, "inner", other)
    w.data = w.read()
    assert not w.owned()  # the inner table is another one now
    assert w.plan()
    w.data = w.read()
    assert struct.unpack_from("<d", w.values()[1])[0] == 6
    h.b[t - h.base + 32:t - h.base + 40] = struct.pack("<Q", h.put(bytes(128)))
    assert not w.owned()


def test_values_the_reader_cannot_describe_are_marked_missing(tmp_path):
    h = Heap()
    f = h.function(b"step", GET, [b"x"], source=b"=ReplicatedStorage.Body")
    closure(h, f)
    (tmp_path / "functions.jsonl").write_text("", encoding="utf-8")
    cap = R.Captured(Moving(h), str(tmp_path), lambda m: None)
    native = closure(h, 0x999)
    scripts = set()
    assert "missing" in cap.encode(*native, "f", scripts)
    lib = h.table([(b"sqrt", native)])[1]
    cap.name_natives({"math": [lib]})
    assert cap.encode(*native, "f", scripts) == {"native": "math.sqrt"}
    cls = h.table([(b"__index", 1.0), (b"size", 4.0)])
    put(h, cls[1], "__index", cls)
    assert cap.encode(*cls, "C", scripts)["table"] == {"__index": {"self": True}, "size": num(4.0)}


@needs_lune
def test_check_records_a_live_table_and_predicts_its_changes(dump, monkeypatch, capsys):
    h = Heap()
    closure(h, h.function(b"step", GET, [b"x"], source=b"=ReplicatedStorage.Body"))
    t = h.table([(b"bodyX", 1.0), (b"bodyV", 3.0), (b"bodyT", 0.0)])[1]
    at = {k: node(h, t, k) for k in ("bodyX", "bodyT")}
    src, stop, moved = Moving(h), threading.Event(), []

    def game():
        x, now = 1.0, 0.0
        while not stop.is_set():
            x, now = x + 3.0 * .0625, now + .0625
            lo, hi = sorted(at.values())
            both = bytearray(h.b[lo:hi + 8])
            for k, v in (("bodyX", x), ("bodyT", now)):
                both[at[k] - lo:at[k] - lo + 8] = struct.pack("<d", v)
            h.b[lo:hi + 8] = both  # one write, as a script that is not interrupted
            moved.append(x)
            time.sleep(.02)
    monkeypatch.setattr("reblox.proc.source.open_source", lambda **k: src)
    g = threading.Thread(target=game)
    g.start()
    try:
        code = main(["check", str(dump / "body.luau"), "--in", str(dump / "dump"), "--out", str(dump / "o"),
                     "--seconds", "2", "--json"])
    finally:
        stop.set()
        g.join()
    r = json.loads(capsys.readouterr().out)["results"][0]
    assert code == 0 and r["objects"] == 1
    assert r["changed"]["total"] >= 20 and r["changed"]["match"] == r["changed"]["total"]
    assert r["controls"]["nothing changes"]["match"] == 0


@needs_lune
def test_a_wrong_function_is_reported_as_wrong(dump):
    args = [LUNE, str(dump / "body.luau"), str(dump / "dump" / "scripts")]
    good = check.judge(*args, states(dump, lambda x, dt: x + 3 * dt), str(dump / "r.json"))
    assert (good["changed"]["match"], good["changed"]["total"]) == (39, 39)
    assert good["mutants"]["caught"] == good["mutants"]["tried"] > 0
    bad = check.judge(*args, states(dump, lambda x, dt: x + 3.001 * dt), str(dump / "r.json"))
    assert bad["changed"]["match"] == 0 and bad["changed"]["errors"] == 0


@needs_lune
def test_objects_made_by_a_recovered_constructor_keep_their_metamethods(dump):
    (dump / "body.luau").write_text(SPEC.replace("return { bodyX = s.x }",
                                                 "return { bodyX = s.x + m.fn.new(a.bodyV).double - 6 }"), encoding="utf-8")
    r = check.judge(LUNE, str(dump / "body.luau"), str(dump / "dump" / "scripts"),
                    states(dump, lambda x, dt: x + 3 * dt), str(dump / "r.json"))
    assert r["changed"]["match"] == 39, r["changed"].get("first_error")


@needs_lune
def test_a_spec_may_not_be_handed_its_own_answer(dump, capsys):
    (dump / "body.luau").write_text(SPEC.replace('inputs = { "bodyT" }', 'inputs = { "bodyT", "bodyX" }'), encoding="utf-8")
    s = states(dump, lambda x, dt: x)
    assert main(["check", str(dump / "body.luau"), "--in", str(dump / "dump"), "--out", str(dump / "o"), "--states", s]) == 1
    assert "own answer" in capsys.readouterr().out


@needs_lune
def test_nothing_moving_is_not_a_pass(dump, capsys):
    s = states(dump, lambda x, dt: x, n=1)
    main(["check", str(dump / "body.luau"), "--in", str(dump / "dump"), "--out", str(dump / "o"), "--states", s])
    assert "NOT TESTED" in capsys.readouterr().out


@needs_lune
@pytest.mark.parametrize("where", ["spec", "script"])
def test_neither_a_spec_nor_a_recovered_script_can_reach_files_or_processes(dump, where):
    probe = "for _, k in { 'require', 'getfenv', 'loadstring', 'process' } do assert(%s == nil, k) end\n"
    named = "({ require = require, getfenv = getfenv, loadstring = loadstring, process = process })[k]"
    file = dump / "body.luau" if where == "spec" else dump / "dump" / "scripts" / "ReplicatedStorage" / "Body.luau"
    file.write_text(probe % named + file.read_text(encoding="utf-8"), encoding="utf-8")
    r = check.judge(LUNE, str(dump / "body.luau"), str(dump / "dump" / "scripts"),
                    states(dump, lambda x, dt: x + 3 * dt), str(dump / "r.json"))
    assert r["changed"]["match"] == 39


@needs_lune
def test_mcp_check_runs_in_the_background_inside_the_workspace(dump, monkeypatch):
    from reblox import mcp_server as M
    monkeypatch.setenv("REBLOX_WORKSPACE", str(dump))
    monkeypatch.setattr(M, "_checks", {})
    states(dump, lambda x, dt: x + 3 * dt)
    assert "outside the workspace" in M.check(["../body.luau"], "dump", "o", states="s.jsonl")
    assert "no such spec" in M.check(["none.luau"], "dump", "o", states="s.jsonl")
    assert "must not start" in M.check(["--pid=1"], "dump", "o", states="s.jsonl")
    assert json.loads(M.check(["body.luau"], "dump", "o", states="s.jsonl"))["state"] == "running"
    M._checks[str((dump / "o").resolve())].wait(60)
    r = json.loads(M.check_status("o"))
    assert r["state"] == "finished" and "39/39 changes predicted" in "\n".join(r["log"])
    assert "not empty" in M.check(["body.luau"], "dump", "o", states="s.jsonl")


@needs_lune
def test_vector_sums_round_after_every_step_like_the_game(tmp_path):
    def single(x):
        return struct.unpack("f", struct.pack("f", x))[0]

    rng = random.Random(1)
    rows, differs = [], 0
    for _ in range(200):
        a, b = ([single(rng.uniform(-300, 300)) for _ in range(3)] for _ in range(2))
        x, y, z = (single(p * q) for p, q in zip(a, b))
        stepwise = single(single(x + y) + z)
        differs += stepwise != single(sum(p * q for p, q in zip(a, b)))
        rows.append("{%s}" % ", ".join(f"{v!r}" for v in (*a, *b, stepwise)))
    assert differs > 20  # rounding once at the end would be noticed
    (tmp_path / "roblox_types.luau").write_bytes((Path(check.__file__).parent / "roblox_types.luau").read_bytes())
    (tmp_path / "t.luau").write_text(
        'local V = require("./roblox_types").Vector3\nfor _, r in {%s} do\n'
        "\tassert(V.new(r[1], r[2], r[3]):Dot(V.new(r[4], r[5], r[6])) == r[7])\nend\nprint('same')\n" % ", ".join(rows),
        encoding="utf-8")
    out = subprocess.run([LUNE, "run", str(tmp_path / "t.luau")], capture_output=True, text=True, timeout=60)
    assert out.stdout.strip() == "same", out.stderr


def _judge(tmp_path, body, rows, *, mode="state", predicts='"y"', extra="", **opts):
    """One made-up function `f(x)`, judged on made-up states."""
    (tmp_path / "s").mkdir(exist_ok=True)
    (tmp_path / "s" / "F.luau").write_text(f"-- =F\n\nfunction f(x)\n{body}\nend\n", encoding="utf-8")
    (tmp_path / "spec.luau").write_text(
        'return { name = "t", script = "F.luau", functions = { "f" }, keys = { "x", "y" }, '
        f'mode = "{mode}", inputs = {{}}, predicts = {{ {predicts} }}, {extra} '
        "run = function(m, a) return { y = m.fn.f(a.x) } end }", encoding="utf-8")
    states = tmp_path / "s.jsonl"
    states.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return check.judge(LUNE, str(tmp_path / "spec.luau"), str(tmp_path / "s"), str(states), str(tmp_path / "r.json"),
                       **opts)


def _rows(n=19, **fields):
    return [{"id": "1", "gap": 0, "f": {k: v(i) for k, v in fields.items()}} for i in range(1, n + 1)]


@needs_lune
def test_a_field_that_was_never_recorded_is_not_predicted(tmp_path):
    r = _judge(tmp_path, "\treturn nil", _rows(x=num))
    assert r["changed"]["total"] == 0 and r["unrecorded"] == ["y"]
    assert "never recorded" in check.summary(r) and "NOT TESTED" in check.summary(r)


@needs_lune
def test_a_specs_own_scale_is_reported(tmp_path):
    r = _judge(tmp_path, "\treturn x * 100", _rows(x=num, y=lambda i: num(i + 1)),
               extra="scale = function() return 1e30 end,")
    assert "own `scale`" in check.summary(r)


@needs_lune
def test_distance_from_the_origin_does_not_excuse_a_wrong_rotation(tmp_path):
    def cf(i):
        c, s = math.cos(i / 10), math.sin(i / 10)
        return {"cf": [10000, 0, 0, c, 0, s, 0, 1, 0, -s, 0, c]}

    rows = _rows(x=lambda i: num(i / 10), y=cf)
    body = "\treturn CFrame.new(10000, 0, 0) * CFrame.Angles(0, x * %s, 0)"
    assert _judge(tmp_path, body % 1.05, rows)["changed"]["match"] == 0
    assert _judge(tmp_path, body % 1, rows)["changed"]["match"] == 19


@needs_lune
def test_an_infinite_previous_value_does_not_excuse_any_answer(tmp_path):
    rows = [{"id": str(i), "gap": 0, "f": {"x": num(1), "y": num(y)}} for i in range(5) for y in (-math.inf, 7)]
    r = _judge(tmp_path, "\treturn x * 0 - 12345", rows, mode="step")
    assert (r["changed"]["total"], r["changed"]["match"], r["unchanged"]["total"]) == (5, 0, 0)


@needs_lune
def test_an_altered_copy_that_never_ends_keeps_the_result(tmp_path):
    body = "\tlocal i = 0\n\twhile i < x do\n\t\ti += 1\n\tend\n\treturn i"
    r = _judge(tmp_path, body, _rows(x=num, y=num), stall=3, timeout=60)
    assert r["changed"]["match"] == 19 and r["mutants"]["tried"] < r["mutants"]["planned"]
    assert "stopped after" in check.summary(r)


@needs_lune
def test_nothing_recorded_fails_the_check(dump, capsys):
    (dump / "none.jsonl").write_text("", encoding="utf-8")
    assert main(["check", str(dump / "body.luau"), "--in", str(dump / "dump"), "--out", str(dump / "o"),
                 "--states", str(dump / "none.jsonl")]) == 1
    assert "nothing was recorded" in capsys.readouterr().out
