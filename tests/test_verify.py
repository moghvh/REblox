import math
import os
import sys

import pytest

from reblox.trace.bundle import write_trace
from reblox.trace.fit import fit_sine, noise_floor
from reblox.verify.cases import case_problem, heldout_split, tolerance_from_noise, trace_to_case
from reblox.verify.runner_contract import compare_trace, mutate_verify, verify_cases
from test_fit import DT, synth

PORT = [sys.executable, os.path.join(os.path.dirname(__file__), "fixtures", "ports", "model_port.py")]
ORIGIN = (5000.0, 4000.0)


def make_cases(tmp_path, kind="sine", n_obj=6):
    traces = [synth(kind, seed=i, n=40) for i in range(n_obj)]
    nf = noise_floor(traces, "pos")
    tol = tolerance_from_noise(0.25, ["pos"], k=4.0)  # 0.25 = measured fit residual floor
    spec = {"speed": 560.0, "t0": DT, "angle": 0.7}
    if kind == "sine":
        spec.update(amplitude=60.0, freq_hz=0.7, phi=0.0)
    tf = str(tmp_path / "t.jsonl")
    write_trace(tf, {"capture": {"rejected": 0}}, traces[0])
    return [(f"o{i}", trace_to_case(tr, "pos", "elapsed", tol, spec=spec, origin=ORIGIN,
                                    trace_file=tf, object_id=f"o{i}"))
            for i, tr in enumerate(traces)], nf


def test_case_shape(tmp_path):
    cases, _ = make_cases(tmp_path)
    for _n, c in cases:
        assert case_problem(c) is None
        assert c["inputs"] == [] and c["tape"] == [] and len(c["trace"]) == 40
        assert len(c["provenance"]["sha256"]) == 64
        assert c["tolerance"]["pos"]["abs"] == pytest.approx(1.0)
    assert case_problem({"inputs": [], "tape": [], "trace": []}) is not None
    assert case_problem({"inputs": [], "trace": [1]}) is not None


def test_tolerance_requires_measured_noise():
    with pytest.raises(ValueError):
        tolerance_from_noise(0.0, ["pos"])


def test_heldout_split_deterministic():
    objs = [f"p{i}" for i in range(10)]
    a = heldout_split(objs, 0.3, 7)
    assert a == heldout_split(list(reversed(objs)), 0.3, 7)
    assert len(a[1]) == 3 and not set(a[0]) & set(a[1]) and set(a[0]) | set(a[1]) == set(objs)
    assert a != heldout_split(objs, 0.3, 8)


def test_correct_port_passes_wrong_fails(tmp_path):
    cases, _ = make_cases(tmp_path)
    ok = verify_cases(PORT, cases)
    assert ok["ok"], ok
    bad = verify_cases(PORT + ["--bias-speed", "1.01"], cases)
    assert not bad["ok"]
    r = bad["results"][0]
    assert not r["passed"] and r["first_fail"] is not None and r["max_error"]["pos"] > 1.0


def test_missing_port_reports_error(tmp_path):
    cases, _ = make_cases(tmp_path, n_obj=2)
    rep = verify_cases([sys.executable, "-c", "import sys; sys.exit(3)"], cases)
    assert not rep["ok"] and "exited 3" in rep["results"][0]["error"]


def test_mutate_kills_every_perturbation(tmp_path):
    cases, _ = make_cases(tmp_path)
    rep = mutate_verify(PORT, cases)
    params = {m["param"] for m in rep["mutations"]}
    assert params == {"speed", "t0", "angle", "amplitude", "freq_hz", "phi",
                      "origin[0]", "origin[1]"}
    assert rep["ok"], rep
    tol = rep["tolerance"]
    assert all(m["predicted_displacement"] >= 2 * tol * 0.999 for m in rep["mutations"])
    assert set(rep["min_detectable"]) == params and rep["frame"] == pytest.approx(DT)


def test_mutate_reports_min_detectable_scales_with_tolerance(tmp_path):
    cases, _ = make_cases(tmp_path)
    tight = mutate_verify(PORT, cases)["min_detectable"]
    for _n, c in cases:
        c["tolerance"]["pos"]["abs"] *= 100   # lax tolerance: only huge errors are caught
    lax = mutate_verify(PORT, cases)
    assert lax["min_detectable"]["speed"] > 50 * tight["speed"]


def test_mutate_baseline_failure_not_ok(tmp_path):
    cases, _ = make_cases(tmp_path)
    rep = mutate_verify(PORT + ["--bias-speed", "1.05"], cases)
    assert rep["ok"] is False and rep["reason"] == "baseline failed" and rep["mutations"] == []


def test_mutant_crash_is_error_not_kill(tmp_path):
    cases, _ = make_cases(tmp_path, n_obj=2)
    flaky = tmp_path / "flaky.py"
    flaky.write_text("import json,sys,runpy\n"
                     "c=json.load(sys.stdin)\n"
                     "sp=c['scenario']['spec']\n"
                     "if abs(sp['speed']-560.0)>1e-9: sys.exit(5)\n"
                     "import io; sys.stdin=io.StringIO(json.dumps(c))\n"
                     f"runpy.run_path({PORT[1]!r}, run_name='__main__')\n")
    rep = mutate_verify([sys.executable, str(flaky)], cases)
    sp = next(m for m in rep["mutations"] if m["param"] == "speed")
    assert sp["status"] == "error" and not sp["killed"] and not rep["ok"] and "speed" in " ".join(rep["errors"])


def test_frame_of_has_no_fallback():
    from reblox.verify import frame_of
    with pytest.raises(ValueError):
        frame_of({"scenario": {"times": [1.0]}})
    assert frame_of({"scenario": {"times": [0.0, 0.5, 1.0]}}) == pytest.approx(0.5)


def test_end_to_end_fit_to_verified_case(tmp_path):
    tr = synth("sine", n=40, seed=11)
    fit = fit_sine(tr, "pos", "elapsed", speed=560.0, origin=ORIGIN)
    spec = {"speed": fit["speed"], "t0": fit["t0"], "angle": fit["angle"],
            "amplitude": fit["amplitude"], "freq_hz": fit["freq_hz"], "phi": fit["phi"]}
    tol = tolerance_from_noise(max(fit["residual"]["rms"], 0.1), ["pos"], k=6.0)
    c = trace_to_case(tr, "pos", "elapsed", tol, spec=spec, origin=ORIGIN)
    assert verify_cases(PORT, [("fit", c)])["ok"]


def test_compare_trace_flags_length_and_index():
    e = [{"t": 0.0, "pos": [0, 0, 0]}, {"t": 1.0, "pos": [1, 0, 0]}]
    a = [{"t": 0.0, "pos": [0, 0, 0]}, {"t": 1.0, "pos": [1.5, 0, 0]}]
    r = compare_trace(e, a, {"pos": {"abs": 0.1}})
    assert not r["passed"] and r["first_fail"] == 1
    assert not compare_trace(e, a[:1], {})["passed"]


@pytest.mark.parametrize("bad", [[float("nan")] * 3, [None] * 3, [float("inf"), 2.0, 3.0], float("nan")])
def test_compare_trace_fails_what_cannot_be_measured(bad):
    want = 1.0 if isinstance(bad, float) else [1.0, 2.0, 3.0]
    rep = compare_trace([{"t": 0.0, "pos": want}], [{"t": 0.0, "pos": bad}], {"pos": {"abs": 1e9}})
    assert not rep["passed"] and rep["first_fail"] == 0


def test_split_command_keeps_windows_backslashes():
    from reblox.verify.runner_contract import split_command
    got = split_command(r"""python C:\work\port.py "C:\my dir\a.json" 'x y'""", windows=True)
    assert got == ["python", r"C:\work\port.py", r"C:\my dir\a.json", "x y"]
    assert split_command(r"a\ b", windows=False) == ["a b"]


def _write_lives(d, n=6, step=lambda i: 0.0, origin=(0, 0, 0), path=lambda t: (100 * t, 0.0, 0.0)):
    os.makedirs(d, exist_ok=True)
    rng = __import__("random").Random(1)
    for k in range(n):
        rows = [{"elapsed": (i + 1) * DT,
                 "pos": [a + rng.gauss(0, 0.01) + (step(i) if ax == 1 else 0.0)
                         for ax, a in enumerate(path((i + 1) * DT))]} for i in range(30)]
        write_trace(os.path.join(d, f"o{k}.jsonl"), {"object": f"o{k}", "origin": list(origin)}, rows)


def test_case_with_a_dropped_run_is_not_verified(tmp_path):
    from reblox.verify.build import build_cases
    from reblox.verify.cases import drop_problem
    from reblox.verify.runner_contract import load_cases
    assert drop_problem([3, 4, 20], 27) is None and drop_problem([], 30) is None
    assert drop_problem([1, 5, 9, 13], 26) and drop_problem([12, 13, 14], 27)
    _write_lives(str(tmp_path / "tr"), step=lambda i: 20.0 if 12 <= i < 15 else 0.0)
    r = build_cases(str(tmp_path / "tr"), str(tmp_path / "out"))
    assert any("will not count as verified" in w for w in r["warnings"])
    rep = verify_cases(PORT, load_cases(str(tmp_path / "out" / "cases")))
    assert rep["n_verified"] == 0 and rep["n_unverified"] == rep["total"] and rep["n_dropped_samples"] > 0


def test_rebuild_leaves_no_earlier_case(tmp_path):
    from reblox.verify.build import build_cases
    _write_lives(str(tmp_path / "tr"))
    out, cdir = str(tmp_path / "out"), tmp_path / "out" / "cases"
    cdir.mkdir(parents=True)
    (cdir / "notes.json").write_text("{}")
    ours = '{"provenance": {"spec_source": "train-fit"}}'
    (cdir / "case_123.json").write_text(ours)
    build_cases(str(tmp_path / "tr"), out, seed=0)
    assert not (cdir / "case_123.json").exists() and (cdir / "notes.json").exists()
    (cdir / "case_old.json").write_text(ours)                    # not digits: refused, never removed
    (cdir / "case_7.json").write_text(ours)
    with pytest.raises(ValueError, match="case_old.json"):
        build_cases(str(tmp_path / "tr"), out, seed=1)
    assert (cdir / "case_old.json").exists() and (cdir / "case_7.json").exists()


def test_repeated_object_ids_stay_separate_objects(tmp_path):
    import shutil
    from reblox.verify.build import build_cases
    _write_lives(str(tmp_path / "tr"), n=4)
    for k in range(4):
        shutil.copy(tmp_path / "tr" / f"o{k}.jsonl", tmp_path / "tr" / f"again_o{k}.jsonl")
    r = build_cases(str(tmp_path / "tr"), str(tmp_path / "out"))
    assert r["n_train"] + r["n_heldout"] == 8 and any("repeat an object id" in w for w in r["warnings"])


def test_two_value_origin_follows_axes(tmp_path):
    from reblox.verify.build import build_cases
    from reblox.verify.runner_contract import load_cases
    _write_lives(str(tmp_path / "tr"), path=lambda t: (10 + 70 * t, 5.0, 20 + 70 * t))
    build_cases(str(tmp_path / "tr"), str(tmp_path / "out"), axes=(0, 2), origin=[10, 20])
    cases = load_cases(str(tmp_path / "out" / "cases"))
    assert cases[0][1]["scenario"]["origin"] == [10.0, 0.0, 20.0]
