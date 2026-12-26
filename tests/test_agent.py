import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from reblox.agent import doctor, setup
from reblox.cli import main

ROOT = Path(__file__).resolve().parents[1]
ALL = [a for c in setup.CLIENTS for a in ("--client", c)]


def run(home, *args):
    return main(["setup", "--home", str(home), *args])


def tree(home):
    return {p.relative_to(home).as_posix(): p.read_bytes() for p in Path(home).rglob("*") if p.is_file()}


def seed(home):
    (home / ".claude.json").write_text(json.dumps({"other": 1, "mcpServers": {"x": {"command": "x"}}}), "utf-8")
    (home / ".cursor").mkdir()
    (home / ".codex").mkdir()
    (home / ".codex" / "config.toml").write_bytes(
        b'# mine\r\nmodel = "m"\r\n\r\n[mcp_servers.x]\r\ncommand = "x"\r\n\r\n[profiles.p]\r\nmodel = "n"\r\n')


def test_setup_only_plans_without_apply(tmp_path, capsys):
    seed(tmp_path)
    before = tree(tmp_path)
    assert run(tmp_path) == 0
    out = capsys.readouterr().out
    assert "add" in out and "reblox.mcp_server" in out and "Nothing was written" in out
    assert tree(tmp_path) == before


def test_setup_apply_keeps_others_is_idempotent_and_removes(tmp_path):
    seed(tmp_path)
    before = tree(tmp_path)
    assert run(tmp_path, "--apply") == 0
    claude = json.loads((tmp_path / ".claude.json").read_text("utf-8"))
    assert claude["other"] == 1 and set(claude["mcpServers"]) == {"x", "reblox"}
    codex = (tmp_path / ".codex" / "config.toml").read_bytes()
    assert b"# mine" in codex and b"\n" not in codex.replace(b"\r\n", b"")
    assert set(tomllib.loads(codex.decode())["mcp_servers"]) == {"x", "reblox"}
    for skills in (".claude", ".cursor", ".agents"):
        assert (tmp_path / skills / "skills" / "reblox" / "SKILL.md").read_bytes() == Path(setup.SKILL).read_bytes()
    # the file as it was, beside the new one
    saved = [k for k in tree(tmp_path) if k.startswith(".claude.json.bak-")]
    assert len(saved) == 1 and tree(tmp_path)[saved[0]] == before[".claude.json"]

    after = tree(tmp_path)
    assert run(tmp_path, "--apply") == 0
    assert tree(tmp_path) == after

    assert run(tmp_path, "--remove", "--apply") == 0
    left = tree(tmp_path)
    assert set(json.loads(left[".claude.json"])["mcpServers"]) == {"x"}
    assert set(tomllib.loads(left[".codex/config.toml"].decode())["mcp_servers"]) == {"x"}
    assert not any(k.endswith("SKILL.md") for k in left)


def test_setup_update_keeps_what_the_user_added(tmp_path):
    (tmp_path / ".codex").mkdir()
    cfg = tmp_path / ".codex" / "config.toml"
    cfg.write_text('[mcp_servers."reblox"]\ncommand = "old"\n[mcp_servers.reblox.env]\nA = "1"\n'
                   "[other]\nk = 2\n", "utf-8")
    assert run(tmp_path, "--client", "codex", "--apply") == 0
    data = tomllib.loads(cfg.read_text("utf-8"))
    ours = data["mcp_servers"]["reblox"]
    assert ours["env"] == {"A": "1"} and ours["args"] == ["-m", "reblox.mcp_server"] and data["other"] == {"k": 2}


@pytest.mark.parametrize("client, name, text", [
    ("claude", ".claude.json", "{not json"),
    ("cursor", ".cursor/mcp.json", "[]"),
    ("codex", ".codex/config.toml", 'mcp_servers = { x = { command = "x" } }\n'),
])
def test_setup_leaves_a_config_it_cannot_edit(tmp_path, client, name, text):
    f = tmp_path / name
    f.parent.mkdir(exist_ok=True)
    f.write_text(text, "utf-8")
    assert run(tmp_path, "--client", client, "--apply") == 1
    assert f.read_text("utf-8") == text


def test_setup_without_any_agent(tmp_path):
    assert run(tmp_path) == 1
    assert run(tmp_path, *ALL) == 0
    assert tree(tmp_path) == {}


def test_doctor(monkeypatch, capsys):
    monkeypatch.setattr("reblox.proc.probe.find_pids", lambda name="": [])
    assert main(["doctor", "--json"]) == 1
    r = json.loads(capsys.readouterr().out)
    items = {i["name"]: i for i in r["checks"]}
    assert r["ready_to_capture"] is False and items["client"]["status"] == "missing" and items["client"]["fix"]
    assert items["python"]["status"] == "ok" and items["game"]["needed_for"] == "capture"
    assert {"disk", "rojo", "lune", "studio", "studio_mcp"} <= set(items)


def test_every_tool_is_in_the_catalog_and_the_readme(capsys):
    pytest.importorskip("mcp")
    assert main(["setup", "--catalog"]) == 0
    table = capsys.readouterr().out.strip()
    source = (ROOT / "src" / "reblox" / "mcp_server.py").read_text("utf-8")
    declared = re.findall(r'@_tool\((?:name="(\w+)")?\)\ndef (\w+)', source)
    names = [given or function for given, function in declared]
    assert names == re.findall(r"^\| `(\w+)` \|", table, re.M)
    assert table in (ROOT / "README.md").read_text("utf-8").replace("\r\n", "\n")


def test_plugin_manifests():
    plugin = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text("utf-8"))
    market = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text("utf-8"))
    assert [p["name"] for p in market["plugins"]] == [plugin["name"]]
    assert plugin["mcpServers"]["reblox"]["args"] == ["-m", "reblox.mcp_server"]
    assert os.path.isfile(ROOT / "skills" / plugin["name"] / "SKILL.md")


def test_setup_keeps_comments_that_follow_our_section():
    from reblox.agent.setup import NAME, _toml_config
    old = f'[mcp_servers.{NAME}]\ncommand = "old"\n\n# about x\n[mcp_servers.x]\ncommand = "x"\n'
    for remove in (False, True):
        _, new = _toml_config(old, {"command": "new"}, remove)
        assert "# about x\n[mcp_servers.x]" in new and ("new" in new) != remove


def test_the_server_says_when_its_package_is_missing():
    code = "import sys; sys.modules['mcp'] = None; import reblox.mcp_server"
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert r.returncode == 1 and "needs the mcp package" in r.stderr and "Traceback" not in r.stderr
