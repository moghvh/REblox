"""Ask Roblox, from an open Studio place, which of a rebuild's asset ids it will actually serve.

An id recovered from a client proves only that the game used it. Sounds in particular are often private to the
game's owner, and Studio then answers "Requester does not have permission for Asset". A rebuild must report those
as missing instead of counting them as copied. Ids are asked for in small parts through real objects: preloading a
sound as a bare id string reports a failure for every sound, also for the ones that play."""
from __future__ import annotations

import collections
import glob
import json
import os
import re

from ..assets.refs import _ID

KINDS = {"image": ("ImageLabel", "Image"), "mesh": ("SpecialMesh", "MeshId"), "sound": ("Sound", "SoundId")}
PART = 25          # ids preloaded at once
CALL = 100         # ids per Studio call, to stay under its time limit

# every form an id is written in, as `assets` reads them: a game may use the web address
_PROPERTY = re.compile(r'name="(\w+)"><url>' + _ID.decode() + "<", re.I)
_SCRIPT = re.compile(_ID.decode(), re.I)

_LUAU = """local ids, state, why = {}, {}, {}
for id in ("@IDS@"):gmatch("%d+") do table.insert(ids, id) end
local hook = game:GetService("LogService").MessageOut:Connect(function(text, kind)
	if kind == Enum.MessageType.MessageOutput then return end
	local id, reason = text:match("rbxassetid://(%d+)[^:]*: (.+)")
	if id then why[id] = reason:sub(1, 100) end
end)
for at = 1, #ids, @PART@ do
	local batch, of = {}, {}
	for i = at, math.min(at + @PART@ - 1, #ids) do
		local object = Instance.new("@CLASS@")
		object.@PROPERTY@ = "rbxassetid://" .. ids[i]
		if object:IsA("Sound") then object.Parent = game:GetService("SoundService") end
		table.insert(batch, object)
		of[object] = ids[i]
	end
	game:GetService("ContentProvider"):PreloadAsync(batch, function(content, status)
		local id = tostring(content):match("%d+")
		if id then state[id] = status.Name end
	end)
	for object, id in of do
		if object:IsA("Sound") then state[id] = object.IsLoaded and object.TimeLength > 0 and "Success" or "Failure" end
		object:Destroy()
	end
end
task.wait(1)
hook:Disconnect()
local out = {}
for _, id in ids do table.insert(out, id .. " " .. (state[id] or "NoAnswer") .. " " .. (why[id] or "")) end
return table.concat(out, "\\n")"""


def ids_in(folder: str) -> dict[str, set[str]]:
    """Asset ids by kind in the model files (.rbxmx) under a folder; ids of unknown kind in its scripts are 'other'."""
    out: dict[str, set[str]] = collections.defaultdict(set)
    for path in glob.glob(os.path.join(folder, "**", "*"), recursive=True):
        if path.endswith(".rbxmx"):
            with open(path, encoding="utf-8", errors="replace") as f:
                for name, i in _PROPERTY.findall(f.read()):
                    kind = "mesh" if name == "MeshId" else "sound" if name == "SoundId" else \
                        "other" if name in ("TexturePack", "AnimationId") else "image"
                    out[kind].add(i)
        elif path.endswith((".luau", ".lua")):
            with open(path, encoding="utf-8", errors="replace") as f:
                out["other"].update(_SCRIPT.findall(f.read()))
    known = set().union(*(v for k, v in out.items() if k != "other")) if out else set()
    out["other"] -= known
    return {k: v for k, v in out.items() if v}


def code(kind: str, ids) -> str:
    cls, prop = KINDS[kind]
    ids = [str(i) for i in ids]
    if any(not i.isdigit() for i in ids):
        raise ValueError("asset ids must be numbers")
    return _LUAU.replace("@IDS@", " ".join(ids)).replace("@PART@", str(PART)).replace("@CLASS@", cls) \
        .replace("@PROPERTY@", prop)


def parse(text: str) -> dict[str, tuple[str, str]]:
    """id -> (status, reason) from the check's answer."""
    out = {}
    for line in text.splitlines():
        m = re.match(r"(\d+) (Success|Failure|TimedOut|Loading|None|NoAnswer) ?(.*)$", line.strip())
        if m:
            out[m[1]] = (m[2], m[3])
    return out


def ask(kind: str, ids, where: str = "Edit") -> dict[str, tuple[str, str]]:
    from .. import studio
    ids = sorted({str(i) for i in ids}, key=int)
    out: dict[str, tuple[str, str]] = {}
    for at in range(0, len(ids), CALL):
        part = ids[at:at + CALL]
        for _, bad, texts in studio.run([("execute_luau", {"datamodel_type": where, "code": code(kind, part)})], 180):
            if bad:
                raise RuntimeError("Studio refused the check: " + " ".join(texts)[:300])
            out.update(parse("\n".join(texts)))
    for i in ids:
        out.setdefault(i, ("NoAnswer", ""))
    return out


def summary(answers: dict[str, tuple[str, str]]) -> str:
    n = collections.Counter(s for s, _ in answers.values())
    why = collections.Counter(w for s, w in answers.values() if s != "Success" and w)
    lines = [f"{len(answers)} asked, {n['Success']} load" + "".join(f", {v} {k}" for k, v in n.items() if k != "Success")]
    return "\n".join(lines + [f"  {v}x {k}" for k, v in why.most_common(5)])


MADE_UP = tuple(str(9_999_999_999_000_000 + i) for i in range(5))    # must fail, or the check proves nothing


def sample(ids, n: int | None) -> list[str]:
    """Up to n ids spread evenly over the sorted list."""
    ids = sorted(ids, key=int)
    return ids if not n or n >= len(ids) else [ids[i * len(ids) // n] for i in range(n)]


def cli_engine_assets(args) -> int:
    found, bad, all_answers = ids_in(args.folder), 0, {}
    if n := len(found.pop("other", ())):
        print(f"{n} ids of unknown kind (animations, ids in scripts) not asked")
    if not found:
        print("no asset ids of a known kind in this folder")
        return 1
    for kind, ids in sorted(found.items()):
        asked = sample(ids, args.sample)
        answers = ask(kind, [*asked, *MADE_UP])
        control = [answers.pop(i) for i in MADE_UP]
        if any(s == "Success" for s, _ in control):
            print(f"{kind}: made-up ids load too, so this check proves nothing")
            bad = 1
            continue
        print(f"{kind}: {len(ids)} ids, {summary(answers)}")
        all_answers[kind] = {i: list(a) for i, a in answers.items()}
    if args.out:
        os.makedirs(args.out, exist_ok=True)
        with open(os.path.join(args.out, "assetcheck.json"), "w", encoding="utf-8") as f:
            json.dump(all_answers, f, indent=1)
    return bad
