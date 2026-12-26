import json
import os
import subprocess
import sys

import pytest

from reblox.cli import COMMANDS, main
from reblox.proc import source
from reblox.proc.source import DumpFile
from synth.heap import Heap


@pytest.mark.parametrize("path", [c[0] for c in COMMANDS], ids=lambda p: " ".join(p))
def test_help_each(path, capsys):
    with pytest.raises(SystemExit) as e:
        main([*path, "--help"])
    assert e.value.code == 0
    assert "--pid" in capsys.readouterr().out


def test_probe_missing_process(capsys):
    rc = main(["probe", "--name", "NoSuchProcess_xyz.exe"])
    assert rc != 0
    assert "No process found" in capsys.readouterr().out


def _dump(tmp_path):
    h = Heap()
    for i in range(6):
        h.table({"alpha": float(i), "beta": float(i), "gamma": "x", "delta": True})
    p = tmp_path / "d.dump"
    DumpFile.write(str(p), h.build())
    return str(p)


def test_graph_tables_requires_keys(tmp_path):
    assert main(["graph", "tables", "--source", _dump(tmp_path)]) == 2


def test_calibrate_dispatch(tmp_path, capsys):
    assert main(["calibrate", "--source", _dump(tmp_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_graph_tables_dispatch(tmp_path, capsys):
    d = _dump(tmp_path)
    out = str(tmp_path / "o")
    assert main(["calibrate", "--source", d, "--out", out]) == 0
    capsys.readouterr()
    assert main(["graph", "tables", "--source", d, "--keys", "alpha,beta", "--out", out, "--allow-unchecked", "--json"]) == 0
    r = json.loads(capsys.readouterr().out)
    assert r["count"] == 6 and r["volatile"] is True and "captured_at" in r and "pid" in r
    assert len(r["addresses"]) == 6 and all(a.startswith("0x") for a in r["addresses"])


def test_fit_dispatch(tmp_path, capsys):
    from reblox.trace.bundle import write_trace
    tr = [{"elapsed": 0.1 * i, "pos": [100.0 * 0.1 * i, 0.0, 0.0]} for i in range(30)]
    f = tmp_path / "t.jsonl"
    write_trace(str(f), {}, tr)
    assert main(["fit", "--trace", str(f), "--model", "linear", "--json"]) == 0
    assert abs(json.loads(capsys.readouterr().out)["speed"] - 100.0) < 1.0


def test_verify_and_sample_need_args():
    assert main(["verify"]) == 2
    assert main(["sample"]) == 2
    assert main(["fit"]) == 2


def test_peek_dump(tmp_path, capsys):
    h = Heap()
    t = h.table({"x": 1.0})
    p = tmp_path / "d.bin"
    DumpFile.write(str(p), h.build())
    assert main(["peek", "--source", str(p), "--addr", hex(t.addr), "--len", "4"]) == 0
    assert "06" in capsys.readouterr().out
    assert main(["peek", "--source", str(p), "--addr", hex(t.addr), "--len", "4", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["hex"].startswith("06")
    assert main(["peek", "--source", str(p), "--addr", "0x10", "--len", "4"]) == 1


def test_capture_without_a_client_does_not_fall_back_to_a_kept_capture(tmp_path, monkeypatch, capsys):
    from reblox.project import pipeline
    from reblox.project.model import Project
    monkeypatch.setattr(pipeline, "in_place", lambda *a, **k: pytest.fail("used the kept capture"))
    proj = str(tmp_path / "p")
    Project(proj).add(111)

    def gone(**kw):
        raise LookupError("no process")

    monkeypatch.setattr(source, "open_source", gone)
    assert main(["capture", "--project", proj, "--json"]) == 1
    got = capsys.readouterr()
    assert not got.out and "was not read (no process)" in got.err and "--place" in got.err
    assert main(["capture", "--project", proj, "--only", "held", "--no-held"]) == 2


def test_names_outside_the_code_page_do_not_crash_a_pipe(tmp_path):
    scripts = tmp_path / "d" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "\ud55c.luau").write_text('game:GetService("TeleportService"):Teleport(123456789)\n', "utf-8")
    env = dict(os.environ, PYTHONIOENCODING="cp1252", PYTHONPATH=os.pathsep.join(sys.path))
    r = subprocess.run([sys.executable, "-m", "reblox", "places", "candidates", str(tmp_path / "d")],
                       capture_output=True, env=env, timeout=60)
    assert r.returncode == 0 and b"123456789" in r.stdout


def test_several_clients_are_never_chosen_between(monkeypatch, capsys):
    from reblox.proc import probe
    monkeypatch.setattr(source, "LiveProcess", lambda pid: pid)
    monkeypatch.setattr(probe, "find_pids", lambda name: [10, 20])
    with pytest.raises(LookupError, match="10, 20.*--pid"):
        source.open_source()
    assert source.open_source(pid=20) == 20
    monkeypatch.setattr(probe, "find_pids", lambda name: [10])
    assert source.open_source() == 10


def test_an_ordinary_mistake_gives_one_line(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("REBLOX_DEBUG", raising=False)
    missing = str(tmp_path / "no.luac")
    assert main(["decompile", missing]) == 1
    assert capsys.readouterr().err == f"error: No such file or directory: {missing}\n"
    assert main(["decompile", "--input", str(tmp_path / "no"), "--out", str(tmp_path)]) == 1
    assert "no folder" in capsys.readouterr().err
    monkeypatch.setenv("REBLOX_DEBUG", "1")
    with pytest.raises(FileNotFoundError):
        main(["decompile", missing])


@pytest.mark.parametrize("error, told", [(KeyboardInterrupt(), 130), (RuntimeError("Studio is not installed"), 1),
                                         (KeyError("a mistake of ours"), None), (RecursionError(), None)])
def test_only_errors_with_a_message_for_the_user_are_shortened(monkeypatch, error, told):
    from reblox import cli
    monkeypatch.delenv("REBLOX_DEBUG", raising=False)

    def fail(args):
        raise error
    parser = type("P", (), {"parse_args": lambda self, argv: type("A", (), {"func": staticmethod(fail)})()})
    monkeypatch.setattr(cli, "build_parser", parser)
    if told is None:
        with pytest.raises(type(error)):
            main([])
    else:
        assert main([]) == told
