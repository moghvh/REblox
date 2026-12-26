import json
import os
import sys
import types

import pytest

from reblox.cli import COMMANDS, build_parser, main
from reblox.places import watch as W
from reblox.proc import source
from reblox.proc.source import BytesSource

from test_places_log import J1, join


def test_commands_listed():
    paths = [c[0] for c in COMMANDS]
    for p in (("watch",), ("places", "combine"), ("places", "candidates")):
        assert p in paths


def test_parsed_arguments():
    ap = build_parser()
    a = ap.parse_args(["watch", "outdir", "--pid", "7"])
    assert (a.out, a.pid, a.log) == ("outdir", 7, None)
    a = ap.parse_args(["places", "combine", "a", "b", "--out", "outdir"])
    assert (a.out, a.dumps) == ("outdir", ["a", "b"])
    assert ap.parse_args(["places", "candidates", "a.readump"]).dumps == ["a.readump"]


@pytest.mark.parametrize("argv,mod,fn", [
    (["places", "combine", "a", "--out", "o"], "reblox.places.combine", "cli_combine"),
    (["places", "candidates", "a"], "reblox.places.discover", "cli_candidates")])
def test_places_dispatch_is_lazy(monkeypatch, argv, mod, fn):
    fake = types.ModuleType(mod)
    seen = []
    setattr(fake, fn, lambda args: seen.append(args.dumps) or 7)
    monkeypatch.setitem(sys.modules, mod, fake)
    assert main(argv) == 7 and seen == [["a"]]


class Gone(BytesSource):
    """A client that exits after a few polls."""
    polls = 4

    def alive(self):
        self.polls -= 1
        return self.polls > 0


def test_watch_command(tmp_path, monkeypatch, capsys):
    log = tmp_path / "p.log"
    log.write_text(join(1, J1, 99) + "\n")
    monkeypatch.setattr(W, "_live", lambda pid, name: (Gone({0x1000: b"a" * 64}), 0.0))
    monkeypatch.setattr(W.time, "sleep", lambda d: None)
    monkeypatch.setattr(W, "free_ram", lambda: 1 << 40)  # asks Windows
    out = str(tmp_path / "out")
    assert main(["watch", out, "--log", str(log)]) == 0
    rows = [json.loads(x) for x in open(os.path.join(out, "worlds.jsonl"))]
    assert rows[0]["event"] == "join" and rows[0]["place"] == 99
    assert "10.20.30.40" not in capsys.readouterr().out


def test_watch_without_a_log(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(W, "_live", lambda pid, name: (Gone({0x1000: b"a"}), None))
    assert main(["watch", str(tmp_path / "out")]) == 1
    assert "no client log" in capsys.readouterr().err


def test_gitignore():
    text = open(os.path.join(os.path.dirname(__file__), "..", ".gitignore")).read().splitlines()
    ignored = [x for x in text if not x.startswith("#")]
    for want in ("*.readump", "*.world.json", "worlds.jsonl"):
        assert want in ignored
    assert ignored.index("worlds.jsonl") > ignored.index("!/src/**")     # or a negation would undo it


@pytest.mark.parametrize("argv", [["watch", "o"], ["places", "brief", "--out", "o"], ["probe"]])
def test_commands_that_need_a_process_refuse_a_dump_file(argv, monkeypatch, capsys):
    monkeypatch.setattr(W, "_live", lambda pid, name: pytest.fail("read the client"))
    monkeypatch.setattr(source, "open_source", lambda **kw: pytest.fail("read the client"))
    assert main([*argv, "--source", "x.readump"]) == 2
    assert "--source is not used" in capsys.readouterr().err


@pytest.mark.parametrize("events,code", [(["capture_failed"], 1), (["low_disk"], 1), ([], 0)])
def test_watch_exit_code_says_when_nothing_could_be_written(tmp_path, monkeypatch, capsys, events, code):
    log = tmp_path / "p.log"
    log.write_text("")
    monkeypatch.setattr(W, "_live", lambda pid, name: (Gone({0x1000: b"a"}), 0.0))
    monkeypatch.setattr(W, "watch", lambda *a, say, **k: [say({"event": e, "t": 0}) for e in events])
    assert main(["watch", str(tmp_path / "out"), "--log", str(log)]) == code


def test_watch_exit_code_keeps_a_partial_success(tmp_path, monkeypatch, capsys):
    log = tmp_path / "p.log"
    log.write_text("")
    monkeypatch.setattr(W, "_live", lambda pid, name: (Gone({0x1000: b"a"}), 0.0))
    rows = [{"event": "captured", "complete": True, "mixed": False, "t": 0}, {"event": "capture_failed", "t": 1}]
    monkeypatch.setattr(W, "watch", lambda *a, say, **k: [say(r) for r in rows])
    assert main(["watch", str(tmp_path / "out"), "--log", str(log), "--json"]) == 0
    got = capsys.readouterr()
    assert [json.loads(x)["event"] for x in got.out.splitlines()] == ["captured", "capture_failed"]
    assert "1 whole, 0 partial or mixed, 1 failed" in got.err


@pytest.mark.parametrize("left", ["brief.json", "containers.jsonl", "whole"])
def test_brief_refuses_a_folder_of_an_earlier_visit(tmp_path, monkeypatch, capsys, left):
    (tmp_path / left).mkdir()
    monkeypatch.setattr(source, "open_source", lambda **kw: pytest.fail("read the client"))
    assert main(["places", "brief", "--out", str(tmp_path)]) == 2
    assert "earlier run" in capsys.readouterr().err
