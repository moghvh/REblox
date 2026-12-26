--!nocheck
--[[ Gives every recovered module what it held in the recorded client.

	rebuild.py writes this file, the recorded values (Data) and one ModuleScript per recovered module. Each module
	asks here for the values it captured, runs its recovered code unchanged, then hands its functions back so every
	recorded table that held one of them gets the real function.
	Tables are made once and shared, so two modules that held the same table still do. ]]

local Http = game:GetService("HttpService")
local Players = game:GetService("Players")

local H = { missing = {}, made = {}, loaded = {}, loading = {} }

local parts = {}
for i = 1, #script.Data:GetChildren() do
	parts[i] = require(script.Data["Part" .. i])
end
local data = Http:JSONDecode(table.concat(parts))
parts = nil

local tables, functions, cells, later, fresh = {}, {}, {}, {}, {}
for id in data.tables do
	tables[id] = {}
end

local function miss(kind, what)
	local t = H.missing[kind] or {}
	H.missing[kind] = t
	t[what] = (t[what] or 0) + 1
end

local function child(at, name, nth)
	for _, k in at:GetChildren() do
		if k.Name == name then
			nth -= 1
			if nth == 0 then
				return k
			end
		end
	end
	return nil
end

local loose = {}
local function instance(v)
	local at, first
	if v[2] == "loose" then
		at, first = loose[v[3]], 4
		if at == nil then
			local holder = script:FindFirstChild("Loose")
			at = holder and holder:FindFirstChild(tostring(v[3]))
			at = at and at:FindFirstChildWhichIsA("Instance")
			if at then
				at.Parent = nil
				loose[v[3]] = at
			end
		end
	elseif v[2] == "LocalPlayer" then
		at, first = Players.LocalPlayer, 3
	elseif v[2] == "DataModel" then
		at, first = game, 3
	else
		local ok, s = pcall(game.GetService, game, v[2])
		at, first = ok and s or nil, 3
	end
	for i = first, #v do
		if at == nil then
			break
		end
		if at == workspace and v[i][1] == "Camera" then
			at = workspace.CurrentCamera
		else
			at = child(at, v[i][1], v[i][2])
		end
	end
	if at == nil then
		local s = tostring(v[2])
		for i = 3, #v do
			s ..= "." .. (type(v[i]) == "table" and v[i][1] or tostring(v[i]))
		end
		miss("instance", s)
	end
	return at
end

--- A recorded function: the real one once its module ran, before that one that loads the module when called.
local function func(m, label)
	local f = functions[m] and functions[m][label]
	if f then
		return f, true
	end
	return function(...)
		if not (functions[m] and functions[m][label]) then
			shared.require(m)
		end
		local g = functions[m] and functions[m][label]
		if not g then
			error(`{m}.{label} was not recovered`, 2)
		end
		return g(...)
	end, false
end

local value
local READ = {
	num = function(v)
		return v[2] == "nan" and 0 / 0 or v[2] == "inf" and math.huge or -math.huge
	end,
	v = function(v) return Vector3.new(v[2], v[3], v[4]) end,
	v2 = function(v) return Vector2.new(v[2], v[3]) end,
	ud2 = function(v) return UDim2.new(v[2], v[3], v[4], v[5]) end,
	bc = function(v) return BrickColor.new(v[2]) end,
	empty = function() return {} end,
	rng = function() return Random.new() end,
	c3 = function(v) return Color3.new(v[2], v[3], v[4]) end,
	cf = function(v) return CFrame.new(table.unpack(v, 2)) end,
	cs = function(v)
		local k = {}
		for i = 2, #v do
			k[i - 1] = ColorSequenceKeypoint.new(v[i][1], Color3.new(v[i][2], v[i][3], v[i][4]))
		end
		return ColorSequence.new(k)
	end,
	ns = function(v)
		local k = {}
		for i = 2, #v do
			k[i - 1] = NumberSequenceKeypoint.new(v[i][1], v[i][2], v[i][3])
		end
		return NumberSequence.new(k)
	end,
	t = function(v) return tables[tostring(v[2])] end,
	m = function(v) return tables[tostring(data.modules[v[2]])] end,
	i = instance,
	f = function(v) return (func(v[2], v[3])) end,
	me = function(v)
		local name = v[2]
		return function(self, ...) return self[name](self, ...) end
	end,
	n = function(v)
		local at = getfenv() -- this module's own: the running thread may belong to a script with globals of the same names
		for w in v[2]:gmatch("[^.]+") do
			at = at and at[w]
		end
		if at == nil then
			miss("builtin", v[2])
		end
		return at
	end,
	sig = function(v) return game:GetService(v[2])[v[3]] end,
	enum = function(v)
		if type(v[3]) == "string" then
			return Enum[v[2]][v[3]]
		end
		-- Counted from two items whose names are known; both ways must lead to the same one.
		local all = Enum[v[2]]:GetEnumItems()
		local a = table.find(all, Enum[v[2]][v[3][1][1]]) + v[3][1][2]
		local b = table.find(all, Enum[v[2]][v[3][2][1]]) + v[3][2][2]
		if a ~= b or all[a] == nil then
			miss("enum item", v[2])
			return nil
		end
		return all[a]
	end,
	font = function(v) return Font.fromName(v[2]) end,
	rp = function(v)
		local p = RaycastParams.new()
		p.FilterType = v[2] == 1 and Enum.RaycastFilterType.Include or Enum.RaycastFilterType.Exclude
		local list = {}
		for _, x in v[3] do
			table.insert(list, (value(x)))
		end
		p.FilterDescendantsInstances = list
		return p
	end,
	new = function(v)
		local id = tostring(v[3])
		if fresh[id] == nil then
			local make = functions[v[2][2]] and functions[v[2][2]][v[2][3]]
			if make then
				fresh[id] = make()
			end
		end
		return fresh[id]
	end,
}

function value(v)
	if type(v) ~= "table" then
		return v
	end
	local read = READ[v[1]]
	if not read then
		miss("unread", tostring(v[2]))
		return nil
	end
	return read(v)
end

--- Remember a place in a table that must change when module m has run.
local function wait(list, m, entry)
	list[m] = list[m] or {}
	table.insert(list[m], entry)
end

for id, t in data.tables do
	local at = tables[id]
	for _, row in t.rows or {} do
		local k, v = row[1], row[2]
		if type(k) == "table" then
			k = value(k)
		end
		if k ~= nil and k == k then
			if type(v) == "table" and v[1] == "f" then
				wait(cells, v[2], { at, k, v[3] })
			elseif type(v) == "table" and v[1] == "new" then
				wait(later, v[2][2], { at, k, v })
				continue
			end
			local x = value(v)
			if x ~= nil then
				rawset(at, k, x)
			end
		end
	end
end
for id, t in data.tables do
	if t.meta then
		local meta = value(t.meta)
		if type(meta) == "table" then
			setmetatable(tables[id], meta)
		end
	end
end

--- The class table a module returned in the recording.
function H.class(m)
	if data.modules[m] then
		return tables[tostring(data.modules[m])]
	end
	-- A module outside the game's own registry: the table its functions hold under the module's name.
	-- One of several modules of one name goes by its path; the name is the last part.
	local name = string.match(m, "[^/]+$")
	for _, row in data.files[m] or {} do
		if row[1] == name and type(row[2]) == "table" and row[2][1] == "t" then
			return tables[tostring(row[2][2])]
		end
	end
	return nil
end

--- What a module gets from another it names at its top: loads it first, unless it is being loaded already.
function H.need(m)
	if not H.loaded[m] and not H.loading[m] then
		shared.require(m)
	end
	return H.class(m)
end

--- Everything module m captured, by the names its recovered code uses.
function H.captured(m)
	H.loading[m] = true
	local out = {}
	for _, row in data.files[m] or {} do
		local v = row[2]
		if type(v) == "table" and v[1] == "new" then
			H.need(v[2][2])
		end
		out[row[1]] = value(v)
	end
	return out
end

--- Make a recorded object again with its class's own `new`. What `new` sets going, such as a connection to the
--- mouse, is no value and so was not recorded. The recorded table, which others may hold already, passes everything on.
function H.remake(at, new, ...)
	local live = new(...)
	table.clear(at)
	setmetatable(at, { __index = live, __newindex = live })
	return live
end

--- A module may return one object of its own class, made by `new()` at its top.
local function single(m, made)
	local at = H.class(m)
	local class = type(at) == "table" and getmetatable(at)
	if type(class) ~= "table" or not made.new or rawget(class, "new") ~= made.new then
		return nil
	end
	local count, more = debug.info(made.new, "a")
	if count ~= 0 or more then
		return nil
	end
	local live = H.remake(at, made.new)
	tables[tostring(data.modules[m])] = live
	return live
end

--- Called at the end of module m with its functions by label. Returns what the module returned when recorded.
-- `name` and `only` come from one of several modules called `name`: references by that name reach the functions
-- listed in `only`, which this module alone has.
function H.done(m, made, name, only)
	functions[m] = made
	if name then
		functions[name] = functions[name] or {}
		for _, label in only do
			functions[name][label] = made[label]
		end
		for _, c in cells[name] or {} do
			if table.find(only, c[3]) then
				rawset(c[1], c[2], made[c[3]])
			end
		end
	end
	for _, c in cells[m] or {} do
		if made[c[3]] then
			rawset(c[1], c[2], made[c[3]])
		else
			miss("function", m .. "." .. c[3])
		end
	end
	H.loaded[m], H.loading[m] = true, nil
	for _, c in later[m] or {} do
		rawset(c[1], c[2], value(c[3]))
	end
	for _, c in name and later[name] or {} do
		if table.find(only, c[3][2][3]) then
			rawset(c[1], c[2], value(c[3]))
		end
	end
	local r = data.returns[m]
	local by = name and data.returns[name]
	if by and table.find(only, by[3]) then
		r = by
	end
	if r then
		return made[r[3]]
	end
	return single(m, made) or H.class(m)
end

--- For a module that holds only data: nothing to run, unless its table is that of a module with code.
function H.data(m, behind)
	if behind then
		H.need(behind)
	end
	H.loaded[m] = true
	local t = H.class(m)
	if t == nil then
		error(`{m} was not loaded in the recorded session, so what it returns is not known`, 2)
	end
	return t
end

--- What a ModuleScript outside the registry returned, by the number the export gave it.
function H.returned(id)
	return value(data.returned[id])
end

-- What the recovered code hears when it asks whether it runs in Studio: the recording came from a live client.
H.studio = false
H.tables = tables
H.record = data -- the recorded values as written by rebuild.py, for Ours

local ours = script:FindFirstChild("Ours")
if ours then
	require(ours)(H)
end

return H
