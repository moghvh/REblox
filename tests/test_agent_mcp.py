import asyncio
import json
import subprocess
import threading
import time

import pytest

pytest.importorskip("mcp")

from reblox import mcp_server as m  # noqa: E402

STAGES = ("capture", "status", "evidence", "properties", "terrain", "motion", "rebuild", "compare")


@pytest.fixture(autouse=True)
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("REBLOX_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(m, "_jobs", {})


@pytest.mark.parametrize("name", STAGES)
def test_project_tools_stay_in_the_workspace(name):
    r = json.loads(getattr(m, name)("../elsewhere"))
    assert r["exit_code"] is None and "outside the workspace" in r["error"]
    assert "required" in json.loads(getattr(m, name)(""))["error"]


def test_project_scripts(tmp_path):
    from reblox.project.model import Project
    place = Project(str(tmp_path / "p")).add(7)
    scripts = tmp_path / "p" / "places" / "7" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "a.luau").write_text("local speed = 16\n", "utf-8")
    assert place.dir == str(scripts.parent)
    found = json.loads(m.search_scripts("p", "speed"))
    assert json.loads(found["stdout"])["matches"] == 1
    assert "speed = 16" in json.loads(m.read_project_script("p", "a.luau"))["text"]
    assert "no place" in json.loads(m.search_scripts("p", "speed", place=8))["error"]
    assert "not a script" in json.loads(m.read_project_script("p", "../../../x.luau"))["error"]


def test_capture_refuses_a_foreign_pid():
    assert "refused" in json.loads(m.capture("p", pid=4))["error"]


def test_job(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "WAIT", 0)
    first = json.loads(m._job(["probe", "--json", "--name=NoSuchProcess_xyz.exe"], "p"))
    assert first["state"] == "running" and first["result"] is None
    with pytest.raises(ValueError, match="already running"):
        m._job(["probe"], "p")
    m._jobs[first["job"]][0].wait(60)
    done = json.loads(m.job_status(first["job"]))
    assert done["state"] == "failed" and done["exit_code"] == 1 and done["result"]["found"] is False
    assert (tmp_path / "p" / "jobs" / first["job"] / "out.txt").is_file()
    assert json.loads(m.job_status("nothing"))["state"] == "unknown"


@pytest.mark.parametrize("name", STAGES)
def test_the_command_line_takes_what_the_tool_sends(name, monkeypatch):
    from reblox.cli import build_parser
    seen = []
    for helper in ("_job", "_run"):
        monkeypatch.setattr(m, helper, lambda argv, *a, **k: seen.append(argv) or "{}")
    extra = {"capture": {"again": True, "only": "scripts", "no_held": True}, "evidence": {"stage": "map"},
             "properties": {"no_studio": True, "remeasure": True}, "motion": {"ask": True},
             "compare": {"no_studio": True}}
    getattr(m, name)("p", place=7, **extra.get(name, {}))
    parser = build_parser()
    if name not in next(a for a in parser._actions if a.dest == "cmd").choices:
        pytest.skip(f"`{name}` is not registered yet")
    args = parser.parse_args(seen[0])
    assert args.project.endswith("p") and args.place == 7 and args.json


def test_a_waiting_tool_leaves_the_server_answering_and_holds_the_heavy_job(monkeypatch):
    release, seen = threading.Event(), {}

    def slow(argv, *a, **k):
        seen["released"] = release.wait(20)  # False: nothing else could run while this waited
        return "{}"

    monkeypatch.setattr(m, "_run", slow)

    async def main():
        task = asyncio.create_task(m.mcp.call_tool("map", {"out": "w", "snapshot": "s"}))
        await asyncio.sleep(0.2)
        await m.mcp.call_tool("job_status", {"job": "x"})
        other = await m.mcp.call_tool("capture", {"project": "p", "snapshot": "s"})
        release.set()
        await task
        return str(other)  # newer mcp versions wrap the text in one more layer

    assert "a map is already running" in asyncio.run(main())
    assert seen["released"] and not m._waiting


def test_two_calls_at_once_start_one_job(monkeypatch):
    class Running:
        def poll(self):
            return None

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired("x", timeout)

    started = []

    def popen(*a, **k):
        time.sleep(0.3)  # long enough for the other call to have looked for a running job
        started.append(a)
        return Running()

    monkeypatch.setattr(m.subprocess, "Popen", popen)
    errors = []

    def call():
        try:
            m._job(["terrain"], "p")
        except ValueError as e:
            errors.append(str(e))

    threads = [threading.Thread(target=call) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert len(started) == 1 and len(errors) == 1 and "already running" in errors[0]


@pytest.mark.parametrize("call", [lambda: m.map_world("", snapshot="s"), lambda: m.drive_run("", dry_run=True)])
def test_an_empty_path_starts_nothing(monkeypatch, call):
    monkeypatch.setattr(m, "_run", lambda *a, **k: pytest.fail("must not run"))
    assert "required" in json.loads(call())["error"]
