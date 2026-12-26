"""Rig checks and animation references, on small made-up data."""
import math

import pytest

from reblox.motion import clips, rigs

ONE = (1, 0, 0, 0, 1, 0, 0, 0, 1)


def at(x=0.0, y=0.0, z=0.0, turn=ONE):
    return (*turn, x, y, z)


def rig(**joint):
    v = {"Part0": 3, "Part1": 4, "C0": at(y=1), "C1": at(y=-1), **joint}
    return {"objects": {1: ("Model", "Doll", None), 2: ("Humanoid", "Humanoid", 1), 3: ("Part", "Root", 1),
                        4: ("Part", "Body", 1), 5: ("Motor6D", "Joint", 3), 6: ("Animator", "Animator", 2)},
            "values": {3: {"CFrame": at()}, 4: {"CFrame": at(y=2)}, 5: {k: x for k, x in v.items() if x != "unread"}}}


def kinds(data):
    return [p["problem"] for p in rigs.check(data)]


def test_a_whole_rig_at_rest_has_no_problem():
    assert rigs.check(rig()) == []


@pytest.mark.parametrize("end, problem", [("unread", "joint_unread"), (None, "joint_unconnected"), (99, "joint_outside")])
def test_ends(end, problem):
    got = rigs.check(rig(Part1=end))
    assert [(p["problem"], p["end"], p["rig"], p["path"]) for p in got] == [(problem, "Part1", "Doll", "Doll.Root.Joint")]


@pytest.mark.parametrize("frame", ["C0", "C1"])
def test_a_lost_joint_frame_is_reported(frame):
    assert [(p["problem"], p["end"]) for p in rigs.check(rig(**{frame: "unread"}))] == [("joint_unread", frame)]


def test_moved_pose_is_measured():
    s = math.sin(0.5), math.cos(0.5)
    data = rig()
    data["values"][4]["CFrame"] = at(y=2, x=3)
    assert rigs.check(data)[0]["studs"] == 3
    # turned about the joint itself: no distance, only the angle
    data["values"][5].update(C0=at(), C1=at())
    data["values"][4]["CFrame"] = at(turn=(s[1], 0, s[0], 0, 1, 0, -s[0], 0, s[1]))
    p, = rigs.check(data)
    assert p["studs"] == 0 and p["radians"] == 0.5


def test_half_a_turn_is_not_taken_for_rest():
    assert rigs.turned(at(), at(turn=(-1, 0, 0, 0, 1, 0, 0, 0, -1)), at(), at())[1] == pytest.approx(math.pi)


def test_rig_without_joints_or_animator():
    data = rig()
    del data["objects"][6]
    assert kinds(data) == ["no_animator"]
    del data["objects"][5]
    assert kinds(data) == ["no_joints"]


def test_model_file(tmp_path):
    frame = "".join(f"<{k}>{v}</{k}>" for k, v in zip(
        ("X", "Y", "Z", "R00", "R01", "R02", "R10", "R11", "R12", "R20", "R21", "R22"), (0, 0, 0, *ONE)))
    f = tmp_path / "m.rbxmx"
    f.write_text(f"""<roblox version="4"><Item class="Model" referent="M"><Properties><string name="Name">Doll</string></Properties>
<Item class="Part" referent="A"><Properties><CoordinateFrame name="CFrame">{frame}</CoordinateFrame></Properties></Item>
<Item class="Motor6D" referent="J"><Properties><Ref name="Part0">A</Ref><Ref name="Part1">null</Ref></Properties></Item>
<Item class="ManualWeld" referent="W"><Properties/></Item>
<Item class="Animation" referent="N"><Properties><Content name="AnimationId"><url>rbxassetid://12</url></Content></Properties></Item>
</Item></roblox>""")
    data = rigs.from_model(str(f))
    assert data["values"]["A"]["CFrame"] == at()
    assert [(p["problem"], p["class"], p["end"]) for p in rigs.check(data)] == [
        ("joint_unconnected", "Motor6D", "Part1"), ("joint_unread", "Motor6D", "C0"), ("joint_unread", "Motor6D", "C1"),
        *(("joint_unread", "ManualWeld", k) for k in ("Part0", "Part1", "C0", "C1"))]
    assert clips.referenced(data, str) == {"12": {"objects": 1, "at": ["N"]}}


def test_scripts(tmp_path):
    (tmp_path / "a.luau").write_text('a.AnimationId = "rbxassetid://77"\nh:LoadAnimation(a)\nif m.C0 == x then end')
    (tmp_path / "b.lua").write_text("m.C0 = m.C0 * f")
    got = clips.scripts(str(tmp_path))
    assert (got["scripts"], got["ids"]) == (2, ["77"])
    assert got["ways"]["animation clips"] == 1 and got["ways"]["joints written by script"] == 1


def answers(text):
    return lambda code: (False, text)


def test_ask_needs_the_made_up_ids_to_fail():
    fail = "\n".join(f"{i} Failure no" for i in clips.MADE_UP)
    got = clips.ask(["5", "6", "7"], answers(f"5 Success KeyframeSequence\n6 Failure not allowed\n{fail}"))
    assert got == {"5": ("Success", "KeyframeSequence"), "6": ("Failure", "not allowed"), "7": ("NoAnswer", "")}
    with pytest.raises(RuntimeError):
        clips.ask(["5"], answers("5 Success KeyframeSequence\n" + fail.replace("Failure", "Success")))
    with pytest.raises(ValueError):
        clips.code(["5) evil"])
