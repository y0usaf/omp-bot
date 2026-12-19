local ui = tern.ui

local TITLE = "Ask Inbox"
local ABOUT = "Read-only pending bot questions from bots/*/inbox.jsonl. Click Open chat to focus the owning bot."
local MAX_BYTES = 16 * 1024 * 1024
local MAX_ITEMS = 60
local POLL_MS = 2000
local DEBOUNCE_MS = 120
local HARNESS_HINT = "Other… sends what you type as your next message instead."

type InboxOption = {
	label: string,
	detail: string?,
}

type InboxAdvice = {
	by: string?,
	choice: number?,
	label: string?,
	reason: string?,
	ts: string?,
}

type InboxItem = {
	id: string,
	bot: string,
	ask: string?,
	question: string,
	context: string?,
	options: { InboxOption },
	recommended: number?,
	advice: InboxAdvice?,
	created: string,
	ts: string,
}

type FileCache = {
	len: number,
	head: string,
	tail: string,
	by_id: { [string]: any },
}

type SurfaceProbe = {
	is_live: boolean,
	capped: boolean,
	has_waiting: boolean,
	has_card: boolean,
	legends: { [string]: boolean },
}

type Deps = {
	state: string,
	focus_bot: (cx: WindowCx, name: string) -> (),
}

local function with(node: Node, props: { [string]: any }): Node
	local p = node.p or {}
	for k, v in props do
		p[k] = v
	end
	node.p = p
	return node
end

local function norm_ws(s: string): string
	return (s:gsub("%s+", " "):gsub("^%s+", ""):gsub("%s+$", ""))
end

local function clip(s: string, max_len: number): string
	local clean = norm_ws(s)
	if #clean <= max_len then
		return clean
	end
	local cut = max_len - 1
	while cut > 0 do
		local b = clean:byte(cut + 1)
		if not b or b < 128 or b >= 192 then
			break
		end
		cut -= 1
	end
	return clean:sub(1, cut) .. "…"
end

local function format_ts(iso: string): string
	local d, t = iso:match("^(%d%d%d%d%-%d%d%-%d%d)T(%d%d:%d%d)")
	if d and t then
		return d .. " " .. t .. "Z"
	end
	return iso
end

local function last_newline(raw: string): number
	for i = #raw, 1, -1 do
		if raw:byte(i) == 10 then
			return i
		end
	end
	return 0
end

local function parse_lines(chunk: string, target: { [string]: any })
	for line in chunk:gmatch("[^\r\n]+") do
		if not line:find('"kind":"report"', 1, true) then
			local ok, rec = pcall(tern.json.decode, line)
			if ok and type(rec) == "table" and type(rec.id) == "string" and rec.id ~= "" then
				target[rec.id] = rec
			end
		end
	end
end

local function extract_node_text(node: any, out: { string })
	if type(node) ~= "table" then
		return
	end
	local p = node.p
	if type(p) == "table" then
		if type(p.text) == "string" and p.text ~= "" then
			out[#out + 1] = p.text
		end
		local spans = p.spans
		if type(spans) == "string" and spans ~= "" then
			out[#out + 1] = spans
		elseif type(spans) == "table" then
			if type(spans.t) == "string" then
				out[#out + 1] = spans.t
			else
				for _, sp in ipairs(spans) do
					if type(sp) == "string" then
						out[#out + 1] = sp
					elseif type(sp) == "table" and type(sp.t) == "string" then
						out[#out + 1] = sp.t
					end
				end
			end
		end
	end
	if type(node.c) == "table" then
		for _, ch in ipairs(node.c) do
			extract_node_text(ch, out)
		end
	end
end

local function scan_tree(node: any, on_node: (any) -> (), on_more: () -> ())
	if type(node) ~= "table" then
		return
	end
	if node.more ~= nil then
		on_more()
	end
	on_node(node)
	if type(node.c) == "table" then
		for _, ch in ipairs(node.c) do
			scan_tree(ch, on_node, on_more)
		end
	end
end

local function scan_surface(surf: any, on_node: (any) -> (), on_more: () -> ())
	if type(surf) ~= "table" then
		return
	end
	if surf.more ~= nil then
		on_more()
	end
	scan_tree(surf.main, on_node, on_more)
	scan_tree(surf.dock, on_node, on_more)
	scan_tree(surf.layer, on_node, on_more)
end

local function local_sets(cx: WindowCx): ({ [number]: boolean }?, { [number]: boolean }?)
	local ok, list = pcall(function()
		local hosts = cx.hosts
		if not hosts then
			return nil
		end
		return hosts:list()
	end)
	if not ok or type(list) ~= "table" then
		return nil, nil
	end
	local sessions: { [number]: boolean } = {}
	local panes: { [number]: boolean } = {}
	local found = false
	for _, host in ipairs(list) do
		if host.kind == "local" then
			found = true
			for _, id in ipairs(host.sessions or {}) do
				sessions[id] = true
			end
			for _, id in ipairs(host.panes or {}) do
				panes[id] = true
			end
		end
	end
	if not found then
		return nil, nil
	end
	return sessions, panes
end

local function probe_bot_surface(cx: WindowCx, bot_name: string, state: string): SurfaceProbe
	local empty: SurfaceProbe = {
		is_live = false,
		capped = false,
		has_waiting = false,
		has_card = false,
		legends = {},
	}
	local local_sessions, local_panes = local_sets(cx)
	local tabs: { [number]: boolean } = {}
	for _, tab in ipairs(cx.session:tabs()) do
		local is_local = (local_sessions and tab.session ~= nil and local_sessions[tab.session])
			or (not local_sessions and (not local_panes or (tab.pane ~= nil and local_panes[tab.pane])))
		if is_local and tab.name == bot_name then
			tabs[tab.id] = true
		end
	end
	local owner_id: number? = nil
	if state ~= "" then
		local owner_path = state .. "/bots/" .. bot_name .. "/owner"
		if tern.fs.exists(owner_path) then
			owner_id = tonumber((tern.fs.read(owner_path):match("^%s*(%d+)")))
		end
	end
	local pane_id: number? = nil
	for _, pane in ipairs(cx.session:panes()) do
		local is_local = not local_panes or local_panes[pane.pane] == true
		if is_local and pane.kind == "agent" and pane.exited == nil and not pane.parked then
			if (pane.tab and tabs[pane.tab]) or (owner_id ~= nil and pane.pane == owner_id) then
				pane_id = pane.pane
				break
			end
		end
	end
	if not pane_id then
		return empty
	end

	local is_omp = false
	local is_setup = false
	local has_waiting = false
	local capped = false
	local card_nodes: { { node: any, shallow: boolean } } = {}

	local function mark_more()
		capped = true
	end

	local function visit(shallow: boolean)
		return function(node: any)
			local p = node.p
			local role = type(p) == "table" and type(p.role) == "string" and p.role or nil
			if not role then
				return
			end
			if role == "omp.setup" or role:sub(1, 10) == "omp.setup." then
				is_setup = true
			elseif role:sub(1, 4) == "omp." then
				is_omp = true
			end
			if role == "omp.ask.waiting" then
				has_waiting = true
			elseif role == "omp.ask.card" then
				card_nodes[#card_nodes + 1] = { node = node, shallow = shallow }
			end
		end
	end

	local ok_d, dock = pcall(function()
		return cx.session:surface(pane_id :: number, { root = "dock", depth = 16, nodes = 500 })
	end)
	local ok_l, layer = pcall(function()
		return cx.session:surface(pane_id :: number, { root = "layer", depth = 16, nodes = 500 })
	end)
	local ok_m, main_top = pcall(function()
		return cx.session:surface(pane_id :: number, { root = "main", depth = 2, nodes = 1000 })
	end)

	if not (ok_d and ok_l and ok_m) then
		return empty
	end
	if type(dock) ~= "table" and type(layer) ~= "table" and type(main_top) ~= "table" then
		return empty
	end

	scan_surface(dock, visit(false), mark_more)
	scan_surface(layer, visit(false), mark_more)
	if type(main_top) == "table" then
		if main_top.more ~= nil then
			capped = true
		end
		if type(main_top.main) == "table" and main_top.main.more ~= nil then
			capped = true
		end
		scan_surface(main_top, visit(true), function() end)
	end

	local legends: { [string]: boolean } = {}
	local function collect_legends(node: any)
		local p = node.p
		if type(p) == "table" and p.role == "omp.ask.legend" then
			local parts = {}
			extract_node_text(node, parts)
			local text = norm_ws(table.concat(parts, ""))
			if text ~= "" then
				legends[text] = true
			end
		end
	end

	for _, entry in ipairs(card_nodes) do
		if entry.shallow and type(entry.node.id) == "string" and entry.node.id ~= "" then
			local ok_c, sub = pcall(function()
				return cx.session:surface(pane_id :: number, { root = entry.node.id, depth = 16, nodes = 500 })
			end)
			if ok_c and type(sub) == "table" then
				scan_surface(sub, collect_legends, mark_more)
			else
				capped = true
			end
		else
			scan_tree(entry.node, collect_legends, mark_more)
		end
	end

	return {
		is_live = is_omp and not is_setup,
		capped = capped,
		has_waiting = has_waiting,
		has_card = #card_nodes > 0,
		legends = legends,
	}
end

local function classify_row(item: InboxItem, probe: SurfaceProbe?): "open" | "closed" | "unknown"
	if not probe then
		return "unknown"
	end
	local q = norm_ws(item.question)
	if q ~= "" and probe.legends[q] then
		return "open"
	end
	if not probe.is_live or probe.capped or probe.has_waiting then
		return "unknown"
	end
	if probe.has_card and next(probe.legends) == nil then
		return "unknown"
	end
	return "closed"
end

local function init(deps: Deps)
	local bots_dir = deps.state .. "/bots"
	local file_cache: { [string]: FileCache } = {}
	local inbox_pane: number? = nil
	local last_sig = ""
	local poll_timer: TimerHandle? = nil
	local debounce_timer: TimerHandle? = nil
	local last_refresh_at = 0

	local function stop_timers()
		if poll_timer then
			pcall(function()
				poll_timer:cancel()
			end)
			poll_timer = nil
		end
		if debounce_timer then
			pcall(function()
				debounce_timer:cancel()
			end)
			debounce_timer = nil
		end
	end

	local function find_inbox_pane(cx: WindowCx): number?
		if inbox_pane ~= nil then
			local ok, info = pcall(function()
				return cx.session:pane(inbox_pane)
			end)
			if ok and info then
				return inbox_pane
			end
			inbox_pane = nil
		end
		local ok, list = pcall(function()
			return cx.canvas:list()
		end)
		if ok and type(list) == "table" then
			for _, c in ipairs(list) do
				if c.owner == tern.plugin.id and c.title == TITLE then
					inbox_pane = c.pane
					return inbox_pane
				end
			end
		end
		return nil
	end

	local function load_pending(): { InboxItem }
		local items: { InboxItem } = {}
		local seen: { [string]: boolean } = {}
		if state == "" then
			file_cache = {}
			return items
		end
		local ok_list, entries = pcall(tern.fs.list, bots_dir)
		if not ok_list or type(entries) ~= "table" then
			file_cache = {}
			return items
		end

		for _, bot_name in ipairs(entries) do
			local path = bots_dir .. "/" .. bot_name .. "/inbox.jsonl"
			if tern.fs.exists(path) then
				seen[path] = true
				local ok_r, raw = pcall(tern.fs.read, path, MAX_BYTES)
				if ok_r and type(raw) == "string" then
					local complete = last_newline(raw)
					local head = complete > 0 and raw:sub(1, math.min(256, complete)) or ""
					local tail = complete > 0 and raw:sub(math.max(1, complete - 255), complete) or ""
					local cached = file_cache[path]

					if cached and complete == cached.len and head == cached.head and tail == cached.tail then
					elseif
						cached
						and complete > cached.len
						and cached.len > 0
						and raw:sub(1, math.min(256, cached.len)) == cached.head
						and raw:sub(math.max(1, cached.len - 255), cached.len) == cached.tail
					then
						parse_lines(raw:sub(cached.len + 1, complete), cached.by_id)
						cached.len = complete
						cached.head = head
						cached.tail = tail
					else
						local by_id: { [string]: any } = {}
						if complete > 0 then
							parse_lines(raw:sub(1, complete), by_id)
						end
						cached = { len = complete, head = head, tail = tail, by_id = by_id }
						file_cache[path] = cached
					end

					local source = (cached :: FileCache).by_id
					local overlay: { [string]: any }? = nil
					if complete < #raw then
						overlay = table.clone(source)
						parse_lines(raw:sub(complete + 1), overlay :: { [string]: any })
					end
					local map = overlay or source

					for _, rec in map do
						if
							type(rec) == "table"
							and rec.kind == "question"
							and rec.status == "pending"
							and type(rec.question) == "string"
							and rec.question ~= ""
						then
							local opts: { InboxOption } = {}
							if type(rec.options) == "table" then
								for _, o in ipairs(rec.options) do
									if type(o) == "table" and type(o.label) == "string" and o.label ~= "" then
										opts[#opts + 1] = {
											label = o.label,
											detail = type(o.detail) == "string" and o.detail or nil,
										}
									end
								end
							end
							local advice: InboxAdvice? = nil
							if
								type(rec.advice) == "table"
								and type(rec.advice.reason) == "string"
								and rec.advice.reason ~= ""
							then
								advice = {
									by = type(rec.advice.by) == "string" and rec.advice.by or nil,
									choice = type(rec.advice.choice) == "number" and rec.advice.choice or nil,
									label = type(rec.advice.label) == "string" and rec.advice.label or nil,
									reason = rec.advice.reason,
									ts = type(rec.advice.ts) == "string" and rec.advice.ts or nil,
								}
							end
							local created = type(rec.created) == "string" and rec.created or ""
							local ts = type(rec.ts) == "string" and rec.ts or created
							items[#items + 1] = {
								id = rec.id,
								bot = bot_name,
								ask = type(rec.ask) == "string" and rec.ask or nil,
								question = rec.question,
								context = type(rec.context) == "string" and rec.context or nil,
								options = opts,
								recommended = type(rec.recommended) == "number" and rec.recommended or nil,
								advice = advice,
								created = created,
								ts = ts,
							}
						end
					end
				end
			end
		end

		for path in file_cache do
			if not seen[path] then
				file_cache[path] = nil
			end
		end

		table.sort(items, function(a, b)
			if a.ts ~= b.ts then
				return a.ts > b.ts
			end
			if a.created ~= b.created then
				return a.created > b.created
			end
			if a.bot ~= b.bot then
				return a.bot < b.bot
			end
			return a.id < b.id
		end)

		return items
	end

	local function build_view(items: { InboxItem }, states: { [string]: "open" | "closed" | "unknown" }): Node
		local total = #items
		local count_label = total == 0 and "All clear"
			or (total == 1 and "1 pending" or (tostring(total) .. " pending"))
		local head = with(
			ui.row({
				with(
					ui.row({
						with(ui.text({ ui.span(TITLE, "strong") }), { role = "omp.inbox.title" }),
						ui.badge(count_label, total > 0 and "accent" or "muted"),
					}),
					{ role = "omp.inbox.head.left" }
				),
				ui.button("Refresh", { icon = "fetch", variant = "quiet", actions = { click = "refresh" } }),
			}),
			{ role = "omp.inbox.head" }
		)

		local body_nodes: { Node } = {}
		if total == 0 then
			body_nodes[#body_nodes + 1] = with(
				ui.col({
					with(ui.text({ ui.span("No pending questions", "strong") }), { role = "omp.inbox.empty.title" }),
					with(
						ui.text({
							ui.span("Pending questions from bots/*/inbox.jsonl appear here newest-first.", "muted"),
						}),
						{ role = "omp.inbox.empty.sub" }
					),
				}),
				{ role = "omp.inbox.empty" }
			)
		else
			local limit = math.min(total, MAX_ITEMS)
			for i = 1, limit do
				local item = items[i]
				local live = states[item.bot .. "\0" .. item.id] or "unknown"

				local meta_children: { Node } = {
					ui.node("col", { role = "omp.bot.mark.still/" .. item.bot }),
					with(ui.text({ ui.span(item.bot, "strong") }), { role = "omp.inbox.bot" }),
				}
				if item.ask == "approval" then
					meta_children[#meta_children + 1] = ui.badge("Approval", "warning")
				elseif item.ask == "decision" then
					meta_children[#meta_children + 1] = ui.badge("Decision", "muted")
				end
				if live == "open" then
					meta_children[#meta_children + 1] = ui.badge("open in chat", "accent")
				elseif live == "closed" then
					meta_children[#meta_children + 1] = ui.badge("card closed · reply in chat", "muted")
				end
				local ts_str = format_ts(item.ts ~= "" and item.ts or item.created)
				if ts_str ~= "" then
					meta_children[#meta_children + 1] =
						with(ui.text({ ui.span(ts_str, "dim mono") }), { role = "omp.inbox.ts" })
				end

				local card_children: { Node } = {
					with(ui.row(meta_children), { role = "omp.inbox.meta" }),
					with(ui.text(clip(item.question, 320)), { role = "omp.inbox.question" }),
				}

				if item.context and item.context ~= "" and norm_ws(item.context) ~= HARNESS_HINT then
					card_children[#card_children + 1] =
						with(ui.text({ ui.span(clip(item.context, 180), "muted") }), { role = "omp.inbox.context" })
				end

				if item.advice and item.advice.reason then
					local adv_prefix = item.advice.label and (item.advice.label .. " — ") or ""
					card_children[#card_children + 1] = with(
						ui.row({
							ui.badge("Goldfish", "muted"),
							with(
								ui.text({ ui.span(clip(adv_prefix .. item.advice.reason, 180), "muted") }),
								{ role = "omp.inbox.advice.text" }
							),
						}),
						{ role = "omp.inbox.advice" }
					)
				end

				if #item.options > 0 then
					local opt_spans: { Span } = {}
					local opt_limit = math.min(#item.options, 4)
					for idx = 1, opt_limit do
						if idx > 1 then
							opt_spans[#opt_spans + 1] = ui.span("  ·  ", "dim")
						end
						local opt = item.options[idx]
						local is_rec = item.recommended ~= nil and (idx - 1) == item.recommended
						if is_rec then
							opt_spans[#opt_spans + 1] = ui.span("★ " .. clip(opt.label, 48), "accent")
						else
							opt_spans[#opt_spans + 1] = ui.span(clip(opt.label, 48), "muted")
						end
					end
					if #item.options > opt_limit then
						opt_spans[#opt_spans + 1] =
							ui.span("  +" .. tostring(#item.options - opt_limit) .. " more", "dim")
					end
					card_children[#card_children + 1] = with(ui.text(opt_spans), { role = "omp.inbox.options" })
				end

				card_children[#card_children + 1] = with(
					ui.row({
						ui.button("Open chat", {
							variant = live == "open" and "primary" or "default",
							actions = { click = "open_bot=" .. item.bot },
						}),
					}),
					{ role = "omp.inbox.actions" }
				)

				body_nodes[#body_nodes + 1] = with(ui.col(card_children), {
					role = "omp.inbox.card",
				})
			end

			if total > MAX_ITEMS then
				body_nodes[#body_nodes + 1] = with(
					ui.text({
						ui.span("… " .. tostring(total - MAX_ITEMS) .. " older pending questions omitted", "muted"),
					}),
					{ role = "omp.inbox.more" }
				)
			end
		end

		return with(
			ui.col({
				head,
				with(ui.col(body_nodes), { role = "omp.inbox.body" }),
			}),
			{ role = "omp.inbox.root" }
		)
	end

	local function collect(cx: WindowCx): ({ InboxItem }, { [string]: "open" | "closed" | "unknown" }, string)
		local items = load_pending()
		local probes: { [string]: SurfaceProbe } = {}
		local states: { [string]: "open" | "closed" | "unknown" } = {}
		local sig_parts = { tostring(#items) }
		local limit = math.min(#items, MAX_ITEMS)
		for i = 1, limit do
			local item = items[i]
			if probes[item.bot] == nil then
				probes[item.bot] = probe_bot_surface(cx, item.bot, deps.state)
			end
			local st = classify_row(item, probes[item.bot])
			states[item.bot .. "\0" .. item.id] = st
			sig_parts[#sig_parts + 1] = item.bot
				.. ":"
				.. item.id
				.. ":"
				.. item.ts
				.. ":"
				.. st
				.. ":"
				.. (item.advice and item.advice.ts or "")
		end
		return items, states, table.concat(sig_parts, "|")
	end

	local schedule_poll: () -> ()

	local function refresh(cx: WindowCx, force: boolean?)
		local pane = find_inbox_pane(cx)
		if not pane then
			stop_timers()
			last_sig = ""
			return
		end
		last_refresh_at = tern.now()
		local items, states, sig = collect(cx)
		if force or sig ~= last_sig then
			last_sig = sig
			pcall(function()
				cx.canvas:set(pane, {
					title = TITLE,
					view = build_view(items, states),
				})
			end)
		end
		schedule_poll()
	end

	schedule_poll = function()
		if poll_timer then
			poll_timer:cancel()
			poll_timer = nil
		end
		poll_timer = tern.timer(POLL_MS, function(cx2)
			poll_timer = nil
			pcall(function()
				if cx2 and find_inbox_pane(cx2) then
					refresh(cx2, false)
				end
			end)
		end)
	end

	local function schedule_refresh(cx: WindowCx)
		if not find_inbox_pane(cx) then
			return
		end
		local elapsed = tern.now() - last_refresh_at
		if elapsed >= DEBOUNCE_MS then
			if debounce_timer then
				debounce_timer:cancel()
				debounce_timer = nil
			end
			refresh(cx, false)
			return
		end
		if debounce_timer then
			return
		end
		debounce_timer = tern.timer(math.max(1, math.ceil(DEBOUNCE_MS - elapsed)), function(cx2)
			debounce_timer = nil
			pcall(function()
				if cx2 then
					refresh(cx2, false)
				end
			end)
		end)
	end

	local function open_inbox(cx: WindowCx)
		local existing = find_inbox_pane(cx)
		if existing then
			refresh(cx, true)
			cx.layout:focus(existing)
			return
		end
		local items, states, sig = collect(cx)
		local pane, err = cx.canvas:open({
			title = TITLE,
			about = ABOUT,
			view = build_view(items, states),
			how = "tab",
			focus = true,
		})
		if not pane then
			cx:toast("error", "Could not open Ask Inbox", err)
			return
		end
		inbox_pane = pane
		last_sig = sig
		schedule_poll()
	end

	tern.command({
		id = "inbox",
		title = "Bots: Open inbox",
		icon = "bell",
		keys = { "ctrl+alt+q" },
		run = open_inbox,
	})
	tern.bind("ctrl+alt+q", "plugin.omp-bot.inbox")

	tern.on("canvas_action", function(ev: CanvasAction, cx: WindowCx)
		if ev.owner ~= tern.plugin.id then
			return nil
		end
		local pane = find_inbox_pane(cx)
		if pane ~= nil and ev.pane ~= pane then
			return nil
		end
		local bot_target = if ev.act == "open_bot"
				and type(ev.value) == "string"
				and ev.value ~= ""
			then ev.value
			else (type(ev.act) == "string" and ev.act:match("^open_bot=(.+)$") or nil)
		if bot_target and bot_target ~= "" then
			deps.focus_bot(cx, bot_target)
			return true
		elseif ev.act == "refresh" then
			refresh(cx, true)
			return true
		end
		return nil
	end)

	for _, event in ipairs({
		"focus",
		"tab_created",
		"tab_closed",
		"pane_created",
		"pane_closed",
		"agent_state",
		"agent_finished",
	}) do
		tern.on(event, function(ev, cx: WindowCx)
			if event == "pane_closed" and type(ev) == "table" and ev.pane == inbox_pane then
				inbox_pane = nil
				last_sig = ""
				stop_timers()
				return
			end
			schedule_refresh(cx)
		end)
	end

	tern.on("unload", function()
		stop_timers()
		inbox_pane = nil
		last_sig = ""
		file_cache = {}
	end)
end

return {
	init = init,
	local_sets = local_sets,
}
