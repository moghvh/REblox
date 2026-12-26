from reblox.places import logfile as L

J1, J2 = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"


def line(sec, text):
    return f"2026-12-23T01:{sec // 60:02d}:{sec % 60:02d}.019Z,109.019531,9404,6 {text}"


def join(sec, job, place):
    return line(sec, f"[FLog::Output] ! Joining game '{job}' place {place} at 10.20.30.40")


def report(sec, place, universe):
    return line(sec, f"[FLog::GameJoinLoadTime] Report game_join_loadtime: placeid:{place}, join_time:0, "
                     f"universeid:{universe}, referral_page:, sid:SECRETSID, userid:987654321,")


LAUNCH = "[FLog::SingleSurfaceApp] launchUGCGameInternal"
LEAVE = "[FLog::SingleSurfaceApp] leaveUGCGameInternal"


def test_parse_kinds_and_nothing_private():
    ev = L.parse([line(1, LAUNCH), join(6, J1, 99), report(9, 99, 555),
                  line(20, "[FLog::SessionTransitionFSM] Teleported."), line(30, LEAVE),
                  line(31, "[FLog::Network] ticket=SECRETTICKET 10.20.30.40"), "junk"])
    assert [e.kind for e in ev] == ["launch", "join", "universe", "teleported", "leave"]
    assert (ev[1].job, ev[1].place) == (J1, 99)
    assert (ev[2].place, ev[2].universe) == (99, 555)
    assert ev[1].time - ev[0].time == 5
    text = repr(ev) + repr(L.worlds(ev))
    for secret in ("10.20.30.40", "987654321", "SECRET"):
        assert secret not in text


def test_script_output_is_not_a_join():
    assert L.parse([line(1, f"[FLog::Output] hello ! Joining game '{J1}' place 5 at 1.1.1.1"),
                    f"[FLog::Output] ! Joining game '{J1}' place 5 at 1.1.1.1"]) == []


def test_latest_join_wins():
    w = L.current(L.parse([join(1, J1, 99), join(50, J2, 100)]))
    assert (w.job, w.place, w.arrived_by) == (J2, 100, "teleport")


def test_leaving_ends_the_world():
    assert L.current(L.parse([join(1, J1, 99), line(9, LEAVE)])) is None
    assert L.current(L.parse([join(1, J1, 99), line(9, LAUNCH)])) is None
    w = L.current(L.parse([join(1, J1, 99), line(9, LEAVE), join(20, J2, 100)]))
    assert w.arrived_by == "join"


def test_universe_is_never_the_previous_worlds():
    ev = L.parse([join(1, J1, 99), report(3, 99, 555), join(50, J2, 100)])
    assert L.current(ev).universe is None
    assert L.current(ev + L.parse([report(52, 99, 555)])).universe is None     # another place's line
    assert L.current(ev + L.parse([report(53, 100, 666)])).universe == 666


def test_find_log(tmp_path, monkeypatch):
    start = L.parse([join(0, J1, 1)])[0].time - 0.019          # 01:00:00Z
    d = tmp_path / "Roblox" / "logs"
    d.mkdir(parents=True)
    for name in ("0.7.1_20261223T005000Z_Player_AAAAA_last.log",
                 "0.7.2_20261223T010003Z_Player_BBBBB_last.log",
                 "0.7.2_20261223T010001Z_Player_CCCCC_CrashHandler_last.log",
                 "0.7.3_20261223T011500Z_Player_DDDDD_last.log"):
        (d / name).write_text("")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    got = L.find_log(start)
    assert got.endswith("BBBBB_last.log") and L.client_version(got) == "0.7.2"
    assert L.find_log(start + 7200) is None
    assert L.find_log(start, log="x.log") == "x.log"


def test_tail_gives_only_whole_lines(tmp_path):
    p = tmp_path / "a.log"
    p.write_bytes(b"one\r\ntwo\nthr")
    lines, pos = L.tail(str(p))
    assert lines == ["one", "two"]
    assert L.tail(str(p), pos) == ([], pos)
    with open(p, "ab") as f:
        f.write(b"ee\n")
    assert L.tail(str(p), pos)[0] == ["three"]
    assert L.tail(str(tmp_path / "none")) == ([], 0)
