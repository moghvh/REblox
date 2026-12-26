from dataclasses import replace

from reblox.graph.layout import CANDIDATE_PROFILES, DEFAULT_PROFILE, calibrate
from synth.heap import Heap
from test_graph import planted


def test_candidates_distinct():
    assert CANDIDATE_PROFILES[0] == DEFAULT_PROFILE
    assert len(set(CANDIDATE_PROFILES)) >= 3


def test_calibrate_passes_default():
    _h, src = planted()
    r = calibrate(src, CANDIDATE_PROFILES)
    assert r.ok and r.profile == DEFAULT_PROFILE and r.reason == ""
    assert r.stats[0]["valid"] >= 9


def test_calibrate_with_ground_truth():
    _h, src = planted()
    r = calibrate(src, CANDIDATE_PROFILES, ["_kindId", "_itemSpeed", "Damage"])
    assert r.ok and r.stats[0]["truth_hit"] == 1.0


def test_calibrate_fails_on_wrong_truth():
    _h, src = planted()
    r = calibrate(src, CANDIDATE_PROFILES, ["qqq1", "qqq2", "qqq3", "_kindId"])
    assert not r.ok and r.profile is None and "ground-truth" in r.reason


def test_calibrate_fails_on_mutated_layout():
    mut = replace(DEFAULT_PROFILE, node_size=40, node_key_ptr_off=24, node_key_tag_off=36,
                  node_vtag_off=16)
    h = Heap(layout=mut)
    for i in range(6):
        h.table({"alpha": float(i), "beta": float(i), "gamma": "x", "delta": True})
    r = calibrate(h.build(), CANDIDATE_PROFILES)
    assert not r.ok and r.reason and r.profile is None


def test_calibrate_picks_matching_candidate():
    cand = CANDIDATE_PROFILES[3]  # node ptr at +24
    h = Heap(layout=cand)
    for i in range(6):
        h.table({"alpha": float(i), "beta": float(i)})
    r = calibrate(h.build(), CANDIDATE_PROFILES)
    assert r.ok and r.profile == cand


def test_calibrate_empty_heap_fails():
    r = calibrate(Heap().build(), CANDIDATE_PROFILES)
    assert not r.ok and "no candidate" in r.reason
