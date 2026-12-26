import json
import os

import pytest

from reblox.cli import main
from reblox.engine.calibrate import calibrate
from reblox.engine.reflect import Meta, reflect, tree_descriptors
from reblox.proc.source import DumpFile
from synth import engine as E

SERVICES = ["Workspace", "Players", "Lighting", "ReplicatedStorage", "ServerStorage", "Teams"]


def _run(src, truth=None, **over):
    lay = calibrate(src, set(SERVICES) | {"Part", "Folder"}, min_nodes=10)
    assert lay["ok"], lay["reason"]
    descs = tree_descriptors(src, lay)
    return reflect(Meta(src, lay["offsets"]["class_name_in_desc"]), descs, truth, **over)


@pytest.fixture(scope="module")
def world():
    return E.build_world(reflection=True)


@pytest.fixture(scope="module")
def doc(world):
    return _run(world[0], {"Anchored", "Position", "CFrame", "Health", "Gravity", "Name", "print"},
                min_truth_props=5)


def test_offsets_derived(doc):
    assert doc["ok"], doc["reason"]
    o = doc["offsets"]
    assert (o["table"], o["form"], o["stride"]) == (E.R_TABLE, "count", 16)
    assert (o["member_name"], o["member_owner"], o["member_type"]) == (E.R_NAME, E.R_OWNER, E.R_TYPE)
    assert o["base"] == E.R_BASE and o["derived"] == E.R_DERIVED       # decoys at 0x200 / 0x1a0 lose
    assert o["tables_round_trip"] >= 2         # the untyped function table also round-trips; not chosen
    assert o["owner_round_trip"] == 1.0 and o["derived_round_trip"] == 1.0 and o["type_coverage"] == 1.0


def test_catalog_and_hierarchy(doc):
    c = doc["classes"]
    assert set(c) == set(E.HIER)                 # ancestors + derived-only classes found
    assert c["WedgePart"]["in_tree"] is False and c["Part"]["in_tree"] is True
    chain, x = [], "Part"
    while x:
        chain.append(x)
        x = c[x]["base"]
    assert chain == ["Part", "FormFactorPart", "BasePart", "PVInstance", "Instance", "Object"]
    for cls, props in E.PROPS.items():
        assert c[cls]["properties"] == sorted([p, t] for p, t in props)
        assert c[cls]["inherited"] == len(E.all_props(cls)) - len(props)
    assert doc["counts"]["properties"] == sum(len(v) for v in E.PROPS.values())


def test_truth(doc):
    t = doc["truth"]
    assert doc["truth_checked"] and t["property_names_in_constants"] == 5 and "Health" not in t["examples"]


def test_truth_too_few(world):
    d = _run(world[0], {"Anchored", "print"}, min_truth_props=5)
    assert not d["ok"] and d["reason"] == "checks failed: truth"


def test_broken_owner_fails():
    src, _b, _i = E.build_world(folders=2, per_folder=5, decoys=10, reflection=True, break_owner=6)
    d = _run(src)
    assert not d["ok"]


def test_no_reflection_fails():
    src, _b, _i = E.build_world(folders=2, per_folder=5, decoys=10)
    d = _run(src)
    assert not d["ok"] and "classes" not in d


def test_cli_reflect_dump(world, tmp_path, capsys):
    p = str(tmp_path / "w.dump")
    DumpFile.write(p, world[0])
    ch = str(tmp_path / "chunks.jsonl")
    E.write_chunks(ch, SERVICES + ["Anchored", "Position", "CFrame", "Gravity", "Name", "print"])
    out = str(tmp_path / "out")
    assert main(["engine", "calibrate", "--source", p, "--chunks", ch, "--out", out]) == 0
    assert main(["engine", "reflect", "--source", p, "--chunks", ch, "--min-truth-props", "5",
                 "--out", out]) == 0
    assert "engine reflect: OK" in capsys.readouterr().out
    txt = open(os.path.join(out, "engine", "reflect.json")).read()
    d = json.loads(txt)
    assert d["ok"] and d["classes"]["Workspace"]["properties"] == [["DistributedGameTime", "double"],
                                                                   ["Gravity", "float"]]
    assert "0x" not in txt and str(E.HEAP) not in txt and "alice_acct" not in txt
    assert main(["engine", "reflect", "--source", p]) == 2
