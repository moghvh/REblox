"""What of a captured tree goes into the place file, and where.

A client's tree is that of one running player. What Studio copies per player at the start of play goes back to where
it was copied from (PlayerGui to StarterGui, PlayerScripts to StarterPlayerScripts, scripts and values in the character
to StarterCharacterScripts); what the server had added to the character goes to ServerStorage, for the stand-in to put on
new ones; what only a running client has (players, avatars, its camera) is left out."""
from __future__ import annotations

from collections import Counter

from ..worldmap.instances import SCRIPTS, Index

# services a place file keeps and a server replicates
ROOTS = ("Workspace", "Lighting", "MaterialService", "ReplicatedFirst", "ReplicatedStorage", "StarterGui", "StarterPack",
         "StarterPlayer", "SoundService", "Teams", "Chat", "TextChatService", "LocalizationService", "TestService")
# Roblox's own, put under PlayerScripts of every game that does not bring its own
ROBLOX_SCRIPTS = {"PlayerModule", "PlayerScriptsLoader", "RbxCharacterSounds", "BubbleChat", "ChatScript"}
CARRIED = {"Folder", "Configuration", "RemoteEvent", "RemoteFunction", "UnreliableRemoteEvent", "BindableEvent",
           "BindableFunction"}        # in a character: what a game puts there, besides scripts and values
PLAYER, CHARACTER, INSIDE = "CapturedPlayer", "CapturedCharacter", "CapturedInsideCharacter"
ROOT = "CharacterRoot"      # where the captured character stood
# what Roblox itself gives every character: a new one has its own
SIDED = ("Hand", "Foot", "UpperArm", "LowerArm", "UpperLeg", "LowerLeg", " Arm", " Leg")
LIMBS = {"HumanoidRootPart", "Head", "Torso", "UpperTorso", "LowerTorso", *(s + p for s in ("Left", "Right") for p in SIDED)}
SOUNDS = {"Climbing", "Died", "FreeFalling", "GettingUp", "Jumping", "Landing", "Running", "Splash", "Swimming"}  # RbxCharacterSounds
WORN = {"Humanoid", "Accessory", "Accoutrement", "Hat", "Shirt", "Pants", "ShirtGraphic", "BodyColors", "CharacterMesh",
        "ForceField"}
OWN = {"Animator", "HumanoidDescription", "Status", "WrapTarget", "WrapLayer", "FaceControls", "TouchTransmitter"}
SCALES = {"BodyDepthScale", "BodyHeightScale", "BodyWidthScale", "BodyTypeScale", "BodyProportionScale", "HeadScale"}
AVATAR_WELDS = {"AccessoryWeld", "HeadWeld", "RightGrip", "LeftGrip"}
AVATAR_JOINTS = {"Root", "RootJoint", "Neck", "Waist",
                 *(s + " " + j for s in ("Left", "Right") for j in ("Shoulder", "Hip")),
                 *(s + j for s in ("Left", "Right") for j in ("Shoulder", "Elbow", "Wrist", "Hip", "Knee", "Ankle"))}
LIMB_VALUES = {"OriginalSize", "OriginalPosition", "AvatarPartScaleType"}


class Plan:
    """`roots`: services in order; `kids(a)`: children as they will be written; `inside`: every object written."""

    def __init__(self, idx: Index, game: int, has_code=lambda a: True, roblox_scripts: bool = True,
                 without: tuple = ()):
        self.idx, self.moved, self.left_out = idx, Counter(), Counter()
        self._kids: dict[int, list[int]] = {}
        self._skip = set(without)                                # classes that must not be in a place file
        self._next = 1                                           # made-up objects: numbers no real address can have
        self.source_of: dict[int, int] = {}                      # made-up folder -> the object whose attributes it holds
        self.worn: dict[int, str] = {}                           # part of the avatar -> its path in the character
        self.root: tuple[int, int] | None = None                 # made-up CFrameValue, the root part whose place it holds
        top = {}
        for a in idx.children_of(game):
            top.setdefault(idx.obj[a][0], a)
        self.roots = [top[c] for c in ROOTS if c in top]
        self.other_services = {c: n for c, a in top.items() if c not in ROOTS and c != "Players" and (n := self._size(a))}
        storage = self._new("ServerStorage", "ServerStorage", game)
        self.roots.append(storage)
        players = [p for p in idx.children_of(top["Players"]) if idx.obj[p][0] == "Player"] if "Players" in top else []
        me = next((p for p in players if self._child(p, "PlayerGui")), None)
        self.left_out["other players"] = len(players) - (me is not None)
        names = {idx.obj[p][1] for p in players}
        body, self.body = None, None
        if "Workspace" in top:
            keep = []
            deep = self._nested(top["Workspace"], names)
            for a in idx.children_of(top["Workspace"]):
                cls, name, _ = idx.obj[a]
                if cls == "Model" and name in names:
                    body = a if me and name == idx.obj[me][1] else body
                    if a != body:
                        self._leave("other players' characters", a)
                elif cls == "Camera":
                    self._leave("the client's camera and what hangs on it", a)
                else:
                    keep.append(a)
            self._kids[top["Workspace"]] = keep
            for a in deep:              # a game can keep its characters in a folder
                _, name, up = idx.obj[a]
                self._kids[up] = [k for k in self._all(up) if k != a]
                if me and name == idx.obj[me][1] and body is None:
                    body = a
                else:
                    self._leave("other players' characters", a)
            self.body = body
        if "TextChatService" in top:
            self._chat(top["TextChatService"])
        starter = top.get("StarterPlayer") or self._new("StarterPlayer", "StarterPlayer", game, root=True)
        if me is not None:
            self._player(me, top, starter, storage, game, roblox_scripts)
        if body is not None:
            pack = top.get("StarterPack") or next((r for r in self.roots if idx.obj[r][0] == "StarterPack"), None)
            tools = [a for a in idx.children_of(body) if idx.obj[a][0] == "Tool"]
            if tools:
                self._move(tools, pack or self._new("StarterPack", "StarterPack", game, root=True), "tool in the hand to StarterPack")
            self._character(body, self._under(starter, "StarterCharacterScripts"), storage, has_code)
        self.inside, self.without = set(), []
        todo = list(self.roots)
        while todo:
            a = todo.pop()
            if a not in self.inside:
                self.inside.add(a)
                self.without += [k for k in self._all(a) if idx.obj[k][0] in self._skip]
                todo += self.kids(a)
        if body is not None:
            self._dropped(body)

    def kids(self, a: int) -> list[int]:
        return [k for k in self._all(a) if self.idx.obj[k][0] not in self._skip]

    def _all(self, a: int) -> list[int]:
        return self._kids[a] if a in self._kids else self.idx.children_of(a)

    def _nested(self, world: int, names: set) -> list[int]:
        """Characters deeper in the world, of players who have none directly in it."""
        obj = self.idx.obj
        direct = {obj[a][1] for a in self.idx.children_of(world) if obj[a][0] == "Model"}
        out = []
        for a, (cls, name, up) in list(obj.items()):
            if cls == "Model" and name in names and name not in direct and any(
                    obj[k][0] == "Humanoid" for k in self.idx.children_of(a)):
                while up in obj and up != world and obj[up][0] != "Camera":
                    up = obj[up][2]
                if up == world:
                    out.append(a)
        return out

    def _dropped(self, body: int) -> None:
        """Count what of the captured character is nowhere in the copy, its accessories apart: a game can have given those."""
        todo = [(body, "the captured character's own parts")]
        while todo:
            a, why = todo.pop()
            if a in self.inside or self.idx.obj[a][0] in self._skip:
                continue                    # below it, what was left out has been counted
            if self.idx.obj[a][0] in ("Accessory", "Accoutrement", "Hat"):
                why = "accessories of the captured character"
            if self.idx.obj[a][0] not in SCRIPTS:
                self.left_out[why] += 1
            todo += [(k, why) for k in self.idx.children_of(a)]

    def _new(self, cls: str, name: str, parent: int, root: bool = False) -> int:
        a, self._next = self._next, self._next + 1
        self.idx.obj[a], self._kids[a] = (cls, name, parent), []
        if root:
            self.roots.append(a)
        return a

    def _child(self, a: int, cls: str) -> int | None:
        return next((k for k in self.kids(a) if self.idx.obj[k][0] == cls), None)

    def _under(self, a: int, cls: str) -> int:
        k = self._child(a, cls)
        if k is None:
            k = self._new(cls, cls, a)
            self._kids[a] = [*self.kids(a), k]
        return k

    def _size(self, a: int) -> int:
        """Objects below `a`."""
        n, todo = 0, list(self.idx.children_of(a))
        while todo:
            n += 1
            todo += self.idx.children_of(todo.pop())
        return n

    def _leave(self, why: str, a: int) -> None:
        self.left_out[why] += 1 + self._size(a)

    def _move(self, items: list[int], to: int, why: str) -> None:
        """Put objects under `to`, except copies of what is there already."""
        have = {self.idx.obj[k][:2] for k in self.kids(to)}
        new = [a for a in items if self.idx.obj[a][:2] not in have]
        for a in items:
            if a not in new:
                self._leave("copies of what a Starter container still holds", a)
        self._kids[to] = [*self.kids(to), *new]
        self.moved[why] += sum(1 + self._size(a) for a in new)

    def _player(self, me, top, starter, storage, game, roblox_scripts) -> None:
        values = []
        for a in self.idx.children_of(me):
            cls = self.idx.obj[a][0]
            kids = self.idx.children_of(a)
            if cls == "PlayerGui":
                to = top.get("StarterGui") or self._new("StarterGui", "StarterGui", game, root=True)
                self._move(kids, to, "PlayerGui to StarterGui")
            elif cls == "PlayerScripts":
                for k in kids if not roblox_scripts else ():
                    if self.idx.obj[k][1] in ROBLOX_SCRIPTS:
                        self._leave("Roblox's own player scripts, which Studio adds", k)
                self._move([k for k in kids if roblox_scripts or self.idx.obj[k][1] not in ROBLOX_SCRIPTS],
                           self._under(starter, "StarterPlayerScripts"), "PlayerScripts to StarterPlayerScripts")
            elif cls == "Backpack":
                to = top.get("StarterPack") or self._new("StarterPack", "StarterPack", game, root=True)
                self._move(kids, to, "Backpack to StarterPack")
            elif cls == "StarterGear":
                self._leave("StarterGear", a)
            else:
                values.append(a)
        holder = self._new("Folder", PLAYER, storage)
        self._kids[storage].append(holder)
        self.source_of[holder] = me
        self._move(values, holder, f"values of the player to ServerStorage.{PLAYER}")

    def _character(self, body, to, storage, has_code) -> None:
        def coded(a):       # a server script came without its code, but modules below it can have theirs
            return self.idx.obj[a][0] in SCRIPTS and (has_code(a) or any(map(coded, self.idx.children_of(a))))

        def ours(a):
            cls = self.idx.obj[a][0]
            return coded(a) or cls in CARRIED or (cls or "").endswith("Value")
        self._move([a for a in self.idx.children_of(body) if ours(a)], to, "character to StarterCharacterScripts")
        for a in self.idx.children_of(body):
            if self.idx.obj[a][0] in SCRIPTS and not coded(a):
                self.left_out["scripts in the character whose code was never sent"] += 1
        holder = self._new("Folder", CHARACTER, storage)
        self._kids[storage].append(holder)
        self.source_of[holder] = body
        self._added(body, holder, storage, ours)

    def _added(self, body, holder, storage, ours) -> None:
        """What is on the captured character and on no new one: beside the avatar's parts, and in them."""
        obj, inside = self.idx.obj, self._new("Folder", INSIDE, holder)     # in the holder: joints between both survive one clone
        self._kids[holder].append(inside)
        for a in self.idx.children_of(body):
            cls, name, _ = obj[a]
            limb = name in LIMBS and cls in ("Part", "MeshPart")
            if cls == "Tool":
                continue                    # in StarterPack
            if not (limb or cls in WORN):
                if cls not in SCRIPTS and not ours(a):
                    self._kids[holder].append(a)
                continue
            if not limb and cls != "Humanoid":
                continue
            self.worn[a] = name
            if name == "HumanoidRootPart":
                self.root = self._new("CFrameValue", ROOT, storage), a
                self._kids[storage].append(self.root[0])
            new = []
            for k in self.idx.children_of(a):
                kind, called, _ = obj[k]
                if kind == "Attachment" and (called or "").endswith("Attachment"):
                    self.worn[k] = f"{name}/{called}"
                elif not self._avatars(kind or "", called, name):
                    new.append(k)
            if new:
                to = self._new("Folder", name, inside)
                self._kids[inside].append(to)
                self._kids[to] = new
        n = sum(1 + self._size(a) for h in (holder, *self._kids[inside]) for a in self._kids[h] if a != inside)
        self.moved[f"added to the character to ServerStorage.{CHARACTER} and .{INSIDE}"] += n

    @staticmethod
    def _avatars(cls: str, name: str, limb: str) -> bool:
        """Whether Roblox gives an object of this class and name to that part of every avatar."""
        return (cls in OWN or cls in SCRIPTS
                or cls == "Attachment" and name == "JointRotation"
                or cls in ("Motor6D", "Motor", "AnimationConstraint") and name in AVATAR_JOINTS
                or cls in ("Weld", "ManualWeld") and name in AVATAR_WELDS
                or cls.endswith("Value") and name in SCALES | LIMB_VALUES
                or limb == "Head" and (cls, name) in (("Decal", "face"), ("SpecialMesh", "Mesh"))
                or limb == "HumanoidRootPart" and cls == "Sound" and name in SOUNDS)

    def _chat(self, chat) -> None:
        """Roblox fills this service itself at the start: its channels, commands and one settings object per kind."""
        keep, seen = [], set()
        for a in self.idx.children_of(chat):
            cls, _, _ = self.idx.obj[a]
            kids = self.idx.children_of(a)
            own = [k for k in kids if not (self.idx.obj[k][1] or "").startswith("RBX")]
            if cls == "Folder" and not own or cls != "Folder" and cls in seen:
                self._leave("chat objects Roblox makes itself", a)
                continue
            seen.add(cls)
            keep.append(a)
            self._kids[a] = own if cls == "Folder" else kids
        self._kids[chat] = keep


def index(src, lay: dict) -> tuple[Index, int]:
    """(index of everything in the game's tree, address of the game)."""
    from ..engine import tree
    got = tree.acquire(src, lay)
    if got is None:
        raise ValueError("no object tree found")
    rd, w, root = got
    classes, names = tree.describe(rd, w, lay)
    up = [w.addrs[p] if p >= 0 else 0 for p in w.parent]
    return Index({a: (c, n, p) for a, c, n, p in zip(w.addrs, classes, names, up)}, src), root
