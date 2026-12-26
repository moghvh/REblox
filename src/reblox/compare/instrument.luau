-- lune run instrument.luau PLACE OUT.rbxl TOKEN CLASSES MAPS (both lists with commas, from engine/ruler.py)
-- A throwaway copy of a place for one test run: every script tags itself when it starts, on its first line so that
-- line numbers in errors stay the same. The place under test is not touched.
local roblox = require("@lune/roblox")
local fs = require("@lune/fs")
local process = require("@lune/process")

local game = roblox.deserializePlace(fs.readFile(process.args[1]))
local mark = 'game:GetService("CollectionService"):AddTag(script,"ReaStarted");'
local classes, maps = {}, string.split(process.args[5], ",")
for _, name in string.split(process.args[4], ",") do
	classes[name] = true
end
local count = 0
for _, i in game:GetDescendants() do
	-- Studio makes and uploads a texture pack for these when it opens a place: nothing may leave this machine
	if classes[i.ClassName] then
		i:Destroy()
	elseif i:IsA("Decal") then
		for _, name in maps do
			pcall(function()
				if (i :: any)[name] ~= nil then
					(i :: any)[name] = ""
				end
			end)
		end
	elseif i:IsA("LuaSourceContainer") then
		i.Source = mark .. i.Source
		count += 1
		-- clones carry it, so copies of one script are counted once and alike names are told apart
		i:SetAttribute("ReaScript", count)
	end
end
game:GetService("Workspace"):SetAttribute("ReaCompare", process.args[3])
fs.writeFile(process.args[2], roblox.serializePlace(game))
print(count)
