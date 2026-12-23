--!strict
local tern = require("tern")

local STATE = tern.getenv("XDG_STATE_HOME") or assert(tern.getenv("HOME")) .. "/.local/state"
local FILE = (tern.getenv("OMP_BOT_STATE") or STATE .. "/omp-bot") .. "/workstreams.txt"

type Row = { name: string, state: string, reason: string }
local rows: { Row } = {}
local shown = false
local watched = ""
local waiter: any = nil

local function read(path: string): string
	local ok, text = pcall(tern.fs.read, path)
	return if ok then text else ""
end

local function alive(helper: string): string?
	local pid, boot, start = helper:match("^%S+ (%d+) (%S+) (%d+)")
	if not pid or boot ~= read("/proc/sys/kernel/random/boot_id"):match("%S+") then
		return nil
	end
	local fields = (read(`/proc/{pid}/stat`):match("^.*%) (.*)$") or ""):split(" ")
	return if fields[20] == start and fields[1] ~= "Z" then pid else nil
end

local function load()
	local text: { [string]: string }, names: { string }, pids: { string } = {}, {}, {}
	rows = {}
	for _, line in read(FILE):split("\n") do
		local name, state, reason = line:match("^(.-) | (%a+) ?|? ?(.*)$")
		local pid = if state == "running" then alive(reason) else nil
		if state == "waiting" then
			table.insert(rows, { name = name, state = state, reason = reason })
		elseif pid then
			if not text[name] then
				table.insert(names, name)
			end
			text[name] = reason:match(" | (.*)$") or text[name] or ""
			table.insert(pids, pid)
		end
	end
	local waiting = table.clone(rows)
	table.sort(names)
	for _, name in names do
		local held = false
		for _, row in waiting do
			held = held or row.name == name
		end
		if not held then
			table.insert(rows, { name = name, state = "running", reason = text[name] })
		end
	end
	table.sort(pids)
	if shown then
		tern.ui.update("dock", rows)
	end
	local key = table.concat(pids, " ")
	if key == watched then
		return
	end
	watched = key
	if waiter then
		waiter:kill("terminate")
		waiter = nil
	end
	if key ~= "" then
		local child: any
		child = tern.process.spawn({ "setpriv", "--pdeathsig", "TERM", "waitpid", "--count", "1", table.unpack(pids) }, {
			exit = function()
				if waiter == child then
					waiter = nil
					load()
				end
			end,
		})
		waiter = child
	end
end

local function toggle()
	shown = not shown
	if shown then
		tern.ui.mount("dock", { ui = "dock", slot = "overlay.panel", model = rows })
	else
		tern.ui.unmount("dock")
	end
end

tern.command({ id = "toggle", title = "Workstreams: Show or hide", keys = { "ctrl+alt+w" }, run = toggle })
toggle()
load()
local tail = tern.process.spawn({ "tail", "-n", "1", "-F", FILE }, { split = "chunks", stdout = load, stderr = load })

tern.on("unload", function()
	tail:kill("terminate")
	if waiter then
		waiter:kill("terminate")
	end
end)
