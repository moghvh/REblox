"""Which animations a place asks for, which way its scripts move things, and what Roblox serves of it.

An animation id is a reference. Roblox serves the clip only where the place's owner may use it, and one it refuses
is reported as missing. What the client itself was given of such a clip is read by `held`."""
from __future__ import annotations

import glob
import os
import re
import tempfile
from collections import Counter

ID = re.compile(r"(?:rbxassetid://|[?&]id=)(\d+)")
# the scripts' ways to make something move; counted per script
WAYS = {"animation clips": r"\bLoadAnimation\b", "clip markers": r"\b(GetMarkerReachedSignal|KeyframeReached)\b",
        "joints written by script": r"\.(C0|C1|Transform)\s*=(?!=)", "tweens": r"\bTweenService\b",
        "bones": r"[\"']Bone[\"']", "attributes read": r"\bGetAttribute\b"}
SET_IN_CODE = re.compile(r"AnimationId\s*=\s*[\"']([^\"']+)")
CALL = 100
MADE_UP = tuple(str(9_999_999_999_000_000 + i) for i in range(3))    # must fail, or the check proves nothing

_LUAU = """local out, clips = {}, game:GetService("AnimationClipProvider")
local left = 0
for id in ("@IDS@"):gmatch("%d+") do
	left += 1
	task.spawn(function()
		local ok, got = pcall(clips.GetAnimationClipAsync, clips, "rbxassetid://" .. id)
		local good = ok and typeof(got) == "Instance"
		table.insert(out, id .. (good and " Success " or " Failure ") .. (good and got.ClassName or tostring(got):gsub("%s+", " "):sub(1, 120)))
		left -= 1
	end)
end
local stop = os.clock() + 60
while left > 0 and os.clock() < stop do task.wait(0.1) end
return table.concat(out, "\\n")"""


def number(text) -> str | None:
    m = ID.search(text or "")
    return m[1] if m else None


def referenced(data: dict, path) -> dict[str, dict]:
    """{animation id: {"objects": count, "at": up to five paths}} from the Animation objects of `rigs` data."""
    out: dict[str, dict] = {}
    for a, (c, _n, _p) in data["objects"].items():
        i = number((data["values"].get(a) or {}).get("AnimationId")) if c == "Animation" else None
        if i:
            r = out.setdefault(i, {"objects": 0, "at": []})
            r["objects"] += 1
            if len(r["at"]) < 5:
                r["at"].append(path(a))
    return out


def scripts(folder: str) -> dict:
    """{"scripts", "ways": {way: scripts using it}, "ids": ids that scripts write into an AnimationId}."""
    ways, ids, n = Counter(), set(), 0
    for f in glob.glob(os.path.join(glob.escape(folder), "**", "*.lua*"), recursive=True):
        if not os.path.isfile(f):
            continue
        with open(f, encoding="utf-8", errors="replace") as h:
            text = h.read()
        n += 1
        ways.update(w for w, p in WAYS.items() if re.search(p, text))
        ids |= {i for t in SET_IN_CODE.findall(text) if (i := number(t))}
    return {"scripts": n, "ways": {w: ways[w] for w in WAYS}, "ids": sorted(ids, key=int)}


def code(ids) -> str:
    ids = [str(i) for i in ids]
    if any(not i.isdigit() for i in ids):
        raise ValueError("asset ids must be numbers")
    return _LUAU.replace("@IDS@", " ".join(ids))


def ask(ids, run=None) -> dict[str, tuple[str, str]]:
    """{id: (status, clip class or reason)}. Nothing is kept but the answer.
    `run(code)` gives (failed, text); by default a Studio of our own is opened on an empty place and closed again."""
    if run is None:
        from ..layouts.studio import Studio
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            place = os.path.join(tmp, f"rea_motion_{os.getpid()}.rbxlx")
            with open(place, "w", encoding="utf-8") as f:
                f.write('<roblox version="4"></roblox>')
            with Studio(place) as s:
                return ask(ids, s.run)
    ids, out = sorted({str(i) for i in ids}, key=int), {}
    for at in range(0, len(ids), CALL):
        bad, text = run(code([*ids[at:at + CALL], *MADE_UP]))
        if bad:
            raise RuntimeError("Studio refused the check: " + text[:300])
        got = {m[1]: (m[2], m[3]) for m in re.finditer(r"^\"?(\d+) (Success|Failure) (.*?)\"?$", text, re.M)}
        if any(got.get(i, ("NoAnswer",))[0] != "Failure" for i in MADE_UP):
            raise RuntimeError("made-up ids did not fail, so this check proves nothing")
        out.update({i: got.get(i, ("NoAnswer", "")) for i in ids[at:at + CALL]})
    return out
