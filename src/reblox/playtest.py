"""Drive the user's own open Studio place from one command line: play, type, click, look, read the log, change scripts.

    engine play start wait:8 'client:return workspace.Name' 'keys:[{"action":"keyPress","key_code":"G"}]' shot log stop

Every step runs in the order given. The signed-in player's name is taken out of all printed text; a screenshot can
still show it."""
from __future__ import annotations

import json
import os
import re

TOOL = "execute_luau"
LOG = """local out, hide = {}, "@HIDE@"
for _, line in game:GetService("LogService"):GetLogHistory() do
	if hide == "" or not line.message:find(hide) then table.insert(out, line.message:sub(1, 600)) end
end
return table.concat(out, "\\n", math.max(1, #out - 200))"""
WHO = """local out = {}
local me = game:GetService("Players").LocalPlayer
if me then out = { me.Name, me.DisplayName, tostring(me.UserId) } end
return "rea-who\\n" .. table.concat(out, "\\n")"""
FOLLOW = """local old = game:GetService("ReplicatedStorage"):FindFirstChild("ReaFollow")
if old then old:Destroy() end
local function find() return @WHAT@ end
local store = Instance.new("StringValue")
store.Name = "ReaFollow"
store.Parent = game:GetService("ReplicatedStorage")
local rows, start = {}, os.clock()
local taken = game:GetService("RunService").Heartbeat:Connect(function()
	local ok, part = pcall(find)
	if ok and part then
		local at = part.Position
		table.insert(rows, string.format("%.4f %.4f %.4f %.4f", os.clock() - start, at.X, at.Y, at.Z))
	end
end)
store.AttributeChanged:Connect(function()
	taken:Disconnect()
	store.Value = table.concat(rows, "\\n")
end)
local ok, part = pcall(find)
return ok and part and "following" or "nothing to follow yet"
"""
TAKE = """local store = game:GetService("ReplicatedStorage"):FindFirstChild("ReaFollow")
if not store then return "rea-rows" end
store:SetAttribute("take", true)
task.wait(0.2)
local rows = store.Value
store:Destroy()
return "rea-rows\\n" .. rows"""
HELP = """start | stop | shot[:playing] | log[:playing or HIDE_PATTERN] | wait:SECONDS | client:CODE_OR_FILE | server:... | edit:... |
keys:JSON | mouse:JSON | push:FILE=game.path.of.script | follow:LUAU_EXPRESSION_OF_A_PART | take:FILE.json |
open:PLACE | save | close"""


def quote(text: str, n: int = 1) -> str:
    """The text as one Luau long string with at least `n` equals signs, whatever brackets it holds."""
    while f"]{'=' * n}]" in text or text.endswith("]" + "=" * n):
        n += 1
    return f"[{'=' * n}[\n{text}]{'=' * n}]"


def _code(v: str) -> str:
    if os.path.isfile(v):
        with open(v, encoding="utf-8") as f:
            return f.read()
    if v.endswith((".luau", ".lua")) and "\n" not in v and " " not in v:
        raise ValueError(f"no such file: {v}")
    return v


def _luau(where: str, code: str) -> tuple[str, dict]:
    return TOOL, {"datamodel_type": where, "code": code}


def _path(at: str) -> str:
    if not re.fullmatch(r"game(\.\w+)+", at):
        raise ValueError(f"push needs FILE=game.path.of.script, not {at!r}")
    first, *rest = at.split(".")[1:]
    return f'game:GetService("{first}")' + "".join(f'["{n}"]' for n in rest)


def parse(words) -> tuple[list, list[str]]:
    """Studio steps for the words of the command line, and the files that `take` steps write, in order."""
    steps, takes = [], []
    # the place may be playing from an earlier call: that shows in what is asked before the first start
    before = [w.partition(":")[0] for w in words]
    before = before[:before.index("start")] if "start" in before else before
    playing = any(k in ("stop", "client", "server", "keys", "mouse", "follow", "take") for k in before)
    for word in words:
        kind, colon, v = word.partition(":")
        if kind in ("wait", "client", "server", "edit", "keys", "mouse", "push", "follow", "take", "open") and not v:
            raise ValueError(f"step {kind!r} needs a value, as in {kind}:...")
        where = "Client" if playing else "Edit"
        if kind in ("shot", "log") and playing is False and v == "playing":
            where, v = "Client", ""
        if kind in ("start", "stop"):
            if kind == "stop":
                steps.append(_luau("Client", WHO))
            playing = kind == "start"
            steps.append(("start_stop_play", {"is_start": playing}))
        elif kind == "shot":
            steps.append(("screen_capture", {"capture_id": "a", "datamodel_type": where}))
        elif kind == "log":
            if '"' in v or "\\" in v or "\n" in v:
                raise ValueError("the log pattern cannot hold quotes or backslashes")
            steps.append(_luau(where, LOG.replace("@HIDE@", v)))
        elif kind == "wait":
            steps.append(("sleep", float(v)))
        elif kind in ("client", "server", "edit"):
            steps.append(_luau(kind.capitalize(), _code(v)))
        elif kind in ("keys", "mouse"):
            steps.append((f"user_{'keyboard' if kind == 'keys' else 'mouse'}_input",
                          {"datamodel_type": "Client", "actions": json.loads(v)}))
        elif kind == "push":
            file, _, at = v.rpartition("=")
            with open(file, encoding="utf-8") as f:
                steps.append(_luau("Edit", f"{_path(at)}.Source = {quote(f.read())}\nreturn \"pushed {at}\""))
        elif kind == "follow":
            steps.append(_luau("Client", FOLLOW.replace("@WHAT@", v)))
        elif kind == "take":
            takes.append(v)
            steps.append(_luau("Client", TAKE))
        elif kind == "open":
            steps.append(("open_place", {"file_path": os.path.abspath(v)}))
        elif kind in ("save", "close"):
            steps.append((f"{kind}_place", {}))
        else:
            raise ValueError(f"unknown step {word!r}; steps are: {HELP}")
    if any(s[0] == "start_stop_play" and s[1]["is_start"] for s in steps) and not playing:
        return steps, takes
    return steps + [_luau("Client", WHO)], takes


def rows(text: str) -> list[list[float]]:
    """Seconds and position per frame from what `take` answered."""
    return [[float(x) for x in m.split()] for m in re.findall(r"^-?\d+\.\d{4}(?: -?\d+\.\d{4}){3}$", text, re.M)]


def names_in(results) -> list[str]:
    out = set()
    for _, bad, texts in results:
        text = "\n".join(texts)
        if not bad and "rea-who" in text:
            out |= {n.strip().strip('"') for n in text.split("rea-who", 1)[1].splitlines() if len(n.strip()) > 2}
    return sorted(out, key=len, reverse=True)


def clean(text: str, names) -> str:
    for n in names:
        text = re.sub(re.escape(n), "LOCAL", text, flags=re.I)
    # a path such as Players.NAME.PlayerGui also names the player when the name could not be asked for
    return re.sub(r"\bPlayers\.(?!LocalPlayer\b)\w+(?=\.(PlayerGui|PlayerScripts|Backpack)\b)", "Players.LOCAL", text)


def cli_engine_play(args) -> int:
    from . import studio
    try:
        steps, takes = parse(args.steps)
    except (ValueError, OSError) as e:
        print(f"error: {e}")
        return 2
    if args.out:
        os.makedirs(args.out, exist_ok=True)
    results = studio.run(steps, args.timeout, args.out)
    names, failed = names_in(results), 0
    for tool, bad, texts in results:
        text = "\n".join(texts)
        if "rea-who" in text or (bad and tool == TOOL and results[-1][2] is texts):
            continue
        if "rea-rows" in text:
            got = rows(text)
            with open(takes.pop(0), "w", encoding="utf-8") as f:
                json.dump(got, f)
            text = f"{len(got)} frames"
            bad = bad or not got
        failed += bad
        print(f"## {tool}{' FAILED' if bad else ''}\n{clean(text, names)}")
    return 1 if failed else 0
