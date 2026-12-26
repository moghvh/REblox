import json
import os
import shutil

import pytest

from reblox.cli import main
from reblox.places import stamp
from reblox.proc import source
from reblox.project import Project, pipeline
from reblox.project.cli import scrub
from synth.blobs import make_chunk

HEAP = 0x10000000


@pytest.fixture(autouse=True)
def no_client(monkeypatch):
    """A running Roblox client must never be read by a test."""
    def refuse(**kw):
        raise LookupError("no process")

    monkeypatch.setattr(source, "open_source", refuse)


def snapshot(path, place=77, read=1000, mixed=False):
    source.DumpFile.write(str(path), source.BytesSource({HEAP: b"\x01" * 4096}))
    world = type("W", (), dict(place=place, universe=None, job="j", arrived_by="join"))()
    stamp.write(stamp.beside(str(path)), stamp.from_world(
        world, coverage={"bytes_wanted": 1000, "bytes_read": read, "stopped_early": False}, mixed=mixed))
    return str(path)


def fake_stages(monkeypatch, fail=()):
    ran = []

    def make(name):
        def run(ctx):
            ran.append(name)
            if name in fail:
                raise ValueError("nothing in Workspace.Somebody at Players.Somebody.Backpack")
            return dict(ok=True, counts={"asset_ids": 2}, limits=["a limit"])
        return run

    monkeypatch.setattr(pipeline, "RUN", {s: make(s) for s in pipeline.STAGES[1:]})
    return ran


def test_file_is_linked_registered_and_done_stages_are_skipped(tmp_path, monkeypatch, capsys):
    ran = fake_stages(monkeypatch, fail=("map",))
    src, out = snapshot(tmp_path / "a.readump"), str(tmp_path / "g")
    assert main(["capture", "--project", out, "--source", src]) == 1          # map failed
    assert ran == ["scripts", "objects", "held", "map", "assets"]              # and the rest still ran
    place = Project(out).place()
    assert place.id == 77 and os.path.samefile(src, place.capture)
    assert place.done("snapshot") and place.done("assets") and not place.done("map")
    assert "Somebody.Backpack" not in capsys.readouterr().out
    ran.clear()
    # the file itself, already in place: nothing is moved, only what is not done runs
    assert main(["capture", "--project", out, "--source", place.capture, "--no-held"]) == 1
    assert ran == ["map"] and os.path.samefile(src, place.capture)
    ran.clear()
    assert main(["capture", "--project", out, "--place", "77", "--only", "assets", "--again", "--json"]) == 0
    assert ran == ["assets"]                                                   # --again redoes a done stage
    assert main(["capture", "--project", out, "--place", "77", "--again"]) == 1
    assert "no process" in capsys.readouterr().err                             # a new snapshot needs a client


def test_only_without_snapshot_never_reads_the_client(tmp_path, monkeypatch):
    ran = fake_stages(monkeypatch)
    out = str(tmp_path / "g")
    assert main(["capture", "--project", out, "--source", snapshot(tmp_path / "a.readump"), "--only", "map"]) == 0
    monkeypatch.setattr(source, "open_source", lambda **kw: pytest.fail("read the client"))
    assert main(["capture", "--project", out, "--only", "map", "--again"]) == 0 and ran == ["map", "map"]


def test_resume_one_stage_without_a_client(tmp_path, monkeypatch, capsys):
    ran = fake_stages(monkeypatch)
    out = str(tmp_path / "g")
    assert main(["capture", "--project", out, "--source", snapshot(tmp_path / "a.readump"), "--only", "map"]) == 0
    assert ran == ["map"]
    capsys.readouterr()
    assert main(["capture", "--project", out, "--place", "77", "--no-held", "--json"]) == 0
    got = json.loads(capsys.readouterr().out)
    assert got["ok"] and [s["status"] for s in got["stages"]] == ["ok", "ok", "skipped", "ok"]
    # a capture somebody else put there is recorded on the first resume
    p = Project(out).add(78)
    os.makedirs(p.dir)
    snapshot(p.capture, place=78)
    assert main(["capture", "--project", out, "--place", "78", "--only", "map"]) == 0 and p.done("snapshot")
    snapshot(p.capture, place=9)
    assert main(["capture", "--project", out, "--place", "78"]) == 1
    assert "another place" in capsys.readouterr().err


@pytest.mark.parametrize("kw, why", [(dict(mixed=True), "two worlds"), (dict(read=10), "partial"),
                                     (dict(place=None), "no place")])
def test_refused_stamps(tmp_path, capsys, kw, why):
    src = snapshot(tmp_path / "a.readump", **kw)
    assert main(["capture", "--project", str(tmp_path / "g"), "--source", src]) == 1
    assert why in capsys.readouterr().err and not (tmp_path / "g").exists()


def test_no_stamp_and_another_capture_of_the_same_place(tmp_path, monkeypatch, capsys):
    fake_stages(monkeypatch)
    out = str(tmp_path / "g")
    a = snapshot(tmp_path / "a.readump")
    assert main(["capture", "--project", out, "--source", a]) == 0
    b = snapshot(tmp_path / "b.readump")
    assert main(["capture", "--project", out, "--source", b]) == 1
    assert "--again" in capsys.readouterr().err
    assert main(["capture", "--project", out, "--source", b, "--again"]) == 0
    assert os.path.samefile(b, Project(out).place().capture) and os.path.getsize(a)
    os.remove(stamp.beside(b))
    assert main(["capture", "--project", out, "--source", b]) == 1
    assert "unknown" in capsys.readouterr().err


class Client(source.BytesSource):
    def __init__(self):
        super().__init__({HEAP: b"\x01" * 4096})
        self.closed = False

    def started(self):
        return 0.0

    def alive(self):
        return True

    def close(self):
        self.closed = True


def test_snapshot_needs_room_and_is_taken_once(tmp_path, monkeypatch, capsys):
    from reblox.places import logfile
    out = str(tmp_path / "g")
    fake_stages(monkeypatch)
    monkeypatch.setattr(source, "open_source", lambda **kw: Client())
    monkeypatch.setattr(logfile, "find_log", lambda *a: None)
    monkeypatch.setattr(pipeline, "client_place", lambda src, log: 88)
    monkeypatch.setattr(shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(0, 0, 100))
    assert main(["capture", "--project", out]) == 1
    assert "GiB" in capsys.readouterr().err
    monkeypatch.undo()

    taken = []

    def capture(src, path, types, log=None):
        taken.append(path)
        snapshot(path, place=88)
        return dict(path=path, regions=1, bytes=4096, seconds=0.1)

    fake_stages(monkeypatch)
    monkeypatch.setattr(source, "open_source", lambda **kw: Client())
    monkeypatch.setattr(source, "capture", capture)
    monkeypatch.setattr(pipeline, "client_place", lambda src, log: 88)
    assert main(["capture", "--project", out]) == 0
    assert main(["capture", "--project", out]) == 0 and len(taken) == 1
    place = Project(out).place(88)
    assert place.done("snapshot") and place.done("map") and not os.path.exists(os.path.join(out, "incoming.readump"))
    assert main(["capture", "--project", out, "--again"]) == 0 and len(taken) == 2
    assert main(["capture", "--project", out, "--place", "5", "--again"]) == 1 and len(taken) == 2


def test_status_and_evidence(tmp_path, monkeypatch, capsys):
    fake_stages(monkeypatch)
    out = str(tmp_path / "g")
    assert main(["status", "--project", out]) == 1
    main(["capture", "--project", out, "--source", snapshot(tmp_path / "a.readump"), "--only", "assets"])
    capsys.readouterr()
    assert main(["status", "--project", out, "--json"]) == 0
    got = json.loads(capsys.readouterr().out)
    st = got["places"][0]["stages"]
    assert st["assets"] == {**st["assets"], "state": "ok", "counts": {"asset_ids": 2}}
    assert st["map"]["state"] == "missing" and got["next"].endswith("--place 77")
    assert main(["status", "--project", out]) == 0 and "a limit" in capsys.readouterr().out
    assert main(["evidence", "--project", out, "assets"]) == 0
    text = capsys.readouterr().out
    assert "asset_ids: 2" in text and "a limit" in text
    assert main(["evidence", "--project", out, "map"]) == 1
    p = Project(out).place()
    with open(p.capture + ".tmp", "wb") as f:                                    # a new capture makes it stale
        f.write(b"x" * 10)
    os.replace(p.capture + ".tmp", p.capture)
    capsys.readouterr()
    main(["status", "--project", out, "--json"])
    assert json.loads(capsys.readouterr().out)["places"][0]["stages"]["assets"]["state"] == "stale"


def test_truth_is_the_scripts_string_constants(tmp_path, monkeypatch):
    place = Project(str(tmp_path)).add(1)
    ctx = pipeline.Context(place)
    ctx.__dict__["scanned"] = ({1: make_chunk(strings=(b"Anchored", b"Size")), 2: b"\x00junk"}, {})
    assert ctx.truth <= {"Anchored", "Size"}


def test_scrub():
    assert scrub("Players.Ann.Backpack Players/Ann PlayerSlot-Ann Players.X") == \
        "Players.X.Backpack Players/X PlayerSlot-X Players.X"


def test_a_killed_stage_is_not_left_ok_and_keeps_the_capture_it_read(tmp_path, monkeypatch):
    fake_stages(monkeypatch)
    out = str(tmp_path / "g")
    assert main(["capture", "--project", out, "--source", snapshot(tmp_path / "a.readump"), "--only", "map"]) == 0
    place = Project(out).place()

    def killed(ctx):
        raise KeyboardInterrupt

    monkeypatch.setitem(pipeline.RUN, "map", killed)
    with pytest.raises(KeyboardInterrupt):
        pipeline.stages(place, ["map"], True, lambda m: None)
    assert not place.done("map") and place.unusable("map")

    def replaced(ctx):      # another command takes a new snapshot while this stage runs
        with open(ctx.place.capture + ".new", "wb") as f:
            f.write(b"newer")
        os.replace(ctx.place.capture + ".new", ctx.place.capture)
        return dict(ok=True)

    monkeypatch.setitem(pipeline.RUN, "map", replaced)
    pipeline.stages(place, ["map"], True, lambda m: None)
    assert place.evidence()["map"]["stale"]


def test_a_file_that_stays_from_an_earlier_run_stops_the_stage(tmp_path, monkeypatch):
    from reblox.project import model
    out = tmp_path / "map"
    (out / "deep").mkdir(parents=True)
    (out / "deep" / "old.jsonl").write_text("old")
    monkeypatch.setattr(model.time, "sleep", lambda s: None)
    with monkeypatch.context() as m:
        m.setattr(model.shutil, "rmtree", lambda *a, **k: None)       # what a file another program holds does
        with pytest.raises(OSError, match="old.jsonl is from an earlier run"):
            model.emptied(str(out))
    assert model.emptied(str(out)) == str(out) and not os.listdir(out)
    with monkeypatch.context() as m:
        m.setattr(model.shutil, "rmtree", lambda *a, **k: None)       # an empty folder that stays does no harm
        assert model.emptied(str(out)) == str(out)


def test_a_snapshot_of_another_place_than_asked_for_is_refused(tmp_path, monkeypatch, capsys):
    ran = fake_stages(monkeypatch)
    src, out = snapshot(tmp_path / "a.readump"), str(tmp_path / "g")
    assert main(["capture", "--project", out, "--source", src, "--place", "78"]) == 1
    assert "is of place 77, not 78" in capsys.readouterr().err and not ran and not os.path.exists(out)
    assert main(["capture", "--project", out, "--source", src, "--place", "77"]) == 0 and ran


def test_a_damaged_project_file_is_named(tmp_path, capsys):
    for text in ("{", "[]"):
        (tmp_path / "project.json").write_text(text)
        assert main(["status", "--project", str(tmp_path)]) == 1
        assert "project.json is damaged" in capsys.readouterr().err


@pytest.mark.skipif(os.name == "nt" or getattr(os, "geteuid", lambda: 0)() == 0, reason="needs a folder its owner cannot read")
def test_a_folder_that_cannot_be_read_is_not_taken_for_empty(tmp_path, monkeypatch):
    from reblox.project import model
    monkeypatch.setattr(model.time, "sleep", lambda s: None)
    shut = tmp_path / "map" / "shut"
    shut.mkdir(parents=True)
    (shut / "old").write_text("old")
    shut.chmod(0)
    try:
        with pytest.raises(OSError, match="shut is from an earlier run"):
            model.emptied(str(tmp_path / "map"))
    finally:
        shut.chmod(0o700)


def test_the_ruler_puts_nothing_in_studio_before_it_has_a_client(tmp_path, monkeypatch, capsys):
    from reblox.engine import ruler
    (tmp_path / "r.json").write_text('{"classes": {}}')
    monkeypatch.setattr(ruler, "make", lambda *a, **k: pytest.fail("made markers"))
    assert main(["engine", "ruler", "Part", "--reflect", str(tmp_path / "r.json"), "--out", str(tmp_path / "o")]) == 1
    assert "no process" in capsys.readouterr().err
