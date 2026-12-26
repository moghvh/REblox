import os

import pytest

from reblox.project import Project


def test_stages_go_stale_with_a_new_capture(tmp_path):
    p = Project(str(tmp_path / "g"))
    with pytest.raises(LookupError):
        p.place()
    a = p.add(11, name="Lobby")
    p.add(22)
    os.makedirs(a.dir)
    with open(a.capture, "wb") as f:
        f.write(b"one")
    a.record("scripts", ok=True, counts={"whole": 3}, files=[a.path("scripts", "x.luau")])
    again = Project(str(tmp_path / "g"))
    assert again.place().id == 11 and [x.id for x in again.places()] == [11, 22]
    assert again.place(11).done("scripts") and not again.place(11).done("map")
    assert again.place(11).evidence()["scripts"]["files"] == ["scripts/x.luau"]
    with open(a.capture, "wb") as f:
        f.write(b"another")
    assert not a.done("scripts") and a.evidence()["scripts"]["stale"]
    a.record("scripts", ok=False)
    assert not a.done("scripts")


def test_files_of_a_failed_or_older_run_are_not_used(tmp_path):
    a = Project(str(tmp_path / "g")).add(11)
    os.makedirs(a.dir)
    with open(a.capture, "wb") as f:
        f.write(b"one")
    assert a.unusable("terrain") is None        # nothing recorded
    a.record("terrain", ok=True)
    assert a.unusable("terrain") is None
    a.failed("terrain", ValueError("no grid"))
    assert "failed" in a.unusable("terrain") and a.evidence()["terrain"]["checks"]["reason"] == "no grid"
    a.record("terrain", ok=False, checks={"partial": True})
    assert a.unusable("terrain") is None
    with open(a.capture, "wb") as f:
        f.write(b"another")
    assert "another capture" in a.unusable("terrain")


def test_a_record_after_a_cut_off_line_is_still_read(tmp_path):
    a = Project(str(tmp_path / "g")).add(11)
    os.makedirs(a.dir)
    a.record("map", ok=True)
    with open(a.path("evidence.jsonl"), "a", encoding="utf-8") as f:
        f.write('{"stage": "assets", "ok"')
    a.record("map", ok=False)
    assert not a.evidence()["map"]["ok"]


@pytest.mark.parametrize("stage, where", [("rebuild", "rebuild.build.rebuild"), ("terrain", "terrain.export.build"),
                                          ("properties", "layouts.build.build"), ("motion", "motion.cli._layout")])
def test_a_command_that_is_killed_does_not_leave_its_older_result_ok(tmp_path, monkeypatch, stage, where):
    from reblox.cli import main
    place = Project(str(tmp_path)).add(5)
    os.makedirs(place.dir, exist_ok=True)
    with open(place.capture, "wb") as f:
        f.write(b"x")
    place.record(stage, ok=True)
    assert place.done(stage)

    def killed(*_a, **_k):
        raise KeyboardInterrupt
    monkeypatch.setattr("reblox." + where, killed)
    with pytest.raises(KeyboardInterrupt):
        main([stage, "--project", str(tmp_path)])
    assert not place.done(stage) and place.unusable(stage)
