local ROOT = tern.plugin.dir .. "/.."
local STATE = tern.getenv("OMP_BOT_STATE")
	or ((tern.getenv("XDG_STATE_HOME") or ((tern.getenv("HOME") or "") .. "/.local/state")) .. "/omp-bot")
local ROSTER = STATE .. "/bots.json"
local SWARM = STATE .. "/bots/Robert/swarm-status.json"
local SERVED = (tern.getenv("XDG_RUNTIME_DIR") or "/tmp") .. "/omp-bot"
local TINTS = { "purple", "teal", "orange", "pink", "blue", "green", "yellow", "red" }
local avatar_cache: any = nil
local function get_avatar(): any
	if avatar_cache == nil then
		avatar_cache = tern.json.decode(tern.fs.read(tern.plugin.dir .. "/avatars.json"))
	end
	return avatar_cache
end
local PARTS = { "shape", "tint", "shading" }
local LOOKS_PATH = (tern.getenv("XDG_CONFIG_HOME") or ((tern.getenv("HOME") or "") .. "/.config"))
	.. "/omp-bot/looks.json"
local LOOK_ZOOM = "200.124%"
local LOOK_EDGE =
	"drop-shadow(0.75px 0 0 rgba(30, 34, 43, 0.85)) drop-shadow(-0.75px 0 0 rgba(30, 34, 43, 0.85)) drop-shadow(0 0.75px 0 rgba(30, 34, 43, 0.85)) drop-shadow(0 -0.75px 0 rgba(30, 34, 43, 0.85))"
local EDGE_DARK =
	"drop-shadow(0.75px 0 0 rgba(242, 243, 245, 0.65)) drop-shadow(-0.75px 0 0 rgba(242, 243, 245, 0.65)) drop-shadow(0 0.75px 0 rgba(242, 243, 245, 0.65)) drop-shadow(0 -0.75px 0 rgba(242, 243, 245, 0.65))"
local NO_EDGE = "drop-shadow(0 0 0 transparent)"
local deck_cache: string? = nil
local side_cache: string? = nil
local function get_deck(): string
	if deck_cache == nil then
		deck_cache = tern.fs.read(tern.plugin.dir .. "/deck.css")
	end
	return deck_cache :: string
end
local function get_side(): string
	if side_cache == nil then
		side_cache = tern.fs.read(tern.plugin.dir .. "/side.css")
	end
	return side_cache :: string
end
local HOST = tern.context == "host"
local UI = tern.ui
local inbox = require("./inbox")
local moods = require("./moods")

local function mul32(a: number, b: number): number
	return ((a % 65536) * b + (((a // 65536) * (b % 65536)) % 65536) * 65536) % 4294967296
end

local function fnv(text: string): number
	local h = 0x811c9dc5
	for i = 1, #text do
		h = mul32(bit32.bxor(h, string.byte(text, i)), 0x01000193)
	end
	return h
end

local function mix(text: string): number
	local h = fnv(text)
	h = mul32(bit32.bxor(h, bit32.rshift(h, 16)), 0x045d9f3b)
	h = mul32(bit32.bxor(h, bit32.rshift(h, 13)), 0xc2b2ae35)
	return bit32.bxor(h, bit32.rshift(h, 16))
end

type Hue = { bubble: { string }, primary: { string }, text: { string } }

local HUES: { [string]: Hue } = {
	red = { bubble = { "#c82532", "#cf2b35" }, primary = { "#e72e3b", "#cf2b35" }, text = { "#cd2834", "#ff6463" } },
	orange = { bubble = { "#d2550a", "#cd5309" }, primary = { "#ee620d", "#cd5309" }, text = { "#c14c00", "#fe6600" } },
	yellow = { bubble = { "#c2730b", "#c8770c" }, primary = { "#da830e", "#c8770c" }, text = { "#aa6300", "#e28600" } },
	green = { bubble = { "#0d9655", "#0e9f5a" }, primary = { "#10ab61", "#0e9f5a" }, text = { "#00854a", "#00ba69" } },
	cyan = { bubble = { "#0d9381", "#0e9886" }, primary = { "#10a693", "#0e9886" }, text = { "#008273", "#00b7a2" } },
	blue = { bubble = { "#126fd4", "#116dd2" }, primary = { "#1680f3", "#116dd2" }, text = { "#0b6dd3", "#4d9bff" } },
	violet = { bubble = { "#7442d1", "#7845d7" }, primary = { "#8351e4", "#7845d7" }, text = { "#7547d0", "#a582ff" } },
	magenta = { bubble = { "#c82779", "#cf297e" }, primary = { "#e52f8b", "#cf297e" }, text = { "#c62378", "#ff55a4" } },
}

local function tint(bot: Bot): Hue
	local t = type(bot.tint) == "string" and bot.tint or ""
	if t:match("^#%x%x%x%x%x%x$") then
		local c = { t, t }
		return { bubble = c, primary = c, text = c }
	end
	if not get_avatar().tints[t] then
		print(
			"omp bots: "
				.. bot.name
				.. " has no colour "
				.. tostring(bot.tint)
				.. ", so it is drawn in "
				.. get_avatar().fallback.tint
		)
		t = get_avatar().fallback.tint
	end
	return HUES[get_avatar().tints[t]]
end

local function look(bot: Bot): { shape: string, ink: { light: string, dark: string }, shaded: boolean }
	local own = type(bot.avatar) == "table" and bot.avatar or {}
	local shape = own.shape
	if shape ~= nil and not get_avatar().marks[shape] then
		print("omp bots: " .. bot.name .. "'s avatar has no shape " .. tostring(shape))
		shape = nil
	end
	local c = tint(bot).bubble
	return {
		shape = shape or get_avatar().shapes[mix(bot.name) % #get_avatar().shapes + 1],
		ink = { light = c[1], dark = c[2] },
		shaded = own.shading == true,
	}
end

local function num(n: number): string
	return string.format("%.6g", n)
end

local layers: { [string]: { { tail: string, tone: boolean } } } = {}

local function paths(frame: string, ink: string, tone: string?): string
	local tails = layers[frame]
	if not tails then
		tails = {}
		for layer in string.gmatch(frame, "[^;]+") do
			local op, body = string.match(layer, "^([^~]*)~(.*)$")
			local d = {}
			for ring in string.gmatch(body :: string, "[^|]+") do
				local x, y, rest = string.match(ring, "^(%S+) (%S+) ?(.*)$")
				d[#d + 1] = "M" .. x .. " " .. y .. (rest ~= "" and ("l" .. rest) or "") .. "z"
			end
			local toned = op == "*"
			tails[#tails + 1] = {
				tone = toned,
				tail = "' fill-rule='evenodd'"
					.. ((op ~= "" and not toned) and (" fill-opacity='" .. op .. "'") or "")
					.. " d='"
					.. table.concat(d)
					.. "'/>",
			}
		end
		layers[frame] = tails
	end
	local out = {}
	for i, layer in ipairs(tails) do
		out[i] = "<path fill='" .. (layer.tone and tone or ink) .. layer.tail
	end
	return table.concat(out)
end

local ESCAPE = { ["%"] = "%25", ["<"] = "%3C", [">"] = "%3E", ["#"] = "%23" }

local function url(svg: string): string
	return 'url("data:image/svg+xml,' .. svg:gsub("[%%<>#]", ESCAPE) .. '")'
end

local function read_looks(): { default: string?, bots: { [string]: string } }?
	if not tern.fs.exists(LOOKS_PATH) then
		return nil
	end
	local ok, looks = pcall(function()
		return tern.json.decode(tern.fs.read(LOOKS_PATH))
	end)
	if not ok or type(looks) ~= "table" then
		print("omp bots: " .. LOOKS_PATH .. " is not a JSON object")
		return nil
	end
	return {
		default = type(looks.default) == "string" and looks.default or nil,
		bots = type(looks.bots) == "table" and looks.bots or {},
	}
end

local LOOKS = read_looks()
local images: { [string]: number | false } = {}
local image_urls: { string } = {}

local function image(path: any): string?
	if type(path) ~= "string" then
		return nil
	end
	if images[path] == nil then
		local ok, svg = pcall(tern.fs.read, path)
		if ok then
			image_urls[#image_urls + 1] = 'url("data:image/svg+xml;base64,' .. tern.base64.encode(svg) .. '")'
			images[path] = #image_urls
		else
			print("omp bots: cannot read look " .. path)
			images[path] = false
		end
	end
	local n = images[path]
	return n and ("var(--omp-look-" .. n .. ")") or nil
end

local function look_image(name: string): string?
	if not LOOKS then
		return nil
	end
	return image(LOOKS.bots[name]) or image(LOOKS.default)
end

local function default_image(): string?
	return LOOKS and image(LOOKS.default)
end

if LOOKS then
	image(LOOKS.default)
	for _, path in LOOKS.bots do
		image(path)
	end
	if not HOST then
		local vars = {}
		for n, u in ipairs(image_urls) do
			vars[#vars + 1] = "--omp-look-" .. n .. ": " .. u .. ";"
		end
		tern.css(
			"looks",
			":root { "
				.. table.concat(vars, " ")
				.. " }\n:root:not([data-theme='dark']) { --omp-look-edge: "
				.. LOOK_EDGE
				.. "; }"
		)
	end
end

local function placed(
	frame: string,
	ink: string,
	tone: string,
	units: number,
	q: number,
	size: number,
	defs: string?
): string
	local canvas = size * 0.92 / 0.6
	local pitch = math.ceil(canvas)
	if (pitch - size) % 2 == 1 then
		pitch += 1
	end
	local offset = num((pitch - canvas) / 2)
	local p = num(pitch)
	return url(
		"<svg xmlns='http://www.w3.org/2000/svg' width='"
			.. p
			.. "' height='"
			.. p
			.. "' viewBox='0 0 "
			.. p
			.. " "
			.. p
			.. "'>"
			.. (defs or "")
			.. "<g transform='translate("
			.. offset
			.. " "
			.. offset
			.. ") scale("
			.. num(canvas / (units * q))
			.. ")'>"
			.. paths(frame, ink, tone)
			.. "</g></svg>"
	)
end

local function rgb(hex: string): { number }
	return { tonumber(hex:sub(2, 3), 16) / 255, tonumber(hex:sub(4, 5), 16) / 255, tonumber(hex:sub(6, 7), 16) / 255 }
end

local function toward(hex: string, to: number, t: number): string
	local out = "#"
	for _, c in ipairs(rgb(hex)) do
		out ..= string.format("%02x", math.floor((c + (to - c) * t) * 255 + 0.5))
	end
	return out
end

local function second(): string
	return "#ffffff"
end

local function gradient(id: string, ink: string): string
	return "<linearGradient id='"
		.. id
		.. "' x1='0' y1='0' x2='1' y2='1'><stop offset='0' stop-color='"
		.. toward(ink, 1, 0.3)
		.. "'/><stop offset='0.55' stop-color='"
		.. ink
		.. "'/><stop offset='1' stop-color='"
		.. toward(ink, 0, 0.2)
		.. "'/></linearGradient>"
end

local function painted(ink: string, shaded: boolean): (string, string, string)
	if not shaded then
		return ink, second(), ""
	end
	return "url(#s)", "url(#t)", "<defs>" .. gradient("s", ink) .. gradient("t", second()) .. "</defs>"
end

local SHADE =
	"box-shadow: inset 0.29em 0.25em 0.25em -0.07em rgba(255, 255, 255, 0.3), inset 0 0 0 0.72em rgba(255, 255, 255, 0.12) !important; "

local function tinted(ink: string, shaded: boolean, tone: string?): string
	local gain = shaded and 1.2 or 0
	local rows = {}
	local far = rgb(tone or ink)
	for i, c in ipairs(rgb(ink)) do
		local d = tone and far[i] - c or 0
		rows[#rows + 1] = num(gain - d) .. " 0 " .. num(d) .. " 0 " .. num(c - gain * 0.15)
	end
	rows[#rows + 1] = shaded and "0 0 0 1.667 -0.667" or "0 0 0 1 0"
	return "filter: color-matrix("
		.. table.concat(rows, " ")
		.. ") var(--mk-edge, "
		.. NO_EDGE
		.. ") !important; "
		.. (shaded and SHADE or "")
end

local function still(mark: any, ink: string, shaded: boolean?): string
	local b = mark.still.box
	local fill, tone, defs = painted(ink, shaded == true)
	return url(
		"<svg xmlns='http://www.w3.org/2000/svg' width='64' height='64' viewBox='"
			.. num(b[1])
			.. " "
			.. num(b[2])
			.. " "
			.. num(b[3])
			.. " "
			.. num(b[4])
			.. "'>"
			.. defs
			.. "<g transform='scale("
			.. num(1 / mark.q)
			.. ")'>"
			.. paths(mark.still.frame, fill, tone)
			.. "</g></svg>"
	)
end

local function face(bot: Bot, theme: string): string
	local got = look(bot)
	return still(get_avatar().marks[got.shape], (got.ink :: any)[theme], got.shaded)
end

local function hero(bot: Bot, theme: string): string
	local got = look(bot)
	local mark = get_avatar().marks[got.shape]
	local fill, tone, defs = painted((got.ink :: any)[theme], got.shaded)
	return placed(mark.hero.frame, fill, tone, mark.hero.canvas, mark.q, 72, defs)
end

local function quote(s: string): string
	return "'" .. s:gsub("'", "'\\''") .. "'"
end

local roster_raw = ""
local roster_cache: { Bot } = {}

local function roster(): { Bot }
	local path = tern.fs.exists(ROSTER) and ROSTER or ROOT .. "/bots.json"
	local raw = tern.fs.read(path)
	if raw ~= roster_raw then
		roster_raw = raw
		roster_cache = tern.json.decode(raw)
	end
	return roster_cache
end

local function owner_file(name: string): string
	return STATE .. "/bots/" .. name .. "/owner"
end

local function owner_id(name: string): number?
	local path = owner_file(name)
	if tern.fs.exists(path) then
		return tonumber((tern.fs.read(path):match("^%s*(%d+)")))
	end
	return nil
end

local function pair(p: { string }): string
	return "light-dark(" .. p[1] .. ", " .. p[2] .. ")"
end

local function lum(hex: string): number
	local l = 0
	for i, w in ipairs({ 0.2126, 0.7152, 0.0722 }) do
		local c = tonumber(hex:sub(2 * i, 2 * i + 1), 16) / 255
		l += w * (if c <= 0.04045 then c / 12.92 else ((c + 0.055) / 1.055) ^ 2.4)
	end
	return l
end

local function ink(hex: string): string
	return if lum(hex) > 0.3 then "#1c1c1e" else "#ffffff"
end

local function ratio(a: string, b: string): number
	local x, y = lum(a), lum(b)
	return (math.max(x, y) + 0.05) / (math.min(x, y) + 0.05)
end

local function edge_of(ink: string, dark: boolean): string?
	if ratio(ink, if dark then "#15171c" else "#f8f9fa") < 3 then
		return if dark then EDGE_DARK else LOOK_EDGE
	end
	return nil
end

local function legible(hex: string, under: string, to: number): string
	for step = 0, 20 do
		local c = toward(hex, to, step / 20)
		if ratio(c, under) >= 4.5 then
			return c
		end
	end
	return toward(hex, to, 1)
end

local function on(p: { string }): string
	return "light-dark(" .. ink(p[1]) .. ", " .. ink(p[2]) .. ")"
end

local function blend(a: string, b: string, t: number): string
	local out = "#"
	for i = 1, 3 do
		local x = tonumber(a:sub(2 * i, 2 * i + 1), 16)
		local y = tonumber(b:sub(2 * i, 2 * i + 1), 16)
		out ..= string.format("%02x", math.floor(x + (y - x) * t + 0.5))
	end
	return out
end

local function darken(root: string): string
	if root:find(":root.tn-phone", 1, true) then
		return (root:gsub(":root%.tn%-phone", ":root.tn-phone[data-theme='dark']", 1))
	end
	return (root:gsub(":root", ":root[data-theme='dark']", 1))
end

local function bubble(root: string, bot: Bot): string
	local hue = tint(bot)
	local c = hue.bubble
	local chat = root
		.. ".tv:has(> .tv-dock > .sf-dock > .sf-col > .sf-col[data-role='omp.bot.top/"
		.. bot.name
		.. "']) .sf-chat-reader"
	local said = ".sf-col[data-role='omp.bot.said/" .. bot.name .. "']"
	local text = { "#1c1c1e", "#f2f3f5" }
	local wash = { blend(c[1], "#ffffff", 0.90), blend(c[2], "#1c2028", 0.82) }
	local ring = { blend(c[1], "#ffffff", 0.68), blend(c[2], "#2a2f3b", 0.60) }
	local reply_bg = { blend(c[1], "#ffffff", 0.85), blend(c[2], "#21252e", 0.76) }
	local reply_ring = { blend(c[1], "#ffffff", 0.62), blend(c[2], "#2b303c", 0.56) }
	local reply_link = { legible(hue.text[1], reply_bg[1], 0), legible(hue.text[2], reply_bg[2], 1) }
	local name = { legible(hue.text[1], wash[1], 0), legible(hue.text[2], wash[2], 1) }
	local edge = { edge_of(c[1], false) or "none", edge_of(c[2], true) or "none" }
	local dark = darken(root)
	return chat
		.. " { --carly-out: "
		.. pair(c)
		.. "; --frost-you-ink: "
		.. on(c)
		.. "; --bot-send: "
		.. pair(hue.primary)
		.. "; --bot-send-ink: "
		.. on(hue.primary)
		.. "; --bot-edge: "
		.. edge[1]
		.. "; --bot-ring: "
		.. pair(ring)
		.. "; --bot-bubble: "
		.. pair(reply_bg)
		.. "; --bot-bubble-ring: "
		.. pair(reply_ring)
		.. "; --bot-bubble-link: "
		.. pair(reply_link)
		.. "; }\n"
		.. root
		.. said
		.. " { --bubble-wash: "
		.. pair(wash)
		.. "; --bubble-ink: "
		.. pair(name)
		.. "; --bubble-ring: "
		.. pair(ring)
		.. "; --bubble-text: "
		.. pair(text)
		.. "; --bubble-edge: "
		.. edge[1]
		.. "; }\n"
		.. dark
		.. ".tv:has(> .tv-dock > .sf-dock > .sf-col > .sf-col[data-role='omp.bot.top/"
		.. bot.name
		.. "']) .sf-chat-reader { --bot-edge: "
		.. edge[2]
		.. "; }\n"
		.. dark
		.. said
		.. " { --bubble-edge: "
		.. edge[2]
		.. "; }"
end

local current: { Bot } = {}
local drawn: { Bot } = {}
local drawn_shading: boolean? = nil
local faces = ""
local pane_faces: { [number]: string } = {}
local EPOCH = tern.now()
local avatars_css = ""
local keyframes: { [string]: boolean } = {}
local manifests: { [string]: any } = {}
local MARK_STATES = {
	"idle",
	"working",
	"streaming",
	"thinking",
	"searching",
	"pending",
	"writing",
	"sending",
	"blocked",
	"stumbled",
	"finished",
	"failed",
	"poke-spin",
	"poke-bounce",
	"poke-nod",
	"sleepy",
}
local LOOKED = ":root:not(#bot):not(#mk):not(#mk3) "

local function shape_manifest(shape: string): any
	if manifests[shape] == nil then
		manifests[shape] = tern.json.decode(tern.fs.read(tern.plugin.dir .. "/marks/" .. shape .. ".json"))
	end
	return manifests[shape]
end
moods.init({ hash = mix, manifest = shape_manifest, epoch = EPOCH })

local function toned(shape: string): string?
	return if shape_manifest(shape).tone then second() else nil
end

local function state_anim(manifest: any, shape: string, st: string, work: string?): string?
	local intro, loop
	if st == "working" or st == "thinking" then
		local v = work or "Working_A"
		intro = manifest.segments["rest>" .. v] and { "rest>" .. v } or {}
		loop = { v }
	elseif st == "streaming" then
		intro = { "rest>Streaming_A" }
		loop = { "Streaming_A" }
	elseif st == "idle" then
		intro = {}
		loop = { "rest" }
	else
		local prog = manifest.programs[moods.programs[st] or st]
		if not prog then
			return nil
		end
		intro = prog.intro
		loop = st == "sleepy" and {} or prog.loop
	end
	local anims = {}
	local at = 0
	for _, key in ipairs(intro) do
		local seg = manifest.segments[key]
		local d = seg.frames / manifest.fps
		anims[#anims + 1] = seg.name .. " " .. num(d) .. "s linear " .. num(at) .. "s 1 forwards"
		at += d
	end
	if st == "sleepy" then
		anims[#anims + 1] = moods.asleep(shape, at)
	end
	for _, key in ipairs(loop) do
		local seg = manifest.segments[key]
		anims[#anims + 1] = seg.name
			.. " "
			.. num(seg.frames / manifest.fps)
			.. "s linear "
			.. num(at)
			.. "s "
			.. (seg.frames > 1 and "infinite" or "1")
			.. " forwards"
	end
	return #anims > 0 and table.concat(anims, ",") or nil
end

local function css_str(s: string): string
	return "'" .. s:gsub("\\", "\\\\"):gsub("'", "\\'") .. "'"
end

local function looked_marks(
	img: string,
	still_sel: string,
	hero_sel: string,
	live_sel: string,
	root: string?,
	top: string?
): { string }
	local at = root or LOOKED
	return {
		at
			.. still_sel
			.. ", "
			.. at
			.. hero_sel
			.. "::before, "
			.. at
			.. live_sel
			.. "::before, "
			.. at
			.. live_sel
			.. "::after"
			.. (top and (", " .. at .. top .. "::after") or "")
			.. " { background-image: "
			.. img
			.. "; --mk-still: "
			.. img
			.. "; }",
		at
			.. still_sel
			.. ", "
			.. at
			.. hero_sel
			.. "::before { background-size: "
			.. LOOK_ZOOM
			.. " "
			.. LOOK_ZOOM
			.. "; background-position: 50% 50%; filter: var(--omp-look-edge, none); }",
		at .. hero_sel .. "::before { left: 0; top: 0; width: 100%; height: 100%; }",
		at
			.. live_sel
			.. "::before, "
			.. at
			.. live_sel
			.. "::after"
			.. (top and (", " .. at .. top .. "::after") or "")
			.. " { left: 0 !important; animation: none !important; filter: var(--omp-look-edge, none) !important; }",
	}
end

local TOP_DOCK = ".tv-dock:has(> .sf-dock > .sf-col > .sf-col[data-role^='omp.bot.top/'])"

local function top_sels(root: string, dock: string, tail: string): string
	return root .. dock .. " ~ .tv-layer" .. tail .. ", " .. root .. dock .. " ~ .tv-fx" .. tail
end

local function bot_sels(name: string): (string, string, string, string)
	return ".sf-col:is([data-role='omp.bot.mark.still/"
		.. name
		.. "'], [data-role='omp.bot.mark.event/"
		.. name
		.. "'])",
		".sf-col[data-role='omp.bot.mark.hero/" .. name .. "']",
		".sf-dock .sf-col:is([data-role='omp.bot.mark.live/"
			.. name
			.. "'], [data-role^='omp.bot.mark.live/"
			.. name
			.. "/'])",
		".tv-dock:has(> .sf-dock > .sf-col > .sf-col[data-role='omp.bot.top/" .. name .. "'])"
end

local DOCK_MARK = "> .sf-dock > .sf-col > .sf-row[data-role^='omp.bot.chat.'] > "
local MORPH = "0.2s ease-in-out"

local function in_state(names: { string }, states: { string }, was: string?): (string, string)
	local who, what, each = {}, {}, {}
	for _, name in ipairs(names) do
		who[#who + 1] = "[data-role^='omp.bot.mark.live/" .. name .. "/']"
	end
	for _, st in ipairs(states) do
		what[#what + 1] = was and ("[data-role*='" .. was .. st .. "/']") or ("[data-role$='/" .. st .. "']")
	end
	for _, w in ipairs(who) do
		for _, s in ipairs(what) do
			each[#each + 1] = DOCK_MARK .. ".sf-col" .. w .. s
		end
	end
	return ".sf-dock .sf-col:is(" .. table.concat(who, ", ") .. "):is(" .. table.concat(what, ", ") .. ")",
		".tv-dock:has(" .. table.concat(each, ", ") .. ")"
end

local function show_avatars(bots: { Bot })
	local shapes: { [string]: boolean } = {}
	local by_shape: { [string]: { string } } = {}
	local rules = {}
	local default = default_image()
	if default then
		table.move(
			looked_marks(
				default,
				".sf-col:is([data-role^='omp.bot.mark.still/'], [data-role^='omp.bot.mark.event/'])",
				".sf-col[data-role^='omp.bot.mark.hero/']",
				".sf-dock .sf-col[data-role^='omp.bot.mark.live/']",
				nil,
				TOP_DOCK .. " ~ .tv-layer"
			),
			1,
			4,
			#rules + 1,
			rules
		)
		table.move(
			looked_marks(
				default,
				".sf-col:is([data-role^='omp.bot.mark.still/'], [data-role^='omp.bot.mark.event/'])",
				".sf-col[data-role^='omp.bot.mark.hero/']",
				".sf-dock .sf-col[data-role^='omp.bot.mark.live/']",
				nil,
				TOP_DOCK .. " ~ .tv-fx"
			),
			1,
			4,
			#rules + 1,
			rules
		)
	else
		local base_rt = ":root:not(#bot):not(#mk) "
		local fb_rest = 'url("marks/' .. get_avatar().fallback.shape .. '/rest.svgz")'
		rules[#rules + 1] = base_rt
			.. ".sf-dock .sf-col[data-role^='omp.bot.mark.live/']::before, "
			.. base_rt
			.. ".sf-dock .sf-col[data-role^='omp.bot.mark.live/']::after, "
			.. top_sels(base_rt, TOP_DOCK, "::after")
			.. " { background-image: "
			.. fb_rest
			.. "; }"
		rules[#rules + 1] = base_rt
			.. ".sf-dock .sf-col[data-role^='omp.bot.mark.live/'], "
			.. top_sels(base_rt, TOP_DOCK, "")
			.. " { --mk-s-idle: "
			.. fb_rest
			.. "; --mk-still: "
			.. fb_rest
			.. "; }"
		local nobody = { name = "", tint = get_avatar().fallback.tint, avatar = get_avatar().fallback } :: any
		for _, theme in ipairs({ "light", "dark" }) do
			local root = theme == "dark" and ":root[data-theme='dark']:not(#bot):not(#mk) "
				or ":root:not(#bot):not(#mk) "
			local ink = (look(nobody).ink :: any)[theme]
			local edge = edge_of(ink, theme == "dark") or NO_EDGE
			rules[#rules + 1] = root
				.. ".sf-dock .sf-col[data-role^='omp.bot.mark.live/'] { --mk-ink: "
				.. ink
				.. "; --mk-edge: "
				.. edge
				.. "; }"
			rules[#rules + 1] = top_sels(root, TOP_DOCK, "") .. " { --mk-edge: " .. edge .. "; }"
			rules[#rules + 1] = top_sels(root, TOP_DOCK, "::after") .. " { " .. tinted(ink, false) .. "}"
			rules[#rules + 1] = root
				.. ".sf-col[data-role^='omp.bot.mark.still/'], "
				.. root
				.. ".sf-col[data-role^='omp.bot.mark.event/'] { background-image: "
				.. face(nobody, theme)
				.. "; }"
			rules[#rules + 1] = root
				.. ".sf-col[data-role^='omp.bot.mark.hero/']::before { background-image: "
				.. hero(nobody, theme)
				.. "; }"
		end
	end
	local shape_vars: { [string]: string } = {}
	local function get_shape_vars(shape: string): string
		if shape_vars[shape] ~= nil then
			return shape_vars[shape]
		end
		local manifest = shape_manifest(shape)
		local idle_still = manifest.static.idle or ("marks/" .. shape .. "/rest.svgz")
		local parts = { '--mk-s-idle: url("' .. idle_still .. '");' }
		for _, st in ipairs(MARK_STATES) do
			local anim = state_anim(manifest, shape, st)
			if anim then
				if not moods.still() then
					parts[#parts + 1] = "--mk-a-" .. st .. ": " .. anim .. ";"
				end
				local still_img = st == "thinking" and idle_still or manifest.static[moods.programs[st] or st]
				if still_img and still_img ~= idle_still then
					parts[#parts + 1] = "--mk-s-" .. st .. ': url("' .. still_img .. '");'
				end
			end
		end
		shape_vars[shape] = table.concat(parts, " ")
		return shape_vars[shape]
	end
	for _, bot in ipairs(bots) do
		local still_sel, hero_sel, live_sel, top_dock = bot_sels(bot.name)
		local img = look_image(bot.name)
		rules[#rules + 1] = top_sels(":root:not(#bot):not(#mk) ", top_dock, "::before")
			.. " { content: "
			.. css_str(bot.name)
			.. "; }"
		rules[#rules + 1] = bubble(":root:not(#bot):not(#mk) ", bot)
		if img then
			rules[#rules + 1] = ":root:not(#bot):not(#mk) .tv:has(> .tv-dock > .sf-dock > .sf-col > .sf-col[data-role='omp.bot.top/"
				.. bot.name
				.. "']) .sf-chat-reader { --bot-face: "
				.. img
				.. "; }"
			table.move(
				looked_marks(img, still_sel, hero_sel, live_sel, nil, top_dock .. " ~ .tv-layer"),
				1,
				4,
				#rules + 1,
				rules
			)
			table.move(
				looked_marks(img, still_sel, hero_sel, live_sel, nil, top_dock .. " ~ .tv-fx"),
				1,
				4,
				#rules + 1,
				rules
			)
		else
			local got = look(bot)
			shapes[got.shape] = true
			by_shape[got.shape] = by_shape[got.shape] or {}
			table.insert(by_shape[got.shape], bot.name)
			local base_rt = ":root:not(#bot):not(#mk) "
			local rest_url = 'url("marks/' .. got.shape .. '/rest.svgz")'
			rules[#rules + 1] = base_rt
				.. live_sel
				.. "::before, "
				.. base_rt
				.. live_sel
				.. "::after, "
				.. top_sels(base_rt, top_dock, "::after")
				.. " { background-image: "
				.. rest_url
				.. "; }"
			local manifest = shape_manifest(got.shape)
			local work = moods.variant(bot.name, manifest)
			local own_work = not moods.still()
				and work ~= "Working_A"
				and state_anim(manifest, got.shape, "working", work)
			rules[#rules + 1] = base_rt
				.. live_sel
				.. ", "
				.. top_sels(base_rt, top_dock, "")
				.. " { --mk-overhang: "
				.. num(manifest.overhang or 0)
				.. "px; --mk-still: "
				.. rest_url
				.. "; "
				.. get_shape_vars(got.shape)
				.. (own_work and (" --mk-a-working: " .. own_work .. "; --mk-a-thinking: " .. own_work .. ";") or "")
				.. " }"
			for _, theme in ipairs({ "light", "dark" }) do
				local root = theme == "dark" and ":root[data-theme='dark']:not(#bot):not(#mk) "
					or ":root:not(#bot):not(#mk) "
				local own = theme == "dark" and ":root[data-theme='dark']:not(#bot):not(#mk):not(#mk3) "
					or ":root:not(#bot):not(#mk):not(#mk3) "
				local ink = (got.ink :: any)[theme]
				local tone = toned(got.shape)
				local f = face(bot, theme)
				rules[#rules + 1] = root
					.. ".tv:has(> .tv-dock > .sf-dock > .sf-col > .sf-col[data-role='omp.bot.top/"
					.. bot.name
					.. "']) .sf-chat-reader { --bot-face: "
					.. f
					.. "; }"
				rules[#rules + 1] = own .. still_sel .. " { background-image: " .. f .. "; }"
				rules[#rules + 1] = top_sels(own, top_dock, "::after") .. " { " .. tinted(ink, got.shaded, tone) .. "}"
				rules[#rules + 1] = own .. hero_sel .. "::before { background-image: " .. hero(bot, theme) .. "; }"
				local edge = edge_of(ink, theme == "dark") or NO_EDGE
				rules[#rules + 1] = root .. live_sel .. " { --mk-ink: " .. ink .. "; --mk-edge: " .. edge .. "; }"
				rules[#rules + 1] = top_sels(root, top_dock, "") .. " { --mk-edge: " .. edge .. "; }"
				if got.shaded or tone then
					rules[#rules + 1] = own
						.. live_sel
						.. "::before, "
						.. own
						.. live_sel
						.. "::after { left: 0 !important; "
						.. tinted(ink, got.shaded, tone)
						.. "}"
				end
			end
		end
	end
	if next(by_shape) ~= nil then
		rules[#rules + 1] =
			":root:not(#bot):not(#mk):not(#mk2) .sf-paused .sf-dock .sf-col[data-role^='omp.bot.mark.live/']::before, :root:not(#bot):not(#mk):not(#mk2) .sf-paused .sf-dock .sf-col[data-role^='omp.bot.mark.live/']::after { animation-play-state: paused !important; }"
		rules[#rules + 1] =
			":root:not(#bot):not(#mk):not(#mk2) .sf-covered .sf-dock .sf-col[data-role^='omp.bot.mark.live/']::before, :root:not(#bot):not(#mk):not(#mk2) .sf-covered .sf-dock .sf-col[data-role^='omp.bot.mark.live/']::after { animation-play-state: running !important; }"
		local fixed_var =
			"animation: none; background-image: var(--mk-still); background-size: 1em 1em; background-position: 0 0; opacity: 1 !important;"
		local hi = ":root:not(#bot):not(#mk):not(#mk2):not(#mk4) "
		local live_any = ".sf-dock .sf-col[data-role^='omp.bot.mark.live/']::before"
		local pill_any = TOP_DOCK .. " ~ .tv-layer::after"
		if moods.still() then
			rules[#rules + 1] = ":root:not(#bot):not(#mk) .sf-dock .sf-col[data-role^='omp.bot.mark.live/']::after, :root:not(#bot):not(#mk) "
				.. TOP_DOCK
				.. " ~ .tv-fx::after { display: none !important; }"
			rules[#rules + 1] = hi .. live_any .. ", " .. hi .. pill_any .. " { " .. fixed_var .. " }"
		end
		rules[#rules + 1] = ":root.sf-still:not(#bot):not(#mk):not(#mk2):not(#mk4) "
			.. live_any
			.. ", :root.sf-still:not(#bot):not(#mk):not(#mk2):not(#mk4) "
			.. pill_any
			.. ", "
			.. hi
			.. ".sf-still "
			.. live_any
			.. " { "
			.. fixed_var
			.. " }"
		rules[#rules + 1] = "@media (prefers-reduced-motion: reduce) { "
			.. hi
			.. live_any
			.. ", "
			.. hi
			.. pill_any
			.. " { "
			.. fixed_var
			.. " } }"
		local at = ":root:not(#bot):not(#mk):not(#mk2) "
		for _, st in ipairs(MARK_STATES) do
			local live_now = ".sf-dock .sf-col[data-role^='omp.bot.mark.live/'][data-role$='/" .. st .. "']"
			local dock_now = ".tv-dock:has("
				.. DOCK_MARK
				.. ".sf-col[data-role^='omp.bot.mark.live/'][data-role$='/"
				.. st
				.. "'])"
			local still_decl = "--mk-still: var(--mk-s-" .. st .. ", var(--mk-s-idle));"
			if moods.still() then
				rules[#rules + 1] = at .. live_now .. ", " .. top_sels(at, dock_now, "") .. " { " .. still_decl .. " }"
			else
				local live_was = ".sf-dock .sf-col[data-role^='omp.bot.mark.live/'][data-role*='." .. st .. "/']"
				local dock_was = ".tv-dock:has("
					.. DOCK_MARK
					.. ".sf-col[data-role^='omp.bot.mark.live/'][data-role*='."
					.. st
					.. "/'])"
				rules[#rules + 1] = at
					.. live_now
					.. ", "
					.. top_sels(at, dock_now, "")
					.. " { --mk-now: var(--mk-a-"
					.. st
					.. ", none); "
					.. still_decl
					.. " }"
				rules[#rules + 1] = at
					.. live_was
					.. ", "
					.. top_sels(at, dock_was, "")
					.. " { --mk-was: var(--mk-a-"
					.. st
					.. ", none); }"
			end
		end
	end
	for shape in shapes do
		if not keyframes[shape] then
			keyframes[shape] = true
			tern.css("marks-" .. shape, tern.fs.read(tern.plugin.dir .. "/marks/" .. shape .. ".split.css"))
		end
	end
	moods.flush()
	local text = table.concat(rules, "\n")
	if text ~= avatars_css then
		avatars_css = text
		tern.css("avatars", text)
	end
end

local PLUGINS = (
	tern.getenv("TERN_CONFIG_DIR")
	or ((tern.getenv("XDG_CONFIG_HOME") or ((tern.getenv("HOME") or "") .. "/.config")) .. "/tern")
) .. "/plugins"
local REMOTE = tern.plugin.data .. "/remote"
local REMOTE_TOML =
	'schema = 1\nid = "omp-bot-remote"\nname = "omp bots remote"\nversion = "0.1.0"\ndescription = "Bot avatars for windows attached to this machine from a phone, written by omp-bot from bots.json."\nwindow = "window.luau"\nstyles = ["remote.css"]\n'
local PHONE = ":root.tn-phone:not(#bot):not(#mk) "
local PHONE_MARKS = ":root.tn-phone:not(#bot):not(#mk):not(#mk2) "
local PHONE_MARKS_DARK = ":root.tn-phone[data-theme='dark']:not(#bot):not(#mk):not(#mk2) "
local PHONE_STILL = ":root.tn-phone.sf-still:not(#bot):not(#mk):not(#mk2) "
local PHONE_LAYER = ":root.tn-phone:not(#bot):not(#mk):not(#mk2):not(#mk4) "
local PHONE_TONE = ":root.tn-phone:not(#bot):not(#mk):not(#mk2):not(#mk3) "
local PHONE_TONE_DARK = ":root.tn-phone[data-theme='dark']:not(#bot):not(#mk):not(#mk2):not(#mk3) "
local REMOTE_MARK_TOML =
	'schema = 1\nid = "omp-bot-remote-%s"\nname = "omp bots remote %s"\nversion = "0.1.0"\ndescription = "The %s bots\' moving marks for windows attached to this machine from a phone, written by omp-bot from bots.json."\nwindow = "window.luau"\nstyles = ["marks.css"]\n'
local REMOTE_CAP = 256 * 1024
local PHONE_TILE = 200
local PHONE_LOOPS = {
	{
		st = "working",
		look = "working",
		seg = "Working_A",
		still = "working",
		live = { "thinking", "streaming", "working", "searching", "writing", "pending", "sending" },
	},
	{ st = "waiting", look = "blocked", seg = "blocked:after", still = "blocked", live = { "blocked" } },
}
local PHONE_POSES = {
	{ st = "done", look = "finished", still = "finished", live = { "finished" } },
	{ st = "failed", look = "failed", still = "failed", live = { "failed", "stumbled" } },
}
local remote_css = ""
local phone_images: { [string]: string } = {}
local phone_clips: { [string]: any } = {}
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

local function look_url(name: string): string?
	local path = LOOKS and (LOOKS.bots[name] or LOOKS.default)
	local n = image(path) and images[path :: string]
	return n and image_urls[n :: number] or nil
end

local function phone_card(name: string): string
	local row = "[aria-label^=" .. css_str(name .. ", ") .. "]"
	return ":is(:is(.pw-row, .dw-tab, .dw-tcard)"
		.. row
		.. ", #tn-ph-top:has(> .ph-head[title^="
		.. css_str(name .. " · ")
		.. "]) .ph-menu) .tn-dk-c"
end

local function phone_image(file: string): string
	if not phone_images[file] then
		phone_images[file] = 'url("data:image/svg+xml;base64,'
			.. tern.base64.encode(tern.fs.read(tern.plugin.dir .. "/" .. file))
			.. '")'
	end
	return phone_images[file]
end

local function phone_clip(shape: string, key: string): any
	local id = shape .. "/" .. key
	if phone_clips[id] == nil then
		phone_clips[id] = false
		local manifest = shape_manifest(shape)
		local seg = manifest.segments[key]
		local body = seg and moods.body(shape, seg.name)
		body = body and moods.whole(body)
		local file = body and body:match('url%("([^"]+)"%)')
		local cols, rows = (body or ""):match("background%-size:(%d+)em (%d+)em")
		if
			not (file and cols and rows)
			or (body :: string):gsub('url%("' .. file:gsub("%p", "%%%0") .. '"%)', ""):find("url%(")
		then
			print("omp bots: no phone clip " .. key .. " for " .. shape)
			return nil
		end
		local across, down = tonumber(cols) :: number, tonumber(rows) :: number
		local function pct(v: string, n: number): string
			return n > 1 and (num(0 - (tonumber(v) :: number) * 100 / (n - 1)) .. "%") or "0%"
		end
		local frames = (body :: string)
			:gsub('background%-image:url%("[^"]*"%);', "")
			:gsub("background%-size:[^;]*;", "")
			:gsub("background%-position:(%-?[%d.]+)em (%-?[%d.]+)em", function(x, y)
				return "background-position:" .. pct(x, across) .. " " .. pct(y, down)
			end)
		local name = "omp-bot-remote-"
			.. shape
			.. "-"
			.. (seg.name:gsub("^mk%-" .. shape:gsub("%-", "%%-") .. "%-", ""))
		local small = (file:gsub("([^/]+)$", "phone/%1"))
		phone_clips[id] = {
			keyframes = "@keyframes " .. name .. frames,
			image = phone_image(tern.fs.exists(tern.plugin.dir .. "/" .. small) and small or file),
			size = num(across * 100) .. "% " .. num(down * 100) .. "%",
			animation = name .. " " .. num(seg.frames / manifest.fps) .. "s linear infinite",
		}
	end
	return phone_clips[id] or nil
end

local function phone_marks(shape: string, group: { Bot }, bare: boolean?): string
	local manifest = shape_manifest(shape)
	local cards = {}
	local lives = {}
	local names = {}
	local tops = {}
	local rules = {}
	local vars = {}
	local made: { [string]: string } = {}
	local function img(image: string): string
		if not made[image] then
			made[image] = "--omp-" .. shape .. "-" .. (#vars + 1)
			vars[#vars + 1] = made[image] .. ": " .. image .. ";"
		end
		return "var(" .. made[image] .. ")"
	end
	local function still(file: string): string
		return "animation: none; background-image: "
			.. img(phone_image(file))
			.. "; background-size: 100% 100%; background-position: 0 0;"
	end
	for _, bot in ipairs(group) do
		local card = phone_card(bot.name)
		local _, _, live, top = bot_sels(bot.name)
		local ink = look(bot).ink
		cards[#cards + 1] = card
		lives[#lives + 1] = live
		names[#names + 1] = bot.name
		tops[#tops + 1] = top
		local edge_light = edge_of(ink.light, false) or NO_EDGE
		local edge_dark = edge_of(ink.dark, true) or NO_EDGE
		rules[#rules + 1] = PHONE_MARKS
			.. card
			.. ", "
			.. PHONE_MARKS
			.. live
			.. " { --mk-ink: "
			.. ink.light
			.. "; --mk-edge: "
			.. edge_light
			.. "; }"
		rules[#rules + 1] = PHONE_MARKS_DARK
			.. card
			.. ", "
			.. PHONE_MARKS_DARK
			.. live
			.. " { --mk-ink: "
			.. ink.dark
			.. "; --mk-edge: "
			.. edge_dark
			.. "; }"
		if manifest.tone then
			for _, theme in ipairs({ "light", "dark" }) do
				local root = theme == "dark" and PHONE_TONE_DARK or PHONE_TONE
				local c = (ink :: any)[theme]
				rules[#rules + 1] = root
					.. card
					.. "::before { left: -"
					.. num((PHONE_TILE - 100) / 2)
					.. "% !important; "
					.. tinted(c, false, second())
					.. "}"
			end
		end
	end
	local function each(root: string, tail: string, list: { string }?): string
		local out = {}
		for _, card in ipairs(list or cards) do
			out[#out + 1] = root .. card .. tail
		end
		return table.concat(out, ", ")
	end
	local function card_in(root: string, st: string): string
		return each(root, "[data-st='" .. st .. "']::before")
	end
	local function marks(root: string, states: { string }, was: string?): string
		local mark, dock = in_state(names, states, was)
		return root .. mark .. ", " .. top_sels(root, dock, "")
	end
	local function play(
		states: { string },
		look: string,
		anim: string,
		image: string,
		size: string,
		still_img: string?
	): string
		local function set(at: string): string
			return "--mk-"
				.. at
				.. ": "
				.. anim
				.. "; --mk-"
				.. at
				.. "-img: "
				.. image
				.. "; --mk-"
				.. at
				.. "-size: "
				.. size
				.. ";"
		end
		local still_var = still_img and (" --mk-still-img: " .. still_img .. ";") or ""
		return marks(PHONE_MARKS, states)
			.. " { "
			.. set("now")
			.. still_var
			.. " }\n"
			.. marks(PHONE_MARKS, { look }, ":")
			.. " { "
			.. set("was")
			.. " }"
	end
	local edge = num((PHONE_TILE - 100) / 2)
	local who = {}
	for _, name in ipairs(names) do
		who[#who + 1] = "[data-role^='omp.bot.mark.live/" .. name .. "/']"
	end
	local own = PHONE_LAYER .. ".sf-dock .sf-col:is(" .. table.concat(who, ", ") .. ")"
	local pills = {}
	for _, w in ipairs(who) do
		pills[#pills + 1] = DOCK_MARK .. ".sf-col" .. w
	end
	local function pill(cond: string, layer: string): string
		local out = {}
		for _, p in ipairs(pills) do
			out[#out + 1] = p .. cond
		end
		return PHONE_LAYER .. ".tv-dock:has(" .. table.concat(out, ", ") .. ") ~ " .. layer .. "::after"
	end
	local NOW = "background-image: var(--mk-now-img); background-size: var(--mk-now-size);"
	local D = "[data-role*='/d/']"
	local CP, DP = "[data-role*='/c:']", "[data-role*='/d:']"
	local layer_tops, fx_tops = {}, {}
	for i, top in ipairs(tops) do
		layer_tops[i] = top .. " ~ .tv-layer"
		fx_tops[i] = top .. " ~ .tv-fx"
	end
	rules[#rules + 1] = own
		.. "::before, "
		.. own
		.. D
		.. "::after, "
		.. own
		.. DP
		.. "::after, "
		.. each(PHONE_LAYER, "::after", layer_tops)
		.. " { animation: var(--mk-now); opacity: 1; "
		.. NOW
		.. " }"
	rules[#rules + 1] = each(PHONE_LAYER, "::after", fx_tops) .. " { animation: none; opacity: 0; " .. NOW .. " }"
	rules[#rules + 1] = own
		.. D
		.. "::before, "
		.. own
		.. ":not("
		.. D
		.. "):not("
		.. DP
		.. "):not("
		.. CP
		.. ")::after, "
		.. pill(D, ".tv-layer")
		.. ", "
		.. pill(D, ".tv-fx")
		.. " { animation: none; opacity: 0; }"
	rules[#rules + 1] = pill(D, ".tv-fx") .. ", " .. pill(DP, ".tv-fx") .. " { animation: var(--mk-now); opacity: 1; }"
	rules[#rules + 1] = own
		.. CP
		.. "::before, "
		.. own
		.. DP
		.. "::after, "
		.. pill(CP, ".tv-layer")
		.. ", "
		.. pill(DP, ".tv-fx")
		.. " { animation: var(--mk-now), omp-bot-in "
		.. MORPH
		.. " both; "
		.. NOW
		.. " }"
	rules[#rules + 1] = own
		.. DP
		.. "::before, "
		.. own
		.. CP
		.. "::after, "
		.. pill(DP, ".tv-layer")
		.. ", "
		.. pill(CP, ".tv-fx")
		.. " { animation: var(--mk-was), omp-bot-out "
		.. MORPH
		.. " both; opacity: 0; background-image: var(--mk-was-img); background-size: var(--mk-was-size); }"
	rules[#rules + 1] = each(PHONE_MARKS, "", lives) .. " { --mk-overhang: " .. num(manifest.overhang or 0) .. "px; }"
	rules[#rules + 1] = each(PHONE_MARKS, "")
		.. " { background: none !important; border: 0 !important; box-shadow: none !important; overflow: visible !important; }"
	rules[#rules + 1] = each(PHONE_MARKS, " > .ico")
		.. ", "
		.. each(PHONE_MARKS, " > span")
		.. ", "
		.. each(PHONE_MARKS, "::after")
		.. " { display: none !important; }"
	rules[#rules + 1] = each(PHONE_MARKS, "::before")
		.. " { content: '' !important; display: block !important; position: absolute !important; left: calc(-"
		.. edge
		.. "% - 1000px) !important; top: -"
		.. edge
		.. "% !important; width: "
		.. PHONE_TILE
		.. "% !important; height: "
		.. PHONE_TILE
		.. "% !important; margin: 0 !important; padding: 0 !important; border: 0 !important; border-radius: 0 !important; box-shadow: none !important; transform: none !important; background-color: transparent !important; background-repeat: no-repeat !important; filter: drop-shadow(1000px 0 0 var(--mk-ink, transparent)) var(--mk-edge, "
		.. NO_EDGE
		.. ") !important; opacity: 1 !important; pointer-events: none; }"
	local rest = phone_image("marks/" .. shape .. "/rest.svgz")
	local rest_var = img(rest)
	rules[#rules + 1] = each(PHONE_MARKS, "::before")
		.. " { "
		.. still("marks/" .. shape .. "/rest.svgz")
		.. " --mk-still-img: "
		.. rest_var
		.. "; }"
	rules[#rules + 1] = each(PHONE_MARKS, "", lives)
		.. ", "
		.. each(PHONE, "", layer_tops)
		.. ", "
		.. each(PHONE, "", fx_tops)
		.. " { --mk-now: none; --mk-now-img: "
		.. rest_var
		.. "; --mk-now-size: 100% 100%; --mk-was: none; --mk-was-img: "
		.. rest_var
		.. "; --mk-was-size: 100% 100%; --mk-still-img: "
		.. rest_var
		.. "; }"
	for _, at in ipairs(PHONE_POSES) do
		local file = manifest.static[at.still]
		if file and phone_image(file) ~= rest then
			local pose_img = img(phone_image(file))
			rules[#rules + 1] = card_in(PHONE_MARKS, at.st)
				.. " { "
				.. still(file)
				.. " --mk-still-img: "
				.. pose_img
				.. "; }"
			rules[#rules + 1] = play(at.live, at.look, "none", pose_img, "100% 100%", pose_img)
		end
	end
	for _, loop in ipairs(PHONE_LOOPS) do
		local clip = phone_clip(shape, loop.seg)
		if clip then
			local still_img = img(phone_image(manifest.static[loop.still] or manifest.static.idle))
			local image = img(clip.image)
			rules[#rules + 1] = clip.keyframes
			rules[#rules + 1] = card_in(PHONE_MARKS, loop.st)
				.. " { --mk-still-img: "
				.. still_img
				.. "; background-image: "
				.. image
				.. "; background-size: "
				.. clip.size
				.. "; "
				.. (moods.still() and "animation: none; background-position: 0 0;" or ("animation: " .. clip.animation .. ";"))
				.. " }"
			if moods.still() then
				rules[#rules + 1] = marks(PHONE_MARKS, loop.live) .. " { --mk-still-img: " .. still_img .. "; }"
			else
				rules[#rules + 1] = play(loop.live, loop.look, clip.animation, image, clip.size, still_img)
			end
		end
	end
	local still_body =
		"animation: none; background-image: var(--mk-still-img); background-size: 100% 100%; background-position: 0 0; opacity: 1 !important;"
	local hi_still = PHONE_STILL:sub(1, -2) .. ":not(#mk4):not(#mk5) "
	local hi_phone = PHONE_MARKS:sub(1, -2) .. ":not(#mk4):not(#mk5) "
	local still_sel = each(PHONE_STILL, "::before")
		.. ", "
		.. each(PHONE_MARKS .. ".sf-still ", "::before")
		.. ", "
		.. each(hi_still, "::before", lives)
		.. ", "
		.. each(hi_still, "::after", layer_tops)
		.. ", "
		.. each(hi_phone .. ".sf-still ", "::before", lives)
		.. ", "
		.. each(hi_phone .. ".sf-still ", "::after", layer_tops)
	local red_sel = each(PHONE_MARKS, "::before")
		.. ", "
		.. each(hi_phone, "::before", lives)
		.. ", "
		.. each(hi_phone, "::after", layer_tops)
	if moods.still() then
		rules[#rules + 1] = each(hi_phone, "::before", lives)
			.. ", "
			.. each(hi_phone, "::after", layer_tops)
			.. " { "
			.. still_body
			.. " }"
	end
	rules[#rules + 1] = still_sel .. " { " .. still_body .. " }"
	rules[#rules + 1] = "@media (prefers-reduced-motion: reduce) { " .. red_sel .. " { " .. still_body .. " } }"
	local bounce = not (bare or moods.still()) and phone_clip(shape, "poke-bounce:intro")
	if bounce then
		rules[#rules + 1] = bounce.keyframes
		rules[#rules + 1] = play(
			{ "poke-spin", "poke-bounce", "poke-nod" },
			"poke",
			(bounce.animation:gsub("infinite$", "1 forwards")),
			img(bounce.image),
			bounce.size
		)
	end
	rules[#rules + 1] = each(PHONE_MARKS .. "#tn-drawer:not(.tn-dw) ", "::before")
		.. " { animation-play-state: paused; }"
	if moods.still() then
		rules[#rules + 1] = each(PHONE_MARKS, "::after", lives)
			.. ", "
			.. each(PHONE, "::after", fx_tops)
			.. " { display: none !important; }"
	end
	table.insert(rules, 1, ":root.tn-phone { " .. table.concat(vars, " ") .. " }")
	return table.concat(rules, "\n") .. "\n"
end

local marks_run = 0
local marks_built: { [string]: string | false } = {}

local function show_remote_marks(bots: { Bot })
	local groups: { [string]: { Bot } } = {}
	local shapes: { string } = {}
	for _, bot in ipairs(bots) do
		if not look_url(bot.name) then
			local shape = look(bot).shape
			if not groups[shape] then
				groups[shape] = {}
				shapes[#shapes + 1] = shape
			end
			table.insert(groups[shape], bot)
		end
	end
	marks_run += 1
	local run = marks_run
	local texts: { string } = {}
	local built: { [string]: string | false } = {}
	local function key(shape: string): string
		local parts = { shape }
		for _, bot in ipairs(groups[shape]) do
			local ink = look(bot).ink
			parts[#parts + 1] = bot.name .. " " .. ink.light .. " " .. ink.dark
		end
		return table.concat(parts, "\n")
	end
	local function write_all()
		marks_built = built
		local kept: { [string]: boolean } = {}
		local want: { [string]: string } = { ["omp-bot-remote"] = remote_css }
		for i, shape in ipairs(shapes) do
			local text = texts[i]
			if text then
				local dir = REMOTE .. "-" .. shape
				tern.fs.mkdir(dir)
				write_if(dir .. "/window.luau", "")
				write_if(dir .. "/plugin.toml", REMOTE_MARK_TOML:format(shape, shape, shape))
				write_if(dir .. "/marks.css", text)
				write_if(PLUGINS .. "/omp-bot-remote-" .. shape .. ".path", dir .. "\n")
				kept[shape] = true
				want["omp-bot-remote-" .. shape] = text
			end
		end
		for _, entry in ipairs(tern.fs.list(PLUGINS)) do
			local shape = entry:match("^omp%-bot%-remote%-(.+)%.path$")
			if shape and not kept[shape] then
				tern.fs.remove(PLUGINS .. "/" .. entry)
				if tern.fs.exists(REMOTE .. "-" .. shape) then
					tern.fs.remove(REMOTE .. "-" .. shape)
				end
			end
		end
		sync_remote(want)
	end
	local function step(i: number)
		if run ~= marks_run then
			return
		end
		local ok, err = pcall(function()
			while shapes[i] and marks_built[key(shapes[i])] ~= nil do
				local k = key(shapes[i])
				built[k] = marks_built[k]
				texts[i] = marks_built[k] or nil
				i += 1
			end
			local shape = shapes[i]
			if not shape then
				write_all()
				return
			end
			local text = phone_marks(shape, groups[shape])
			if #text > REMOTE_CAP then
				text = phone_marks(shape, groups[shape], true)
			end
			if #text > REMOTE_CAP then
				print("omp bots: the phone's " .. shape .. " marks are over Tern's 256 KiB styles limit")
				built[key(shape)] = false
			else
				texts[i] = text
				built[key(shape)] = text
			end
			tern.timer(0, function()
				step(i + 1)
			end)
		end)
		if not ok then
			print("omp bots: phone marks: " .. tostring(err))
		end
	end
	tern.timer(0, function()
		step(1)
	end)
end

local function show_remote(bots: { Bot })
	local rules = {}
	for _, bot in ipairs(bots) do
		local card = phone_card(bot.name)
		local still_sel, hero_sel, live_sel, top = bot_sels(bot.name)
		local paint =
			" { background: %s 50%% 50%% / contain no-repeat !important; border: 0 !important; box-shadow: none !important; }"
		rules[#rules + 1] = PHONE .. card .. " > .ico, " .. PHONE .. card .. " > span { visibility: hidden; }"
		rules[#rules + 1] = top_sels(PHONE, top, "::before") .. " { content: " .. css_str(bot.name) .. "; }"
		rules[#rules + 1] = bubble(PHONE, bot)
		local img = look_url(bot.name)
		if img then
			rules[#rules + 1] = PHONE
				.. ".tv:has(> .tv-dock > .sf-dock > .sf-col > .sf-col[data-role='omp.bot.top/"
				.. bot.name
				.. "']) .sf-chat-reader { --bot-face: "
				.. img
				.. "; }"
			rules[#rules + 1] = PHONE .. card .. paint:format(img)
			table.move(
				looked_marks(img, still_sel, hero_sel, live_sel, PHONE, top .. " ~ .tv-layer"),
				1,
				4,
				#rules + 1,
				rules
			)
			table.move(
				looked_marks(img, still_sel, hero_sel, live_sel, PHONE, top .. " ~ .tv-fx"),
				1,
				4,
				#rules + 1,
				rules
			)
		else
			local got = look(bot)
			for _, theme in ipairs({ "light", "dark" }) do
				local root = theme == "dark" and ":root.tn-phone[data-theme='dark']:not(#bot):not(#mk) " or PHONE
				local ink = (got.ink :: any)[theme]
				local tone = toned(got.shape)
				local f = face(bot, theme)
				local edge = edge_of(ink, theme == "dark") or NO_EDGE
				rules[#rules + 1] = root
					.. ".tv:has(> .tv-dock > .sf-dock > .sf-col > .sf-col[data-role='omp.bot.top/"
					.. bot.name
					.. "']) .sf-chat-reader { --bot-face: "
					.. f
					.. "; }"
				rules[#rules + 1] = root .. card .. ", " .. root .. still_sel .. paint:format(f)
				rules[#rules + 1] = root
					.. card
					.. ", "
					.. root
					.. live_sel
					.. ", "
					.. top_sels(root, top, "")
					.. " { --mk-edge: "
					.. edge
					.. "; }"
				rules[#rules + 1] = top_sels(root, top, "::after") .. " { " .. tinted(ink, got.shaded, tone) .. "}"
				rules[#rules + 1] = root .. hero_sel .. "::before { background-image: " .. hero(bot, theme) .. "; }"
				if got.shaded or tone then
					rules[#rules + 1] = root
						.. live_sel
						.. "::before, "
						.. root
						.. live_sel
						.. "::after { left: 0 !important; "
						.. tinted(ink, got.shaded, tone)
						.. "}"
				end
			end
		end
	end
	rules[#rules + 1] = PHONE
		.. ".tv:has(> .tv-dock > .sf-dock > .sf-col > .sf-col[data-role^='omp.bot.top/']) .sf-chat-reader .sf-kbd[data-role='omp.composer.send']:not(.sf-kbd-tap) { background: var(--bot-send) !important; color: var(--bot-send-ink) !important; border-radius: 999px !important; }"
	rules[#rules + 1] = PHONE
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
	show_remote_marks(bots)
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

local function clear_tints(cx: WindowCx, local_sessions: { [number]: boolean }?, local_panes: { [number]: boolean }?)
	local by_name: { [string]: Bot } = {}
	for _, bot in ipairs(current) do
		by_name[bot.name] = bot
	end
	for _, tab in ipairs(cx.session:tabs()) do
		if is_local_tab(tab, local_sessions, local_panes) then
			local bot = tab.name and by_name[tab.name]
			if bot and bot.tint and tab.color == bot.tint then
				cx.layout:color_tab(tab.id, nil)
			end
		end
	end
end

local pane_bots: { [number]: { name: string, shape: string } } = {}
local mood_timer: any = nil
local mood_snap = ""

local function mood_path(name: string): string
	return STATE .. "/bots/" .. name .. "/mood"
end

local function show_faces(cx: WindowCx?, full: (boolean | number)?)
	if not cx then
		return
	end
	local now = tern.now()
	local seen = pane_bots
	pane_bots = {}
	local local_sessions, local_panes = local_sets(cx)
	clear_tints(cx, local_sessions, local_panes)
	local by_name: { [string]: Bot } = {}
	for _, bot in ipairs(drawn) do
		by_name[bot.name] = bot
	end
	local owner: { [number]: Bot } = {}
	for _, tab in ipairs(cx.session:tabs()) do
		if is_local_tab(tab, local_sessions, local_panes) then
			local bot = tab.name and by_name[tab.name]
			if bot then
				owner[tab.id] = bot
			end
		end
	end
	local pane_owner: { [number]: Bot } = {}
	for _, bot in ipairs(drawn) do
		local id = owner_id(bot.name)
		if id then
			pane_owner[id] = bot
		end
	end
	local cards = {}
	local rules = {}
	local panes: { [number]: string } = {}
	local default = default_image()
	if default then
		cards[#cards + 1] = "[data-program='omp']"
		rules[#rules + 1] = LOOKED
			.. ":is(#tabbar, #sidebar, #banners) .tn-dk-c[data-program='omp']::before { background-image: "
			.. default
			.. "; left: 0 !important; filter: var(--omp-look-edge, none) !important; }"
	end
	for _, pane in ipairs(cx.session:panes()) do
		local bot = is_local_pane(pane, local_panes) and ((pane.tab and owner[pane.tab]) or pane_owner[pane.pane])
			or nil
		if bot then
			local card = "[data-pane='" .. pane.pane .. "']"
			cards[#cards + 1] = card
			local selector = ":is(#tabbar, #sidebar, #banners) .tn-dk-c" .. card
			local img = look_image(bot.name)
			if img then
				rules[#rules + 1] = LOOKED
					.. selector
					.. "::before { background-image: "
					.. img
					.. "; left: 0 !important; filter: var(--omp-look-edge, none) !important; }"
			else
				local got = look(bot)
				local edge_light = edge_of(got.ink.light, false) or NO_EDGE
				local edge_dark = edge_of(got.ink.dark, true) or NO_EDGE
				rules[#rules + 1] = ":root:not(#bot) "
					.. selector
					.. " { --mk-ink: "
					.. got.ink.light
					.. "; --mk-edge: "
					.. edge_light
					.. "; }"
				rules[#rules + 1] = ":root[data-theme='dark']:not(#bot) "
					.. selector
					.. " { --mk-ink: "
					.. got.ink.dark
					.. "; --mk-edge: "
					.. edge_dark
					.. "; }"
				rules[#rules + 1] = LOOKED
					.. selector
					.. '::before { background-image: url("marks/'
					.. got.shape
					.. '/rest.svgz"); left: -1000px !important; filter: drop-shadow(1000px 0 0 var(--mk-ink, transparent)) var(--mk-edge, '
					.. NO_EDGE
					.. ") !important; }"
				local tone = toned(got.shape)
				if got.shaded or tone then
					rules[#rules + 1] = ":root:not(#bot):not(#mk):not(#mk3):not(#mk4) "
						.. selector
						.. "::before { left: 0 !important; "
						.. tinted(got.ink.light, got.shaded, tone)
						.. "}"
					rules[#rules + 1] = ":root[data-theme='dark']:not(#bot):not(#mk):not(#mk3):not(#mk4) "
						.. selector
						.. "::before { left: 0 !important; "
						.. tinted(got.ink.dark, got.shaded, toned(got.shape))
						.. "}"
				end
				pane_bots[pane.pane] = { name = bot.name, shape = got.shape }
				local again = full == true or full == pane.pane
				if again or not seen[pane.pane] then
					moods.hear(bot.name, mood_path(bot.name), got.shape, now)
				end
				if not seen[pane.pane] or seen[pane.pane].name ~= bot.name then
					moods.greet(bot.name, got.shape, now)
				end
				local own = {}
				local mood_rules = moods.rules(bot.name, got.shape, card, now, again)
				table.move(mood_rules, 1, #mood_rules, 1, own)
				local flip, at = moods.stamp(card)
				local anim_name, period = moods.working(bot.name, got.shape, flip)
				if anim_name then
					local anim = anim_name
						.. " "
						.. num(period)
						.. "s linear "
						.. num(-(((at - EPOCH) / 1000) % period))
						.. "s infinite"
					local w_roots = {
						"#tabbar .tt.working .tn-dk-c" .. card .. "::before",
						"#banners .working .tn-dk-c" .. card .. "::before",
						"#sidebar .tn-dk-c[data-st='working']" .. card .. "::before",
					}
					local function w_at(prefix: string): string
						return prefix .. w_roots[1] .. ", " .. prefix .. w_roots[2] .. ", " .. prefix .. w_roots[3]
					end
					local held = "animation: none; "
						.. (moods.frame(got.shape, moods.variant(bot.name, shape_manifest(got.shape)), 0) or "")
					own[#own + 1] = w_at(LOOKED)
						.. " { "
						.. (moods.still() and held or ("animation: " .. anim .. "; animation-play-state: running;"))
						.. " }"
					own[#own + 1] = w_at(":root.sf-still:not(#bot):not(#mk):not(#mk3) ") .. " { " .. held .. " }"
				end
				local fidget = moods.idle(card)
				if fidget then
					local _, _, live_sel, top_dock = bot_sels(bot.name)
					own[#own + 1] = LOOKED
						.. live_sel
						.. ", "
						.. top_sels(LOOKED, top_dock, "")
						.. " { --mk-a-idle: "
						.. fidget
						.. "; }"
				end
				panes[pane.pane] = table.concat(own, "\n")
			end
		end
	end
	if #cards > 0 then
		local list = ":is(" .. table.concat(cards, ", ") .. ")"
		local direct = {}
		for _, card in ipairs(cards) do
			direct[#direct + 1] = "> .tn-dk > .tn-dk-c" .. card
		end
		local has_cards = table.concat(direct, ", ")
		local deck = get_deck():gsub("%%DECK%%", ":is(#tabbar, #banners) .tn-dk-c" .. list)
			:gsub("%%TAB%%", "#tabbar .tt:has(" .. has_cards .. ")")
		local side = get_side():gsub("%%SIDE%%", "#sidebar .tn-dk-c" .. list)
			:gsub("%%ROW%%", "#sidebar .nav-row:has(" .. has_cards .. ")")
		table.insert(rules, 1, deck)
		table.insert(rules, 2, side)
	end
	moods.flush()
	local text = table.concat(rules, "\n")
	if text ~= faces then
		faces = text
		tern.css("faces", text)
	end
	for id, was in pane_faces do
		if not panes[id] then
			pane_faces[id] = nil
			moods.forget("[data-pane='" .. id .. "']")
			if was ~= "" then
				tern.css("faces-" .. id, "")
			end
		end
	end
	for id, own in panes do
		if pane_faces[id] ~= own then
			pane_faces[id] = own
			tern.css("faces-" .. id, own)
		end
	end
	if mood_timer then
		mood_timer:cancel()
		mood_timer = nil
	end
	local soon = moods.next_change(now)
	if soon then
		mood_timer = tern.timer(math.max(1, math.ceil(soon - now) + 5), function(cx2)
			mood_timer = nil
			if cx2 then
				pcall(show_faces, cx2)
			end
		end)
	end
	local snap = tern.json.encode(moods.snapshot(now))
	if snap ~= mood_snap then
		mood_snap = snap
		pcall(tern.fs.write, tern.plugin.data .. "/moods.json", snap)
	end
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
	return prefix .. quote(ROOT .. "/bin/omp-bot") .. " " .. quote(name) .. create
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
	return tern.fs.exists(STATE .. "/bots/" .. name .. "/served")
		or tern.fs.exists(SERVED .. "/" .. name .. ".sock.served")
end

local function register(bots: { Bot })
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

local function shading_all(): boolean?
	local ok, value = pcall(tern.kv.get, "shading")
	return if ok and type(value) == "boolean" then value else nil
end

local function forced(bots: { Bot }, shading: boolean?): { Bot }
	if shading == nil then
		return bots
	end
	local out = {}
	for i, bot in ipairs(bots) do
		local own = type(bot.avatar) == "table" and table.clone(bot.avatar) or {}
		own.shading = shading
		local copy = table.clone(bot :: any)
		copy.avatar = own
		out[i] = copy
	end
	return out
end

local remote_queued = false

local function show(bots: { Bot })
	current = bots
	drawn_shading = shading_all()
	drawn = forced(bots, drawn_shading)
	if not HOST then
		show_avatars(drawn)
		register(bots)
		return
	end
	if not remote_queued then
		remote_queued = true
		tern.timer(0, function()
			remote_queued = false
			local ok, err = pcall(show_remote, drawn)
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

local ALERT_TITLE = "Bot Alerts"
local ALERT_ABOUT = "Paused bots. Click Resume to run omp-bot-ctl resume <bot>."
local ALERT_DETAIL = {
	policy = "Provider policy block; review the incident, then resume.",
	overflow = "Context window overflow; restart the bot, then resume.",
	delivery = "Wake delivery started no turn; review, then resume.",
	errors = "Three failed turns; review the incident, then resume.",
}
local alert_pane: number? = nil
local alert_sig = ""
local alert_seen: { [string]: boolean } = {}

local function tag(node: any, role: string): any
	node.p = node.p or {}
	node.p.role = role
	return node
end

local function halted(): { { name: string, cause: string, detail: string } }
	local out = {}
	local root = STATE .. "/bots"
	local ok, names = pcall(tern.fs.list, root)
	if not ok or type(names) ~= "table" then
		return out
	end
	for _, name in ipairs(names) do
		local path = root .. "/" .. name .. "/board-halt.json"
		if tern.fs.exists(path) then
			local cause = "paused"
			local ok_r, raw = pcall(tern.fs.read, path, 4096)
			if ok_r and type(raw) == "string" then
				local ok_j, data = pcall(tern.json.decode, raw)
				if ok_j and type(data) == "table" and type(data.cause) == "string" then
					cause = data.cause
				end
			end
			out[#out + 1] = {
				name = name,
				cause = cause,
				detail = ALERT_DETAIL[cause] or "Automatic wakes paused; review the incident, then resume.",
			}
		end
	end
	return out
end

local function alert_view(list: { { name: string, cause: string, detail: string } }): any
	local cards = {}
	for _, item in ipairs(list) do
		cards[#cards + 1] = tag(
			UI.card({ UI.span(item.name, "strong"), UI.span(" · " .. item.cause, "muted") }, {
				UI.text({ UI.span(item.detail, "muted") }),
				tag(
					UI.row({
						UI.button(
							"Resume",
							{
								icon = "play",
								variant = "primary",
								actions = { click = "resume_bot=" .. item.name },
								title = "Resume " .. item.name .. " with omp-bot-ctl resume " .. item.name,
							}
						),
					}),
					"omp.bot.alert.actions"
				),
			}, { icon = "bell", tone = "warning" }),
			"omp.bot.alert.card"
		)
	end
	if #cards == 0 then
		cards[1] = tag(
			UI.col({
				UI.text({ UI.span("No paused bots", "strong") }),
				UI.text({ UI.span("A bot that pauses its automatic wakes gets a Resume button here.", "muted") }),
			}),
			"omp.bot.alert.empty"
		)
	end
	return tag(
		UI.col({
			tag(
				UI.row({
					tag(UI.text({ UI.span("Bot alerts", "strong") }), "omp.bot.alert.title"),
					UI.badge(
						#list == 0 and "All clear" or (tostring(#list) .. " paused"),
						#list == 0 and "muted" or "warning"
					),
				}),
				"omp.bot.alert.head"
			),
			tag(UI.col(cards), "omp.bot.alert.body"),
		}),
		"omp.bot.alert.root"
	)
end

local function find_alert_pane(cx: WindowCx): number?
	if alert_pane ~= nil and cx.session:pane(alert_pane) then
		return alert_pane
	end
	alert_pane = nil
	local ok, list = pcall(function()
		return cx.canvas:list()
	end)
	if ok and type(list) == "table" then
		for _, c in ipairs(list) do
			if c.owner == tern.plugin.id and c.title == ALERT_TITLE then
				alert_pane = c.pane
				return alert_pane
			end
		end
	end
	return nil
end

local function open_alert_canvas(cx: WindowCx, view: any, how: string, focus: boolean): number?
	local pane, err =
		cx.canvas:open({ title = ALERT_TITLE, about = ALERT_ABOUT, view = view, how = how, focus = focus })
	if pane then
		alert_pane = pane
		return pane
	end
	if err then
		print("omp bots: alert canvas: " .. tostring(err))
	end
	return nil
end

local alert_poll: (WindowCx?) -> ()

local function resume_bot(cx: WindowCx?, name: string)
	if type(name) ~= "string" or name == "" then
		return
	end
	tern.process.run(
		{ ROOT .. "/bin/omp-bot-ctl", "resume", name },
		{ env = state_env(), timeout_ms = 10000 },
		function(result: any, cx2: WindowCx?)
			if result.status == 0 then
				if cx2 then
					cx2:toast("info", "Resumed " .. name)
				end
				alert_sig = ""
				alert_seen[name] = nil
				if cx2 then
					alert_poll(cx2)
				end
			elseif cx2 then
				cx2:toast(
					"error",
					"Could not resume " .. name,
					((result.stderr or result.stdout or ""):gsub("%s+$", ""))
				)
			end
		end
	)
end

alert_poll = function(cx: WindowCx?)
	if not cx then
		return
	end
	local list = halted()
	local parts = {}
	for _, item in ipairs(list) do
		parts[#parts + 1] = item.name .. ":" .. item.cause
	end
	local sig = table.concat(parts, "|")
	if sig == alert_sig then
		return
	end
	alert_sig = sig
	local kept = {}
	local fresh = false
	for _, item in ipairs(list) do
		kept[item.name] = true
		if not alert_seen[item.name] then
			alert_seen[item.name] = true
			fresh = true
		end
	end
	for name in alert_seen do
		if not kept[name] then
			alert_seen[name] = nil
		end
	end
	local view = alert_view(list)
	local pane = find_alert_pane(cx)
	if pane then
		pcall(function()
			cx.canvas:set(pane, { title = ALERT_TITLE, about = ALERT_ABOUT, view = view })
		end)
	elseif fresh and #list > 0 then
		if not open_alert_canvas(cx, view, "beside", false) then
			open_alert_canvas(cx, view, "tab", true)
		end
	end
	pcall(tern.chrome.refresh)
end

local function open_alerts(cx: WindowCx)
	local view = alert_view(halted())
	local pane = find_alert_pane(cx)
	if pane then
		cx.canvas:set(pane, { title = ALERT_TITLE, about = ALERT_ABOUT, view = view })
		cx.layout:focus(pane)
		return
	end
	if not open_alert_canvas(cx, view, "tab", true) then
		cx:toast("error", "Could not open Bot Alerts")
	end
end

local function resume_paused(cx: WindowCx)
	local list = halted()
	if #list == 0 then
		return cx:toast("info", "No paused bots")
	end
	if #list == 1 then
		return resume_bot(cx, list[1].name)
	end
	local items = {}
	for _, item in ipairs(list) do
		items[#items + 1] = { label = item.name, detail = item.cause, icon = "play" }
	end
	cx:pick({ items = items, placeholder = "Resume which bot?", icon = "play", action = "resume" })
		:next(function(item: any, _, cx2: WindowCx)
			if item and cx2 then
				resume_bot(cx2, item.label)
			end
		end)
end

local function resume_focused(cx: WindowCx)
	local pane = cx.session:focused()
	if not pane then
		return cx:toast("info", "No focused pane")
	end
	local info = cx.session:pane(pane)
	for _, item in ipairs(halted()) do
		if owner_id(item.name) == pane or (info and info.title == item.name) then
			return resume_bot(cx, item.name)
		end
	end
	cx:toast("info", "The focused pane is not a paused bot")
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
							{ ROOT .. "/bin/omp-bot-remove", name },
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
					{ ROOT .. "/bin/omp-bot-remove", name },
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

local function pick_faces(cx: WindowCx, opts: any, faces: { Bot }): any
	local n = #faces
	local rules = {}
	for i, bot in ipairs(faces) do
		local row = "#pick .ck-item:nth-child("
			.. i
			.. " of .ck-item):nth-last-child("
			.. (n - i + 1)
			.. " of .ck-item)"
		rules[#rules + 1] = ":root:not(#bot) "
			.. row
			.. " .ck-ic { width: 28px; height: 28px; background: "
			.. face(bot, "light")
			.. " center / 28px 28px no-repeat; }"
		rules[#rules + 1] = ":root[data-theme='dark']:not(#bot) "
			.. row
			.. " .ck-ic { background-image: "
			.. face(bot, "dark")
			.. "; }"
		rules[#rules + 1] = ":root:not(#bot) " .. row .. " .ck-ic > .ico { display: none; }"
	end
	tern.css("pick", table.concat(rules, "\n"))
	return cx:pick(opts)
end

local function save_avatar(name: string, own: { [string]: any }?)
	local fields = {}
	for _, kind in ipairs(PARTS) do
		if own and own[kind] ~= nil then
			fields[#fields + 1] = tern.json.encode(kind) .. ": " .. tern.json.encode(own[kind])
		end
	end
	tern.process.run(
		{ ROOT .. "/bin/omp-bot-avatar", name, own and ("{" .. table.concat(fields, ", ") .. "}") or "--name" },
		{ env = state_env(), timeout_ms = 10000 },
		function(result, cx)
			if result.status ~= 0 then
				if cx then
					cx:toast("error", "Could not save " .. name .. "'s avatar", (result.stderr:gsub("%s+$", "")))
				end
				return
			end
			show(roster())
			show_faces(cx)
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
	local kind = PARTS[step]
	local now = look({ name = bot.name, tint = own.tint, avatar = own } :: any)
	local items, faces = {}, {}
	local function add(item: any, colour: string, try: { [string]: any }?)
		item.icon = "sparkle"
		items[#items + 1] = item
		faces[#faces + 1] = { name = bot.name, tint = colour, avatar = try } :: any
	end
	if kind == "shape" then
		add(
			{
				label = "From name",
				detail = "shape picked from the name " .. bot.name,
				reset = true,
				current = bot.avatar == nil,
			},
			own.tint,
			nil
		)
		for _, list in ipairs({ get_avatar().shapes, get_avatar().extra }) do
			for _, name in ipairs(list) do
				add(
					{ label = name, value = name, current = now.shape == name },
					own.tint,
					{ shape = name, shading = own.shading }
				)
			end
		end
	elseif kind == "tint" then
		local tints = table.clone(TINTS)
		if own.tint and not get_avatar().tints[own.tint] then
			table.insert(tints, 1, own.tint)
		end
		for _, name in ipairs(tints) do
			add(
				{
					label = name,
					detail = tint({ name = bot.name, tint = name } :: any).bubble[1],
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
		add(
			{ label = "flat", value = false, current = not now.shaded },
			own.tint,
			{ shape = own.shape, shading = false }
		)
		add({ label = "shaded", value = true, current = now.shaded }, own.tint, { shape = own.shape, shading = true })
	end
	local last = step == #PARTS
	pick_faces(
		cx,
		{
			items = items,
			placeholder = bot.name .. "'s " .. KIND_NAMES[kind],
			icon = "sparkle",
			action = last and "save" or "next",
		},
		faces
	):next(function(item, _, cx2)
		tern.css("pick", "")
		if not item or not cx2 then
			return
		end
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
	end)
end

local function change_avatar(cx: WindowCx)
	local bots = {}
	local items = {}
	for _, bot in ipairs(roster()) do
		if not look_image(bot.name) then
			bots[#bots + 1] = bot
			items[#items + 1] = { label = bot.name, icon = "sparkle", bot = bot }
		end
	end
	if #bots == 0 then
		cx:toast("info", "Every bot's avatar is set in " .. LOOKS_PATH)
		return
	end
	pick_faces(cx, { items = items, placeholder = "Change whose avatar?", icon = "sparkle", action = "next" }, bots):next(
		function(item, _, cx2)
			tern.css("pick", "")
			if item and cx2 then
				local got = look(item.bot)
				pick_part(cx2, item.bot, { shape = got.shape, tint = item.bot.tint, shading = got.shaded }, 1)
			end
		end
	)
end

local watcher: any = nil
local unloading = false

local function changed(_data: string, cx: WindowCx?)
	local ok, bots = pcall(roster)
	if ok and (bots ~= current or shading_all() ~= drawn_shading) then
		show(bots)
		if not HOST then
			show_faces(cx)
		end
	end
end

local function watch()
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

tern.command({ id = "new", title = "Bots: Open bot", icon = "sparkle", run = new_bot })
tern.command({ id = "remove", title = "Bots: Remove bot", icon = "trash", run = remove_bot })
tern.command({
	id = "avatar",
	title = "Bots: Change avatar",
	icon = "sparkle",
	available = function()
		return default_image() == nil
	end,
	run = change_avatar,
})
tern.command({ id = "open_all", title = "Bots: Open all", icon = "sparkle", run = open_all })
tern.command({
	id = "stage",
	title = "Bots: Stage demo",
	available = function()
		return false
	end,
	run = stage,
})

local function shade_all(cx: WindowCx)
	local now = shading_all()
	cx:pick({
		items = {
			{ label = "On", detail = "every bot shaded", icon = "sparkle", value = true, current = now == true },
			{ label = "Off", detail = "every bot flat", icon = "sparkle", value = false, current = now == false },
			{
				label = "Each bot's own",
				detail = "the shading set in Bots: Change avatar",
				icon = "sparkle",
				current = now == nil,
			},
		},
		placeholder = "Shading for all bots",
		icon = "sparkle",
		action = "set",
	}):next(function(item, _, cx2)
		if not item then
			return
		end
		tern.kv.set("shading", item.value)
		show(roster())
		show_faces(cx2)
	end)
end

tern.command({
	id = "shading",
	title = "Bots: Shading for all",
	icon = "sparkle",
	available = function()
		return default_image() == nil
	end,
	run = shade_all,
})
tern.command({ id = "alerts", title = "Bots: Alerts", icon = "bell", run = open_alerts })
tern.command({ id = "resume", title = "Bots: Resume paused bot", icon = "play", run = resume_paused })
tern.command({ id = "resume_focused", title = "Bots: Resume focused bot", icon = "play", run = resume_focused })
tern.chrome.widget("alerts", {
	name = "Bot alerts",
	description = "Paused bots with a one-click Resume",
	icon = "bell",
	styles = { "text" },
	render = function()
		local list = halted()
		if #list == 0 then
			return nil
		end
		local rows = {}
		for _, item in ipairs(list) do
			rows[#rows + 1] = {
				id = item.name,
				label = item.name,
				text = item.cause,
				tone = "warning",
				actions = { { id = "resume", label = "Resume" } },
			}
		end
		return {
			text = tostring(#list) .. " paused",
			icon = "bell",
			tone = "warning",
			command = "plugin.omp-bot.alerts",
			card = rows,
		}
	end,
})
tern.on("widget_action", function(ev: any, cx: WindowCx)
	if ev.widget ~= "alerts" or ev.act ~= "resume" then
		return nil
	end
	if type(ev.row) == "string" then
		resume_bot(cx, ev.row)
	end
	return true
end)
tern.on("canvas_action", function(ev: CanvasAction, cx: WindowCx)
	if ev.owner ~= tern.plugin.id then
		return nil
	end
	local name = if ev.act == "resume_bot" and type(ev.value) == "string"
		then ev.value
		elseif type(ev.act) == "string" then ev.act:match("^resume_bot=(.+)$")
		else nil
	if name and name ~= "" then
		resume_bot(cx, name)
		return true
	end
	return nil
end)
local swarm_running = -1
local swarm_css = ""
local function show_swarm()
	local running = 0
	if tern.fs.exists(SWARM) then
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

local alert_timer: any = nil
local function alert_tick(cx: WindowCx?)
	if cx then
		local ok, err = pcall(alert_poll, cx)
		if not ok then
			print("omp bots: alerts: " .. tostring(err))
		end
	end
	pcall(show_swarm)
	alert_timer = tern.timer(1000, alert_tick)
end
show_swarm()
tern.on("unload", function()
	if alert_timer then
		alert_timer:cancel()
		alert_timer = nil
	end
	if pending_timer then
		pending_timer:cancel()
		pending_timer = nil
	end
	if mood_timer then
		mood_timer:cancel()
		mood_timer = nil
	end
	pending_events = {}
end)
alert_timer = tern.timer(1000, alert_tick)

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
	show_faces(cx, pane)
	alert_poll(cx)
end

local function mood_event(event: string, ev: any)
	local who = type(ev) == "table" and type(ev.pane) == "number" and pane_bots[ev.pane] or nil
	if not who then
		return
	end
	local now = tern.now()
	if event == "title" or event == "agent_state" or event == "command_started" or event == "command_finished" then
		moods.hear(who.name, mood_path(who.name), who.shape, now)
	elseif event == "agent_finished" then
		moods.hear(who.name, mood_path(who.name), who.shape, now)
		moods.finish(who.name, tostring(ev.result), who.shape, now)
	end
end

local pending_events: { { event: string, ev: any } } = {}
local pending_timer: any = nil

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
		mood_event(item.event, item.ev)
	end
	pcall(show_faces, cx)
	pcall(alert_poll, cx)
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
