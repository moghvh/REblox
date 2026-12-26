"""Per-instance initial conditions (static header fields) vs shared dynamics; sample rule."""
import json
import math
import os
import sys
from types import SimpleNamespace

import pytest

from reblox.cli import main
from reblox.trace.bundle import angle_of, contiguous_runs, life_filter, write_trace
from reblox.verify.build import angle_clusters, build_cases
from reblox.verify.runner_contract import cli_verify, load_cases, mutate_verify, verify_cases
from test_fit import synth

PORT = [sys.executable, os.path.join(os.path.dirname(__file__), "fixtures", "ports", "model_port.py")]
ORIGIN = [5000.0, 4000.0, 0.0]
ANGLES = (0.4, 0.9, 1.4)


def write_multidir(d, n=18, kind="sine", static=True, consistent=True, field="emission", scalar=False):
    os.makedirs(d, exist_ok=True)
    for i in range(n):
        ang = ANGLES[i % 3]
        s = synth(kind, n=40, seed=i, sigma=0.25, phi=0.3, ang=ang)
        hdr = {"object": f"o{i:02d}", "origin": ORIGIN}
        if static:
            v = ang if scalar else [math.cos(ang), math.sin(ang), 0.0]
            hdr["static"] = {"origin": ORIGIN, field: v, "projectileId": 100.0 + i}
            hdr["static_consistent"] = consistent
        write_trace(os.path.join(d, f"o{i:02d}.jsonl"), hdr, s)


def vns(cases, **kw):
    return SimpleNamespace(cases=cases, port_cmd=PORT, cwd=None, mutate=False, frame=None,
                           spec_file=None, json=False, allow_insample=False, source=None, **kw)


def test_mixed_directions_without_static_warn_and_fail(tmp_path):
    write_multidir(str(tmp_path / "tr"))
    r = build_cases(str(tmp_path / "tr"), str(tmp_path / "o"), seed=1)
    assert len(r["clusters"]) == 3
    assert any("discrete heading clusters" in w and "--angle-from" in w for w in r["warnings"])
    rep = verify_cases(PORT, load_cases(str(tmp_path / "o" / "cases")))
    assert not rep["ok"]  # one angle cannot fit three directions; cases were not silently split


def test_angle_from_static_all_directions_pass_and_mutate(tmp_path, capsys):
    write_multidir(str(tmp_path / "tr"))
    out = str(tmp_path / "o")
    r = build_cases(str(tmp_path / "tr"), out, seed=1, angle_from="emission", input_static=("projectileId",))
    assert r["clusters"] == []
    assert "angle" not in r["spec"] and abs(r["spec"]["angle_offset"]) < 0.01
    cases = load_cases(os.path.join(out, "cases"))
    assert len(cases) == 5
    for _n, c in cases:
        inst = c["scenario"]["instance"]
        assert set(inst["inputs"]) == {"emission", "projectileId"}
        assert abs(inst["angle"] - angle_of(inst["inputs"]["emission"])) < 1e-12
        assert "angle" not in c["scenario"]["spec"]
        p = c["provenance"]["instance_inputs"]
        assert p["angle_from"] == "emission" and "not fitted" in p["source"] and p["mutated"] is False
    assert len({round(c["scenario"]["instance"]["angle"], 3) for _n, c in cases}) >= 2
    rep = verify_cases(PORT, cases)
    assert rep["ok"] and rep["passed"] == 5
    m = mutate_verify(PORT, cases)
    assert m["ok"], m
    params = {x["param"] for x in m["mutations"]}
    assert "angle_offset" in params and "angle" not in params
    assert not any("emission" in p or "projectileId" in p for p in params)  # instance inputs are data
    names = {c["name"] for c in json.load(open(os.path.join(out, "spec.json")))["claims"]}
    assert "instance_angle_from" in names and "angle_offset" in names


def test_static_is_not_fitted_wrong_static_fails(tmp_path):
    write_multidir(str(tmp_path / "tr"))
    out = str(tmp_path / "o")
    build_cases(str(tmp_path / "tr"), out, seed=1, angle_from="emission")
    cases = load_cases(os.path.join(out, "cases"))
    n, c = cases[0]
    c["scenario"]["instance"]["angle"] += 0.1  # the port is driven by the input, not by the trace
    assert not verify_cases(PORT, [(n, c)])["ok"]


def test_scalar_angle_static_and_cli(tmp_path, capsys):
    write_multidir(str(tmp_path / "tr"), field="heading", scalar=True)
    out = str(tmp_path / "o")
    assert main(["cases", "build", "--traces", str(tmp_path / "tr"), "--out", out, "--seed", "1",
                 "--angle-from", "heading", "--input-static", "projectileId"]) == 0
    assert "per-instance heading" in capsys.readouterr().out
    ns = vns(os.path.join(out, "cases"))
    ns.mutate = True
    assert cli_verify(ns) == 0


def test_missing_or_inconsistent_static(tmp_path):
    write_multidir(str(tmp_path / "a"), static=False)
    with pytest.raises(ValueError, match="no 'static'"):
        build_cases(str(tmp_path / "a"), str(tmp_path / "oa"), angle_from="emission")
    write_multidir(str(tmp_path / "b"))
    with pytest.raises(ValueError, match="not in header static"):
        build_cases(str(tmp_path / "b"), str(tmp_path / "ob"), angle_from="nope")
    write_multidir(str(tmp_path / "c"), consistent=False)
    with pytest.raises(ValueError, match="at least 2"):
        build_cases(str(tmp_path / "c"), str(tmp_path / "oc"), angle_from="emission")


def test_wrong_direction_field_warns(tmp_path):
    write_multidir(str(tmp_path / "tr"), field="emission")
    # scramble the static headings: they no longer explain the motion
    for i, f in enumerate(sorted(os.listdir(tmp_path / "tr"))):
        p = tmp_path / "tr" / f
        lines = p.read_text().splitlines()
        h = json.loads(lines[0])
        a = 0.3 * (i * i % 7)
        h["static"]["emission"] = [math.cos(a), math.sin(a), 0.0]
        p.write_text("\n".join([json.dumps(h)] + lines[1:]) + "\n")
    r = build_cases(str(tmp_path / "tr"), str(tmp_path / "o"), seed=1, angle_from="emission")
    assert any("explains the fitted heading only" in w for w in r["warnings"])


def test_angle_of():
    assert abs(angle_of([0.0, 1.0, 5.0]) - math.pi / 2) < 1e-12
    assert abs(angle_of([1.0, 1.0], (0, 1)) - math.pi / 4) < 1e-12
    assert abs(angle_of([9.0, 0.0, 9.0], (0, 2)) - math.pi / 4) < 1e-12
    assert abs(angle_of(-0.5) - (2 * math.pi - 0.5)) < 1e-12
    for bad in ([0.0, 0.0, 0.0], [1.0], "x", True, [float("nan"), 1.0]):
        with pytest.raises(ValueError):
            angle_of(bad)


def test_angle_clusters_wrap():
    cl = angle_clusters([0.001, 2 * math.pi - 0.001, 1.0], 0.01)
    assert sorted(c["n"] for c in cl) == [1, 2]
    assert angle_clusters([], 0.1) == []


def test_life_filter_uses_time_axis_only():
    dt = 1 / 60
    ts = [i * dt for i in range(12)]
    ts[7] += 0.5 * dt  # hitch: steps 6->7 and 7->8 are 1.5 and 0.5 frames
    kept, info = life_filter(ts, trim_ends=1, regular_tol=0.12)
    assert info["dropped"] == [0, 6, 7, 8, 11] and kept == [1, 2, 3, 4, 5, 9, 10]
    assert contiguous_runs(kept) == [[1, 2, 3, 4, 5], [9, 10]]
    assert life_filter(ts)[0] == list(range(12))  # no rule -> nothing dropped
    assert life_filter(ts, trim_ends=2)[1]["dropped"] == [0, 1, 10, 11]


def test_sample_rule_recorded_and_applied_to_train_and_heldout(tmp_path):
    d = tmp_path / "tr"
    write_multidir(str(d))
    for f in sorted(os.listdir(d)):  # corrupt the life boundaries: first sample still at origin
        p = d / f
        lines = p.read_text().splitlines()
        row = json.loads(lines[1])
        row["pos"] = list(ORIGIN)
        lines[1] = json.dumps(row)
        p.write_text("\n".join(lines) + "\n")
    out = str(tmp_path / "o")
    r = build_cases(str(d), out, seed=1, angle_from="emission", trim_ends=1, regular_tol=0.12)
    cases = load_cases(os.path.join(out, "cases"))
    assert verify_cases(PORT, cases)["ok"]
    for _n, c in cases:
        sr = c["provenance"]["sample_rule"]
        assert sr["trim_ends"] == 1 and sr["regular_tol"] == 0.12 and 0 in sr["dropped_original_indices"]
        assert len(c["trace"]) <= 38
    spec = json.load(open(os.path.join(out, "spec.json")))
    assert any(c["name"] == "sample_rule" for c in spec["claims"])
    # without the rule the stuck first sample is an outlier of every trace (dropped as a glitch by the
    # own-trace robust fit, so this stays passing, but the rule is what removes it deterministically)
    assert r["n_heldout"] == len(cases)
