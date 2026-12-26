"""End to end on synthetic data: dump -> calibrate -> instances -> tables -> fit -> verify."""
import json
import math
import os
import sys

from reblox.cli import main
from reblox.proc.source import DumpFile
from reblox.trace.bundle import write_trace
from reblox.verify.cases import tolerance_from_noise, trace_to_case
from reblox.verify.runner_contract import mutate_verify, verify_cases
from synth.heap import Heap, Vec3
from test_fit import DT, synth

PORT = [sys.executable, os.path.join(os.path.dirname(__file__), "fixtures", "ports", "model_port.py")]
ORIGIN = (5000.0, 4000.0)


def test_pipeline(tmp_path, capsys):
    h = Heap()
    for i in range(5):
        h.table({"position": Vec3(float(i), 2.0, 3.0), "elapsed": 0.5 * i,
                 "_kindId": 7.0, "_itemSpeed": 560.0})
    dump = str(tmp_path / "heap.dump")
    DumpFile.write(dump, h.build())
    out = str(tmp_path / "out")

    assert main(["calibrate", "--source", dump, "--out", out, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"]

    assert main(["graph", "instances", "--source", dump, "--discover", "--out", out, "--allow-unchecked", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["classes"] >= 1
    classes = json.load(open(os.path.join(out, "graph", "classes.json")))
    assert any(set(c["keys"]) >= {"position", "elapsed"} and c["count"] == 5
               for c in classes.values())

    assert main(["graph", "tables", "--source", dump, "--keys", "position,elapsed",
                 "--out", out, "--allow-unchecked", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["count"] == 5

    traces = [synth("linear", seed=i, n=60) for i in range(4)]
    tf = str(tmp_path / "trace.jsonl")
    write_trace(tf, {"capture": {"rejected": 0}}, traces[0])
    assert main(["fit", "--trace", tf, "--model", "linear", "--origin", "5000,4000", "--json"]) == 0
    fit = json.loads(capsys.readouterr().out)
    assert abs(fit["speed"] - 560.0) / 560.0 < 0.005

    spec = {"speed": fit["speed"], "t0": fit["t0"], "angle": math.atan2(fit["direction"][1], fit["direction"][0])}
    tol = tolerance_from_noise(0.25, ["pos"], k=4.0)
    cases = [(f"o{i}", trace_to_case(tr, "pos", "elapsed", tol, spec=spec, origin=ORIGIN, trace_file=tf))
             for i, tr in enumerate(traces)]
    rep = verify_cases(PORT, cases)
    assert rep["ok"], rep
    assert mutate_verify(PORT, cases, frame=DT)["ok"]
