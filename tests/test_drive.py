"""Input driver tests. FakeBackend / dry-run only: no real OS input is ever sent."""
import json

import pytest

from reblox.cli import main
from reblox.drive.backend import FakeBackend
from reblox.drive.runner import run_schedule, wait_for_focus
from reblox.drive.schedule import (ScheduleError, excitation, load_schedule, save_schedule,
                                       schedule_hash, validate_schedule)

PID = 4242


def sched(*steps):
    return {"seed": 7, "steps": [dict(t=t, action=a, **({"key": k} if k else {})) for t, a, k in steps]}


SIMPLE = sched((0.0, "down", "W"), (0.05, "up", "W"), (0.1, "down", "A"), (0.15, "up", "A"))


def run(schedule, backend, **kw):
    kw.setdefault("poll_interval", 0.001)
    return run_schedule(schedule, PID, backend, **kw)


# ---- schedule ----

def test_validation_accepts_and_canonicalises():
    out = validate_schedule(sched((0, "down", "w"), (1, "wait", None), (2, "up", "W")))
    assert [s["key"] for s in out if "key" in s] == ["W", "W"]


@pytest.mark.parametrize("steps", [
    [(1, "down", "W"), (0, "up", "W")],            # unsorted
    [(0, "down", "W")],                            # never released
    [(0, "up", "W")],                              # up without down
    [(0, "down", "W"), (1, "down", "W"), (2, "up", "W")],
    [(0, "press", "W")],
    [(-1, "down", "W"), (1, "up", "W")],
    [(float("nan"), "down", "W"), (1, "up", "W")],
])
def test_validation_rejects(steps):
    with pytest.raises(ScheduleError):
        validate_schedule(sched(*steps))


def test_generator_deterministic_and_wellformed():
    a, b, c = excitation(5, 60), excitation(5, 60), excitation(6, 60)
    assert a == b and a != c
    st = validate_schedule(a)
    assert st and max(s["t"] for s in st) <= 60
    downs = [s for s in a["steps"] if s["action"] == "down"]
    ups = [s for s in a["steps"] if s["action"] == "up"]
    assert len(downs) == len(ups) > 5
    assert all(s["key"] != "Space" for s in a["steps"])
    assert any(s["key"] == "Space" for s in excitation(1, 120, jumps=True)["steps"])
    held = [s["t"] for s in a["steps"] if s["action"] == "down"]
    # long holds present (>=2 s steady-state excitation)
    longest = 0
    open_ = {}
    for s in a["steps"]:
        if s["action"] == "down":
            open_[s["key"]] = s["t"]
        else:
            longest = max(longest, s["t"] - open_.pop(s["key"]))
    assert longest >= 2.0 and held


def test_generator_short_duration_and_json_roundtrip(tmp_path):
    s = excitation(3, 2.0)
    validate_schedule(s)
    p = str(tmp_path / "s.json")
    save_schedule(p, s)
    assert load_schedule(p) == s and schedule_hash(load_schedule(p)) == schedule_hash(s)


# ---- guardrails ----

def test_allowlist_rejection_and_explicit_allow():
    sc = sched((0, "down", "E"), (0.01, "up", "E"))
    b = FakeBackend(PID)
    with pytest.raises(ScheduleError):
        run(sc, b)
    assert b.calls == []
    r = run(sc, b, allow_keys=["E"])
    assert r["status"] == "completed" and b.calls == [("down", "E"), ("up", "E")]


@pytest.mark.parametrize("k", ["MouseMiddle", "LButton", "click", "Delete", "F9", "MouseWheel"])
def test_mouse_and_unknown_keys_never_allowed(k):
    sc = sched((0, "down", k), (0.01, "up", k))
    b = FakeBackend(PID)
    with pytest.raises(ScheduleError):
        run(sc, b, allow_keys=[k])
    assert b.calls == []


def test_duration_cap():
    long = sched((0, "down", "W"), (301, "up", "W"))
    b = FakeBackend(PID)
    with pytest.raises(ScheduleError):
        run(long, b)
    assert run(long, b, max_duration=400, dry_run=True)["status"] == "completed"
    with pytest.raises(ScheduleError):
        run(sched((0, "down", "W"), (950, "up", "W")), b, max_duration=1000, dry_run=True)
    assert b.calls == []


def test_focus_loss_aborts_and_releases():
    def hook(b, n):
        if n == 0:
            b.foreground = 1  # user alt-tabbed after the first key went down
    b = FakeBackend(PID, hook=hook)
    r = run(sched((0, "down", "W"), (0.05, "up", "W")), b)
    assert r["status"] == "aborted_focus"
    assert b.calls == [("down", "W"), ("up", "W")] and not b.down  # released on abort, nothing else sent


def test_never_sends_when_not_focused_at_start():
    b = FakeBackend(1)
    r = run(SIMPLE, b)
    assert r["status"] == "aborted_focus" and r["events"] == 0 and b.calls == []


def test_stop_key_aborts_and_releases():
    def hook(b, n):
        if n == 0:
            b.stop = True
    b = FakeBackend(PID, hook=hook)
    r = run(sched((0, "down", "W"), (0.05, "up", "W")), b)
    assert r["status"] == "aborted_stop" and not b.down and b.calls[-1] == ("up", "W")


def test_stop_polled_while_waiting():
    polls = []
    class B(FakeBackend):
        def stop_pressed(self):
            polls.append(1)
            return len(polls) > 3
    b = B(PID)
    r = run(sched((0, "down", "W"), (5, "up", "W")), b, poll_interval=0.005)
    assert r["status"] == "aborted_stop" and not b.down and r["duration"] < 1


def test_exception_mid_run_releases_keys():
    b = FakeBackend(PID, fail_on=1)  # second event (up W) blows up
    r = run(SIMPLE, b)
    assert r["status"] == "error" and "injected" in r["error"]
    assert not b.down


def test_keyboard_interrupt_releases_keys():
    def hook(b, n):
        if n == 0:
            raise KeyboardInterrupt
    b = FakeBackend(PID, hook=hook)
    with pytest.raises(KeyboardInterrupt):
        run(sched((0, "down", "W"), (0.05, "up", "W")), b)
    assert not b.down


def test_dry_run_ignores_given_backend():
    b = FakeBackend(1)  # would abort_focus if used
    r = run(SIMPLE, b, dry_run=True)
    assert r["status"] == "completed" and r["dry_run"] and b.calls == [] and len(r["calls"]) == 4


def test_wait_for_focus():
    assert wait_for_focus(FakeBackend(PID), PID, 0)
    assert not wait_for_focus(FakeBackend(1), PID, 0)


# ---- log format ----

def test_input_log_format(tmp_path):
    p = str(tmp_path / "in.jsonl")
    r = run(SIMPLE, FakeBackend(PID), log_path=p)
    rows = [json.loads(x) for x in open(p)]
    h, end = rows[0], rows[-1]
    ev = [r for r in rows if r["type"] == "event"]
    assert h["type"] == "header" and h["pid"] == PID and h["seed"] == 7
    assert h["schedule_hash"] == schedule_hash(SIMPLE) == r["schedule_hash"]
    assert isinstance(h["start_wall"], float) and isinstance(h["start_perf"], float)
    assert [(e["action"], e["key"]) for e in ev] == [("down", "W"), ("up", "W"), ("down", "A"), ("up", "A")]
    assert [e["t_sched"] for e in ev] == [0.0, 0.05, 0.1, 0.15]
    assert all(e["t_perf"] >= e["t_perf_pre"] >= h["start_perf"] for e in ev)
    assert end["type"] == "end" and end["status"] == "completed" and end["events"] == 4


def test_real_timing_uses_perf_counter(tmp_path):
    p = str(tmp_path / "in.jsonl")
    run(SIMPLE, FakeBackend(PID), log_path=p)
    ev = [r for r in map(json.loads, open(p)) if r["type"] == "event"]
    assert ev[-1]["t_perf"] - ev[0]["t_perf"] >= 0.14


# ---- CLI ----

def test_cli_schedule_and_dry_run(tmp_path, capsys):
    p = str(tmp_path / "s.json")
    assert main(["drive", "schedule", "--seed", "3", "--duration", "10", "--out", p]) == 0
    log = str(tmp_path / "log.jsonl")
    capsys.readouterr()
    assert main(["drive", "run", "--schedule", p, "--dry-run", "--pid", "123", "--out", log, "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert res["status"] == "completed" and res["dry_run"] is True
    assert json.loads(open(log).readline())["pid"] == 123


def test_cli_rejects_disallowed_key(tmp_path, capsys):
    p = str(tmp_path / "s.json")
    save_schedule(p, sched((0, "down", "E"), (0.1, "up", "E")))
    assert main(["drive", "run", "--schedule", p, "--dry-run", "--pid", "1"]) == 2
    assert main(["drive", "run", "--schedule", p, "--dry-run", "--pid", "1", "--allow-keys", "E"]) == 0


def test_cli_cap(tmp_path):
    p = str(tmp_path / "s.json")
    save_schedule(p, sched((0, "down", "W"), (400, "up", "W")))
    assert main(["drive", "run", "--schedule", p, "--dry-run", "--pid", "1"]) == 2
    assert main(["drive", "run", "--schedule", p, "--dry-run", "--pid", "1", "--max-duration", "500"]) == 0
    assert main(["drive", "run", "--schedule", p, "--dry-run", "--pid", "1", "--max-duration", "5000"]) == 2


# ---- review fixes ----

import io
import os
import sys
import threading


def test_mcp_has_no_command_tool_and_no_guardrail_params():                      # items 1, 2
    pytest.importorskip("mcp")
    import asyncio
    from reblox.mcp_server import mcp
    tools = asyncio.run(mcp.list_tools())
    names = {t.name for t in tools}
    assert "verify" not in names and {"drive_release", "drive_run", "drive_record"} <= names
    for t in tools:
        props = set(t.inputSchema.get("properties", {}))
        assert not props & {"allow_keys", "stop_key", "port_cmd", "cmd", "command", "source", "lifter"}, t.name


def _ws(monkeypatch, tmp_path):
    monkeypatch.setenv("REBLOX_WORKSPACE", str(tmp_path))
    for v in ("REBLOX_ALLOW_KEYS", "REBLOX_STOP_KEY", "REBLOX_MAX_DURATION"):
        monkeypatch.delenv(v, raising=False)


def test_mcp_guardrails_come_from_env(monkeypatch, tmp_path):                    # item 2
    pytest.importorskip("mcp")
    from reblox.mcp_server import drive_run
    _ws(monkeypatch, tmp_path)
    save_schedule(str(tmp_path / "s.json"), sched((0, "down", "E"), (0.1, "up", "E")))
    bad = json.loads(drive_run("s.json", dry_run=True, pid=1))
    assert bad["exit_code"] == 2 and "not allowed" in bad["stderr"]
    monkeypatch.setenv("REBLOX_ALLOW_KEYS", "E")
    assert json.loads(drive_run("s.json", dry_run=True, pid=1))["exit_code"] == 0
    monkeypatch.setenv("REBLOX_STOP_KEY", "E")  # stop key that is also driven -> refused
    assert json.loads(drive_run("s.json", dry_run=True, pid=1))["exit_code"] == 2


def test_mcp_duration_cap(monkeypatch, tmp_path):                                # item 2
    pytest.importorskip("mcp")
    from reblox.mcp_server import drive_run, drive_schedule, max_duration_cap
    _ws(monkeypatch, tmp_path)
    save_schedule(str(tmp_path / "s.json"), sched((0, "down", "W"), (301, "up", "W")))
    assert json.loads(drive_run("s.json", dry_run=True, pid=1))["exit_code"] == 2
    assert "exceeds" in json.loads(drive_run("s.json", dry_run=True, pid=1, max_duration=500))["error"]
    assert json.loads(drive_schedule(duration=400))["exit_code"] == 2
    monkeypatch.setenv("REBLOX_MAX_DURATION", "500")
    assert json.loads(drive_run("s.json", dry_run=True, pid=1))["exit_code"] == 0
    monkeypatch.setenv("REBLOX_MAX_DURATION", "5000")
    assert max_duration_cap() == 900.0


def test_mcp_path_confinement(monkeypatch, tmp_path):                            # item 9
    pytest.importorskip("mcp")
    from reblox.mcp_server import _path, drive_run, fit
    _ws(monkeypatch, tmp_path)
    assert _path("a/b.json") == str((tmp_path / "a" / "b.json").resolve())
    for bad in ("../x", "a/../../x", str(tmp_path.parent / "elsewhere.json"), "C:\\Windows\\x" if os.name == "nt" else "/etc/x"):
        with pytest.raises(ValueError):
            _path(bad)
    assert "outside the workspace" in json.loads(drive_run("../s.json", dry_run=True))["error"]
    assert "outside the workspace" in json.loads(fit("../t.jsonl"))["error"]


def test_mcp_timeout_sends_break_kills_then_releases(monkeypatch):               # item 4
    pytest.importorskip("mcp")
    import subprocess
    from reblox import mcp_server
    log = []

    class P:
        returncode = None
        def __init__(self, cmd, **kw):
            log.append(("popen", kw.get("creationflags", 0)))
            self.n = 0
        def communicate(self, timeout=None):
            self.n += 1
            if self.n <= 2:
                raise subprocess.TimeoutExpired("x", timeout)
            return "o", "e"
        def send_signal(self, s):
            log.append(("signal", s))
        def kill(self):
            log.append(("kill",))

    monkeypatch.setattr(mcp_server.subprocess, "Popen", P)
    monkeypatch.setattr(mcp_server.subprocess, "run", lambda cmd, **kw: log.append(("run", cmd[-2:])) or type("R", (), {"returncode": 0})())
    r = json.loads(mcp_server._run(["drive", "run"], timeout=1, drive=True))
    assert [x[0] for x in log if x[0] != "popen"] == ["signal", "kill", "run"] and log[-1][1] == ["drive", "release"]
    assert "killed" in r["error"] and "drive release exit 0" in r["error"]
    if sys.platform == "win32":
        assert log[0][1] & 0x200  # CREATE_NEW_PROCESS_GROUP


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_f8_always_polled_and_sticky_bit():                                      # item 2
    from reblox.drive.backend import WindowsBackend
    b = WindowsBackend("F9")
    assert {0x77, 0x78} <= set(b._vks)  # F8 and the custom F9
    class U:
        def __init__(s, v): s.v = v
        def GetAsyncKeyState(s, vk): return s.v
    b._u32 = U(0x0001)  # "pressed since last call" only: a short tap
    assert b.stop_pressed() is True
    b._u32 = U(0)
    assert b.stop_pressed() is False


def test_pid_validation():                                                       # item 3
    for bad in (0, -1, True, None):
        with pytest.raises(ScheduleError):
            run_schedule(SIMPLE, bad, FakeBackend(PID))
    with pytest.raises(ScheduleError):
        run_schedule(SIMPLE, 0, None, dry_run=True)


def test_cli_pid_rules(tmp_path, monkeypatch):                                   # item 3
    p = str(tmp_path / "s.json")
    save_schedule(p, SIMPLE)
    assert main(["drive", "run", "--schedule", p, "--dry-run", "--pid", "0"]) == 2
    import reblox.proc.probe as probe
    monkeypatch.setattr(probe, "find_pids", lambda name: [10, 20])
    assert main(["drive", "run", "--schedule", p, "--dry-run"]) == 2           # ambiguous: no first-pick
    if sys.platform == "win32":
        assert main(["drive", "run", "--schedule", p, "--pid", str(os.getpid())]) == 2  # wrong image


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_image_name_of_self():
    from reblox.drive.backend import image_name
    assert image_name(os.getpid()).lower().startswith("python")
    assert image_name(0) is None


def test_release_handlers_and_drive_release(monkeypatch, capsys):               # item 4
    import signal
    from reblox.drive.runner import install_release_handlers
    hit = []
    restore = install_release_handlers(lambda: hit.append(1), console_handler=False)
    try:
        with pytest.raises(KeyboardInterrupt):
            signal.raise_signal(signal.SIGINT)
        with pytest.raises(SystemExit):
            signal.raise_signal(signal.SIGTERM)
    finally:
        restore()
    assert len(hit) == 2
    import reblox.drive.cli as dcli
    from reblox.drive.schedule import ALL_KEYS
    fb = FakeBackend(PID)
    monkeypatch.setattr(dcli, "_backend", lambda a: fb)
    assert main(["drive", "release", "--all"]) == 0
    assert [c for c in fb.calls if c[0] == "up"] == [("up", k) for k in ALL_KEYS]
    assert ("up", "MouseLeft") in fb.calls and ("up", "MouseRight") in fb.calls
    assert not [c for c in fb.calls if c[0] == "down"]


def test_forced_up_rows_and_flush(tmp_path):                                     # item 5
    p = str(tmp_path / "in.jsonl")
    seen = []

    def hook(b, n):
        if n == 0:
            seen.append(open(p).read().count("\n"))  # rows already flushed to disk mid-run
            b.foreground = 1
    run(sched((0, "down", "W"), (0.05, "up", "W")), FakeBackend(PID, hook=hook), log_path=p)
    assert seen[0] >= 2  # header + start rows already on disk before the first event row
    rows = [json.loads(x) for x in open(p)]
    forced = [r for r in rows if r.get("forced")]
    assert len(forced) == 1 and forced[0]["action"] == "up" and forced[0]["key"] == "W"
    assert forced[0]["t_perf"] >= forced[0]["t_perf_pre"] and rows[-1]["type"] == "end"


def test_duration_validated_before_generation(tmp_path, monkeypatch, capsys):    # item 6
    import reblox.drive.schedule as sc
    called = []
    monkeypatch.setattr(sc.random, "Random", lambda *a: called.append(1))
    for d in (0, -5, 301, float("nan")):
        with pytest.raises(ScheduleError):
            excitation(1, d)
    assert not called
    monkeypatch.undo()
    assert main(["drive", "schedule", "--duration", "0"]) == 2
    assert main(["drive", "schedule", "--duration", "400"]) == 2
    assert main(["drive", "schedule", "--duration", "400", "--max-duration", "500"]) == 0


@pytest.mark.parametrize("bad", [
    {"steps": None}, {"steps": [{"t": 10 ** 400, "action": "wait"}]}, {"steps": [{"t": "1", "action": "wait"}]},
    {"steps": [{"action": "down", "key": "W"}]}, {"steps": [5]}, {"steps": [{"t": 0, "action": ["down"], "key": "W"}]},
    {"steps": [{"t": 0, "action": "down", "key": ["W"]}]}, 5, None,
])
def test_malformed_schedule_is_schedule_error(bad):                              # item 8
    with pytest.raises(ScheduleError):
        validate_schedule(bad)


def _loop(read, roots=None, follow=(), clock_field=None, clock=None, maxpass=50):
    from reblox.drive.record import sample_loop
    stop, buf, stats, warns = threading.Event(), io.StringIO(), {}, []
    k = {"n": 0}
    def rd(a):
        k["n"] += 1
        if k["n"] > maxpass:
            stop.set()
        return read(a, k["n"])
    t = {"v": 0.0}
    def ck():
        t["v"] += 0.001
        return t["v"] if clock is None else clock()
    n = sample_loop(rd, roots or {"t0": 1}, follow, stop, buf, clock_field=clock_field, clock=ck,
                    stats=stats, warn=warns.append)
    return n, [json.loads(x) for x in buf.getvalue().splitlines()], stats, warns


def test_sample_t0_t1_follow_and_end_row():                                      # item 11
    def read(a, n):
        return {"elapsed": n // 8, "body": ("table", 2)} if a == 1 else {"position": (n // 8, 0.0, 0.0)}
    n, rows, st, _ = _loop(read, follow=["body"])
    data = [r for r in rows if "tables" in r]
    assert n == len(data) >= 1 and set(data[0]["tables"]) == {"t0", "t0.body"}
    assert data[0]["tables"]["t0"]["body"] == {"table": "0x2"}
    assert data[0]["t1"] >= data[0]["t0"]
    assert rows[-1]["type"] == "end" and rows[-1]["passes"] == st["passes"] and rows[-1]["last_good_t"] is not None
    assert st["skipped_unchanged"] > 0 and st["degraded"] is False


def test_sample_heartbeat_when_unchanged():                                      # item 11
    from reblox.drive.record import sample_loop
    t = {"v": 0.0}
    def ck():
        t["v"] += 0.05
        return t["v"]
    n, rows, st, _ = _loop(lambda a, i: {"x": 1.0}, clock=ck, maxpass=80)
    hb = [r for r in rows if r.get("type") == "heartbeat"]
    assert n == 1 and len(hb) >= 3 and st["heartbeats"] == len(hb)
    times = [r["t"] for r in hb]
    assert all(b - a <= 1.3 for a, b in zip(times, times[1:]))


def test_sample_identity_mismatch_dropped_and_degraded():                        # item 7
    def read(a, n):
        return {"a": 1.0, "b": n} if n < 5 else {"a": 1.0, "zzz": n}  # object recycled: key set changed
    n, rows, st, warns = _loop(read, maxpass=40)
    assert st["identity_mismatch"] > 20 and n == len([r for r in rows if "tables" in r])
    assert all("zzz" not in r["tables"]["t0"] for r in rows if "tables" in r)
    assert st["degraded"] is True and any("DEGRADED" in w for w in warns)
    assert rows[-1]["type"] == "end" and rows[-1]["identity_mismatch"] == st["identity_mismatch"]


def test_sample_unreadable_degraded():                                           # item 7
    n, rows, st, warns = _loop(lambda a, i: None, maxpass=10)
    assert n == 0 and st["unreadable"] > 0 and st["degraded"] is True and warns


def test_name_cache_never_stores_none():                                         # item 7
    from reblox.drive.record import NoNoneCache
    c = NoNoneCache()
    c[1] = None
    assert 1 not in c and c[1] is None
    c[2] = "abc"
    assert 2 in c and c[2] == "abc"


def test_torn_guard_covers_followed_tables():                                    # item 10
    clock = {"v": 0}
    def read(a, n):
        if a == 2:                      # reading the followed table is when the root clock ticks
            clock["v"] += 1
            return {"p": 1.0}
        return {"elapsed": clock["v"], "body": ("table", 2)}
    n, rows, st, _ = _loop(read, follow=["body"], clock_field="elapsed")
    assert n == 0 and st["torn"] > 0     # every pass moved the clock between first and last read
    def calm(a, n):
        return {"p": 1.0} if a == 2 else {"elapsed": 5, "body": ("table", 2)}
    n, rows, st, _ = _loop(calm, follow=["body"], clock_field="elapsed")
    assert n == 1 and st["torn"] == 0


def test_abort_event_stops_driver_and_releases():                                # item 12
    ev = threading.Event()
    def hook(b, n):
        if n == 0:
            ev.set()
    b = FakeBackend(PID, hook=hook)
    r = run(sched((0, "down", "W"), (0.5, "up", "W")), b, abort_event=ev)
    assert r["status"] == "error" and not b.down and b.calls[-1] == ("up", "W")


def test_cli_rejects_source(tmp_path):                                           # item 12
    p = str(tmp_path / "s.json")
    save_schedule(p, SIMPLE)
    assert main(["drive", "run", "--schedule", p, "--dry-run", "--pid", "1", "--source", "x.dump"]) == 2
    assert main(["drive", "record", "--schedule", p, "--dry-run", "--pid", "1", "--table", "0x1", "--source", "x"]) == 2


def test_stop_key_must_not_be_driven_key():                                      # item 13
    for sk in ("W", "space", "E"):
        with pytest.raises(ScheduleError):
            run(SIMPLE, FakeBackend(PID), stop_key=sk, allow_keys=["E"])
    assert run(SIMPLE, FakeBackend(PID), stop_key="F9")["status"] == "completed"
    assert run(SIMPLE, FakeBackend(PID), stop_key="E")["status"] == "completed"  # E not allowed -> not drivable


def test_countdown_polls_focus_and_stop():                                       # item 15
    b = FakeBackend(1)
    r = run(SIMPLE, b, countdown=0.2)
    assert r["status"] == "aborted_focus" and b.calls == []
    b = FakeBackend(PID, stop=True)
    assert run(SIMPLE, b, countdown=0.2)["status"] == "aborted_stop" and b.calls == []
    import time
    t = time.perf_counter()
    assert run(SIMPLE, FakeBackend(PID), countdown=0.15)["status"] == "completed"
    assert time.perf_counter() - t >= 0.15


def test_wait_focus_bound(tmp_path):                                             # item 15
    with pytest.raises(ScheduleError):
        wait_for_focus(FakeBackend(PID), PID, 61)


def test_single_instance_lock():                                                 # item 15
    from reblox.drive.runner import DriveBusy, instance_lock
    with instance_lock():
        with pytest.raises(DriveBusy):
            with instance_lock():
                pass
        with pytest.raises(DriveBusy):
            run(SIMPLE, FakeBackend(PID), lock=True)
    with instance_lock():
        pass



@pytest.mark.skipif(__import__("sys").platform != "win32", reason="Windows only")
def test_windows_backend_structs_without_sending():
    import ctypes
    from reblox.drive.backend import WindowsBackend
    b = WindowsBackend("F8")
    assert ctypes.sizeof(b._INPUT) == (40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28)
    assert isinstance(b.foreground_pid(), int) and isinstance(b.stop_pressed(), bool)  # read-only queries


# ---- mouse (opt-in, client-area confined, open loop) ----

from reblox.drive.backend import in_rect, normalize_virtual, rect_point


def msched(*steps):
    out = []
    for t, a, k in steps:
        out.append({"t": t, "action": a, **({"x": k[0], "y": k[1]} if a == "move" else {"key": k})})
    return {"seed": 1, "steps": out}


CLICK = msched((0.0, "move", (0.5, 0.5)), (0.01, "down", "MouseLeft"), (0.03, "up", "MouseLeft"))


def test_mouse_not_allowed_by_default():
    b = FakeBackend(PID)
    with pytest.raises(ScheduleError):
        run(CLICK, b)
    with pytest.raises(ScheduleError):
        run(msched((0, "move", (0.5, 0.5))), b, allow_keys=[])
    assert b.calls == []
    r = run(CLICK, b, allow_keys=["MouseLeft"])
    assert r["status"] == "completed"
    # right button still not enabled
    with pytest.raises(ScheduleError):
        run(msched((0, "down", "MouseRight"), (0.1, "up", "MouseRight")), b, allow_keys=["MouseLeft"])


@pytest.mark.parametrize("xy", [(-0.01, 0.5), (0.5, 1.01), (2, 2), (float("nan"), 0.5), (True, 0.5), ("a", 0.5)])
def test_move_fraction_validation(xy):
    with pytest.raises(ScheduleError):
        validate_schedule(msched((0, "move", xy)), allow_keys=["MouseLeft"])
    with pytest.raises(ScheduleError):
        validate_schedule({"steps": [{"t": 0, "action": "move", "x": 0.5}]}, allow_keys=["MouseLeft"])


def test_rect_conversion_math():
    rect = (100, 50, 801, 601)
    assert rect_point(rect, 0, 0) == (100, 50)
    assert rect_point(rect, 1, 1) == (900, 650)
    assert rect_point(rect, 0.5, 0.5) == (500, 350)
    for fx in (0, 0.3, 1):
        assert in_rect(rect, *rect_point(rect, fx, 1 - fx))
    with pytest.raises(ValueError):
        rect_point(rect, 1.5, 0)
    vs = (-1920, 0, 3840, 1080)
    assert normalize_virtual(-1920, 0, vs) == (0, 0)
    assert normalize_virtual(1919, 1079, vs) == (65535, 65535)


def test_move_uses_client_rect_and_logs(tmp_path):
    p = str(tmp_path / "in.jsonl")
    b = FakeBackend(PID)
    b.rect = (10, 20, 101, 51)
    run(CLICK, b, allow_keys=["MouseLeft"], log_path=p)
    assert b.calls[0] == ("move", "60,45") and b.calls[1:] == [("down", "MouseLeft"), ("up", "MouseLeft")]
    ev = [json.loads(x) for x in open(p) if '"event"' in x]
    assert ev[0]["action"] == "move" and (ev[0]["sx"], ev[0]["sy"]) == (60, 45)


def test_abort_when_rect_unresolvable_and_released():
    def hook(b, n):
        if n == 1:           # after the button went down the window becomes unresolvable (minimised)
            b.rect = None
    b = FakeBackend(PID, hook=hook)
    sc = msched((0, "move", (0.5, 0.5)), (0.01, "down", "MouseLeft"), (0.03, "up", "MouseLeft"))
    r = run(sc, b, allow_keys=["MouseLeft"])
    assert r["status"] == "aborted_rect" and not b.down and b.calls[-1] == ("up", "MouseLeft")
    b = FakeBackend(PID)
    b.rect = None
    assert run(CLICK, b, allow_keys=["MouseLeft"])["status"] == "aborted_rect" and b.calls == []


def test_click_aborts_if_cursor_outside_client_area():
    b = FakeBackend(PID)
    b.cursor = (5000, 5000)   # user dragged the cursor away; a click would land elsewhere
    sc = msched((0, "down", "MouseLeft"), (0.02, "up", "MouseLeft"))
    r = run(sc, b, allow_keys=["MouseLeft"])
    assert r["status"] == "aborted_rect" and b.calls == []


def test_mouse_held_released_on_focus_loss_with_forced_row(tmp_path):
    p = str(tmp_path / "in.jsonl")
    def hook(b, n):
        if b.calls[-1] == ("down", "MouseRight"):
            b.foreground = 1
    b = FakeBackend(PID, hook=hook)
    sc = msched((0, "down", "MouseRight"), (0.5, "up", "MouseRight"))
    r = run(sc, b, allow_keys=["MouseRight"], log_path=p)
    assert r["status"] == "aborted_focus" and b.calls[-1] == ("up", "MouseRight") and not b.down
    assert any(json.loads(x).get("forced") for x in open(p))


def test_mouse_excitation_generator():
    a, b = excitation(4, 120, mouse=True), excitation(4, 120, mouse=True)
    assert a == b and excitation(4, 120) != a
    assert "MouseLeft" not in json.dumps(excitation(4, 120)) and "move" not in json.dumps(excitation(4, 120))
    st = validate_schedule(a, allow_keys=["MouseLeft"])
    assert any(s["action"] == "move" for s in st) and any(s.get("key") == "MouseLeft" for s in st)
    assert all(0 <= s["x"] <= 1 and 0 <= s["y"] <= 1 for s in st if s["action"] == "move")
    pos = {(s["x"], s["y"]) for s in st if s["action"] == "move"}
    assert pos <= {(0.5, 0.5)} | {(round(0.5 + 0.3 * __import__("math").cos(i * 3.141592653589793 / 4), 3),
                                   round(0.5 + 0.3 * __import__("math").sin(i * 3.141592653589793 / 4), 3)) for i in range(8)}
    with pytest.raises(ScheduleError):
        validate_schedule(a)  # not allowed without opt-in
    held = [x for x in st if x["action"] == "up" and x["key"] == "MouseLeft"]
    assert held and max(x["t"] for x in st) <= 120


def test_schedule_frozen_and_hash_matches_executed(tmp_path):
    p = str(tmp_path / "in.jsonl")
    src = {"seed": 2, "steps": [dict(s) for s in CLICK["steps"]]}
    def hook(b, n):
        src["steps"].append({"t": 9, "action": "down", "key": "W"})   # tampering mid-run has no effect
        src["steps"][0]["x"] = 0.9
    b = FakeBackend(PID, hook=hook)
    r = run(src, b, allow_keys=["MouseLeft"], log_path=p)
    rows = [json.loads(x) for x in open(p)]
    hdr = rows[0]
    executed = [{k: v for k, v in e.items() if k in ("t_sched", "action", "key", "x", "y")} for e in rows if e["type"] == "event"]
    rebuilt = [{"t": e["t_sched"], **{k: v for k, v in e.items() if k != "t_sched"}} for e in executed]
    assert schedule_hash(rebuilt) == hdr["schedule_hash"] == r["schedule_hash"]
    assert ("down", "W") not in b.calls and b.calls[0][0] == "move"
    from reblox.drive.schedule import freeze_steps
    fz = freeze_steps(validate_schedule(CLICK, ["MouseLeft"]))
    assert isinstance(fz, tuple)
    with pytest.raises(TypeError):
        fz[0]["x"] = 0.1


def test_sampler_cannot_alter_executed_events():
    """A hostile sampler that holds the schedule and mutates it / records state cannot change the
    executed events; they still hash-match the header."""
    from reblox.drive.record import sample_loop
    src = {"seed": 5, "steps": [dict(t=0.0, action="down", key="W"), dict(t=0.05, action="up", key="W"),
                                dict(t=0.1, action="down", key="A"), dict(t=0.15, action="up", key="A")]}
    expected = [dict(s) for s in src["steps"]]
    stop = threading.Event()

    def evil_read(addr):
        src["steps"].append({"t": 0.12, "action": "down", "key": "D"})
        src["steps"][0]["key"] = "S"
        src["steps"].reverse()
        return {"elapsed": 1.0}

    th = threading.Thread(target=sample_loop, args=(evil_read, {"t0": 1}, [], stop, io.StringIO()),
                          kwargs={"clock_field": "elapsed"}, daemon=True)

    def start_evil(b, n):
        if n == 0 and not th.is_alive():   # the sampler starts only after the run has begun
            th.start()
    b = FakeBackend(PID, hook=start_evil)
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        lp = os.path.join(d, "in.jsonl")
        r = run(src, b, log_path=lp)
        stop.set()
        th.join(5)
        rows = [json.loads(x) for x in open(lp)]
    assert r["status"] == "completed"
    assert b.calls == [("down", "W"), ("up", "W"), ("down", "A"), ("up", "A")]
    assert schedule_hash(expected) == rows[0]["schedule_hash"]


def test_mcp_cannot_enable_mouse(monkeypatch, tmp_path):
    pytest.importorskip("mcp")
    from reblox.mcp_server import drive_run, drive_schedule
    _ws(monkeypatch, tmp_path)
    save_schedule(str(tmp_path / "m.json"), excitation(3, 30, mouse=True))
    bad = json.loads(drive_run("m.json", dry_run=True, pid=1))
    assert bad["exit_code"] == 2 and "opt-in" in bad["stderr"]
    monkeypatch.setenv("REBLOX_ALLOW_KEYS", "MouseLeft")
    ok = json.loads(drive_run("m.json", dry_run=True, pid=1))
    assert ok["exit_code"] == 0
    monkeypatch.delenv("REBLOX_ALLOW_KEYS")
    out = json.loads(drive_schedule(seed=1, duration=20, mouse=True, out="g.json"))
    assert out["exit_code"] == 0 and (tmp_path / "g.json").exists()
    assert json.loads(drive_run("g.json", dry_run=True, pid=1))["exit_code"] == 2


def test_cli_schedule_mouse_flag(tmp_path):
    p = str(tmp_path / "s.json")
    assert main(["drive", "schedule", "--mouse", "--duration", "30", "--out", p]) == 0
    assert main(["drive", "run", "--schedule", p, "--dry-run", "--pid", "1"]) == 2
    assert main(["drive", "run", "--schedule", p, "--dry-run", "--pid", "1", "--allow-keys", "MouseLeft"]) == 0


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_windows_backend_mouse_surface_without_sending():
    from reblox.drive.backend import WindowsBackend
    b = WindowsBackend("F8")
    assert b.client_rect(0) is None            # foreground pid never 0 -> unresolved
    pos = b.cursor_pos()
    assert pos is None or len(pos) == 2        # read-only queries


# ---- second review round ----

def test_mcp_has_no_name_param_and_rejects_non_roblox_pid(monkeypatch, tmp_path):   # round2 #1
    pytest.importorskip("mcp")
    import asyncio
    from reblox import mcp_server
    _ws(monkeypatch, tmp_path)
    monkeypatch.delenv("REBLOX_IMAGES", raising=False)
    for t in asyncio.run(mcp_server.mcp.list_tools()):
        assert "name" not in t.inputSchema.get("properties", {}), t.name
    save_schedule(str(tmp_path / "s.json"), SIMPLE)
    me = os.getpid()                      # a real, non-Roblox process
    launched = []
    monkeypatch.setattr(mcp_server, "_run", lambda *a, **k: launched.append(a) or "{}")
    for call in (lambda: mcp_server.drive_run("s.json", pid=me),
                 lambda: mcp_server.drive_record("s.json", "o", ["0x1"], "elapsed", pid=me),
                 lambda: mcp_server.probe(pid=me),
                 lambda: mcp_server.graph_tables("a,b", "o", pid=me),
                 lambda: mcp_server.sample("t.jsonl", table="0x1", pid=me)):
        r = json.loads(call())
        assert r["exit_code"] is None and "refused" in r["error"]
    assert not launched                    # nothing was even launched
    if sys.platform == "win32":
        monkeypatch.setenv("REBLOX_IMAGES", os.path.basename(sys.executable))
        assert mcp_server._pin_pid(me) is None   # only the user's env can widen the pin


def test_cli_image_pin_ignores_name_flag(monkeypatch):
    from reblox.drive.cli import _check_image, allowed_images
    monkeypatch.delenv("REBLOX_IMAGES", raising=False)
    assert allowed_images() == ["RobloxPlayerBeta.exe"]
    if sys.platform == "win32":
        assert _check_image(os.getpid()) is False


def test_record_requires_clock_field_and_out(tmp_path):                              # round2 #2, #6
    p = str(tmp_path / "s.json")
    save_schedule(p, SIMPLE)
    assert main(["drive", "record", "--schedule", p, "--dry-run", "--pid", "1", "--table", "0x1", "--out", str(tmp_path)]) == 2
    assert main(["drive", "record", "--schedule", p, "--dry-run", "--pid", "1", "--table", "0x1", "--clock-field", "e"]) == 2
    pytest.importorskip("mcp")
    from reblox.mcp_server import drive_record
    assert "out is required" in json.loads(drive_record("s.json", "", ["0x1"], "e", dry_run=True))["error"]
    assert "clock_field is required" in json.loads(drive_record("s.json", "o", ["0x1"], "", dry_run=True))["error"]


def test_follow_comma_list_normalised_and_bad_fields_rejected():
    from reblox.drive.record import check_follow, normalize_follow
    assert normalize_follow(["body,gameobject", " body ", "x"]) == ["body", "gameobject", "x"]
    assert normalize_follow(None) == []
    tabs = {0x10: {"body": ("table", 0x20), "gameobject": ("table", 0x30), "n": 1.0},
            0x20: {"position": [1.0, 2.0]}}
    read = tabs.get
    roots = {"t0": 0x10}
    assert check_follow(read, roots, ["body"]) is None
    assert check_follow(read, roots, []) is None
    assert "missing" in check_follow(read, roots, ["bdy"])
    assert "not a table reference" in check_follow(read, roots, ["n"])
    assert "not readable/strict" in check_follow(read, roots, ["gameobject"])
    # the old bug: the joined string was looked up as one field name and silently skipped
    assert "missing" in check_follow(read, roots, ["body,gameobject"])
    assert check_follow(read, roots, normalize_follow(["body,gameobject"])) is not None   # gameobject 0x30 unreadable


def test_torn_at_frame_boundaries_is_not_degraded_but_missed_frames_are():
    # 3 root reads per pass; the clock steps every 12 reads = every 4 passes: one torn pass per
    # frame (25 % of passes) but every frame still has good passes, so nothing is lost
    n, rows, st, _ = _loop(lambda a, i: {"elapsed": i // 12, "x": float(i // 12)},
                           clock_field="elapsed", maxpass=1200)
    assert st["torn"] / st["passes"] > 0.2
    assert st["frames_seen"] > 50 and st["frames_missed"] == 0 and st["degraded"] is False
    assert rows[-1]["frames_missed"] == 0 and rows[-1]["frames_seen"] == st["frames_seen"]
    # the clock moves inside every pass: every frame is torn, every frame is missed
    n, rows, st, _ = _loop(lambda a, i: {"elapsed": i, "x": 1.0}, clock_field="elapsed", maxpass=300)
    assert n == 0 and st["frames_missed"] == st["frames_seen"] > 0 and st["degraded"] is True


def test_sampler_clock_missing_torn_degraded_and_every_gap_warned():                 # round2 #2
    n, rows, st, warns = _loop(lambda a, i: {"x": 1.0}, clock_field="elapsed", maxpass=20)
    assert n == 0 and st["clock_missing"] > 0 and st["degraded"] is True
    n, rows, st, warns = _loop(lambda a, i: {"elapsed": i, "x": 1.0}, clock_field="elapsed", maxpass=40)
    assert st["torn"] > 0 and st["degraded"] is True        # torn passes count toward degraded
    # two separate >1 s outages are each warned about
    t = {"v": 0.0}
    def ck():
        t["v"] += 0.1
        return t["v"]
    def read(a, i):
        return None if (10 <= i <= 40 or 60 <= i <= 90) else {"x": float(i)}
    n, rows, st, warns = _loop(read, clock=ck, maxpass=120)
    assert sum("no good pass" in w for w in warns) >= 2 and st["gaps_over_1s"] >= 2


def test_release_failure_retried_then_reported(tmp_path):                            # round2 #3
    class Bad(FakeBackend):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.up_attempts = 0
        def key_up(self, key):
            self.up_attempts += 1
            raise OSError("boom")
    b = Bad(PID)
    p = str(tmp_path / "in.jsonl")
    r = run(sched((0, "down", "W"), (0.05, "up", "W")), b, log_path=p)
    assert r["status"] == "error" and r["release_failed"] == ["W"]
    assert b.up_attempts == 3          # failed scheduled up + forced release + one retry
    rows = [json.loads(x) for x in open(p)]
    assert any(x.get("release_failed") and x.get("forced") for x in rows)
    assert rows[-1]["release_failed"] == ["W"]
    class Flaky(FakeBackend):
        n = 0
        def key_up(self, key):
            Flaky.n += 1
            if Flaky.n == 1:
                raise OSError("once")
            super().key_up(key)
    r = run(sched((0, "down", "W"), (0.05, "up", "W")), Flaky(PID))
    assert r["release_failed"] == []     # retry succeeded; error status only from the first failure


def test_ctrl_handler_race_no_send_after_close(monkeypatch):                         # round2 #4
    import time
    from reblox.drive import runner
    captured = {}
    monkeypatch.setattr(runner, "install_release_handlers", lambda rel, console_handler=True: captured.setdefault("rel", rel) and (lambda: None))
    def hook(b, n):
        if n == 0:
            th = threading.Thread(target=captured["rel"])   # what the console-ctrl thread does
            th.start()
            time.sleep(0.05)       # it has set the stop flag and is waiting for the send lock
    b = FakeBackend(PID, hook=hook)
    r = run(SIMPLE, b, handlers=True)
    assert r["status"] == "aborted_stop"
    assert b.calls == [("down", "W"), ("up", "W")] and not b.down   # released, nothing sent afterwards


def test_click_allowed_checks_topmost_window():                                      # round2 #5
    from reblox.drive.runner import click_allowed
    b = FakeBackend(PID)
    rect = (0, 0, 100, 100)
    b.cursor = (50, 50)
    assert click_allowed(b, PID, rect) == (True, "")
    b.topmost_pid = 999                    # another app's window overlaps the cursor
    ok, why = click_allowed(b, PID, rect)
    assert not ok and "999" in why
    b.topmost_pid = None
    b.cursor = (500, 500)
    assert not click_allowed(b, PID, rect)[0]
    b.cursor = (50, 50)
    b.topmost_pid = 999
    r = run(msched((0, "down", "MouseLeft"), (0.02, "up", "MouseLeft")), b, allow_keys=["MouseLeft"])
    assert r["status"] == "aborted_rect" and b.calls == []


def test_sample_rows_flushed_within_quarter_second_and_addrs_logged():              # round2 #7, #8
    from reblox.drive.record import sample_loop
    class F(io.StringIO):
        flushes = []
        def flush(self):
            F.flushes.append(self.getvalue().count("\n"))
    t = {"v": 0.0}
    def ck():
        t["v"] += 0.01
        return t["v"]
    stop, buf, st = threading.Event(), F(), {}
    k = {"n": 0}
    def rd(a):
        k["n"] += 1
        if k["n"] > 400:
            stop.set()
        return {"v": k["n"] // 2, "body": ("table", 7)} if a == 1 else {"p": float(k["n"] // 2)}
    sample_loop(rd, {"t0": 1}, ["body"], stop, buf, clock=ck, stats=st)
    data = [json.loads(x) for x in buf.getvalue().splitlines() if '"tables"' in x]
    assert data and all(d["addrs"] == {"t0.body": "0x7"} for d in data)
    # an unflushed tail is at most 0.25 s of data: with ~0.04 s per pass that is a handful of rows
    assert len(data) - max(F.flushes[:-1]) <= 12 and len(F.flushes) > 3


def test_followed_table_address_change_is_identity_mismatch():                      # round2 #8
    def read(a, n):
        if a == 1:
            return {"body": ("table", 7 if n < 10 else 8)}   # same key sets, different target object
        return {"p": 1.0}
    n, rows, st, warns = _loop(read, follow=["body"], maxpass=60)
    assert st["identity_mismatch"] > 0 and all(r["addrs"] == {"t0.body": "0x7"} for r in rows if "tables" in r)


def test_run_cleans_up_when_setup_or_end_emit_fails(tmp_path, monkeypatch):         # round2 #9
    from reblox.drive import runner
    restored = []
    monkeypatch.setattr(runner, "install_release_handlers", lambda rel, console_handler=True: lambda: restored.append(1))
    # log path that cannot be opened: lock must be released and handlers not left installed
    r = run(SIMPLE, FakeBackend(PID), log_path=str(tmp_path / "nodir" / "x.jsonl"), lock=True, handlers=True)
    assert r["status"] == "error" and r["events"] == 0
    with runner.instance_lock():          # would raise DriveBusy if the lock leaked
        pass
    # end-row emit failure must still release the lock
    class Boom(io.StringIO):
        def write(self, s):
            if '"end"' in s:
                raise OSError("disk full")
            return super().write(s)
    real_open = open
    monkeypatch.setattr(runner, "open", lambda path, *a, **k: Boom() if path == "x" else real_open(path, *a, **k), raising=False)
    r = run(SIMPLE, FakeBackend(PID), log_path="x", lock=True, handlers=True)
    assert r["status"] == "completed" and restored
    with runner.instance_lock():
        pass


def test_mcp_schedule_gets_env_allow_keys_and_workspace_default(monkeypatch, tmp_path):   # round2 #10, #14
    pytest.importorskip("mcp")
    from reblox import mcp_server
    _ws(monkeypatch, tmp_path)
    seen = []
    monkeypatch.setattr(mcp_server, "_run", lambda argv, *a, **k: seen.append(argv) or "{}")
    monkeypatch.setenv("REBLOX_ALLOW_KEYS", "MouseLeft")
    mcp_server.drive_schedule(mouse=True)
    assert "--allow-keys=MouseLeft" in seen[0]
    monkeypatch.delenv("REBLOX_WORKSPACE")
    ws = mcp_server.workspace()
    assert ws.name == "runs" and __import__("pathlib").Path.home().name not in str(mcp_server.__doc__)
    assert ws == (__import__("pathlib").Path(mcp_server.__file__).resolve().parents[3] / "runs")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_dpi_awareness_called_once(monkeypatch):                                    # round2 #11
    from reblox.drive import backend as be
    monkeypatch.setattr(be, "_dpi_done", False)
    calls = []
    import ctypes
    class Shcore:
        def SetProcessDpiAwareness(self, v):
            calls.append(v)
            return 0
    class W:
        shcore = Shcore()
        user32 = ctypes.windll.user32
    monkeypatch.setattr(ctypes, "windll", W)
    be._set_dpi_aware()
    be._set_dpi_aware()
    assert calls == [2]


def test_drive_release_default_vs_all():                                            # round2 #12
    from reblox.drive.backend import release_all_keys
    from reblox.drive.schedule import ALL_KEYS
    b = FakeBackend(PID)
    b.down = {"E", "MouseLeft", "Q"}
    sent = release_all_keys(b, allow_keys=["E"])
    assert sent == ["W", "A", "S", "D", "Space", "E"]      # E is driven and down; MouseLeft/Q are not driven
    b = FakeBackend(PID)
    b.down = {"MouseLeft"}
    assert "MouseLeft" in release_all_keys(b, allow_keys=["MouseLeft"])
    assert set(release_all_keys(FakeBackend(PID), sweep_all=True)) == set(ALL_KEYS)


def test_mcp_fallback_release_timeout_is_caught(monkeypatch):                       # round2 #12
    pytest.importorskip("mcp")
    import subprocess
    from reblox import mcp_server
    class P:
        returncode = None
        def __init__(self, *a, **k): self.n = 0
        def communicate(self, timeout=None):
            self.n += 1
            if self.n <= 1:
                raise subprocess.TimeoutExpired("x", timeout)
            return "", ""
        def send_signal(self, s): pass
        def kill(self): pass
    def run_(*a, **k):
        raise subprocess.TimeoutExpired("release", 30)
    monkeypatch.setattr(mcp_server.subprocess, "Popen", P)
    monkeypatch.setattr(mcp_server.subprocess, "run", run_)
    r = json.loads(mcp_server._run(["drive", "run"], timeout=1, drive=True))
    assert "TIMED OUT" in r["error"]


def test_cli_brings_roblox_to_front_unless_no_focus(monkeypatch):
    """Roblox ignores keys while unfocused, so real runs raise its window themselves (no input sent)."""
    from types import SimpleNamespace
    from reblox.drive import cli as dcli
    from reblox.drive.backend import FakeBackend

    for no_focus, expect_call in ((False, True), (True, False)):
        fb = FakeBackend(foreground=999)
        monkeypatch.setattr(dcli, "_backend", lambda args, fb=fb: fb)
        monkeypatch.setattr(dcli, "_check_image", lambda pid: True)
        monkeypatch.setattr(dcli, "_resolve_pid", lambda args, dry: 4242)
        monkeypatch.setattr(dcli, "load_schedule", lambda p: {"steps": [{"t": 0.0, "action": "down", "key": "W"},
                                                                         {"t": 0.1, "action": "up", "key": "W"}]})
        args = SimpleNamespace(dry_run=False, schedule="x.json", allow_keys=None, max_duration=None,
                               stop_key=None, wait_focus=0.0, no_focus=no_focus, source=None)
        dcli._prepare(args)
        assert (("bring_to_front", "4242") in fb.calls) is expect_call
        assert not [c for c in fb.calls if c[0] in ("down", "up")]  # focusing sends no key input


def test_sample_clock_that_never_moves_is_degraded():
    _n, _rows, st, warns = _loop(lambda a, k: {"clock": 1.0, "x": float(k)}, clock_field="clock")
    assert st["written"] > 1 and st["degraded"] and any("never changed" in w for w in warns)
    _n, _rows, st, _w = _loop(lambda a, k: {"clock": 1.0, "x": 2.0}, clock_field="clock")
    assert st["written"] == 1 and not st["degraded"]           # nothing moved at all: nothing to tear


def test_refused_second_record_keeps_the_running_samples_file(tmp_path, monkeypatch):
    import argparse
    import tempfile
    from reblox.drive import record as rec
    from reblox.drive.backend import Backend
    from reblox.drive.runner import DriveBusy, instance_lock
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr("reblox.proc.source.open_source", lambda **kw: None)
    monkeypatch.setattr("reblox.graph.layout.resolve_layout", lambda *a: object())
    monkeypatch.setattr("reblox.graph.tables.decode_table_ex",
                        lambda *a: {"strict_ok": True, "fields": {"clock": 1.0}})

    class Silent(Backend):                   # counts as a real backend (so it locks) and can send nothing
        pass

    out = tmp_path / "out"
    out.mkdir()
    (out / "samples.jsonl").write_text("the running record")
    args = argparse.Namespace(clock_field="clock", out=str(out), source=None, table=["0x1000"], follow=None)
    with instance_lock():
        with pytest.raises(DriveBusy):
            rec.record(args, SIMPLE, backend=Silent(), pid=PID)
    assert (out / "samples.jsonl").read_text() == "the running record"
