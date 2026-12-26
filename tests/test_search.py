"""`search` and the MCP dump tools, on a small hand-written dump directory."""
import json
import os
import subprocess
import sys
import time

import pytest

from reblox.cli import main


@pytest.fixture
def dumped(tmp_path):
    d = tmp_path / "d"
    (d / "scripts" / "A").mkdir(parents=True)
    (d / "scripts" / "A" / "Bow.luau").write_text("local speed = 16\nlocal id = 12345\nspeed = speed + 1\n", encoding="utf-8")
    (d / "scripts" / "Other.luau").write_text("-- Speed \u2603\n" + "x" * 5000 + "needle\n", encoding="utf-8")
    (d / "assets.jsonl").write_text(json.dumps({"id": 1}) + "\n" + json.dumps({"id": 12345, "n": 7}) + "\n")
    (tmp_path / "secret.luau").write_text("outside")
    return d


def run(capsys, d, *argv):
    code = main(["search", "--in", str(d), "--json", *argv])
    return code, json.loads(capsys.readouterr().out)


def test_search_totals_are_exact_beyond_the_limit(dumped, capsys):
    code, r = run(capsys, dumped, "--text", "speed", "--limit", "1")
    assert (code, r["matches"], r["files_matched"], r["shown"]) == (0, 2, 1, 1)
    assert r["hits"] == [{"file": "A/Bow.luau", "line": 1, "text": "local speed = 16"}]
    assert run(capsys, dumped, "--text", "speed", "--ignore-case")[1]["matches"] == 3
    assert run(capsys, dumped, "--text", "speed", "--ignore-case", "--file", "other")[1]["matches"] == 1


def test_search_is_literal_unless_regex(dumped, capsys):
    assert run(capsys, dumped, "--text", "s.eed")[0] == 1
    assert run(capsys, dumped, "--text", "s.eed", "--regex")[1]["matches"] == 2
    assert main(["search", "--in", str(dumped), "--text", "(", "--regex"]) == 2


def test_search_shows_the_match_in_a_long_line_and_the_asset_record(dumped, capsys):
    assert "needle" in run(capsys, dumped, "--text", "needle")[1]["hits"][0]["text"]
    code, r = run(capsys, dumped, "--text", "12345")
    assert r["asset"] == {"id": 12345, "n": 7} and r["matches"] == 1


def test_search_without_a_dump_is_an_error(tmp_path):
    assert main(["search", "--in", str(tmp_path), "--text", "x"]) == 2


@pytest.fixture
def server(monkeypatch, tmp_path):
    pytest.importorskip("mcp")
    from reblox import mcp_server
    monkeypatch.setenv("REBLOX_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(mcp_server, "_dumps", {})
    return mcp_server


def test_mcp_search_and_read_script(server, dumped):
    r = json.loads(server.search("d", "speed", file="Bow"))
    assert r["exit_code"] == 0 and json.loads(r["stdout"])["matches"] == 2
    assert json.loads(server.search("d", "--limit=5"))["exit_code"] == 1  # a value, not a flag
    got = json.loads(server.read_script("d", "A/Bow.luau", start=2, lines=1))
    assert got["text"] == "local id = 12345" and got["total_lines"] == 4


@pytest.mark.parametrize("out,file", [("d", "../../secret.luau"), ("d", "../assets.jsonl"), ("..", "x.luau")])
def test_mcp_read_script_stays_inside_the_dump(server, dumped, out, file):
    assert "ValueError" in json.loads(server.read_script(out, file))["error"]


def test_mcp_dump_refusals(server, dumped, monkeypatch):
    monkeypatch.setattr(server.subprocess, "Popen", lambda *a, **k: pytest.fail("must not start"))
    snap = dumped.parent / "s.readump"
    snap.write_bytes(b"x")
    assert "not empty" in json.loads(server.dump("d", snapshot="s.readump"))["error"]
    assert "no snapshot" in json.loads(server.dump("new", snapshot="none"))["error"]
    assert "outside" in json.loads(server.dump("../new", snapshot="s.readump"))["error"]
    assert "refused" in json.loads(server.dump("new", pid=os.getpid()))["error"]


def test_mcp_dump_runs_in_background_and_reports_state(server, dumped, monkeypatch):
    real, seen = subprocess.Popen, []

    def popen(cmd, **kw):
        seen.append((cmd, kw["creationflags"]))
        return real([sys.executable, "-c", "import time; print('working', flush=True); time.sleep(2); raise SystemExit(3)"], **kw)
    monkeypatch.setattr(server.subprocess, "Popen", popen)
    (dumped.parent / "s.readump").write_bytes(b"x")
    assert json.loads(server.dump("new", snapshot="s.readump"))["state"] == "running"
    assert json.loads(server.dump_status("new"))["state"] == "running"
    assert "already running" in json.loads(server.dump("new2", snapshot="s.readump"))["error"]
    if sys.platform == "win32":
        assert seen[0][1] & subprocess.BELOW_NORMAL_PRIORITY_CLASS
    end = time.monotonic() + 30
    while (s := json.loads(server.dump_status("new")))["state"] == "running" and time.monotonic() < end:
        time.sleep(0.1)
    assert (s["state"], s["exit_code"], s["log"]) == ("failed", 3, ["working"])


def test_mcp_dump_status_after_a_server_restart(server, dumped):
    assert json.loads(server.dump_status("d"))["state"] == "unknown"
    (dumped / "report.json").write_text('{"recovered": 5}')
    s = json.loads(server.dump_status("d"))
    assert s["state"] == "finished" and s["report"]["recovered"] == 5


@pytest.fixture
def place(tmp_path):
    """A project's place with captured scripts and asset records, as `capture` lays them out."""
    from reblox.project.model import Project
    p = Project(str(tmp_path / "proj")).add(111)
    os.makedirs(p.path("scripts", "whole"))
    os.makedirs(p.path("assets"))
    with open(p.capture, "wb") as f:
        f.write(b"first")
    with open(p.path("scripts", "whole", "a.luau"), "w") as f:
        f.write("local OLD = 1\n")
    with open(p.path("assets", "assets.jsonl"), "w") as f:
        f.write(json.dumps({"id": 987654321, "n": 1}) + "\n")
    p.record("scripts", ok=True)
    p.record("assets", ok=True)
    return p


def test_search_finds_the_asset_record_of_a_project_place(place, capsys):
    code, r = run(capsys, place.dir, "--text", "987654321")
    assert code == 0 and r["asset"] == {"id": 987654321, "n": 1}


@pytest.mark.parametrize("new_capture", [True, False])
def test_search_refuses_scripts_that_are_not_current(place, capsys, new_capture):
    if new_capture:
        with open(place.capture, "wb") as f:
            f.write(b"another visit")
    else:
        place.record("scripts", ok=False)
    assert main(["search", "--in", place.dir, "--text", "OLD"]) == 2
    out = capsys.readouterr()
    assert not out.out and "not of the current capture" in out.err


def test_mcp_project_scripts_refuse_an_older_capture(server, place):
    assert "OLD" in json.loads(server.read_project_script("proj", "whole/a.luau"))["text"]
    with open(place.capture, "wb") as f:
        f.write(b"another visit")
    assert "made from another capture" in json.loads(server.read_project_script("proj", "whole/a.luau"))["error"]
    r = json.loads(server.search_scripts("proj", "OLD"))
    assert r["exit_code"] == 2 and not r["stdout"]
