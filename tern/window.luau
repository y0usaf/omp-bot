local base = require("./base")
local inbox = require("./inbox")
local LOOKS: { [string]: any } = { today = require("./today"), plain = require("./plain") }
local PLUGIN_DIR, IS_WINDOWS, HOST, STATE = base.PLUGIN_DIR, base.IS_WINDOWS, base.HOST, base.STATE
local ROOT = PLUGIN_DIR .. "/.."
local ROSTER = STATE ~= "" and (STATE .. "/bots.json") or ""
local SWARM = STATE ~= "" and (STATE .. "/bots/Robert/swarm-status.json") or ""
local SERVED = (tern.getenv("XDG_RUNTIME_DIR") or tern.getenv("TEMP") or "/tmp") .. "/omp-bot"
local TINTS = { "purple", "teal", "orange", "pink", "blue", "green", "yellow", "red" }

local function wanted(): any
	local ok, name = pcall(tern.kv.get, "look")
	return ok and LOOKS[name] or LOOKS.today
end

local look = wanted()

local function switched(): boolean
	local want = wanted()
	if want == look then
		return false
	end
	if not HOST then
		look.off()
	end
	look = want
	return true
end

local function quote(s: string): string
	return "'" .. s:gsub("'", "'\\''") .. "'"
end

local roster_raw = ""
local roster_cache: { Bot } = {}

local function roster(): { Bot }
	local path: string? = nil
	for _, candidate in ipairs({ ROSTER, PLUGIN_DIR .. "/bots.json", ROOT .. "/bots.json" }) do
		if candidate ~= "" and tern.fs.exists(candidate) then
			path = candidate
			break
		end
	end
	if not path then
		return roster_cache
	end
	local raw = tern.fs.read(path)
	if raw ~= roster_raw then
		roster_raw = raw
		roster_cache = tern.json.decode(raw)
	end
	return roster_cache
end

local function owner_file(name: string): string
	if STATE == "" then
		return ""
	end
	return STATE .. "/bots/" .. name .. "/owner"
end

local function owner_id(name: string): number?
	local path = owner_file(name)
	if path ~= "" and tern.fs.exists(path) then
		return tonumber((tern.fs.read(path):match("^%s*(%d+)")))
	end
	return nil
end

local current: { Bot } = {}

local PLUGINS = (
	tern.getenv("TERN_CONFIG_DIR")
	or (base.CONFIG ~= "" and (base.CONFIG .. "/tern") or "")
) .. "/plugins"
local REMOTE = tern.plugin.data .. "/remote"
local REMOTE_TOML =
	'schema = 1\nid = "omp-bot-remote"\nname = "omp bots remote"\nversion = "0.1.0"\ndescription = "Bot avatars for windows attached to this machine from a phone, written by omp-bot from bots.json."\nwindow = "window.luau"\nstyles = ["remote.css"]\n'
local REMOTE_MARK_TOML =
	'schema = 1\nid = "omp-bot-remote-%s"\nname = "omp bots remote %s"\nversion = "0.1.0"\ndescription = "The %s bots\' moving marks for windows attached to this machine from a phone, written by omp-bot from bots.json."\nwindow = "window.luau"\nstyles = ["marks.css"]\n'
local remote_css = ""
local RELOADS = tern.plugin.data .. "/remote.reloads"
local RELOAD_TRIES = 3

local function write_if(path: string, text: string)
	if not (tern.fs.exists(path) and tern.fs.read(path) == text) then
		tern.fs.write(path, text)
	end
end

local function tern_cli(args: { string }, done: (result: any) -> ())
	local argv = { "tern" }
	table.move(args, 1, #args, 2, argv)
	local ok, err = pcall(tern.process.run, argv, { timeout_ms = 60000 }, function(result: any)
		if result.status ~= 0 then
			print("omp bots: tern " .. table.concat(args, " ") .. ": " .. result.stdout .. result.stderr)
		end
		done(result)
	end)
	if not ok then
		print("omp bots: tern " .. table.concat(args, " ") .. ": " .. tostring(err))
	end
end

local function sync_remote(want: { [string]: string })
	if IS_WINDOWS then
		return
	end
	tern_cli({ "plugin", "list", "--json" }, function(result: any)
		local ok, list = pcall(tern.json.decode, result.stdout)
		if result.status ~= 0 or not ok or type(list) ~= "table" then
			return
		end
		local served: { [string]: string } = {}
		for _, p in ipairs(list.plugins or {}) do
			if type(p.id) == "string" and p.id:match("^omp%-bot%-remote") then
				served[p.id] = p.css or ""
			end
		end
		local stale = false
		local sizes = {}
		for id, text in pairs(want) do
			stale = stale or served[id] ~= text
			sizes[#sizes + 1] = id .. "=" .. #text
		end
		for id in pairs(served) do
			stale = stale or want[id] == nil
		end
		if not stale then
			if tern.fs.exists(RELOADS) then
				tern.fs.remove(RELOADS)
			end
			return
		end
		table.sort(sizes)
		local key = tern.plugin.dir .. " " .. table.concat(sizes, " ")
		local last = tern.fs.exists(RELOADS) and tern.fs.read(RELOADS) or ""
		local count, last_key = last:match("^(%d+) (.*)$")
		local tries = last_key == key and tonumber(count) or 0
		if tries >= RELOAD_TRIES then
			print("omp bots: the daemon still serves other phone packages than these after " .. tries .. " reloads")
			return
		end
		tern.fs.write(RELOADS, (tries + 1) .. " " .. key)
		tern_cli({ "plugin", "reload" }, function()
			sync_remote(want)
		end)
	end)
end

local phone_run = 0

local function write_marks(texts: { [string]: string })
	local want: { [string]: string } = { ["omp-bot-remote"] = remote_css }
	for name, text in texts do
		local dir = REMOTE .. "-" .. name
		tern.fs.mkdir(dir)
		write_if(dir .. "/window.luau", "")
		write_if(dir .. "/plugin.toml", REMOTE_MARK_TOML:format(name, name, name))
		write_if(dir .. "/marks.css", text)
		write_if(PLUGINS .. "/omp-bot-remote-" .. name .. ".path", dir .. "\n")
		want["omp-bot-remote-" .. name] = text
	end
	for _, entry in ipairs(tern.fs.list(PLUGINS)) do
		local name = entry:match("^omp%-bot%-remote%-(.+)%.path$")
		if name and not texts[name] then
			tern.fs.remove(PLUGINS .. "/" .. entry)
			if tern.fs.exists(REMOTE .. "-" .. name) then
				tern.fs.remove(REMOTE .. "-" .. name)
			end
		end
	end
	sync_remote(want)
end

local function show_remote(bots: { Bot })
	if IS_WINDOWS then
		return
	end
	local rules, marks = look.phone(bots)
	rules[#rules + 1] = base.PHONE
		.. ".tv:has(> .tv-dock > .sf-dock > .sf-col > .sf-col[data-role^='omp.bot.top/']) .sf-chat-reader .sf-kbd[data-role='omp.composer.send']:not(.sf-kbd-tap) { background: var(--bot-send) !important; color: var(--bot-send-ink) !important; border-radius: 999px !important; }"
	rules[#rules + 1] = base.PHONE
		.. ".tv:has(> .tv-dock > .sf-dock > .sf-col > .sf-col[data-role^='omp.bot.top/']) .sf-chat-reader .sf-kbd[data-role='omp.composer.send'] .kbd { background: transparent !important; border-color: transparent !important; box-shadow: none !important; color: inherit !important; }"
	local text = table.concat(rules, "\n") .. "\n"
	if text == remote_css then
		return
	end
	tern.fs.mkdir(REMOTE)
	write_if(REMOTE .. "/window.luau", "")
	write_if(REMOTE .. "/plugin.toml", REMOTE_TOML)
	write_if(REMOTE .. "/remote.css", text)
	write_if(PLUGINS .. "/omp-bot-remote.path", REMOTE .. "\n")
	remote_css = text
	phone_run += 1
	local run = phone_run
	marks(function()
		return run == phone_run
	end, write_marks)
end

local local_sets = inbox.local_sets

local function is_local_tab(tab: any, sessions: { [number]: boolean }?, panes: { [number]: boolean }?): boolean
	if sessions and tab.session ~= nil then
		return sessions[tab.session] == true
	end
	if panes and tab.pane ~= nil then
		return panes[tab.pane] == true
	end
	return true
end

local function pane_key(id: number): string
	if id < 4503599627370496 then
		return string.format("%.0f", id)
	end
	local hi = (math.floor(id / 70368744177664) % 64) * 16777216 + math.floor(id / 1048576) % 67108864
	local a1, a0 = math.floor(hi / 10000000), hi % 10000000
	local l0 = a0 * 4967296 + id % 1048576
	local l1 = a1 * 4967296 + a0 * 429 + math.floor(l0 / 10000000)
	local l2 = a1 * 429 + math.floor(l1 / 10000000)
	return string.format("%.0f%07.0f%07.0f", l2, l1 % 10000000, l0 % 10000000)
end

local function is_local_pane(pane: any, panes: { [number]: boolean }?): boolean
	if panes then
		return panes[pane.pane] == true
	end
	return true
end

local function ensure_local_host(cx: WindowCx)
	if not cx.hosts then
		return
	end
	local ok, cur = pcall(function()
		return cx.hosts:current()
	end)
	if ok and cur and cur.kind ~= "local" then
		pcall(function()
			cx.hosts:switch("local")
		end)
	end
end

local function show_tabs(cx: WindowCx?, full: (boolean | number)?)
	if not cx then
		return
	end
	local local_sessions, local_panes = local_sets(cx)
	local by_name: { [string]: Bot } = {}
	local pane_owner: { [number]: Bot } = {}
	for _, bot in ipairs(current) do
		by_name[bot.name] = bot
		local id = owner_id(bot.name)
		if id then
			pane_owner[id] = bot
		end
	end
	local named, panes = {}, {}
	local owner: { [number]: Bot } = {}
	for _, tab in ipairs(cx.session:tabs()) do
		local here = is_local_tab(tab, local_sessions, local_panes)
		local bot = tab.name and by_name[tab.name]
		if here and bot then
			named[#named + 1] = { tab = tab, bot = bot }
		end
		if IS_WINDOWS or here then
			local label = tab.name or (IS_WINDOWS and tab.title or nil)
			owner[tab.id] = label and by_name[label] or nil
		end
	end
	for _, pane in ipairs(cx.session:panes()) do
		local bot = (pane.tab and owner[pane.tab])
			or (IS_WINDOWS and pane.title and by_name[pane.title] or nil)
			or (is_local_pane(pane, local_panes) and pane_owner[pane.pane] or nil)
		if bot then
			panes[#panes + 1] = { pane = pane.pane, key = pane_key(pane.pane), bot = bot }
		end
	end
	look.tabs(cx, { named = named, panes = panes, again = show_tabs }, full)
end

local function open_names(cx: WindowCx): { [string]: number }
	local local_sessions, local_panes = local_sets(cx)
	local names = {}
	for _, tab in ipairs(cx.session:tabs()) do
		if is_local_tab(tab, local_sessions, local_panes) and tab.name then
			names[tab.name] = tab.pane
		end
	end
	local live_local: { [number]: boolean } = {}
	for _, pane in ipairs(cx.session:panes()) do
		if is_local_pane(pane, local_panes) and not pane.parked and pane.exited == nil then
			live_local[pane.pane] = true
		end
	end
	for _, bot in ipairs(roster()) do
		local id = owner_id(bot.name)
		if not names[bot.name] and id and live_local[id] then
			names[bot.name] = id
		end
	end
	return names
end

local bin_cache: { [string]: string } = {}

local function tool_bin(name: string): string
	local cached = bin_cache[name]
	if cached then
		return cached
	end
	local found = name == "omp-bot" and tern.getenv("OMP_BOT_LAUNCHER") or nil
	if not (found and found ~= "") then
		found = nil
		local sep = IS_WINDOWS and "[^;]+" or "[^:]+"
		for dir in string.gmatch(tern.getenv("PATH") or "", sep) do
			local abs = if IS_WINDOWS
				then (dir:match("^%a:[/\\]") ~= nil or dir:sub(1, 2) == "\\\\")
				else dir:sub(1, 1) == "/"
			local candidate = dir:gsub("\\", "/") .. "/" .. name
			if abs and tern.fs.exists(candidate) then
				found = candidate
				break
			end
		end
	end
	local path = found or ROOT .. "/bin/" .. name
	bin_cache[name] = path
	return path
end

local function command(name: string, tint: string?): string
	local env = {}
	for _, key in ipairs({ "OMP_BIN", "OMP_BOT_MODEL", "OMP_BOT_STATE", "OMP_BOT_NO_TOOLS" }) do
		local value = tern.getenv(key)
		if value and value ~= "" then
			env[#env + 1] = key .. "=" .. quote(value)
		end
	end
	local prefix = #env > 0 and "env " .. table.concat(env, " ") .. " " or ""
	local create = tint and " --create " .. quote(tint) or ""
	return prefix .. quote(tool_bin("omp-bot")) .. " " .. quote(name) .. create
end

local registered = ""

local function parked_pane(cx: WindowCx, name: string): number?
	local _, local_panes = local_sets(cx)
	local id = owner_id(name)
	if not id then
		return nil
	end
	for _, pane in ipairs(cx.session:panes()) do
		if is_local_pane(pane, local_panes) and pane.pane == id and pane.parked and pane.exited == nil then
			return pane.pane
		end
	end
	return nil
end

local function served(name: string): boolean
	return (STATE ~= "" and tern.fs.exists(STATE .. "/bots/" .. name .. "/served"))
		or tern.fs.exists(SERVED .. "/" .. name .. ".sock.served")
end

local function register(bots: { Bot })
	if IS_WINDOWS then
		return
	end
	local tabs = {}
	for _, bot in ipairs(bots) do
		if not served(bot.name) then
			tabs[bot.name] = { command = command(bot.name), owner = owner_file(bot.name) }
		end
	end
	local text = tern.json.encode(tabs)
	if text ~= registered then
		registered = text
		tern.kv.set("agent-tabs", tabs)
	end
end

local remote_queued = false

local function show(bots: { Bot })
	current = bots
	if not HOST then
		look.chat(bots)
		register(bots)
		return
	end
	if IS_WINDOWS then
		return
	end
	if not remote_queued then
		remote_queued = true
		tern.timer(0, function()
			remote_queued = false
			local ok, err = pcall(show_remote, current)
			if not ok then
				print("omp bots: remote avatars: " .. tostring(err))
			end
		end)
	end
end

local function open(cx: WindowCx, bot: Bot, new: boolean?)
	ensure_local_host(cx)
	local tab: number? = nil
	if not new then
		local parked = parked_pane(cx, bot.name)
		if parked then
			tab = cx.layout:move_to_new_tab(parked, nil, { focus = true })
		end
	end
	if not tab then
		local id = cx.layout:new_tab({ command = command(bot.name, new and bot.tint or nil) })
		if not id then
			cx:toast("error", "Could not open " .. bot.name)
			return
		end
		tab = cx.session:tab_of(id) or id
	end
	cx.layout:name_tab(tab, bot.name)
end

local function replace_exited(cx: WindowCx, pane: number, bot: Bot): boolean
	local info = cx.session:pane(pane)
	if not (info and info.exited ~= nil) then
		return false
	end
	local tab = cx.session:tab_of(pane)
	local parked = parked_pane(cx, bot.name)
	if parked and tab then
		local moved = cx.layout:move_to_tab(parked, tab, { focus = true })
		if moved then
			cx.layout:close(pane)
			return true
		end
	end
	local repl = cx.layout:split(pane, "right", { command = command(bot.name) })
	if not repl then
		return false
	end
	cx.layout:close(pane)
	return true
end

local function open_all(cx: WindowCx)
	local names = open_names(cx)
	for _, bot in ipairs(roster()) do
		local pane = names[bot.name]
		if not pane then
			open(cx, bot)
		else
			replace_exited(cx, pane, bot)
		end
	end
end

local function stage(cx: WindowCx)
	local config = tern.getenv("TERN_CONFIG_DIR")
	if not (config and config:find("omp-bot-demo", 1, true)) then
		cx:toast("error", "Bots: Stage demo only runs in the omp-bot-demo window")
		return
	end
	if tern.fs.exists(config .. "/settings.json") then
		cx.settings:set_many(tern.json.decode(tern.fs.read(config .. "/settings.json")))
	end
	open_all(cx)
	local bots = {}
	for _, bot in ipairs(roster()) do
		bots[bot.name] = true
	end
	local local_sessions, local_panes = local_sets(cx)
	for _, tab in ipairs(cx.session:tabs()) do
		if is_local_tab(tab, local_sessions, local_panes) and not (tab.name and bots[tab.name]) then
			cx.layout:close(tab.pane)
		end
	end
end

local function state_env(): { [string]: string }
	local env = {}
	local state = tern.getenv("OMP_BOT_STATE")
	if state then
		env.OMP_BOT_STATE = state
	end
	return env
end

local function create(cx: WindowCx, bots: { Bot })
	cx:prompt({ placeholder = "Name your bot", icon = "sparkle", action = "create" }):next(function(name, _, cx2)
		name = name and name:match("^%s*(.-)%s*$")
		if not name or name == "" or not cx2 then
			return
		end
		if #name > 40 or name:sub(1, 1) == "." or name:find("[^%w%._ %-]") then
			cx2:toast("error", "Bot names use letters, digits, spaces, '.', '_' or '-', and can't start with '.'")
			return
		end
		local function free_tint(): string
			local used = {}
			for _, other in ipairs(bots) do
				used[other.tint or ""] = true
			end
			local tint = TINTS[#bots % #TINTS + 1]
			for _, t in ipairs(TINTS) do
				if not used[t] then
					tint = t
					break
				end
			end
			return tint
		end
		for _, existing in ipairs(bots) do
			if existing.name == name then
				cx2
					:pick({
						items = {
							{
								label = "Open " .. name,
								detail = "keeps its conversation",
								icon = "sparkle",
								reuse = true,
							},
							{
								label = "Start a fresh " .. name,
								detail = "archives the old conversation first",
								icon = "plus",
								fresh = true,
							},
						},
						placeholder = name .. " already exists",
						icon = "sparkle",
						action = "open",
					})
					:next(function(choice, _, cx3)
						if not choice or not cx3 then
							return
						end
						if choice.reuse then
							open(cx3, existing)
							return
						end
						local pane = open_names(cx3)[name]
						if pane then
							cx3.layout:close(pane)
						end
						tern.process.run(
							{ tool_bin("omp-bot-remove"), name },
							{ env = state_env(), timeout_ms = 30000 },
							function(result, cx4)
								if not cx4 then
									return
								end
								if result.status ~= 0 then
									cx4:toast("error", "Could not clear " .. name, (result.stderr:gsub("%s+$", "")))
									return
								end
								local bot = { name = name, tint = free_tint(), cwd = "~" }
								local now = roster()
								now[#now + 1] = bot
								show(now)
								open(cx4, bot, true)
							end
						)
					end)
				return
			end
		end
		local bot = { name = name, tint = free_tint(), cwd = "~" }
		bots[#bots + 1] = bot
		show(bots)
		open(cx2, bot, true)
	end)
end

local function focus_bot(cx: WindowCx, name: string)
	local bot: Bot? = nil
	for _, entry in ipairs(roster()) do
		if entry.name == name then
			bot = entry
			break
		end
	end
	local pane = open_names(cx)[name]
	if pane then
		ensure_local_host(cx)
		if not (bot and replace_exited(cx, pane, bot)) then
			cx.layout:focus(pane)
		end
		return
	end
	if bot then
		open(cx, bot)
		return
	end
	cx:toast("info", name .. " is not in the bot roster")
end

local function new_bot(cx: WindowCx)
	local bots = roster()
	local items = {}
	for _, bot in ipairs(bots) do
		items[#items + 1] = { label = bot.name, icon = "sparkle", bot = bot }
	end
	items[#items + 1] = { label = "Someone new…", icon = "plus" }
	cx:pick({ items = items, placeholder = "Which bot?", icon = "sparkle", action = "open" })
		:next(function(item, _, cx2)
			if not item or not cx2 then
				return
			end
			if item.bot then
				focus_bot(cx2, item.bot.name)
			else
				create(cx2, bots)
			end
		end)
end

local function remove_bot(cx: WindowCx)
	local items = {}
	for _, bot in ipairs(roster()) do
		items[#items + 1] = { label = bot.name, icon = "trash", bot = bot }
	end
	cx:pick({ items = items, placeholder = "Remove which bot?", icon = "trash", action = "remove" })
		:next(function(item, _, cx2)
			if not item or not cx2 then
				return
			end
			local name = item.bot.name
			cx2:pick({
				items = {
					{
						label = "Remove " .. name,
						detail = "Its conversation is archived, not deleted",
						icon = "trash",
						go = true,
					},
					{ label = "Cancel" },
				},
				placeholder = "Remove " .. name .. "?",
				icon = "trash",
				action = "confirm",
			}):next(function(choice, _, cx3)
				if not choice or not choice.go or not cx3 then
					return
				end
				local pane = open_names(cx3)[name]
				if pane then
					cx3.layout:close(pane)
				end
				tern.process.run(
					{ tool_bin("omp-bot-remove"), name },
					{ env = state_env(), timeout_ms = 30000 },
					function(result, cx4)
						if result.status == 0 then
							show(roster())
							if cx4 then
								cx4:toast("info", "Removed " .. name)
							end
						elseif cx4 then
							cx4:toast("error", "Could not remove " .. name, (result.stderr:gsub("%s+$", "")))
						end
					end
				)
			end)
		end)
end

local function save_avatar(name: string, own: { [string]: any }?)
	local fields = {}
	for _, kind in ipairs({ "shape", "tint", "shading" }) do
		if own and own[kind] ~= nil then
			fields[#fields + 1] = tern.json.encode(kind) .. ": " .. tern.json.encode(own[kind])
		end
	end
	tern.process.run(
		{ tool_bin("omp-bot-avatar"), name, own and ("{" .. table.concat(fields, ", ") .. "}") or "--name" },
		{ env = state_env(), timeout_ms = 10000 },
		function(result, cx)
			if result.status ~= 0 then
				if cx then
					cx:toast("error", "Could not save " .. name .. "'s " .. look.menu.noun, (result.stderr:gsub("%s+$", "")))
				end
				return
			end
			show(roster())
			show_tabs(cx)
		end
	)
end

local KIND_NAMES: { [string]: string } = { shape = "shape", tint = "colour", shading = "shading" }

local pick_part: (WindowCx, Bot, { [string]: any }, number) -> ()

local function pick_hex(cx: WindowCx, bot: Bot, own: { [string]: any }, step: number, value: string)
	cx:prompt({ value = value, placeholder = bot.name .. "'s colour, #rrggbb", icon = "sparkle", action = "next" })
		:next(function(text, _, cx2)
			if not text or not cx2 then
				return
			end
			local hex = text:lower():gsub("%s", "")
			if not hex:match("^#") then
				hex = "#" .. hex
			end
			if not hex:match("^#%x%x%x%x%x%x$") then
				cx2:toast("error", text .. " is not a colour", "Type six hex digits, like #1e88e5")
				pick_hex(cx2, bot, own, step, text)
				return
			end
			own.tint = hex
			pick_part(cx2, bot, own, step + 1)
		end)
end

function pick_part(cx: WindowCx, bot: Bot, own: { [string]: any }, step: number)
	local kind = look.menu.parts[step]
	local items, faces = {}, {}
	local function add(item: any, colour: string, try: { [string]: any }?)
		item.icon = "sparkle"
		items[#items + 1] = item
		faces[#faces + 1] = { name = bot.name, tint = colour, avatar = try } :: any
	end
	if kind == "tint" then
		local tints = table.clone(TINTS)
		if own.tint and not base.HUES[own.tint] then
			table.insert(tints, 1, own.tint)
		end
		for _, name in ipairs(tints) do
			add(
				{
					label = name,
					detail = base.tint({ name = bot.name, tint = name } :: any).bubble[1],
					value = name,
					current = own.tint == name,
				},
				name,
				{ shape = own.shape, shading = own.shading }
			)
		end
		add(
			{ label = "Custom hex…", detail = "any #rrggbb", custom = true },
			own.tint,
			{ shape = own.shape, shading = own.shading }
		)
	else
		look.menu.items(kind, bot, own, add)
	end
	local last = step == #look.menu.parts
	look.menu.pick(
		cx,
		{
			items = items,
			placeholder = bot.name .. "'s " .. KIND_NAMES[kind],
			icon = "sparkle",
			action = last and "save" or "next",
		},
		faces,
		function(item, cx2)
			if item.reset then
				save_avatar(bot.name, nil)
				return
			end
			if item.custom then
				pick_hex(cx2, bot, own, step, if own.tint and own.tint:match("^#%x%x%x%x%x%x$") then own.tint else "#")
				return
			end
			own[kind] = item.value
			if last then
				save_avatar(bot.name, own)
			else
				pick_part(cx2, bot, own, step + 1)
			end
		end
	)
end

local function change_avatar(cx: WindowCx)
	local bots = {}
	local items = {}
	for _, bot in ipairs(roster()) do
		if look.menu.can(bot) then
			bots[#bots + 1] = bot
			items[#items + 1] = { label = bot.name, icon = "sparkle", bot = bot }
		end
	end
	if #bots == 0 then
		cx:toast("info", look.menu.none)
		return
	end
	look.menu.pick(
		cx,
		{ items = items, placeholder = "Change whose " .. look.menu.noun .. "?", icon = "sparkle", action = "next" },
		bots,
		function(item, cx2)
			pick_part(cx2, item.bot, look.menu.start(item.bot), 1)
		end
	)
end

local watcher: any = nil
local unloading = false

local function changed(_data: string, cx: WindowCx?)
	local ok, bots = pcall(roster)
	local moved = switched()
	if ok and (moved or bots ~= current or look.event("store", nil)) then
		show(bots)
		if not HOST then
			show_tabs(cx)
		end
	end
end

local function watch()
	if IS_WINDOWS then
		return
	end
	local ok, child = pcall(
		tern.process.spawn,
		{ "sh", "-c", 'exec tail -n 1 -F --pid="$PPID" -- "$0" "$1"', ROSTER, tern.plugin.data .. "/kv.json" },
		{
			split = "chunks",
			stdout = changed,
			stderr = changed,
			exit = function()
				watcher = nil
				if not unloading then
					tern.timer(1000, watch)
				end
			end,
		}
	)
	if ok then
		watcher = child
	else
		print("omp bots: cannot watch " .. ROSTER .. ": " .. tostring(child))
	end
end

watch()

tern.on("unload", function()
	unloading = true
	if watcher then
		watcher:kill()
	end
end)

if HOST then
	show(roster())
	return
end

tern.command({
	id = "new",
	title = "Bots: Open bot",
	icon = "sparkle",
	available = function()
		return not IS_WINDOWS
	end,
	run = new_bot,
})
tern.command({
	id = "remove",
	title = "Bots: Remove bot",
	icon = "trash",
	available = function()
		return not IS_WINDOWS
	end,
	run = remove_bot,
})
for _, one in { LOOKS.today, LOOKS.plain } do
	tern.command({
		id = one.menu.id,
		title = one.menu.title,
		icon = "sparkle",
		available = function()
			return not IS_WINDOWS and look == one and one.menu.available()
		end,
		run = change_avatar,
	})
end
tern.command({
	id = "look",
	title = "Bots: Look",
	icon = "sparkle",
	run = function(cx)
		cx:pick({
			items = {
				{ label = "Today", detail = "faces and moods", icon = "sparkle", value = "today", current = look == LOOKS.today },
				{ label = "Plain", detail = "omp as it comes, each bot by name and colour", icon = "sparkle", value = "plain", current = look == LOOKS.plain },
			},
			placeholder = "How the bots look",
			icon = "sparkle",
			action = "set",
		}):next(function(item, _, cx2)
			if not item then
				return
			end
			tern.kv.set("look", item.value)
			if switched() then
				show(roster())
				show_tabs(cx2)
			end
		end)
	end,
})
tern.command({
	id = "open_all",
	title = "Bots: Open all",
	icon = "sparkle",
	available = function()
		return not IS_WINDOWS
	end,
	run = open_all,
})
tern.command({
	id = "stage",
	title = "Bots: Stage demo",
	available = function()
		return false
	end,
	run = stage,
})

tern.command({
	id = "shading",
	title = "Bots: Shading for all",
	icon = "sparkle",
	available = function()
		return look.menu.shade ~= nil and look.menu.available()
	end,
	run = function(cx)
		if not look.menu.shade then
			return
		end
		look.menu.shade(cx, function(cx2)
			show(roster())
			show_tabs(cx2)
		end)
	end,
})
local swarm_running = -1
local swarm_css = ""
local function show_swarm()
	local running = 0
	if SWARM ~= "" and tern.fs.exists(SWARM) then
		local ok, raw = pcall(tern.fs.read, SWARM, 262144)
		if ok and type(raw) == "string" and raw ~= "" then
			local ok_j, data = pcall(tern.json.decode, raw)
			if ok_j and type(data) == "table" and type(data.counts) == "table" then
				local n = tonumber(data.counts.running)
				if n and n > 0 then
					running = math.floor(n)
				end
			end
		end
	end
	if running == swarm_running then
		return
	end
	swarm_running = running
	local text = ""
	if running > 0 then
		local sel = "#tabbar .tt[title^='Robert '], #tabbar .tt[aria-label^='Robert']"
		text = ":root:not(#bot):not(#mk) "
			.. sel
			.. "::after { content: '"
			.. tostring(running)
			.. "'; display: inline-block; margin-left: 4px; padding: 0 4px; border-radius: 999px; font-size: 10px; font-weight: 600; line-height: 15px; color: var(--t3); background: var(--l1); box-shadow: inset 0 0 0 1px var(--l2); pointer-events: none; vertical-align: middle; }"
	end
	if text ~= swarm_css then
		swarm_css = text
		tern.css("swarm-badge", text)
	end
end

local pending_events: { { event: string, ev: any } } = {}
local pending_timer: any = nil
local swarm_timer: any = nil
local function swarm_tick()
	pcall(show_swarm)
	swarm_timer = tern.timer(1000, swarm_tick)
end
tern.on("unload", function()
	if swarm_timer then
		swarm_timer:cancel()
		swarm_timer = nil
	end
	if pending_timer then
		pending_timer:cancel()
		pending_timer = nil
	end
	pending_events = {}
end)
if not IS_WINDOWS and SWARM ~= "" then
	show_swarm()
	swarm_timer = tern.timer(1000, swarm_tick)
end

local ready = false
local function ensure_ready()
	if ready then
		return
	end
	ready = true
	inbox.init({ state = STATE, focus_bot = focus_bot })
	show(roster())
end

local function resync(cx: WindowCx?, pane: number?)
	ensure_ready()
	if not cx then
		return
	end
	show_tabs(cx, pane)
end

local function flush_events(cx: WindowCx?)
	pending_timer = nil
	local events = pending_events
	pending_events = {}
	if not cx then
		return
	end
	ensure_ready()
	local bots = roster()
	if bots ~= current then
		show(bots)
	end
	for _, item in ipairs(events) do
		look.event(item.event, item.ev)
	end
	pcall(show_tabs, cx)
end

local function schedule(ev: any, event: string)
	pending_events[#pending_events + 1] = { event = event, ev = ev }
	if not pending_timer then
		pending_timer = tern.timer(0, flush_events)
	end
end

for _, event in ipairs({ "tab_created", "tab_closed", "pane_created", "pane_closed", "title", "agent_state", "agent_finished", "command_started", "command_finished" }) do
	tern.on(event, function(ev, _cx: WindowCx)
		schedule(ev, event)
	end)
end

tern.timer(0, resync)
