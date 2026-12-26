-- lune run read.luau PLACE_OR_MODEL OUT.json [SPEC.json]
-- One row per instance: [id, parent id, class, name, what compare looks at]. SPEC is {class: [more properties]}.
local roblox = require("@lune/roblox")
local fs = require("@lune/fs")
local serde = require("@lune/serde")
local process = require("@lune/process")

local file, out, specfile = process.args[1], process.args[2], process.args[3]
local spec = specfile and serde.decode("json", fs.readFile(specfile)) or {}
local bytes = fs.readFile(file)
local roots
if file:lower():match("%.rbxmx?$") then
	roots = roblox.deserializeModel(bytes)
else
	roots = roblox.deserializePlace(bytes):GetChildren()
end

local ASSETS = { "MeshId", "TextureID", "TextureId", "SoundId", "AnimationId", "Image", "Texture", "ColorMap",
	"NormalMap", "SkyboxBk", "SkyboxDn", "SkyboxFt", "SkyboxLf", "SkyboxRt", "SkyboxUp", "PantsTemplate",
	"ShirtTemplate", "HoverImage", "PressedImage", "MoonTextureId", "SunTextureId" }
local JOINTS = { Motor6D = true, Weld = true, WeldConstraint = true, Motor = true, ManualWeld = true, Snap = true }
local SCRIPTS = { Script = true, LocalScript = true, ModuleScript = true }

local function get(i, p)
	local ok, v = pcall(function()
		return i[p]
	end)
	if ok then
		return v
	end
	return nil
end
-- JSON has no word for these, so they travel as text
local function num(x)
	return if x ~= x then "nan" elseif x == math.huge then "inf" elseif x == -math.huge then "-inf" else x
end
-- for the values the geometry checks calculate with
local function flat(x)
	return if type(x) ~= "number" or (x == x and math.abs(x) ~= math.huge) then x else 0
end
local function text(s)
	return if utf8.len(s) then s else (s:gsub("[\128-\255]", "?"))
end
local function value(v)
	local t = typeof(v)
	if t == "number" then
		return num(v)
	elseif t == "boolean" then
		return v
	elseif t == "string" then
		return text(v)
	elseif t == "Vector3" then
		return { num(v.X), num(v.Y), num(v.Z) }
	elseif t == "Vector2" then
		return { num(v.X), num(v.Y) }
	elseif t == "Color3" then
		return { num(v.R), num(v.G), num(v.B) }
	elseif t == "UDim2" then
		return { num(v.X.Scale), v.X.Offset, num(v.Y.Scale), v.Y.Offset }
	elseif t == "UDim" then
		return { num(v.Scale), v.Offset }
	elseif t == "CFrame" then
		local c = { v:GetComponents() }
		for k, x in c do
			c[k] = num(x)
		end
		return c
	elseif t == "EnumItem" then
		return v.Value
	end
	return nil
end

local function flatten(list)
	for k, x in list do
		list[k] = if type(x) == "string" then 0 else x
	end
	return list
end

-- asking an object for a property its class lacks raises an error, which costs far more than the read
local database = roblox.getReflectionDatabase()
local asked = {}
local function assetProperties(class)
	local list = asked[class]
	if not list then
		local known, at = {}, database:GetClass(class)
		while at do
			for name in at.Properties do
				known[name] = true
			end
			at = at.Superclass and database:GetClass(at.Superclass)
		end
		list = {}
		for _, p in ASSETS do
			if known[p] then
				table.insert(list, p)
			end
		end
		asked[class] = list
	end
	return list
end

local rows, ids, links = {}, {}, {}
local class_of = {}
local stack = {}
for k = #roots, 1, -1 do
	table.insert(stack, { roots[k], 0 })
end
while #stack > 0 do
	local top = table.remove(stack)
	local i, parent = top[1], top[2]
	local id = #rows + 1
	local class = i.ClassName
	local props = {}
	ids[i] = id
	local isPart = class_of[class]
	if isPart == nil then
		isPart = i:IsA("BasePart")
		class_of[class] = isPart
	end
	if isPart then
		local cf, s, c, m = get(i, "CFrame"), get(i, "Size"), get(i, "Color"), get(i, "Material")
		props.cf = cf and flatten(value(cf))
		props.size = s and flatten(value(s))
		props.colour = c and { math.round(c.R * 255), math.round(c.G * 255), math.round(c.B * 255) }
		props.material = m and m.Name
		props.transparency = flat(get(i, "Transparency"))
		props.collide = get(i, "CanCollide")
		props.anchored = get(i, "Anchored")
	end
	if SCRIPTS[class] then
		props.source = text(get(i, "Source") or "")
		props.off = get(i, "Disabled") == true
	end
	if JOINTS[class] then
		links[id] = { get(i, "Part0"), get(i, "Part1") }
	end
	if class == "Terrain" then
		local grid = get(i, "SmoothGrid") or ""
		props.grid = #grid
		if #grid > 2 then
			local hex = table.create(#grid)
			for at = 1, #grid do
				hex[at] = string.format("%02x", string.byte(grid, at))
			end
			props.cells = table.concat(hex)
		end
	end
	local assets = {}
	for _, p in assetProperties(class) do
		local v = get(i, p)
		if type(v) == "string" and v:match("%d") and v:match("rbxasset") or type(v) == "string" and v:match("roblox%.com/asset") then
			table.insert(assets, { p, text(v) })
		end
	end
	if #assets > 0 then
		props.assets = assets
	end
	if spec[class] then
		local x = {}
		for _, p in spec[class] do
			local v = get(i, p)
			if typeof(v) == "Instance" then
				x[p] = text(v.Name)
			elseif v ~= nil then
				x[p] = value(v)
			end
		end
		props.x = x
	end
	rows[id] = { id, parent, class, text(i.Name), props }
	local kids = i:GetChildren()
	for k = #kids, 1, -1 do
		table.insert(stack, { kids[k], id })
	end
end
for id, pair in links do
	local props = rows[id][5]
	props.part0 = pair[1] and ids[pair[1]] or 0
	props.part1 = pair[2] and ids[pair[2]] or 0
end
fs.writeFile(out, serde.encode("json", rows))
