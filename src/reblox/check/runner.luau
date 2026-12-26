-- Runs a recovered function on recorded live states and compares its answers with what the game did next.
-- usage: lune run runner.luau job.json result.json      (written by reblox.check.cli)
local fs = require("@lune/fs")
local luau = require("@lune/luau")
local serde = require("@lune/serde")
local process = require("@lune/process")
local T = require("./roblox_types")
local okRoblox, roblox = pcall(require, "@lune/roblox")

local job = serde.decode("json", fs.readFile(process.args[1]))
local EXACT, SINGLE = 1e-9, 1e-5 -- allowed relative error for 64-bit and 32-bit values

local clockNow = 0
local tick64 = buffer.create(8)

-- Values --------------------------------------------------------------------------------------------------------------
local moduleAt
local natives -- filled below

local function decode(v, notes)
	if type(v) == "string" then
		local c, rest = string.sub(v, 1, 1), string.sub(v, 2)
		if c == "s" then
			return rest
		end
		buffer.writeu32(tick64, 4, tonumber(string.sub(rest, 1, 8), 16) :: number)
		buffer.writeu32(tick64, 0, tonumber(string.sub(rest, 9, 16), 16) :: number)
		return buffer.readf64(tick64, 0)
	elseif type(v) ~= "table" then
		return v
	elseif v.v then
		return T.Vector3.new(v.v[1], v.v[2], v.v[3])
	elseif v.cf then
		return T.CFrame.new(table.unpack(v.cf))
	elseif v.t then
		return { __address = v.t }
	elseif v.native then
		return natives[v.native] or function()
			error(`native function {v.native} is not available outside Roblox`)
		end
	elseif v.fn then
		return function(...)
			local m = moduleAt(v.script)
			local f = m and m.exports[v.fn]
			if not f then
				error(`{v.fn} of {v.script} was not recovered`)
			end
			return f(...)
		end
	elseif v.table then
		local out = {}
		for k, x in v.table do
			out[k] = decode(x)
		end
		for i, x in v.array or {} do
			out[tonumber(i) :: number] = decode(x)
		end
		for k, x in v.table do
			if type(x) == "table" and x.self then
				out[k] = out
			end
		end
		return out
	elseif v.missing then
		return setmetatable({}, {
			__index = function(_, k)
				error(`{v.missing} is not available outside Roblox (read .{tostring(k)})`)
			end,
			__call = function()
				error(`{v.missing} is not available outside Roblox`)
			end,
		})
	end
	return nil
end

local function kind(v)
	local k = T.typeof(v)
	return k
end

local function size(v): number
	local k = kind(v)
	if k == "number" then
		return math.abs(v)
	elseif k == "Vector3" or k == "Vector2" then
		return v.Magnitude
	elseif k == "CFrame" then
		return math.max(1, v.Position.Magnitude)
	end
	return 1
end

-- What an error is measured against. An infinite or NaN value would excuse any finite answer.
local function measure(v): number
	local n = size(v)
	return if n < math.huge then n else 1
end

-- `scale` is what the caller divides by: a CFrame's rotation is multiplied by it, so that standing far from the origin
-- widens the allowed error of the position only.
local function distance(a, b, scale: number?): number
	local k = kind(a)
	if k ~= kind(b) then
		return math.huge
	elseif k == "number" then
		return if a == b or (a ~= a and b ~= b) then 0 else math.abs(a - b)
	elseif k == "Vector3" or k == "Vector2" then
		return (a - b).Magnitude
	elseif k == "CFrame" then
		local d = 0
		for i = 1, 12 do
			d = math.max(d, math.abs(rawget(a, i) - rawget(b, i)) * (if i > 3 then scale or 1 else 1))
		end
		return d
	elseif k == "table" and rawget(a, "__address") and rawget(b, "__address") then
		return if a.__address == b.__address then 0 else math.huge
	end
	return if a == b then 0 else math.huge
end

-- Recovered scripts ---------------------------------------------------------------------------------------------------
natives = {}
for name, lib in { math = math, string = string, table = table, bit32 = bit32, buffer = buffer, coroutine = coroutine,
	utf8 = utf8, vector = T.vector, Vector3 = T.Vector3, Vector2 = T.Vector2, CFrame = T.CFrame } do
	for k, f in lib do
		if type(f) == "function" then
			natives[`{name}.{k}`] = f
		end
	end
end
natives["os.clock"] = function()
	return clockNow
end
local basics = { setmetatable = setmetatable, getmetatable = getmetatable, rawget = rawget, rawset = rawset, next = next,
	pairs = pairs, ipairs = ipairs, select = select, tonumber = tonumber, tostring = tostring, unpack = table.unpack,
	type = T.type, typeof = T.typeof, error = error, assert = assert, pcall = pcall, xpcall = xpcall, rawequal = rawequal,
	rawlen = rawlen }
for k, f in basics do
	natives[k] = f
end

-- Recovered scripts are other people's code. They and the spec get only the globals listed here: Lune's own would include
-- `require`, and with it files, processes and the network.
local function isolated(code, globals, name)
	for k, f in basics do
		globals[k] = globals[k] or f
	end
	return luau.load(code, { environment = globals, injectGlobals = false, debugName = name })
end

local function names(text)
	local functions, variables, seen = {}, {}, {}
	for line in string.gmatch(text, "[^\n]+") do
		local f = string.match(line, "^function ([%a_][%w_]*)%(") or string.match(line, "^local function ([%a_][%w_]*)%(")
		if f and not seen[f] then
			seen[f] = true
			table.insert(functions, f)
		end
		local v = string.match(line, "^local ([%a_][%w_]*)")
		if v and v ~= "function" and not seen["=" .. v] then
			seen["=" .. v] = true
			table.insert(variables, v)
		end
	end
	return functions, variables
end

local function pathOf(dotted)
	local path = string.gsub(dotted, "^=", "")
	return if string.match(path, "%.luau$") then path else string.gsub(path, "%.", "/") .. ".luau"
end

-- Reading a file yields, which Luau forbids inside a metamethod, so every script that the checked one can reach is read
-- before anything runs.
local texts = {}
local function sourceOf(path)
	if texts[path] == nil then
		local ok, text = pcall(fs.readFile, `{job.scripts}/{path}`)
		texts[path] = if ok then string.gsub(text, "\r\n", "\n") else false
	end
	return texts[path]
end
local function readAll(first)
	local queue = { first }
	for path in job.others or {} do
		table.insert(queue, path)
	end
	local at = 1
	while at <= #queue do
		local path = queue[at]
		at += 1
		if texts[path] == nil then
			for line in string.gmatch(sourceOf(path) or "", "[^\n]+") do
				local other = string.match(line, "^%-%- [%a_][%w_]* = =?(%S+) table {")
					or string.match(line, "^%-%- [%a_][%w_]* = .-function =(.-):%d+")
				if other and other ~= "table" then
					table.insert(queue, pathOf(other))
				end
			end
		end
	end
end

local standIns = {} -- [path] = tables that stand for that script's module table
local function giveMetamethods(path, exports)
	for _, t in standIns[path] or {} do
		for k, f in exports do
			if string.sub(k, 1, 2) == "__" then
				rawset(t, k, f)
			end
		end
	end
end

local spec
local function load(path, text, isSpecScript)
	local module = { exports = {}, set = nil, get = nil }
	local values = if isSpecScript then job.captured or {} else (job.others or {})[path] or {}
	local env = {
		math = math, string = string, table = table, bit32 = bit32, buffer = buffer, coroutine = coroutine, utf8 = utf8,
		vector = T.vector, Vector3 = T.Vector3, Vector2 = T.Vector2, CFrame = T.CFrame, type = T.type, typeof = T.typeof,
		os = { clock = natives["os.clock"], time = os.time, date = os.date },
		tick = natives["os.clock"], time = natives["os.clock"],
		print = function() end, warn = function() end, _G = {}, shared = {},
	}
	if okRoblox then
		env.Enum = roblox.Enum
		for _, k in { "Color3", "UDim2", "UDim", "Ray", "Region3", "NumberRange" } do
			env[k] = roblox[k]
		end
	end
	local own = {}
	-- what the header of a recovered script says about its captured variables
	for name, now in string.gmatch(text, "%f[^\n%z]%-%- ([%a_][%w_]*) = ([^\n]*)") do
		now = string.gsub(now, "^shared variable, now ", "")
		local other = string.match(now, "^=?(%S+) table {")
		local fromScript, fn = string.match(now, "^function =?(.-):(%d+)")
		if other and other ~= "table" then
			env[name] = setmetatable({}, {
				__index = function(_, k)
					local m = if pathOf(other) == path then module else moduleAt(other)
					return m and (m.exports[k] or m.exports["_" .. tostring(k)])
				end,
			})
			if pathOf(other) == path then
				table.insert(own, env[name])
			else
				standIns[pathOf(other)] = standIns[pathOf(other)] or {}
				table.insert(standIns[pathOf(other)], env[name])
			end
		elseif fromScript then
			env[name] = nil
		elseif tonumber(now) then
			env[name] = tonumber(now)
		elseif now == "true" or now == "false" then
			env[name] = now == "true"
		elseif string.sub(now, 1, 1) == '"' then
			local ok, s = pcall(serde.decode, "json", now)
			env[name] = if ok then s else nil
		end
	end
	for name, v in values do
		local value = decode(v)
		local before = env[name]
		if type(value) == "table" and v.table and type(before) == "table" then
			-- a module table: live data fields, functions from the recovered script
			for k, x in value do
				if type(v.table[k]) == "table" and v.table[k].self then
					rawset(before, k, before)
				elseif type(x) ~= "function" then
					rawset(before, k, x)
				end
			end
		else
			env[name] = value
		end
	end
	if isSpecScript then
		for name, n in spec.native or {} do
			env[name] = natives[n] or error(`spec.native: unknown native function {n}`)
		end
		for name, v in spec.stub or {} do
			env[name] = v
		end
	end
	local functions, variables = names(text)
	local tail = { "\n__out, __set, __get = {}, {}, {}" }
	for _, f in functions do
		table.insert(tail, `__out[{string.format("%q", f)}] = {f}`)
	end
	-- few enough captured names per closure for the compiler
	for i, v in variables do
		if i <= 150 then
			table.insert(tail, `__set.{v} = function(x) {v} = x end __get.{v} = function() return {v} end`)
		end
	end
	table.insert(tail, "return __out, __set, __get")
	local ok, bytes = pcall(luau.compile, text .. table.concat(tail, "\n"))
	if not ok then
		error(`{path} does not compile: {bytes}`)
	end
	local chunk = isolated(bytes, env, path)
	module.exports, module.set, module.get = chunk()
	for _, t in own do
		for k, f in module.exports do
			if string.sub(k, 1, 2) == "__" then
				rawset(t, k, f)
			end
		end
	end
	module.env = env
	return module
end

local modules = {}
moduleAt = function(dotted)
	local path = pathOf(dotted)
	if modules[path] == nil then
		local text = sourceOf(path)
		modules[path] = false -- while it loads
		modules[path] = text and load(path, text, false)
		if modules[path] then
			giveMetamethods(path, modules[path].exports)
		end
	end
	return modules[path] or nil
end

-- Spec ----------------------------------------------------------------------------------------------------------------
local specEnv = {
	Vector3 = T.Vector3, Vector2 = T.Vector2, CFrame = T.CFrame, vector = T.vector, typeof = T.typeof, type = T.type,
	math = math, string = string, table = table, bit32 = bit32, buffer = buffer, print = print, natives = natives,
}
spec = isolated(luau.compile(fs.readFile(job.spec)), specEnv, "spec")()

if job.describe then
	fs.writeFile(process.args[2], serde.encode("json", {
		name = spec.name, script = spec.script, functions = spec.functions, keys = spec.keys, root = spec.root,
		fields = spec.fields, each = spec.each, mode = spec.mode or "step", inputs = spec.inputs or {}, predicts = spec.predicts,
		loosened = spec.tol ~= nil or spec.scale ~= nil, note = spec.note,
	}))
	return
end

readAll(spec.script)
local text = assert(sourceOf(spec.script), `{spec.script} is not in the dump`)
local function api(module)
	return {
		fn = module.exports,
		set = function(name, v)
			assert(module.set[name], `{name} is not a top-level variable of the recovered script`)(v)
		end,
		get = function(name)
			return assert(module.get[name], `{name} is not a top-level variable of the recovered script`)()
		end,
		clock = function(t)
			clockNow = t
		end,
		script = function(dotted)
			return (assert(moduleAt(dotted), `{dotted} was not recovered`)).exports
		end,
	}
end

local isInput = {}
for _, k in spec.inputs or {} do
	isInput[k] = true
end
for _, k in spec.predicts do
	assert(not isInput[k], `{k} is both an input and a prediction: that would hand the function its own answer`)
end

-- Cases ---------------------------------------------------------------------------------------------------------------
local mode = spec.mode or "step"
local cases, before, count = {}, {}, { states = 0, not_applicable = 0, unreadable = 0 }
for line in string.gmatch(fs.readFile(job.states), "[^\n]+") do
	local r = serde.decode("json", line)
	count.states += 1
	local a = if mode == "step" then before[r.id] else r
	before[r.id] = r
	if a then
		table.insert(cases, { a = a.f, b = r.f, gap = r.gap or 0, id = r.id })
	end
end

local function state(raw, only)
	local out = {}
	for k, v in raw do
		if only == nil or only[k] then
			out[k] = decode(v)
		end
	end
	return out
end
local known = nil
if mode == "state" then
	-- the function is shown everything recorded except what it has to predict
	known = {}
	for _, c in cases do
		for k in c.a do
			known[k] = true
		end
	end
	for _, k in spec.predicts do
		known[k] = nil
	end
end

-- A predicted field that no state holds was never read: nil answered with nil would prove nothing about it.
local unrecorded = {}
for _, k in spec.predicts do
	local seen = false
	for _, c in cases do
		if c.b[k] ~= nil then
			seen = true
			break
		end
	end
	if not seen and #cases > 0 then
		table.insert(unrecorded, k)
	end
end

local usable = {}
for _, c in cases do
	c.want = {}
	for _, k in spec.predicts do
		c.want[k] = decode(c.b[k])
	end
	local a, given = state(c.a, known), state(c.b, isInput)
	local fits, why = true, nil
	if spec.when then
		local ok, r = pcall(spec.when, a, given)
		if not ok then
			error(`spec.when failed: {r}`)
		end
		fits = r
	end
	if not fits then
		count.not_applicable += 1
		continue
	end
	c.tol, c.scale = {}, {}
	local changed = false
	for _, k in spec.predicts do
		-- in "state" mode every case with a recorded value to compare against is a test
		if mode == "state" and c.want[k] ~= nil then
			changed = true
		end
		local old = decode(c.a[k])
		local custom = spec.scale and spec.scale(a, given, k)
		c.scale[k] = math.max(custom or math.max(measure(c.want[k]), measure(old)), 1e-6)
		c.tol[k] = (spec.tol and spec.tol[k]) or (if kind(c.want[k]) == "number" then EXACT else SINGLE)
		if distance(old, c.want[k], c.scale[k]) > c.tol[k] * c.scale[k] then
			changed = true
		end
	end
	c.changed = changed
	table.insert(usable, c)
end

local function judge(c, got)
	local all, exact, worst, bad = true, true, 0, nil
	for _, k in spec.predicts do
		local d = if got[k] == nil and c.want[k] ~= nil then math.huge else distance(got[k], c.want[k], c.scale[k])
		local e = d / c.scale[k]
		if d ~= 0 then
			exact = false
		end
		if not (e <= c.tol[k]) then
			all, bad = false, bad or {}
			bad[k] = if e == math.huge then "different kind of value or missing" else e
		end
	end
	return all, exact, bad
end

local function runner(module)
	local m = api(module)
	return function(c)
		return spec.run(m, state(c.a, known), state(c.b, isInput))
	end
end

local CLOSE = (job.close_ms or 8) / 1000
local function score(run, list, keep)
	local r = { total = #list, match = 0, identical = 0, errors = 0, close_total = 0, close_match = 0, fields = {} }
	local failed, firstError = {}, nil
	for i, c in list do
		local close = c.gap < CLOSE
		if close then
			r.close_total += 1
		end
		local ok, got = pcall(run, c)
		if not ok or type(got) ~= "table" then
			r.errors += 1
			firstError = firstError or (if ok then "run returned no table" else tostring(got))
			failed[i] = true
			continue
		end
		local all, exact, bad = judge(c, got)
		if all then
			r.match += 1
			if close then
				r.close_match += 1
			end
		else
			failed[i] = true
			if keep and close and #keep < 200 then
				table.insert(keep, { case = i, id = c.id, gap = c.gap, off_by = bad, before = c.a, after = c.b })
			end
		end
		if exact then
			r.identical += 1
		end
		for _, k in spec.predicts do
			if not (bad and bad[k]) then
				r.fields[k] = (r.fields[k] or 0) + 1
			end
		end
	end
	r.first_error = firstError
	return r, failed
end

local moving, still = {}, {}
for _, c in usable do
	table.insert(if c.changed then moving else still, c)
end
local main = load(spec.script, text, true)
modules[spec.script] = main
local function connect()
	local todo = {}
	for path in standIns do
		table.insert(todo, path)
	end
	for _, path in todo do
		if modules[path] == nil then
			pcall(moduleAt, path)
		elseif modules[path] then
			giveMetamethods(path, modules[path].exports)
		end
	end
end
connect()
local misses = {}
local result, failed = score(runner(main), moving, misses)
local unchanged = score(runner(main), still)

-- Controls ------------------------------------------------------------------------------------------------------------
local controls = {}
if mode == "step" then
	controls["nothing changes"] = score(function(c)
		return state(c.a)
	end, moving)
else
	local tally, best = {}, nil
	for _, c in moving do
		local key = serde.encode("json", (function()
			local o = {}
			for i, k in spec.predicts do
				o[i] = c.a[k] or false
			end
			return o
		end)())
		tally[key] = tally[key] or { n = 0, want = c.want }
		tally[key].n += 1
		if not best or tally[key].n > best.n then
			best = tally[key]
		end
	end
	controls["always the most common value"] = score(function()
		return best.want
	end, moving)
end
do
	local run = runner(main)
	controls["inputs of another case"] = score(function(c)
		local at = table.find(moving, c) or 1
		return run(moving[(at + #moving // 2) % #moving + 1])
	end, table.move(moving, 1, math.min(#moving, 2000), 1, {}))
end

-- Every constant and operator of the checked functions, changed one at a time. A change that no case notices marks code
-- that the recording did not test.
local function span(name)
	local from = string.find(text, `\nfunction {name}(`, 1, true) or string.find(text, `\nlocal function {name}(`, 1, true)
	if not from then
		return nil
	end
	local _, to = string.find(text, "\nend", from + 1, true)
	return from, to
end
local SWAP = { ["+"] = "-", ["-"] = "+", ["*"] = "/", ["/"] = "*", ["<"] = ">=", [">"] = "<=", ["<="] = ">", [">="] = "<",
	["=="] = "~=", ["~="] = "==", ["and"] = "or", ["or"] = "and", ["+="] = "-=", ["-="] = "+=", ["*="] = "/=", ["/="] = "*=" }
local mutants = {}
for _, name in spec.functions do
	local from, to = span(name)
	if not from then
		error(`{spec.script} has no top-level function {name}`)
	end
	local body = string.gsub(string.sub(text, from, to), '"[^"\n]*"', function(s)
		return string.rep("_", #s)
	end)
	body = string.gsub(body, "%-%-[^\n]*", function(s)
		return string.rep("_", #s)
	end)
	for at, word, after in string.gmatch(body, "()%f[%w_%.](%d[%w%.]*)()") do
		local n = tonumber(word)
		if n and string.sub(body, at - 1, at - 1) ~= "[" then
			table.insert(mutants, { fn = name, at = from + at - 1, stop = from + after - 2, new = if n == 0 then "0.01" else tostring(n * 1.01) })
		end
	end
	for at, op, after in string.gmatch(body, "%s()([%+%-%*/<>=~]+)()%s") do
		if SWAP[op] then
			table.insert(mutants, { fn = name, at = from + at - 1, stop = from + after - 2, new = SWAP[op] })
		end
	end
	for at, op, after in string.gmatch(body, "%s()(%l+)()%s") do
		if op == "and" or op == "or" then
			table.insert(mutants, { fn = name, at = from + at - 1, stop = from + after - 2, new = SWAP[op] })
		end
	end
end
table.sort(mutants, function(x, y)
	return x.at < y.at
end)
local allMutants = #mutants
local limit = job.mutants or 60
if #mutants > limit then
	local some = {}
	for i = 1, limit do
		table.insert(some, mutants[1 + (i - 1) * #mutants // limit])
	end
	mutants = some
end
local sample, sampleFailed = {}, {}
do
	local step = math.max(1, #moving // 1000)
	for i = 1, #moving, step do
		table.insert(sample, moving[i])
		sampleFailed[#sample] = failed[i]
	end
end
local ids, objects = {}, 0
for _, c in moving do
	if not ids[c.id] then
		ids[c.id] = true
		objects += 1
	end
end
local caught, survivors = 0, {}
-- An altered copy can loop for ever. The result is written before the first and after each, so it survives that.
local function write(tried)
	fs.writeFile(process.args[2], serde.encode("json", {
		name = spec.name, script = spec.script, mode = mode, functions = spec.functions, predicts = spec.predicts,
		loosened = spec.tol, custom_scale = spec.scale ~= nil, unrecorded = unrecorded, states = count.states,
		not_applicable = count.not_applicable, objects = objects, changed = result, unchanged = unchanged,
		controls = controls, misses = misses,
		mutants = { possible = allMutants, planned = #mutants, tried = tried, caught = caught, survivors = survivors },
	}))
end
for number, mu in mutants do
	write(number - 1)
	local changedText = string.sub(text, 1, mu.at - 1) .. mu.new .. string.sub(text, mu.stop + 1)
	local ok, m = pcall(load, spec.script, changedText, true)
	local noticed = false
	if ok then
		modules[spec.script] = m
		connect()
		local run = runner(m)
		for i, c in sample do
			if not sampleFailed[i] then
				local fine, got = pcall(run, c)
				if not fine or type(got) ~= "table" or not judge(c, got) then
					noticed = true
					break
				end
			end
		end
	end
	if noticed then
		caught += 1
	elseif ok then
		local _, line = string.gsub(string.sub(text, 1, mu.at), "\n", "")
		local s = string.match(string.sub(text, 1, mu.at), "()[^\n]*$")
		local code = string.match(string.sub(text, s), "^%s*([^\n]*)")
		table.insert(survivors, { fn = mu.fn, line = line + 1, code = code, was = string.sub(text, mu.at, mu.stop), now = mu.new })
	end
end

modules[spec.script] = main
write(#mutants)
