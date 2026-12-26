import json
import os
import sys
from types import SimpleNamespace

import numpy as np
import pytest

from reblox.cli import main
from reblox.trace.bundle import write_trace
from reblox.verify.build import aggregate_spec, build_cases
from reblox.verify.cases import case_label
from reblox.verify.runner_contract import cli_verify, load_cases, mutate_verify
from test_fit import synth

PORT = [sys.executable, os.path.join(os.path.dirname(__file__), "fixtures", "ports", "model_port.py")]
ORIGIN = [5000.0, 4000.0, 0.0]


def write_objects(d, kind="sine", n=10, outliers=(), split_fields=False, sigma=0.25):
    os.makedirs(d, exist_ok=True)
    for i in range(n):
        s = synth(kind, n=40, seed=i, sigma=sigma, phi=0.3)
        for j in outliers:
            s[j]["pos"][0] += 30.0
        if split_fields:
            s = [{"elapsed": r["elapsed"], "px": r["pos"][0], "py": r["pos"][1], "pz": r["pos"][2]} for r in s]
        write_trace(os.path.join(d, f"o{i}.jsonl"), {"object": f"o{i}", "origin": ORIGIN}, s)


def verify_ns(cases, **kw):
    return SimpleNamespace(cases=cases, port_cmd=PORT, cwd=None, mutate=False, frame=None,
                           spec_file=None, json=False, allow_insample=False, source=None, **kw)


def test_build_verify_mutate_synthetic(tmp_path, capsys):
    write_objects(str(tmp_path / "tr"))
    out = str(tmp_path / "out")
    assert main(["cases", "build", "--traces", str(tmp_path / "tr"), "--out", out, "--seed", "3"]) == 0
    text = capsys.readouterr().out
    assert "diff2_heldout" in text and "fit_residual" in text and "tolerance noise" in text
    cases = load_cases(os.path.join(out, "cases"))
    assert len(cases) == 3
    train_files = {c["provenance"]["case_trace_sha256"] for _n, c in cases}
    for _n, c in cases:
        p = c["provenance"]
        assert p["split"] == "heldout" and p["spec_source"] == "train-fit" and p["n_heldout"] == 3
        assert p["n_train"] == 7 and p["case_trace_sha256"] not in p["fit_trace_sha256s"]
        assert len(p["fit_trace_sha256s"]) == 7 and case_label(c)[0] == "verified"
    assert len(train_files) == 3
    spec = json.load(open(os.path.join(out, "spec.json")))
    names = {c["name"] for c in spec["claims"]}
    assert {"model", "speed", "amplitude", "freq_hz", "phi", "noise_floor", "tolerance_abs"} <= names
    assert all({"value", "source", "evidence"} <= set(c) for c in spec["claims"])
    ns = verify_ns(os.path.join(out, "cases"))
    assert cli_verify(ns) == 0
    ns.mutate = True
    assert cli_verify(ns) == 0
    assert "verified held-out" in capsys.readouterr().out


def test_build_warns_few_heldout_and_separate_fields(tmp_path, capsys):
    write_objects(str(tmp_path / "tr"), kind="linear", n=4, split_fields=True)
    out = str(tmp_path / "out")
    rc = main(["cases", "build", "--traces", str(tmp_path / "tr"), "--out", out, "--pos-field", "pos",
               "--x-field", "px", "--y-field", "py", "--z-field", "pz", "--heldout-frac", "0.25"])
    assert rc == 0
    assert "warning: only 1 held-out" in capsys.readouterr().out
    assert len(os.listdir(os.path.join(out, "cases"))) == 1


def test_train_outliers_do_not_corrupt_spec(tmp_path):
    write_objects(str(tmp_path / "tr"), outliers=(5, 20), n=12)
    r = build_cases(str(tmp_path / "tr"), str(tmp_path / "out"), seed=1)
    assert r["spec"]["model"] == "sine"
    assert abs(r["spec"]["speed"] - 560) / 560 < 0.005 and abs(r["spec"]["amplitude"] - 60) / 60 < 0.02
    cases = load_cases(os.path.join(str(tmp_path / "out"), "cases"))
    assert all(c["provenance"]["dropped_outlier_indices"] == [5, 20] for _n, c in cases)
    assert cli_verify(verify_ns(os.path.join(str(tmp_path / "out"), "cases"))) == 0


def test_verify_refuses_circular_and_unlabelled(tmp_path, capsys):
    write_objects(str(tmp_path / "tr"))
    out = str(tmp_path / "out")
    build_cases(str(tmp_path / "tr"), out, seed=3)
    cdir = os.path.join(out, "cases")
    name, case = load_cases(cdir)[0]
    # circular: the case trace is one of the traces the spec was fitted on
    case["provenance"]["case_trace_sha256"] = case["provenance"]["fit_trace_sha256s"][0]
    json.dump(case, open(os.path.join(cdir, name), "w"))
    capsys.readouterr()
    assert cli_verify(verify_ns(cdir)) == 2
    assert "refusing" in capsys.readouterr().out
    ns = verify_ns(cdir)
    ns.allow_insample = True
    assert cli_verify(ns) == 0
    out_text = capsys.readouterr().out
    assert "[in-sample]" in out_text and "[verified]" in out_text and "1 in-sample" in out_text
    # split label missing
    case["provenance"].pop("split")
    json.dump(case, open(os.path.join(cdir, name), "w"))
    assert cli_verify(verify_ns(cdir)) == 2


def test_aggregate_spec_median_per_model_and_circular_phi():
    fits = [{"model": "sine", "speed": 560 + d, "t0": 0.01, "angle": 1.0, "amplitude": 60.0, "freq_hz": 0.7,
             "phi": p} for d, p in [(0, 3.1), (1, -3.1), (100, 3.14)]]
    fits.append({"model": "linear", "speed": 1.0, "t0": 0.0, "angle": 0.0})
    spec, info = aggregate_spec(fits)
    assert spec["model"] == "sine" and spec["speed"] == 561 and abs(abs(spec["phi"]) - np.pi) < 0.1
    assert info["model_counts"] == {"sine": 3, "linear": 1}


def test_import_capture_roundtrip(tmp_path, capsys):
    cap = {"kind": "x", "trace": [{"projectileId": 7.0, "origin": [1.0, 2.0, 0.0],
                                   "samples": [{"elapsed": 0.1 * i, "x": float(i), "y": 2.0, "z": 0.0} for i in range(5)]}]}
    p = tmp_path / "cap.json"
    p.write_text(json.dumps(cap))
    assert main(["cases", "import-capture", str(p), "--out", str(tmp_path / "t")]) == 0
    from reblox.trace.bundle import read_trace
    h, rows = read_trace(str(tmp_path / "t" / "obj_7.jsonl"))
    assert h["object"] == "7" and h["origin"] == [1.0, 2.0, 0.0] and rows[3]["pos"] == [3.0, 2.0, 0.0]
    assert main(["cases", "import-capture", str(tmp_path / "missing.json"), "--out", str(tmp_path / "t")]) == 2


def test_fit_cli_axes_origin_and_fields(tmp_path, capsys):
    s = synth("linear")
    rows = [{"elapsed": r["elapsed"], "px": r["pos"][0], "py": r["pos"][1], "pz": 0.0} for r in s]
    f = str(tmp_path / "t.jsonl")
    write_trace(f, {}, rows)
    assert main(["fit", "--trace", f, "--model", "linear", "--x-field", "px", "--y-field", "py",
                 "--z-field", "pz", "--origin", "5000,4000,0", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert abs(out["speed"] - 560) / 560 < 0.005 and abs(out["t0"] - 1 / 60) < 0.003 and "_res" not in out
    assert main(["fit", "--trace", f, "--x-field", "px", "--y-field", "py", "--origin", "5000", "--json"]) == 2
