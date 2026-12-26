-- Plays animation clips recovered from the client's memory in this copy only. Each child module holds one clip, named by
-- the id of the refused asset. A clip is registered in this running game under a temporary id (nothing is uploaded),
-- and every Animation that asks for the refused asset gets that id. Works in Studio only, which is where a copy runs.
local encoding, provider = game:GetService("EncodingService"), game:GetService("KeyframeSequenceProvider")
local http = game:GetService("HttpService")
local ROW = 28
local Clips = { ids = {} :: { [string]: string }, failed = {} :: { [string]: string } }

local function enum(kind: any, value: number): any
	for _, item in kind:GetEnumItems() do
		if item.Value == value then return item end
	end
	return kind:GetEnumItems()[1]
end

function Clips.build(data: { head: string, poses: string }): KeyframeSequence
	local head = http:JSONDecode(data.head)
	local raw = encoding:DecompressBuffer(encoding:Base64Decode(buffer.fromstring(data.poses)), Enum.CompressionAlgorithm.Zstd)
	local styles, directions = {}, {}
	for i = 0, 5 do styles[i] = enum(Enum.PoseEasingStyle, i) end
	for i = 0, 2 do directions[i] = enum(Enum.PoseEasingDirection, i) end
	local above = {}
	for _, j in head.joints do above[j[2]] = j[1] end
	local whole, row = Instance.new("KeyframeSequence"), 0
	whole.Name = head.id
	whole.Loop = head.loop
	whole.Priority = enum(Enum.AnimationPriority, head.priority)
	for _, k in head.keyframes do
		local frame, made = Instance.new("Keyframe"), {}
		frame.Time, frame.Name = k[1], k[2]
		for _, m in k[4] do
			local marker = Instance.new("KeyframeMarker")
			marker.Name, marker.Value, marker.Parent = m[1], m[2], frame
		end
		-- a bone with nothing to say still has to be there for the bones below it
		local function pose(bone: number): Pose
			local p = made[bone]
			if not p then
				p = Instance.new("Pose")
				p.Name, p.Weight = head.bones[bone + 1], 0
				made[bone] = p
				p.Parent = if above[bone] then pose(above[bone]) else frame
			end
			return p
		end
		for _ = 1, k[3] do
			local at = row * ROW
			local p = pose(head.joints[buffer.readu16(raw, at) + 1][2])
			p.EasingStyle, p.EasingDirection = styles[buffer.readu8(raw, at + 2)], directions[buffer.readu8(raw, at + 3)]
			p.Weight = buffer.readf32(raw, at + 4)
			p.CFrame = CFrame.new(buffer.readf32(raw, at + 8), buffer.readf32(raw, at + 12), buffer.readf32(raw, at + 16),
				buffer.readi16(raw, at + 20) / 32767, buffer.readi16(raw, at + 22) / 32767,
				buffer.readi16(raw, at + 24) / 32767, buffer.readi16(raw, at + 26) / 32767)
			row += 1
		end
		frame.Parent = whole
	end
	return whole
end

function Clips.number(text: string): string?
	return text:match("rbxassetid://(%d+)") or text:match("[?&]id=(%d+)")
end

local function give(animation: Instance)
	if animation:IsA("Animation") then
		local id = Clips.number(animation.AnimationId)
		if id and Clips.ids[id] then
			animation:SetAttribute("RebuildClip", id)
			animation.AnimationId = Clips.ids[id]
		end
	end
end

function Clips.start()
	local began = os.clock()
	for _, m in script:GetChildren() do
		local ok, got = pcall(function()
			local whole = Clips.build(require(m) :: any)
			local id = provider:RegisterKeyframeSequence(whole)
			whole:Destroy()
			return id
		end)
		if ok then Clips.ids[m.Name] = got else Clips.failed[m.Name] = tostring(got) end
		m:SetAttribute(if game:GetService("RunService"):IsServer() then "ServerPlays" else "ClientPlays", tostring(got))
	end
	game.DescendantAdded:Connect(function(d) pcall(give, d) end)
	for _, d in game:GetDescendants() do pcall(give, d) end
	for id, why in Clips.failed do warn(`RebuildClips: {id} cannot be played: {why}`) end
	script:SetAttribute("Seconds", os.clock() - began)
end

return Clips
