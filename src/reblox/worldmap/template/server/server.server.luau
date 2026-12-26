-- Ours. Stands in for the game's server, whose code never reaches a client. Everything decided here is ours, not read.
local remote = game:GetService("ReplicatedStorage").Remotes.RemoteEvent
local log = {}

-- GAME: one function per message the client sends; the recovered network module shows their names and arguments.
local answers = {}

remote.OnServerEvent:Connect(function(player, name, ...)
	log[name] = (log[name] or 0) + 1
	if answers[name] then
		answers[name](player, ...)
	end
end)

local ask = Instance.new("BindableFunction") -- AskServer:Invoke() lists what came in; with a name it sends that message
ask.Name = "AskServer"
ask.OnInvoke = function(name, ...)
	if name then
		remote:FireAllClients(name, ...)
	end
	local out = {}
	for k, n in log do
		table.insert(out, `{k}={n}{if answers[k] then "" else " (no answer)"}`)
	end
	table.sort(out)
	return table.concat(out, "\n")
end
ask.Parent = game:GetService("ServerStorage")
