-- lune run compile.luau <folder of .luau files> <optimization level>: writes <name>.<level>.luac next to each.
local fs = require("@lune/fs")
local luau = require("@lune/luau")
local process = require("@lune/process")

local folder, level = process.args[1], tonumber(process.args[2])
for _, file in fs.readDir(folder) do
	local name = file:match("^(.+)%.luau$")
	if name then
		-- Roblox's compiler turns Vector3.new of numbers into a constant; this one does so for vector.create
		local text = fs.readFile(`{folder}/{file}`):gsub("Vector3%.new%f[%W]", "vector.create")
		local ok, code = pcall(luau.compile, text, { optimizationLevel = level, debugLevel = 1 })
		if ok and #code > 0 and code:byte(1) ~= 0 then
			fs.writeFile(`{folder}/{name}.{level}.luac`, code)
		else
			fs.writeFile(`{folder}/{name}.{level}.err`, tostring(code))
		end
	end
end
