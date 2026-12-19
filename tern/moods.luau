local SETTLE_MS = 8000
local ACTIVE: { [string]: boolean } = {
	thinking = true,
	streaming = true,
	working = true,
	searching = true,
	writing = true,
	sending = true,
	pending = true,
	stumbled = true,
	blocked = true,
}
local KNOWN: { [string]: boolean } = {
	finished = true,
	failed = true,
	idle = true,
	sleepy = true,
	["poke-spin"] = true,
	["poke-bounce"] = true,
	["poke-nod"] = true,
}
for mood in ACTIVE do
	KNOWN[mood] = true
end
local LOUD: { [string]: boolean } = { blocked = true, failed = true }
local GATED: { [string]: boolean } = { idle = true, sleepy = true, greet = true, react = true }
local SHOTS: { [string]: string } = { greet = "poke-spin", react = "poke-bounce" }
local PROGRAMS: { [string]: string } = { pending = "waiting", stumbled = "failed", sleepy = "settle" }
local ROWS = 3
local FIDGETS = { "poke-nod", "poke-bounce" }
local PERIODS = { 17, 23, 29 }
local BREATH_S = 4.6
local MARKS = ":is(#tabbar, #sidebar, #banners) .tn-dk-c"
local ROOT = ":root:not(#bot):not(#mk):not(#mk3):not(#mk4) "
local STILL = ":root.sf-still:not(#bot):not(#mk):not(#mk3):not(#mk4) "
local CALM = ":root:not(#bot):not(#mk):not(#mk3):not(#mk4):not(#mk5) "
local FALLBACK = ":root:not(#bot):not(#mk):not(#mk3) "
local FALLBACK_STILL = ":root.sf-still:not(#bot):not(#mk):not(#mk3) "
local QUIET = ":not([data-st='working']):not([data-st='waiting']):not([data-st='failed'])"
local CALM_ENV = tern.getenv("OMP_BOT_STILL")
local STILL_ON = CALM_ENV ~= nil and CALM_ENV ~= "" and CALM_ENV ~= "0"

type Mind = {
	base: string,
	since: number,
	anim_since: number,
	ends: number?,
	shot: string?,
	shot_at: number,
	shot_ends: number,
	bridged: boolean,
	shape: string,
}
type Phase = { mood: string, at: number }
type Deps = { hash: (string) -> number, manifest: (string) -> any, epoch: number }

local deps: Deps
local minds: { [string]: Mind } = {}
local sheets: { [string]: string } = {}
local made: { [string]: { [string]: boolean } } = {}
local extra: { [string]: { string } } = {}
local cache: { [string]: { key: string, flip: boolean, at: number, idle: string?, text: { string } } } = {}

local function num(n: number): string
	return string.format("%.6g", n)
end

local function sheet(file: string): string
	if not sheets[file] then
		sheets[file] = tern.fs.read(tern.plugin.dir .. "/marks/" .. file)
	end
	return sheets[file]
end

local bodies: { [string]: string | false } = {}

local function body(shape: string, name: string): string?
	local file = shape .. ".split.css"
	local id = file .. " " .. name
	if bodies[id] == nil then
		local text = sheet(file)
		local needle = "@keyframes " .. name
		local found: string | false = false
		local s, e = text:find(needle, 1, true)
		while s do
			local kf = text:match("^%b{}", e + 1)
			if kf then
				found = kf
				break
			end
			s, e = text:find(needle, s + 1, true)
		end
		bodies[id] = found
	end
	return bodies[id] or nil
end

local function whole(raw: string): string
	local rows = 0
	for k, n in raw:gmatch('%.(%d+)%.svgz"%);background%-size:[%d.]+em (%d+)em') do
		rows = math.max(rows, (tonumber(k) :: number) * ROWS + (tonumber(n) :: number))
	end
	if rows == 0 then
		return raw
	end
	return (
		raw:gsub(
			'url%("([^"]-)%.(%d+)%.svgz"%);background%-size:([%d.]+)em %d+em;background%-position:(%-?[%d.]+)em (%-?[%d.]+)em',
			function(file, k, cols, x, y)
				return 'url("'
					.. file
					.. '.svgz");background-size:'
					.. cols
					.. "em "
					.. rows
					.. "em;background-position:"
					.. x
					.. "em "
					.. num((tonumber(y) :: number) - (tonumber(k) :: number) * ROWS)
					.. "em"
			end
		)
	)
end

local dirty: { [string]: boolean } = {}

local function add(shape: string, name: string, text: string)
	made[shape] = made[shape] or {}
	if made[shape][name] then
		return
	end
	made[shape][name] = true
	extra[shape] = extra[shape] or {}
	table.insert(extra[shape], text)
	dirty[shape] = true
end

local function flush()
	for shape in dirty do
		tern.css("moods-" .. shape, table.concat(extra[shape], "\n"))
	end
	dirty = {}
end

local function keyframes(shape: string, id: string, kf: string, flip: boolean): string
	add(shape, id, "@keyframes " .. id .. kf)
	add(shape, id .. "-b", "@keyframes " .. id .. "-b" .. kf)
	return flip and id .. "-b" or id
end

local function twin(shape: string, name: string, flip: boolean): string
	if not flip then
		return name
	end
	local raw = body(shape, name)
	if raw then
		add(shape, name .. "-b", "@keyframes " .. name .. "-b" .. raw)
	end
	return name .. "-b"
end

local function seconds(manifest: any, keys: { string }): number
	local total = 0
	for _, key in ipairs(keys) do
		total += manifest.segments[key].frames / manifest.fps
	end
	return total
end

local function visual(mood: string): string
	return mood == "thinking" and "working" or mood
end

local function mind(name: string, now: number, shape: string): Mind
	local m = minds[name]
	if not m then
		m = {
			base = "idle",
			since = now,
			anim_since = now,
			ends = nil,
			shot = nil,
			shot_at = 0,
			shot_ends = 0,
			bridged = false,
			shape = shape,
		}
		minds[name] = m
	end
	m.shape = shape
	return m
end

local function base_of(m: Mind, now: number): string
	if m.ends and now >= m.ends then
		return "idle"
	end
	return m.base
end

local function shoot(m: Mind, shot: string, shape: string, now: number)
	local manifest = deps.manifest(shape)
	local prog = manifest.programs[SHOTS[shot]]
	m.shot = shot
	m.shot_at = now
	m.shot_ends = now + (prog and seconds(manifest, prog.intro) or 0) * 1000
end

local function set(name: string, mood: string, shape: string, now: number, bridged: boolean, ends: number?): boolean
	if not KNOWN[mood] then
		return false
	end
	local m = mind(name, now, shape)
	m.bridged = m.bridged or bridged
	if m.base == mood and m.ends == ends then
		return false
	end
	if ACTIVE[mood] and mood ~= "blocked" and not ACTIVE[base_of(m, now)] then
		shoot(m, "react", shape, now)
	end
	local same_visual = visual(m.base) == visual(mood) and m.ends == ends
	m.base = mood
	m.since = now
	if not same_visual then
		m.anim_since = now
	end
	m.ends = ends
	return true
end

local function hear(name: string, path: string, shape: string, now: number): boolean
	if path == "" or not tern.fs.exists(path) then
		return false
	end
	local ok, raw = pcall(tern.fs.read, path, 64)
	if not ok or type(raw) ~= "string" then
		return false
	end
	local mood = raw:match("^%s*([%w%-]+)")
	return mood ~= nil and set(name, mood, shape, now, true, nil)
end

local function finish(name: string, result: string, shape: string, now: number): boolean
	local m = mind(name, now, shape)
	if m.bridged then
		return false
	end
	local mood = result == "done" and "finished" or result == "failed" and "failed" or nil
	if not mood then
		return false
	end
	local manifest = deps.manifest(shape)
	local prog = manifest.programs[mood]
	return set(
		name,
		mood,
		shape,
		now,
		false,
		now + math.max(SETTLE_MS, (prog and seconds(manifest, prog.intro) or 0) * 1000)
	)
end

local function greet(name: string, shape: string, now: number): boolean
	local m = mind(name, now, shape)
	if ACTIVE[base_of(m, now)] or LOUD[base_of(m, now)] or (m.shot and now < m.shot_ends) then
		return false
	end
	shoot(m, "greet", shape, now)
	return true
end

local function phases(name: string, now: number): { Phase }
	local m = minds[name]
	if not m then
		return { { mood = "idle", at = deps.epoch } }
	end
	local base = base_of(m, now)
	local list: { Phase } = {}
	local shot = m.shot and now < m.shot_ends and not LOUD[base]
	if shot then
		list[1] = { mood = m.shot :: string, at = m.shot_at }
	end
	if base == "idle" and m.ends then
		list[#list + 1] = { mood = "idle", at = math.max(m.ends, shot and m.shot_ends or 0) }
		return list
	end
	list[#list + 1] = { mood = base, at = shot and m.shot_ends or math.max(m.anim_since, m.shot_ends) }
	if m.ends then
		list[#list + 1] = { mood = "idle", at = m.ends }
	end
	return list
end

local function effective(name: string, now: number): (string, number)
	local list = phases(name, now)
	return list[1].mood, list[1].at
end

local function fidget(name: string): (string, number, number)
	local h = deps.hash(name .. ":fidget")
	local clip = FIDGETS[h % #FIDGETS + 1]
	local period = PERIODS[(h // 7) % #PERIODS + 1]
	return clip, period, ((h // 97) % (period * 1000)) / 1000
end

local function variant(name: string, manifest: any): string
	local chain = manifest.chains and manifest.chains.working or { "Working_A" }
	return chain[deps.hash(name .. ":work") % #chain + 1]
end

local function fidget_next(name: string, shape: string, after: number): (number, number, any)
	local manifest = deps.manifest(shape)
	local clip, period, offset = fidget(name)
	local seg = manifest.segments[clip .. ":intro"]
	if not seg then
		return after, 0, nil
	end
	local d = seg.frames / manifest.fps
	local lead = period - d - offset
	local k = math.ceil(((after - deps.epoch) / 1000 - lead) / period)
	return deps.epoch + (k * period + lead) * 1000, d, seg
end

local function next_change(now: number): number?
	local soon: number? = nil
	for _, m in minds do
		for _, t in ipairs({ m.shot_ends, m.ends or 0 }) do
			if t > now and (soon == nil or t < soon) then
				soon = t
			end
		end
	end
	return soon
end

local function fidget_loop(shape: string, clip: string, period: number, flip: boolean): string?
	local manifest = deps.manifest(shape)
	local seg = manifest.segments[clip .. ":intro"]
	local raw = seg and body(shape, seg.name)
	if not (seg and raw) then
		return nil
	end
	local d = seg.frames / manifest.fps
	local stops = {}
	for pct, decl in raw:gmatch("([%d%.]+)%%%s*(%b{})") do
		local p = tonumber(pct)
		if p and p < 100 then
			stops[#stops + 1] = num(p * d / period) .. "%" .. decl
		end
	end
	if #stops == 0 then
		return nil
	end
	local rest = '{background-image:url("marks/'
		.. shape
		.. '/rest.svgz");background-size:1em 1em;background-position:0em 0em;animation-timing-function:step-end}'
	stops[#stops + 1] = num(100 * d / period) .. "%" .. rest
	stops[#stops + 1] = "100%" .. rest
	return keyframes(
		shape,
		"omp-bot-fidget-" .. shape .. "-" .. clip .. "-" .. tostring(period),
		"{" .. table.concat(stops) .. "}",
		flip
	)
end

local function breath(shape: string, flip: boolean): string?
	local manifest = deps.manifest(shape)
	local seg = manifest.segments["settle:loop"]
	local raw = seg and body(shape, seg.name)
	local image = raw and raw:match('url%("([^"]+)"%)')
	if not image then
		return nil
	end
	local frame = 'background-image:url("' .. image .. '");animation-timing-function:ease-in-out;'
	return keyframes(
		shape,
		"omp-bot-breathe-" .. shape,
		"{0%,100%{"
			.. frame
			.. "background-size:1em 1em;background-position:0em 0em}50%{"
			.. frame
			.. "background-size:1.05em 0.93em;background-position:-0.025em 0.07em}}",
		flip
	)
end

local function program(manifest: any, mood: string, name: string): ({ string }?, { string }?)
	if mood == "working" or mood == "thinking" then
		local v = variant(name, manifest)
		return manifest.segments["rest>" .. v] and { "rest>" .. v } or {}, { v }
	elseif mood == "streaming" then
		return manifest.segments["rest>Streaming_A"] and { "rest>Streaming_A" } or {}, { "Streaming_A" }
	end
	local prog = manifest.programs[SHOTS[mood] or PROGRAMS[mood] or mood]
	if not prog then
		return nil, nil
	end
	return prog.intro, prog.loop
end

local function phase_anims(
	shape: string,
	name: string,
	mood: string,
	start: number,
	last: boolean,
	now: number,
	flip: boolean
): { string }
	local manifest = deps.manifest(shape)
	local out = {}
	if mood == "idle" then
		local clip, period, offset = fidget(name)
		local id = fidget_loop(shape, clip, period, flip)
		if id then
			local seg = manifest.segments[clip .. ":intro"]
			local d = seg.frames / manifest.fps
			local lead = period - d - offset
			local delay: number
			if start > 0 then
				local at = fidget_next(name, shape, now + start * 1000)
				delay = (at - now) / 1000
			else
				delay = -(((now - deps.epoch) / 1000 - lead) % period)
			end
			out[1] = id .. " " .. num(period) .. "s linear " .. num(delay) .. "s infinite"
		end
		return out
	end
	local intro, loop
	if mood == "sleepy" then
		intro, loop = manifest.programs.settle and manifest.programs.settle.intro or {}, {}
	else
		intro, loop = program(manifest, mood, name)
		if not (intro and loop) then
			return out
		end
	end
	local at = start
	for _, key in ipairs(intro :: { string }) do
		local seg = manifest.segments[key]
		local d = seg.frames / manifest.fps
		out[#out + 1] = twin(shape, seg.name, flip) .. " " .. num(d) .. "s linear " .. num(at) .. "s 1 forwards"
		at += d
	end
	if mood == "sleepy" then
		local id = breath(shape, flip)
		if id and last then
			out[#out + 1] = id .. " " .. num(BREATH_S) .. "s ease-in-out " .. num(at) .. "s infinite"
		end
	elseif last then
		for _, key in ipairs(loop :: { string }) do
			local seg = manifest.segments[key]
			out[#out + 1] = twin(shape, seg.name, flip)
				.. " "
				.. num(seg.frames / manifest.fps)
				.. "s linear "
				.. num(at)
				.. "s infinite forwards"
		end
	end
	return out
end

local function frame(shape: string, key: string, at: number): string?
	local manifest = deps.manifest(shape)
	local seg = manifest.segments[key]
	local raw = seg and body(shape, seg.name)
	if not raw then
		return nil
	end
	local image = raw:match('url%("([^"]+)"%)')
	local size = raw:match("background%-size:([^;}]+)")
	local cols = tonumber((size or ""):match("^([%d.]+)em")) or 1
	if not (image and size) then
		return nil
	end
	local k = math.floor(at * (seg.frames - 1) + 0.5)
	local row = k // cols
	local base = raw:match('url%("([^"]-)%.%d+%.svgz"%)')
	if base then
		image = base .. "." .. (row // ROWS) .. ".svgz"
		size = raw:match('url%("' .. (image:gsub("%p", "%%%0")) .. '"%);background%-size:([^;}]+)')
		if not size then
			return nil
		end
		row %= ROWS
	end
	return 'background-image: url("'
		.. image
		.. '"); background-size: '
		.. size
		.. "; background-position: "
		.. num(-(k % cols))
		.. "em "
		.. num(-row)
		.. "em;"
end

local function pose(shape: string, mood: string, name: string): string
	local manifest = deps.manifest(shape)
	local got: string? = nil
	if mood == "sleepy" then
		got = frame(shape, "settle:intro", 0.5)
	elseif mood ~= "idle" and mood ~= "greet" and mood ~= "react" then
		local intro, loop = program(manifest, mood, name)
		local first = loop and loop[1] and manifest.segments[loop[1]]
		if first and first.frames > 1 then
			got = frame(shape, loop[1], 0)
		elseif intro and intro[#intro] then
			got = frame(shape, intro[#intro], 0.5)
		end
	end
	return got
		or (
			'background-image: url("marks/'
			.. shape
			.. '/rest.svgz"); background-size: 1em 1em; background-position: 0 0;'
		)
end

local function build(name: string, shape: string, card: string, list: { Phase }, now: number, flip: boolean): { string }
	local anims = {}
	for i, phase in ipairs(list) do
		local part = phase_anims(shape, name, phase.mood, (phase.at - now) / 1000, i == #list, now, flip)
		table.move(part, 1, #part, #anims + 1, anims)
	end
	if #anims == 0 then
		return {}
	end
	local gated = true
	for _, phase in ipairs(list) do
		gated = gated and GATED[phase.mood] == true
	end
	local marks = MARKS .. card .. (gated and QUIET or "") .. "::before"
	local fixed = "animation: none; " .. pose(shape, list[#list].mood, name)
	return {
		ROOT
			.. marks
			.. " { "
			.. (STILL_ON and fixed or ("animation: " .. table.concat(anims, ", ") .. "; animation-play-state: running;"))
			.. " }",
		STILL .. marks .. " { " .. fixed .. " }",
		"@media (prefers-reduced-motion: reduce) { " .. CALM .. marks .. " { " .. fixed .. " } }",
	}
end

local function fallback(shape: string, card: string, flip: boolean, now: number): { string }
	local manifest = deps.manifest(shape)
	local rules = {}
	local seg = manifest.segments["blocked:after"]
	if seg then
		local period = seg.frames / manifest.fps
		local sel = MARKS .. card .. "[data-st='waiting']::before"
		local fixed = "animation: none; " .. pose(shape, "blocked", "")
		local moving = "animation: "
			.. twin(shape, seg.name, flip)
			.. " "
			.. num(period)
			.. "s linear "
			.. num(-(((now - deps.epoch) / 1000) % period))
			.. "s infinite; animation-play-state: running;"
		rules[#rules + 1] = FALLBACK .. sel .. " { " .. (STILL_ON and fixed or moving) .. " }"
		rules[#rules + 1] = FALLBACK_STILL .. sel .. " { " .. fixed .. " }"
		rules[#rules + 1] = "@media (prefers-reduced-motion: reduce) { " .. FALLBACK .. sel .. " { " .. fixed .. " } }"
	end
	for _, at in ipairs({ { "failed", "failed" }, { "done", "finished" } }) do
		rules[#rules + 1] = FALLBACK
			.. MARKS
			.. card
			.. "[data-st='"
			.. at[1]
			.. "']::before { animation: none; "
			.. pose(shape, at[2], "")
			.. " }"
	end
	return rules
end

local function rules(name: string, shape: string, card: string, now: number, resync: boolean): { string }
	local list = phases(name, now)
	local key = { shape }
	for _, phase in ipairs(list) do
		key[#key + 1] = visual(phase.mood) .. "@" .. num(phase.at)
	end
	local was = cache[card]
	if was and not resync and was.key == table.concat(key, "|") then
		return was.text
	end
	local flip = not (was and was.flip)
	local text = fallback(shape, card, flip, now)
	local own = build(name, shape, card, list, now, flip)
	table.move(own, 1, #own, #text + 1, text)
	local idle = (not STILL_ON) and phase_anims(shape, name, "idle", 0, true, now, flip)[1] or nil
	cache[card] = { key = table.concat(key, "|"), flip = flip, at = now, idle = idle, text = text }
	return text
end

local function forget(card: string)
	cache[card] = nil
end

local function idle(card: string): string?
	return cache[card] and cache[card].idle
end

local function stamp(card: string): (boolean, number)
	local got = cache[card]
	return got ~= nil and got.flip, got and got.at or deps.epoch
end

local function asleep(shape: string, at: number): string?
	local id = breath(shape, false)
	return id and (id .. " " .. num(BREATH_S) .. "s ease-in-out " .. num(at) .. "s infinite")
end

local function working(name: string, shape: string, flip: boolean): (string?, number)
	local manifest = deps.manifest(shape)
	local seg = manifest.segments[variant(name, manifest)]
	if not seg then
		return nil, 0
	end
	return twin(shape, seg.name, flip), seg.frames / manifest.fps
end

local function snapshot(now: number): { [string]: any }
	local out = {}
	for name, m in minds do
		local mood, since = effective(name, now)
		local clip, period, offset = fidget(name)
		out[name] = {
			mood = mood,
			at = since,
			since = m.since,
			base = base_of(m, now),
			bridged = m.bridged,
			fidget = { clip = clip, period = period, offset = offset },
			working = variant(name, deps.manifest(m.shape)),
		}
	end
	return out
end

local function init(d: Deps)
	deps = d
end

local function still(): boolean
	return STILL_ON
end

return {
	init = init,
	hear = hear,
	finish = finish,
	greet = greet,
	next_change = next_change,
	rules = rules,
	forget = forget,
	snapshot = snapshot,
	still = still,
	flush = flush,
	frame = frame,
	body = body,
	whole = whole,
	idle = idle,
	stamp = stamp,
	asleep = asleep,
	variant = variant,
	working = working,
	programs = PROGRAMS,
}
