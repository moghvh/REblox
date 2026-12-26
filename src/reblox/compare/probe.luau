-- Run by compare through Studio's MCP server in a playing copy of the rebuild; nothing of it is saved in a place.
local SIDE, POINTS = "@SIDE@", [==[@POINTS@]==]
local Http = game:GetService("HttpService")
local Tags = game:GetService("CollectionService")
local Players = game:GetService("Players")
local out = {}

local function full(i)
	local ok, name = pcall(i.GetFullName, i)
	return ok and name or "?"
end
local function few(list, value)
	if #list < 40 then
		table.insert(list, value)
	end
end
local function all(class)
	local found = {}
	for _, name in { "Workspace", "ReplicatedStorage", "ReplicatedFirst", "SoundService", "Lighting", "Players",
		"ServerScriptService", "ServerStorage", "StarterGui", "StarterPlayer" } do
		local ok, service = pcall(game.GetService, game, name)
		if ok then
			for _, d in service:GetDescendants() do
				if d:IsA(class) then
					table.insert(found, d)
				end
			end
		end
	end
	return found
end

if SIDE == "server" then
	-- Events a client fired while nothing listened wait in a queue and go to the first connection: ours.
	local waiting, hooks, remotes, functions = {}, {}, 0, 0
	for _, r in all("RemoteEvent") do
		remotes += 1
		local name = full(r)
		table.insert(hooks, r.OnServerEvent:Connect(function()
			waiting[name] = (waiting[name] or 0) + 1
		end))
	end
	task.wait(0.2)
	for _, hook in hooks do
		hook:Disconnect()
	end
	functions = #all("RemoteFunction")
	out.remotes = { events = remotes, functions_not_checked = functions, unhandled = waiting }
end

-- errors and warnings have a cap each, so that warnings cannot push errors out; Roblox's own scripts are kept apart
local log, dropped, held = {}, 0, { MessageError = 0, MessageWarning = 0 }
local own, own_count = {}, 0
for _, m in game:GetService("LogService"):GetLogHistory() do
	local kind = m.messageType.Name
	if held[kind] then
		if m.message:match("^CorePackages[%./]") or m.message:match("^CoreGui[%./]") then
			own_count += 1
			few(own, m.message:sub(1, 300))
		elseif held[kind] < 400 then
			held[kind] += 1
			table.insert(log, { kind, m.message:sub(1, 300) })
		else
			dropped += 1
		end
	end
end
out.log, out.log_dropped = log, dropped
out.log_own, out.log_own_count = own, own_count

local started, scripts = {}, 0
for _, s in all("LuaSourceContainer") do
	scripts += 1
	local id = Tags:HasTag(s, "ReaStarted") and s:GetAttribute("ReaScript")
	if id then
		table.insert(started, { id, full(s) })
	end
end
out.scripts, out.started = scripts, started

if SIDE == "server" then
	-- what is under each captured spawn and character position
	local params = RaycastParams.new()
	local skip = {}
	for _, p in Players:GetPlayers() do
		if p.Character then
			table.insert(skip, p.Character)
		end
	end
	params.FilterType = Enum.RaycastFilterType.Exclude
	params.FilterDescendantsInstances = skip
	local ground = {}
	for _, p in Http:JSONDecode(POINTS) do
		local hit = workspace:Raycast(Vector3.new(p[1], p[2] + 1, p[3]), Vector3.new(0, -60, 0), params)
		local seen = hit ~= nil and (hit.Instance:IsA("Terrain") or hit.Instance.Transparency < 1)
		table.insert(ground, hit == nil and "none" or seen and "ground" or "invisible")
	end
	out.ground = ground
	out.terrain_cells = workspace.Terrain:CountCells()
else
	local me = Players.LocalPlayer
	local character = me.Character
	local root = character and character:FindFirstChild("HumanoidRootPart")
	if root then
		local before = root.Position
		task.wait(2)
		local humanoid = character:FindFirstChildWhichIsA("Humanoid")
		local params = RaycastParams.new()
		params.FilterType = Enum.RaycastFilterType.Exclude
		params.FilterDescendantsInstances = { character }
		out.character = {
			fell = before.Y - root.Position.Y,
			anchored = root.Anchored,
			floor = humanoid and humanoid.FloorMaterial.Name,
			below = workspace:Raycast(root.Position, Vector3.new(0, -20, 0), params) ~= nil,
		}
	end

	local screens = {}
	for _, gui in me:WaitForChild("PlayerGui", 5):GetChildren() do
		if gui:IsA("ScreenGui") then
			local shows = false
			for _, d in gui:GetDescendants() do
				if d:IsA("GuiObject") and d.Visible and d.AbsoluteSize.X > 0 then
					shows = true
					break
				end
			end
			table.insert(screens, { gui.Name, gui.Enabled and shows })
		end
	end
	out.screens = screens

	local by_id, ids, distinct = {}, {}, 0
	for _, s in all("Sound") do
		if s.SoundId ~= "" and not by_id[s.SoundId] then
			by_id[s.SoundId] = s
			distinct += 1
			if #ids < 150 then
				table.insert(ids, s)
			end
		end
	end
	if #ids > 0 then
		game:GetService("ContentProvider"):PreloadAsync(ids)
		task.wait(1)
	end
	local failed = {}
	local loaded = 0
	for _, s in ids do
		if s.IsLoaded and s.TimeLength > 0 then
			loaded += 1
		else
			few(failed, full(s) .. " " .. s.SoundId)
		end
	end
	out.sounds = { asked = #ids, of = distinct, loaded = loaded, failed = failed }

	-- what turns the joints (their Transform), and as a second witness where each part sits against the root
	local function pose(rig)
		local t = {}
		local root = rig:FindFirstChild("HumanoidRootPart") or rig:FindFirstChildWhichIsA("BasePart", true)
		for _, j in rig:GetDescendants() do
			if j:IsA("Motor6D") or j:IsA("Bone") or j:IsA("AnimationConstraint") then
				t[j] = j.Transform
			elseif j:IsA("BasePart") and root and j ~= root and not j.Anchored then
				t[j] = root.CFrame:ToObjectSpace(j.CFrame)
			end
		end
		return t
	end
	local function differs(a, b)
		local x, y = { a:GetComponents() }, { b:GetComponents() }
		for i = 1, 12 do
			if math.abs(x[i] - y[i]) > 0.002 then
				return true
			end
		end
		return false
	end
	local function moved(rig)
		local first = pose(rig)
		local count = 0
		for _ = 1, 3 do
			task.wait(0.13)
			for j, at in pose(rig) do
				if first[j] and differs(at, first[j]) then
					first[j] = nil
					count += 1
				end
			end
		end
		return count
	end
	local animators = all("Animator")
	-- `unsure`: playing or tried animations of which the joints' motion says nothing
	local anim = { rigs = 0, playing_of = 0, playing = 0, moving = 0, still = {}, tried_of = 0, tried = 0, tried_moving = 0,
		tried_still = {}, unsure = 0 }
	for _, a in animators do
		local rig = a.Parent and a.Parent.Parent
		if rig and a:IsDescendantOf(game) then
			anim.rigs += 1
			local tracks = a:GetPlayingAnimationTracks()
			anim.playing_of += #tracks
			if #tracks > 0 and anim.playing < 60 then
				anim.playing += #tracks
				if moved(rig) > 0 then
					-- one of them moves the joints; which of the others do is not seen
					anim.moving += 1
					anim.unsure += #tracks - 1
				else
					few(anim.still, full(rig) .. " " .. tracks[1].Animation.AnimationId)
				end
			end
			-- the animations the rig itself names, whether or not the game is playing them now
			for _, x in rig:GetDescendants() do
				if x:IsA("Animation") and x.AnimationId ~= "" then
					anim.tried_of += 1
				end
				if x:IsA("Animation") and x.AnimationId ~= "" and anim.tried < 25 then
					anim.tried += 1
					-- an idle or other track left playing would move the joints for the one that is tried
					for _, other in a:GetPlayingAnimationTracks() do
						other:Stop(0)
					end
					task.wait(0.1)
					if moved(rig) > 0 then
						anim.unsure += 1 -- something else still moves it
					else
						local ok, track = pcall(a.LoadAnimation, a, x)
						local count, loaded = 0, false
						if ok then
							track.Priority = Enum.AnimationPriority.Action4
							track:Play(0)
							local until_ = os.clock() + 2
							while track.Length == 0 and os.clock() < until_ do
								task.wait(0.05)
							end
							loaded = track.Length > 0
							count = loaded and moved(rig) or 0
							track:Stop(0)
						end
						if count > 0 then
							anim.tried_moving += 1
						else
							few(anim.tried_still, full(x) .. " " .. x.AnimationId .. (loaded and "" or " did not load"))
						end
					end
				end
			end
		end
	end
	out.animations = anim
end
return "rea-probe " .. Http:JSONEncode(out)
