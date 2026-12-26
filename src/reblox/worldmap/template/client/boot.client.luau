-- Ours. Puts the exported screens where the game had them, starts the recovered client, and answers questions about it.
local First = game:GetService("ReplicatedFirst")
local Storage = game:GetService("ReplicatedStorage")
local player = game:GetService("Players").LocalPlayer
if not game:IsLoaded() then
	game.Loaded:Wait()
end
for _, screen in Storage.Screens:GetChildren() do
	screen:Clone().Parent = player:WaitForChild("PlayerGui")
end

-- GAME: how the game's own code finds a module by name. If it ships a loader, build that one here instead.
local named = {}
for _, d in First:GetDescendants() do
	if d:IsA("ModuleScript") and not d:FindFirstAncestor("Held") then
		named[d.Name] = d
	end
end
shared.require = function(name)
	return require(named[name] or error(`no recovered module is called {name}`, 2))
end
local Held = require(First:WaitForChild("Held"))

local heard = {} -- sounds that started: asset, times, and whether its file had arrived
local function listen(d)
	if d:IsA("Sound") then
		d.Played:Connect(function(id)
			local n = heard[id] or { 0, false }
			heard[id] = { n[1] + 1, n[2] or d.IsLoaded }
		end)
	end
end
game.DescendantAdded:Connect(function(d)
	pcall(listen, d)
end)
for _, d in game:GetDescendants() do
	pcall(listen, d)
end

local function show(v, depth)
	if type(v) ~= "table" then
		return if type(v) == "string" then `"{v}"` else tostring(v)
	end
	if depth == 0 then
		return "{..}"
	end
	local out = {}
	for k, x in v do
		table.insert(out, `{tostring(k)}={show(x, depth - 1)}`)
		if #out > 60 then
			break
		end
	end
	return "{" .. table.concat(out, ", ") .. "}"
end

-- Studio's command line runs apart from game scripts and would load every module a second time, so questions come
-- through here: Ask:Invoke("LOADED"), Ask:Invoke("HEARD"), Ask:Invoke("MISSING"),
-- Ask:Invoke(MODULE, "key.key") reads a value or calls a method, Ask:Invoke(MODULE, ".key", ...) a plain function.
local probes = {}
function probes.LOADED()
	local out = {}
	for name in Held.loaded do
		table.insert(out, name)
	end
	table.sort(out)
	return table.concat(out, "\n")
end
function probes.HEARD()
	local out = {}
	for id, n in heard do
		table.insert(out, `{string.match(id, "%d+")} x{n[1]}{if n[2] then "" else " (no file)"}`)
	end
	table.clear(heard)
	return `{#out} sounds: {table.concat(out, ", ")}`
end
function probes.MISSING()
	return show(Held.missing, 3)
end
-- GAME: more probes, such as turning the game's own camera to a target.

local ask = Instance.new("BindableFunction")
ask.Name = "Ask"
ask.OnInvoke = function(name, key, ...)
	if probes[name] then
		return probes[name](key, ...)
	end
	local v = shared.require(name)
	if key and key:sub(1, 1) == "." then
		return show(table.pack(pcall(v[key:sub(2)], ...)), 3)
	end
	for part in string.gmatch(key or "", "[^%.]+") do
		if type(v[part]) == "function" then
			return show(table.pack(pcall(v[part], v, ...)), 3)
		end
		v = v[part]
	end
	return show(v, 2)
end
ask.Parent = Storage

-- GAME: start the client here, for example shared.require("NAME_OF_ITS_MAIN_MODULE"). Then start whatever `engine audit` lists as
-- missing; pages that fill themselves from the player's data only after that data has arrived.
warn("boot: nothing is started yet, name the game's first module in boot.client.luau")
