import json
import os
import threading

from reblox.places import logfile as L
from reblox.places import stamp as S
from reblox.places.watch import LEAST, POLL, watch

J = [f"{i}{i}{i}{i}{i}{i}{i}{i}-0000-0000-0000-000000000000" for i in range(1, 6)]


def ev(t, kind, job=None, place=None, universe=None):
    return L.Event(kind, t, job, place, universe)


def visit(t, job, place):
    return [ev(t - 5, "launch"), ev(t, "join", job, place)]


class Sim:
    def __init__(self, out, script, end=200, grow=20, take=1.0, broken=()):
        self.out, self.script, self.end = str(out), sorted(script, key=lambda e: e.time), end
        self.t, self.grow, self.take, self.broken = 0.0, grow, take, broken
        self.seen, self.shots, self.disk = 0, [], 1 << 50

    def events(self):
        new = [e for e in self.script[self.seen:] if e.time <= self.t]
        self.seen += len(new)
        return new

    def sleep(self, d):
        self.t += d

    def size(self):         # memory grows for `grow` seconds after each join
        joins = [e.time for e in self.script if e.kind == "join" and e.time <= self.t]
        return 1000 + int(min(self.t - joins[-1], self.grow) * 100) if joins else 1000

    def capture(self, path, still_here, graphics):
        stage = "early" if "-early" in os.path.basename(path) else "loaded"
        assert graphics == (stage == "loaded")
        start = self.t
        self.t += self.take
        here = still_here()
        with open(path, "wb") as f:
            f.write(b"x")
        self.shots.append((round(start, 1), stage))
        bad = stage in self.broken
        return {"bytes_wanted": 100, "bytes_read": 10 if bad else 100, "stopped_early": bad or not here}

    def run(self):
        watch(self.out, self.events, lambda: self.t < self.end, self.capture, lambda: self.t, self.sleep,
              size=self.size, free=lambda: self.disk, client_version="0.7")
        return self

    def journal(self):
        with open(os.path.join(self.out, "worlds.jsonl"), encoding="utf-8") as f:
            return [json.loads(x) for x in f]

    def said(self):
        return [r["event"] for r in self.journal()]

    def stamps(self):
        return [S.read(os.path.join(self.out, n)) for n in sorted(os.listdir(self.out))
                if n.endswith(".world.json")]


def test_early_then_loaded(tmp_path):
    s = Sim(tmp_path, visit(10, J[0], 99) + [ev(13, "universe", place=99, universe=555)]).run()
    stages = [stage for _t, stage in s.shots]
    assert stages == ["early"] * (len(stages) - 1) + ["loaded"]
    early, loaded = s.shots[0][0], s.shots[-1][0]
    assert 12 <= early <= 13
    assert 35 <= loaded <= 37                      # grows for 20 s, then 5 s unchanged
    for st in s.stamps():
        assert st["place_id"]["value"] == 99 and st["universe_id"]["value"] == 555
        assert st["complete"] and not st["mixed"] and st["client_version"] == "0.7"
    assert s.said().count("captured") == len(stages)


def test_early_capture_is_taken_again_as_memory_grows(tmp_path):
    s = Sim(tmp_path, visit(10, J[0], 99) + [ev(24, "leave")]).run()
    times = [t for t, _stage in s.shots]
    assert len(times) > 2 and 20 < times[-1] < 24
    kept = [n for n in os.listdir(tmp_path) if n.endswith((".readump", ".world.json"))]
    assert len(kept) == 2                          # the last whole one and its stamp replace the others


def test_early_capture_is_not_repeated_without_growth(tmp_path):
    s = Sim(tmp_path, visit(10, J[0], 99), grow=0).run()
    assert [stage for _t, stage in s.shots] == ["early", "loaded"]


def test_leaving_during_a_repeat_keeps_the_whole_one_before(tmp_path):
    s = Sim(tmp_path, visit(10, J[0], 99) + [ev(14.5, "leave")]).run()
    assert [st["complete"] and not st["mixed"] for st in s.stamps()].count(True) == 1
    assert len([n for n in os.listdir(tmp_path) if n.endswith(".readump")]) == len(s.shots) == 2


def test_early_capture_is_dropped_only_after_a_whole_loaded_one(tmp_path):
    def files(d):
        return sorted(n.split("-")[-1] for n in os.listdir(d) if n.endswith(".readump"))
    a, b = tmp_path / "a", tmp_path / "b"
    Sim(a, visit(10, J[0], 99)).run()
    assert files(a) == ["loaded.readump"]
    Sim(b, visit(10, J[0], 99), broken=("loaded",)).run()
    assert files(b) == ["early.readump", "loaded.readump"]


def test_small_jitter_counts_as_settled(tmp_path):
    s = Sim(tmp_path, visit(10, J[0], 99))         # a live client moves by about 0.3 % all the time
    calm = s.size
    s.size = lambda: calm() * 1000 + int(s.t * 2) % 7 * 1000
    s.run()
    assert s.shots[-1][0] <= 40 and s.stamps()[-1]["coverage"]["settled"] is True


def test_never_settling_memory_is_taken_at_the_cap(tmp_path):
    s = Sim(tmp_path, visit(10, J[0], 99), grow=1000).run()
    assert 70 <= s.shots[-1][0] <= 72
    assert s.stamps()[-1]["coverage"]["settled"] is False


def test_three_second_visit_still_gets_the_early_capture(tmp_path):
    s = Sim(tmp_path, visit(10, J[0], 99) + [ev(13, "leave")]).run()
    assert [stage for _t, stage in s.shots] == ["early"] and s.shots[0][0] < 13


def test_nothing_after_leaving(tmp_path):
    s = Sim(tmp_path, visit(10, J[0], 99) + [ev(15, "leave")], grow=0).run()
    assert [stage for _t, stage in s.shots] == ["early"]
    assert s.said() == ["join", "captured", "leave"]


def test_change_during_capture_is_mixed_and_next_world_follows(tmp_path):
    s = Sim(tmp_path, visit(10, J[0], 99) + visit(14, J[1], 100), take=3.0).run()
    by = {(st["place_id"]["value"], st["coverage"]["stage"]): st for st in s.stamps()}
    assert by[99, "early"]["mixed"] is True and by[99, "early"]["job_id"]["value"] == J[0]
    assert by[100, "loaded"]["mixed"] is False and by[100, "loaded"]["arrived_by"] == "teleport"
    assert (99, "loaded") not in by


def test_history_uses_the_latest_join_only(tmp_path):
    s = Sim(tmp_path, visit(10, J[0], 99) + visit(20, J[1], 100))
    s.t = 30.0
    s.run()
    assert {st["place_id"]["value"] for st in s.stamps()} == {100}


def test_complete_place_is_skipped_also_after_restart(tmp_path):
    script = visit(10, J[0], 99) + visit(100, J[1], 99)
    s = Sim(tmp_path, script, end=250, grow=0).run()
    assert len(s.shots) == 2 and s.said().count("skipped") == 1
    assert Sim(tmp_path, visit(10, J[2], 99)).run().shots == []


def test_partial_place_is_captured_again(tmp_path):
    s = Sim(tmp_path, visit(10, J[0], 99), grow=0, broken=("loaded",)).run()
    assert len(s.shots) == 2
    again = Sim(tmp_path, visit(10, J[0], 99), grow=0).run()
    assert len(again.shots) == 2
    assert len([n for n in os.listdir(tmp_path) if n.endswith(".readump")]) == 3      # the partial visit keeps both of its captures     # nothing overwritten


def test_refused_and_absent_joins(tmp_path):
    s = Sim(tmp_path, [ev(5, "launch"), ev(6, "leave"), ev(50, "launch")]).run()
    assert s.shots == [] and s.said().count("no_join_seen") == 2


def test_low_disk_takes_no_snapshot(tmp_path):
    s = Sim(tmp_path, visit(10, J[0], 99))
    s.disk = 100
    s.run()
    assert s.shots == [] and s.said().count("low_disk") == 2


def test_the_log_is_not_read_for_every_chunk(tmp_path):
    s = Sim(tmp_path, visit(10, J[0], 99), grow=0)
    reads, events, capture = [0], s.events, s.capture

    def counted():
        reads[0] += 1
        return events()

    def many(path, still_here, graphics):
        before = reads[0]
        assert all(still_here() for _ in range(5000)) and reads[0] - before <= 1
        return capture(path, still_here, graphics)

    s.events, s.capture = counted, many
    s.run()
    assert len(s.shots) == 2


def test_interrupted_capture_leaves_no_unfinished_file(tmp_path):
    s = Sim(tmp_path, visit(10, J[0], 99))

    def stop(path, still_here, graphics):
        open(path, "wb").close()
        raise KeyboardInterrupt

    s.capture = stop
    try:
        s.run()
    except KeyboardInterrupt:
        pass
    assert [n for n in os.listdir(tmp_path) if "readump" in n] == []


def test_failed_capture_is_not_retried(tmp_path):
    s = Sim(tmp_path, visit(10, J[0], 99))
    calls = []

    def boom(path, still_here, graphics):
        calls.append(path)
        raise OSError("10.20.30.40")

    s.capture = boom
    s.run()
    assert len(calls) == 2 and s.said().count("capture_failed") == 2
    assert "10.20.30.40" not in json.dumps(s.journal())


def test_outputs_hold_nothing_private(tmp_path):
    from test_places_log import join, line, report
    lines = [join(1, J[0], 99), report(2, 99, 555),
             line(3, "[FLog::Network] ticket=SECRETTICKET user 987654321 at 10.20.30.40")]
    s = Sim(tmp_path, [])
    s.t = s.end = L.parse(lines)[0].time + 100
    s.end += 100
    batch = [L.parse(lines)]
    s.events = lambda: batch.pop() if batch else []
    s.run()
    text = "".join(p.read_text(errors="replace") for p in tmp_path.iterdir())
    assert s.shots and "99" in text
    for secret in ("10.20.30.40", "987654321", "SECRET"):
        assert secret not in text


class Copy:
    def __init__(self, stopped):
        self.coverage = {"bytes_wanted": 100, "bytes_read": 40 if stopped else 100, "stopped_early": stopped}

    def save(self, path):
        with open(path, "wb") as f:
            f.write(b"y")


class HoldSim(Sim):
    """The same client with copies in RAM: `pass_` seconds each, None when `ram` is False."""
    def __init__(self, *a, pass_=1.0, ram=True, **kw):
        super().__init__(*a, **kw)
        self.pass_, self.ram, self.holds = pass_, ram, []

    def hold(self, still_here):
        if not self.ram:
            return None
        self.holds.append(self.t)
        self.t += self.pass_
        return Copy(not still_here())

    def run(self):
        watch(self.out, self.events, lambda: self.t < self.end, self.capture, lambda: self.t, self.sleep,
              size=self.size, free=lambda: self.disk, hold=self.hold)
        return self


def test_sent_back_after_seconds_keeps_the_newest_whole_copy(tmp_path):
    s = HoldSim(tmp_path, visit(10, J[0], 99) + [ev(17, "teleported")] + visit(17, J[1], 100)[1:]).run()
    st = next(st for st in s.stamps() if st["place_id"]["value"] == 99)
    assert st["complete"] and not st["mixed"] and st["coverage"]["stage"] == "early"
    assert 4 <= st["coverage"]["seconds_after_join"] <= 7
    assert [t for t, _ in s.shots if t < 17] == []          # nothing went to disk while the visit lasted


def test_settled_world_writes_only_the_loaded_file(tmp_path):
    s = HoldSim(tmp_path, visit(10, J[0], 99)).run()
    assert [stage for _t, stage in s.shots] == ["loaded"]
    assert len([n for n in os.listdir(tmp_path) if n.endswith(".readump")]) == 1


def test_copies_follow_each_other_with_a_short_rest(tmp_path):
    s = HoldSim(tmp_path, visit(10, J[0], 99), pass_=3.0).run()
    gaps = [b - a for a, b in zip(s.holds, s.holds[1:])]
    assert len(gaps) > 1 and all(g == 3.0 + POLL for g in gaps)


def test_whole_copy_replaces_a_partial_loaded_file(tmp_path):
    HoldSim(tmp_path, visit(10, J[0], 99), broken=("loaded",)).run()
    assert sorted(n.split("-")[-1] for n in os.listdir(tmp_path) if n.endswith(".readump")) \
        == ["early.readump"]


def test_leaving_during_the_first_copy_says_it_is_mixed(tmp_path):
    s = HoldSim(tmp_path, visit(10, J[0], 99) + [ev(12, "leave")], pass_=3.0).run()
    [st] = s.stamps()
    assert st["mixed"] and not st["complete"]


def test_client_that_closes_still_leaves_the_copy(tmp_path):
    s = HoldSim(tmp_path, visit(10, J[0], 99), end=16).run()
    [st] = s.stamps()
    assert st["complete"] and not st["mixed"]


def test_without_ram_early_captures_go_to_disk(tmp_path):
    s = HoldSim(tmp_path, visit(10, J[0], 99), ram=False).run()
    assert s.shots[0][1] == "early" and s.shots[-1][1] == "loaded"


def test_a_slow_save_does_not_hide_the_next_short_world(tmp_path):
    gate, waited = threading.Event(), []

    class Slow(HoldSim):
        def hold(self, still_here):
            copy = super().hold(still_here)
            if len(self.holds) == 1:
                write = copy.save
                copy.save = lambda path: (waited.append(gate.wait(3)), write(path))[1]
            elif self.t > 22:
                gate.set()              # the first world's file is finished only during the third
            return copy

    s = Slow(tmp_path, visit(10, J[0], 99) + visit(12.2, J[1], 100) + visit(17, J[2], 101)).run()
    assert waited == [True]             # False: the watcher stood still until the save gave up
    assert {99, 100, 101} <= {st["place_id"]["value"] for st in s.stamps()}
    assert not [n for n in os.listdir(tmp_path) if n.endswith(".part")]


def test_a_quiet_stretch_while_loading_is_not_taken_for_settled(tmp_path):
    for kind in (Sim, HoldSim):
        class Quiet(kind):
            def size(self):         # still for 12 s after the join, then the game's code arrives
                since = self.t - 10
                return 1000 if since < 12 else 1000 + int(min(since - 12, 6) * 500)

        s = Quiet(tmp_path / kind.__name__, visit(10, J[0], 99)).run()
        loaded = [t for t, stage in s.shots if stage == "loaded"]
        assert len(loaded) == 1 and loaded[0] >= 10 + LEAST
        assert s.size() == 4000 and loaded[0] >= 10 + 12 + 6
