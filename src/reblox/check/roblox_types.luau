-- Roblox value types for running recovered code outside Roblox: Vector3, Vector2 and CFrame with 32-bit components.
local T = {}
local scratch = buffer.create(4)
local function f32(x: number): number
	buffer.writef32(scratch, 0, x)
	return buffer.readf32(scratch, 0)
end
T.f32 = f32

local V = {}
local CF = {}
local V2 = {}
local kinds = { [V] = "Vector3", [CF] = "CFrame", [V2] = "Vector2" }

local function kind(x): string
	if type(x) == "table" then
		return kinds[getmetatable(x)] or "table"
	end
	return typeof(x)
end
T.typeof = kind
T.type = function(x)
	local k = kind(x)
	return if k == "Vector3" then "vector" elseif k == "CFrame" or k == "Vector2" then "userdata" else type(x)
end

local function v3(x, y, z)
	return setmetatable({ X = f32(x), Y = f32(y), Z = f32(z) }, V)
end
-- Rounds to 32 bits after every product and sum, x + y + z in that order. Rounding once at the end gives other last
-- bits: on 4,787 recorded walk-cycle states of a live game only this order reproduced every value exactly.
local function dot(a, b)
	return f32(f32(f32(a.X * b.X) + f32(a.Y * b.Y)) + f32(a.Z * b.Z))
end
local function cross(a, b)
	return v3(a.Y * b.Z - a.Z * b.Y, a.Z * b.X - a.X * b.Z, a.X * b.Y - a.Y * b.X)
end
local function length(a)
	return f32(math.sqrt(dot(a, a)))
end
local methods3 = {
	Dot = dot,
	Cross = cross,
	Lerp = function(a, b, t)
		return a + (b - a) * t
	end,
	FuzzyEq = function(a, b, e)
		return length(a - b) <= (e or 1e-5)
	end,
	Min = function(a, b)
		return v3(math.min(a.X, b.X), math.min(a.Y, b.Y), math.min(a.Z, b.Z))
	end,
	Max = function(a, b)
		return v3(math.max(a.X, b.X), math.max(a.Y, b.Y), math.max(a.Z, b.Z))
	end,
	Abs = function(a)
		return v3(math.abs(a.X), math.abs(a.Y), math.abs(a.Z))
	end,
	Floor = function(a)
		return v3(math.floor(a.X), math.floor(a.Y), math.floor(a.Z))
	end,
	Angle = function(a, b)
		return math.atan2(length(cross(a, b)), dot(a, b))
	end,
}
V.__index = function(a, k)
	if k == "x" or k == "y" or k == "z" then
		return rawget(a, string.upper(k))
	elseif k == "Magnitude" or k == "magnitude" then
		return length(a)
	elseif k == "Unit" or k == "unit" then
		return a / length(a)
	end
	return methods3[k] or error(`Vector3 has no member {k}`)
end
V.__newindex = function()
	error("Vector3 cannot be assigned to")
end
V.__add = function(a, b)
	return v3(a.X + b.X, a.Y + b.Y, a.Z + b.Z)
end
V.__sub = function(a, b)
	return v3(a.X - b.X, a.Y - b.Y, a.Z - b.Z)
end
V.__mul = function(a, b)
	if type(a) == "number" then
		a = f32(a)
		return v3(a * b.X, a * b.Y, a * b.Z)
	elseif type(b) == "number" then
		b = f32(b)
		return v3(a.X * b, a.Y * b, a.Z * b)
	end
	return v3(a.X * b.X, a.Y * b.Y, a.Z * b.Z)
end
V.__div = function(a, b)
	if type(a) == "number" then
		a = f32(a)
		return v3(a / b.X, a / b.Y, a / b.Z)
	elseif type(b) == "number" then
		b = f32(b)
		return v3(a.X / b, a.Y / b, a.Z / b)
	end
	return v3(a.X / b.X, a.Y / b.Y, a.Z / b.Z)
end
V.__unm = function(a)
	return v3(-a.X, -a.Y, -a.Z)
end
V.__eq = function(a, b)
	return a.X == b.X and a.Y == b.Y and a.Z == b.Z
end
V.__tostring = function(a)
	return `{a.X}, {a.Y}, {a.Z}`
end
T.Vector3 = {
	new = function(x, y, z)
		return v3(x or 0, y or 0, z or 0)
	end,
	zero = v3(0, 0, 0),
	one = v3(1, 1, 1),
	xAxis = v3(1, 0, 0),
	yAxis = v3(0, 1, 0),
	zAxis = v3(0, 0, 1),
}
T.vector = {
	create = v3,
	zero = T.Vector3.zero,
	one = T.Vector3.one,
	dot = dot,
	cross = cross,
	magnitude = length,
	normalize = function(a)
		return a / length(a)
	end,
	min = methods3.Min,
	max = methods3.Max,
	abs = methods3.Abs,
	floor = methods3.Floor,
	lerp = methods3.Lerp,
	angle = methods3.Angle,
}

local function v2(x, y)
	return setmetatable({ X = f32(x), Y = f32(y) }, V2)
end
local function dot2(a, b)
	return f32(f32(a.X * b.X) + f32(a.Y * b.Y))
end
V2.__index = function(a, k)
	if k == "x" or k == "y" then
		return rawget(a, string.upper(k))
	end
	local m = f32(math.sqrt(dot2(a, a)))
	if k == "Magnitude" or k == "magnitude" then
		return m
	elseif k == "Unit" or k == "unit" then
		return a / m
	elseif k == "Dot" then
		return dot2
	elseif k == "Lerp" then
		return function(p, q, t)
			return p + (q - p) * t
		end
	end
	return error(`Vector2 has no member {k}`)
end
V2.__add = function(a, b)
	return v2(a.X + b.X, a.Y + b.Y)
end
V2.__sub = function(a, b)
	return v2(a.X - b.X, a.Y - b.Y)
end
V2.__mul = function(a, b)
	if type(a) == "number" then
		return v2(a * b.X, a * b.Y)
	elseif type(b) == "number" then
		return v2(a.X * b, a.Y * b)
	end
	return v2(a.X * b.X, a.Y * b.Y)
end
V2.__div = function(a, b)
	if type(b) == "number" then
		return v2(a.X / b, a.Y / b)
	end
	return v2(a.X / b.X, a.Y / b.Y)
end
V2.__unm = function(a)
	return v2(-a.X, -a.Y)
end
V2.__eq = function(a, b)
	return a.X == b.X and a.Y == b.Y
end
T.Vector2 = {
	new = function(x, y)
		return v2(x or 0, y or 0)
	end,
	zero = v2(0, 0),
	one = v2(1, 1),
}

-- CFrame: [1..3] position, [4..12] rotation by rows
local function cf(...)
	local c = { ... }
	for i = 1, 12 do
		c[i] = f32(c[i])
	end
	return setmetatable(c, CF)
end
local function columns(p, r, u, b)
	return cf(p.X, p.Y, p.Z, r.X, u.X, b.X, r.Y, u.Y, b.Y, r.Z, u.Z, b.Z)
end
local function rotate(c, v)
	return v3(
		c[4] * v.X + c[5] * v.Y + c[6] * v.Z,
		c[7] * v.X + c[8] * v.Y + c[9] * v.Z,
		c[10] * v.X + c[11] * v.Y + c[12] * v.Z
	)
end
local function unrotate(c, v)
	return v3(
		c[4] * v.X + c[7] * v.Y + c[10] * v.Z,
		c[5] * v.X + c[8] * v.Y + c[11] * v.Z,
		c[6] * v.X + c[9] * v.Y + c[12] * v.Z
	)
end
local function position(c)
	return v3(c[1], c[2], c[3])
end
local function compose(a, b)
	local p = rotate(a, position(b)) + position(a)
	local o = { p.X, p.Y, p.Z }
	for r = 0, 2 do
		for k = 0, 2 do
			o[4 + 3 * r + k] = a[4 + 3 * r] * b[4 + k] + a[5 + 3 * r] * b[7 + k] + a[6 + 3 * r] * b[10 + k]
		end
	end
	return cf(table.unpack(o))
end
local function inverse(c)
	local p = -unrotate(c, position(c))
	return cf(p.X, p.Y, p.Z, c[4], c[7], c[10], c[5], c[8], c[11], c[6], c[9], c[12])
end
local function axisAngle(axis, t)
	local n = math.sqrt(axis.X ^ 2 + axis.Y ^ 2 + axis.Z ^ 2)
	if n == 0 then
		return cf(0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1)
	end
	local x, y, z, c, s = axis.X / n, axis.Y / n, axis.Z / n, math.cos(t), math.sin(t)
	local d = 1 - c
	return cf(
		0, 0, 0,
		c + x * x * d, x * y * d - z * s, x * z * d + y * s,
		x * y * d + z * s, c + y * y * d, y * z * d - x * s,
		x * z * d - y * s, y * z * d + x * s, c + z * z * d
	)
end
local function toAxisAngle(c)
	local x, y, z = c[11] - c[9], c[6] - c[10], c[7] - c[5]
	local s, t = math.sqrt(x * x + y * y + z * z), c[4] + c[8] + c[12] - 1
	local angle = math.atan2(s, t)
	if s > 1e-6 then
		return v3(x / s, y / s, z / s), angle
	elseif t > 0 then
		return v3(1, 0, 0), 0
	end
	local ax = math.sqrt(math.max(0, (c[4] + 1) / 2))
	local ay = math.sqrt(math.max(0, (c[8] + 1) / 2)) * (if c[5] < 0 then -1 else 1)
	local az = math.sqrt(math.max(0, (c[12] + 1) / 2)) * (if c[6] < 0 then -1 else 1)
	return v3(ax, ay, az), math.pi
end
local X, Y, Z = v3(1, 0, 0), v3(0, 1, 0), v3(0, 0, 1)
local function eulerXYZ(x, y, z)
	return compose(compose(axisAngle(X, x or 0), axisAngle(Y, y or 0)), axisAngle(Z, z or 0))
end
local function eulerYXZ(x, y, z)
	return compose(compose(axisAngle(Y, y or 0), axisAngle(X, x or 0)), axisAngle(Z, z or 0))
end
local function toXYZ(c)
	return math.atan2(-c[9], c[12]), math.asin(math.clamp(c[6], -1, 1)), math.atan2(-c[5], c[4])
end
local function toYXZ(c)
	return math.asin(math.clamp(-c[9], -1, 1)), math.atan2(c[6], c[12]), math.atan2(c[7], c[8])
end
local function lookAlong(at, dir, up)
	local b = -(dir / length(dir))
	local r = cross(up or Y, b)
	if length(r) < 1e-6 then
		r = cross(if math.abs(b.X) > 0.9 then Z else X, b)
	end
	r = r / length(r)
	return columns(at, r, cross(b, r), b)
end
local function rotationOnly(c)
	return cf(0, 0, 0, table.unpack(c, 4, 12))
end
local methodsC = {
	Inverse = inverse,
	ToWorldSpace = compose,
	ToObjectSpace = function(a, b)
		return compose(inverse(a), b)
	end,
	PointToWorldSpace = function(c, p)
		return rotate(c, p) + position(c)
	end,
	PointToObjectSpace = function(c, p)
		return unrotate(c, p - position(c))
	end,
	VectorToWorldSpace = rotate,
	VectorToObjectSpace = unrotate,
	ToAxisAngle = toAxisAngle,
	ToEulerAnglesXYZ = toXYZ,
	ToEulerAnglesYXZ = toYXZ,
	ToOrientation = toYXZ,
	Lerp = function(a, b, t)
		local axis, angle = toAxisAngle(compose(inverse(rotationOnly(a)), rotationOnly(b)))
		local r = compose(rotationOnly(a), axisAngle(axis, angle * t))
		local p = position(a) + (position(b) - position(a)) * t
		return cf(p.X, p.Y, p.Z, table.unpack(r, 4, 12))
	end,
	GetComponents = function(c)
		return table.unpack(c, 1, 12)
	end,
	Orthonormalize = function(c)
		return c
	end,
}
methodsC.components = methodsC.GetComponents
for _, k in { "Inverse", "ToWorldSpace", "ToObjectSpace", "PointToWorldSpace", "PointToObjectSpace", "VectorToWorldSpace",
	"VectorToObjectSpace", "ToAxisAngle", "ToEulerAnglesXYZ", "ToEulerAnglesYXZ" } do
	methodsC[string.lower(string.sub(k, 1, 1)) .. string.sub(k, 2)] = methodsC[k] -- the older spelling still works
end
local properties = {
	Position = position,
	p = position,
	Rotation = rotationOnly,
	LookVector = function(c)
		return v3(-c[6], -c[9], -c[12])
	end,
	RightVector = function(c)
		return v3(c[4], c[7], c[10])
	end,
	UpVector = function(c)
		return v3(c[5], c[8], c[11])
	end,
}
properties.XVector, properties.YVector = properties.RightVector, properties.UpVector
properties.ZVector = function(c)
	return v3(c[6], c[9], c[12])
end
properties.lookVector = properties.LookVector
CF.__index = function(c, k)
	local coordinate = k == "X" and 1 or k == "Y" and 2 or k == "Z" and 3
	if coordinate then
		return rawget(c, coordinate)
	elseif properties[k] then
		return properties[k](c)
	end
	return methodsC[k] or error(`CFrame has no member {k}`)
end
CF.__mul = function(a, b)
	return if getmetatable(b) == V then rotate(a, b) + position(a) else compose(a, b)
end
CF.__add = function(c, v)
	return cf(c[1] + v.X, c[2] + v.Y, c[3] + v.Z, table.unpack(c, 4, 12))
end
CF.__sub = function(c, v)
	return cf(c[1] - v.X, c[2] - v.Y, c[3] - v.Z, table.unpack(c, 4, 12))
end
CF.__eq = function(a, b)
	for i = 1, 12 do
		if rawget(a, i) ~= rawget(b, i) then
			return false
		end
	end
	return true
end
T.CFrame = {
	identity = cf(0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1),
	new = function(a, b, c, ...)
		local n = select("#", ...)
		if a == nil then
			return T.CFrame.identity
		elseif type(a) == "table" then
			return if b then lookAlong(a, b - a) else cf(a.X, a.Y, a.Z, 1, 0, 0, 0, 1, 0, 0, 0, 1)
		elseif n == 0 then
			return cf(a, b, c, 1, 0, 0, 0, 1, 0, 0, 0, 1)
		elseif n == 4 then
			local x, y, z, w = ...
			local s = 2 / (x * x + y * y + z * z + w * w)
			return cf(
				a, b, c,
				1 - s * (y * y + z * z), s * (x * y - z * w), s * (x * z + y * w),
				s * (x * y + z * w), 1 - s * (x * x + z * z), s * (y * z - x * w),
				s * (x * z - y * w), s * (y * z + x * w), 1 - s * (x * x + y * y)
			)
		end
		return cf(a, b, c, ...)
	end,
	Angles = eulerXYZ,
	fromEulerAnglesXYZ = eulerXYZ,
	fromEulerAnglesYXZ = eulerYXZ,
	fromOrientation = eulerYXZ,
	fromAxisAngle = axisAngle,
	fromMatrix = function(p, r, u, b)
		return columns(p, r, u, b or cross(r, u))
	end,
	lookAt = function(at, target, up)
		return lookAlong(at, target - at, up)
	end,
	lookAlong = lookAlong,
}
return T
