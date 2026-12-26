import pytest

from reblox.engine.tree import acquire
from reblox.places import stamp
from reblox.proc.source import DumpFile
from synth import engine as E

JOB = "abcdef01-2222-3333-4444-555555555555"
PLACE = 100000000000001
LAY = {"offsets": {"self": E.OFF["self"], "parent": E.OFF["parent"], "children": E.OFF["children"],
                   "name": E.OFF["name"], "class_desc": E.OFF["class_desc"], "class_name_in_desc": E.INNER}}


@pytest.fixture(scope="module")
def two():
    src, _b, info = E.build_world(folders=4, per_folder=10, place=PLACE, job=JOB, stale=800)
    return src, info


def test_without_prefer_the_larger_wins_as_before(two):
    src, info = two
    assert acquire(src, LAY)[2] == info["stale"]


@pytest.mark.parametrize("prefer", [PLACE, str(PLACE), JOB])
def test_prefer_picks_the_world_holding_the_id(two, prefer):
    src, info = two
    assert acquire(src, LAY, prefer=prefer)[2] == info["root"]


@pytest.mark.parametrize("prefer", [12345, "no-such-job"])
def test_unknown_id_behaves_as_before(two, prefer):
    src, info = two
    assert acquire(src, LAY, prefer=prefer)[2] == info["stale"]


@pytest.mark.parametrize("place, found", [(PLACE, "root"), (12345, "stale"), (None, "stale")])
def test_a_snapshots_own_stamp_picks_the_world(two, tmp_path, place, found):
    src, info = two
    path = str(tmp_path / "memory.readump")
    DumpFile.write(path, src)
    stamp.write(stamp.beside(path), {"format": stamp.FORMAT, "place_id": {"value": place}})
    snap = DumpFile(path)
    try:
        assert acquire(snap, LAY)[2] == info[found]
    finally:
        snap.close()
