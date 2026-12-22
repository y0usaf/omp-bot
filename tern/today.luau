local base = require("./base")
local moods = require("./moods")
local HOST, IS_WINDOWS, STATE, PHONE, TOP_DOCK = base.HOST, base.IS_WINDOWS, base.STATE, base.PHONE, base.TOP_DOCK
local tint, rgb, toward, pair, ratio = base.tint, base.rgb, base.toward, base.pair, base.ratio
local legible, on, css_str, top_sels = base.legible, base.on, base.css_str, base.top_sels
local avatar_cache: any = nil
local function get_avatar(): any
	if avatar_cache == nil then
		avatar_cache = tern.json.decode(tern.fs.read(tern.plugin.dir .. "/avatars.json"))
	end
	return avatar_cache
end
local LOOKS_PATH = base.CONFIG ~= "" and (base.CONFIG .. "/omp-bot/looks.json") or ""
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
	if LOOKS_PATH == "" or not tern.fs.exists(LOOKS_PATH) then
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

local function edge_of(ink: string, dark: boolean): string?
	if ratio(ink, if dark then "#15171c" else "#f8f9fa") < 3 then
		return if dark then EDGE_DARK else LOOK_EDGE
	end
	return nil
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
	local chat = root .. base.chat_of(bot.name)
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
		.. base.chat_of(bot.name)
		.. " { --bot-edge: "
		.. edge[2]
		.. "; }\n"
		.. dark
		.. said
		.. " { --bubble-edge: "
		.. edge[2]
		.. "; }"
end

local drawn: { Bot } = {}
local drawn_shading: boolean? = nil
local faces = ""
local pane_faces: { [string]: string } = {}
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
		return nil
	else
		local prog = manifest.programs[moods.programs[st] or st]
		if not prog then
			return nil
		end
		intro = prog.intro
		loop = prog.loop
	end
	local anims = {}
	local at = 0
	for _, key in ipairs(intro) do
		local seg = manifest.segments[key]
		local d = seg.frames / manifest.fps
		anims[#anims + 1] = seg.name .. " " .. num(d) .. "s linear " .. num(at) .. "s 1 forwards"
		at += d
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
		base.top_dock(name)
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

local function chat(bots: { Bot })
	drawn_shading = shading_all()
	drawn = forced(bots, drawn_shading)
	bots = drawn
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
		local nobody = { name = "", tint = "blue", avatar = get_avatar().fallback } :: any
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
		rules[#rules + 1] = base.named(":root:not(#bot):not(#mk) ", bot.name)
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
				.. "px; --mk-mid: "
				.. num(manifest.mid or 0)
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
			":root:not(#bot):not(#mk):not(#mk2) :is(.sf-paused, .sf-hibernated, .sf-covered) .sf-dock .sf-col[data-role^='omp.bot.mark.live/']::before, :root:not(#bot):not(#mk):not(#mk2) :is(.sf-paused, .sf-hibernated, .sf-covered) .sf-dock .sf-col[data-role^='omp.bot.mark.live/']::after { animation-play-state: paused !important; }"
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

local PHONE_MARKS = ":root.tn-phone:not(#bot):not(#mk):not(#mk2) "
local PHONE_MARKS_DARK = ":root.tn-phone[data-theme='dark']:not(#bot):not(#mk):not(#mk2) "
local PHONE_STILL = ":root.tn-phone.sf-still:not(#bot):not(#mk):not(#mk2) "
local PHONE_LAYER = ":root.tn-phone:not(#bot):not(#mk):not(#mk2):not(#mk4) "
local PHONE_TONE = ":root.tn-phone:not(#bot):not(#mk):not(#mk2):not(#mk3) "
local PHONE_TONE_DARK = ":root.tn-phone[data-theme='dark']:not(#bot):not(#mk):not(#mk2):not(#mk3) "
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
local phone_images: { [string]: string } = {}
local phone_clips: { [string]: any } = {}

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

local phone_built: { [string]: string | false } = {}

local function phone(bots: { Bot }): ({ string }, (() -> boolean, ({ [string]: string }) -> ()) -> ())
	drawn_shading = shading_all()
	bots = forced(bots, drawn_shading)
	local rules = {}
	for _, bot in ipairs(bots) do
		local card = phone_card(bot.name)
		local still_sel, hero_sel, live_sel, top = bot_sels(bot.name)
		local paint =
			" { background: %s 50%% 50%% / contain no-repeat !important; border: 0 !important; box-shadow: none !important; }"
		rules[#rules + 1] = PHONE .. card .. " > .ico, " .. PHONE .. card .. " > span { visibility: hidden; }"
		rules[#rules + 1] = base.named(PHONE, bot.name)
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
	return rules,
		function(live, done)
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
			local texts: { [string]: string } = {}
			local built: { [string]: string | false } = {}
			local function key(shape: string): string
				local parts = { shape }
				for _, bot in ipairs(groups[shape]) do
					local ink = look(bot).ink
					parts[#parts + 1] = bot.name .. " " .. ink.light .. " " .. ink.dark
				end
				return table.concat(parts, "\n")
			end
			local function step(i: number)
				if not live() then
					return
				end
				local ok, err = pcall(function()
					while shapes[i] and phone_built[key(shapes[i])] ~= nil do
						local k = key(shapes[i])
						built[k] = phone_built[k]
						texts[shapes[i]] = phone_built[k] or nil
						i += 1
					end
					local shape = shapes[i]
					if not shape then
						phone_built = built
						done(texts)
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
						texts[shape] = text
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
end

local pane_bots: { [number]: { name: string, shape: string } } = {}
local mood_timer: any = nil
local mood_snap = ""
local away = false

local function mood_path(name: string): string
	if STATE == "" then
		return ""
	end
	return STATE .. "/bots/" .. name .. "/mood"
end

local function tabs(cx: WindowCx, seen_tabs: any, full: (boolean | number)?)
	local now = tern.now()
	local seen = pane_bots
	pane_bots = {}
	for _, at in ipairs(seen_tabs.named) do
		if at.bot.tint and at.tab.color == at.bot.tint then
			cx.layout:color_tab(at.tab.id, nil)
		end
	end
	local by_name: { [string]: Bot } = {}
	for _, bot in ipairs(drawn) do
		by_name[bot.name] = bot
	end
	local cards = {}
	local rules = {}
	local panes: { [string]: string } = {}
	local default = default_image()
	if default then
		cards[#cards + 1] = "[data-program='omp']"
		rules[#rules + 1] = LOOKED
			.. ":is(#tabbar, #sidebar, #banners) .tn-dk-c[data-program='omp']::before { background-image: "
			.. default
			.. "; left: 0 !important; filter: var(--omp-look-edge, none) !important; }"
	end
	for _, pane in ipairs(seen_tabs.panes) do
		local bot = by_name[pane.bot.name]
		if bot then
			local card = "[data-pane='" .. pane.key .. "']"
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
				if again or away or not seen[pane.pane] then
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
				panes[pane.key] = table.concat(own, "\n")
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
		local deck = get_deck()
			:gsub("%%DECK%%", ":is(#tabbar, #banners) .tn-dk-c" .. list)
			:gsub("%%TAB%%", "#tabbar .tt:has(" .. has_cards .. ")")
		local side = get_side()
			:gsub("%%SIDE%%", "#sidebar .tn-dk-c" .. list)
			:gsub("%%ROW%%", "#sidebar .nav-row:has(" .. has_cards .. ")")
		table.insert(rules, 1, deck)
		table.insert(rules, 2, side)
	end
	moods.flush()
	local text = table.concat(rules, "\n")
	away = false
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
				pcall(seen_tabs.again, cx2)
			end
		end)
	end
	local snap = tern.json.encode(moods.snapshot(now))
	if snap ~= mood_snap then
		mood_snap = snap
		pcall(tern.fs.write, tern.plugin.data .. "/moods.json", snap)
	end
end

local function event(name: string, ev: any): boolean
	if name == "store" then
		return shading_all() ~= drawn_shading
	end
	local who = type(ev) == "table" and type(ev.pane) == "number" and pane_bots[ev.pane] or nil
	if not who then
		return false
	end
	local now = tern.now()
	if name == "title" or name == "agent_state" or name == "command_started" or name == "command_finished" then
		moods.hear(who.name, mood_path(who.name), who.shape, now)
	elseif name == "agent_finished" then
		moods.hear(who.name, mood_path(who.name), who.shape, now)
		moods.finish(who.name, tostring(ev.result), who.shape, now)
	end
	return false
end

local function stop()
	if mood_timer then
		mood_timer:cancel()
		mood_timer = nil
	end
end

tern.on("unload", stop)

local function off()
	stop()
	away = true
	for shape in keyframes do
		tern.css("marks-" .. shape, "")
	end
	for id in pane_faces do
		tern.css("faces-" .. id, "")
	end
	tern.css("faces", "")
	tern.css("avatars", "")
	moods.off()
	keyframes, pane_faces, faces, avatars_css = {}, {}, "", ""
end

local menu = {
	id = "avatar",
	title = "Bots: Change avatar",
	noun = "avatar",
	parts = { "shape", "tint", "shading" },
	available = function(): boolean
		return default_image() == nil
	end,
	can = function(bot: Bot): boolean
		return look_image(bot.name) == nil
	end,
	none = "Every bot's avatar is set in " .. LOOKS_PATH,
	start = function(bot: Bot): { [string]: any }
		local got = look(bot)
		return { shape = got.shape, tint = bot.tint, shading = got.shaded }
	end,
	items = function(kind: string, bot: Bot, own: { [string]: any }, add: (any, string, { [string]: any }?) -> ())
		local now = look({ name = bot.name, tint = own.tint, avatar = own } :: any)
		if kind == "shape" then
			add({
				label = "From name",
				detail = "shape picked from the name " .. bot.name,
				reset = true,
				current = bot.avatar == nil,
			}, own.tint, nil)
			for _, list in ipairs({ get_avatar().shapes, get_avatar().extra }) do
				for _, name in ipairs(list) do
					add(
						{ label = name, value = name, current = now.shape == name },
						own.tint,
						{ shape = name, shading = own.shading }
					)
				end
			end
		else
			add(
				{ label = "flat", value = false, current = not now.shaded },
				own.tint,
				{ shape = own.shape, shading = false }
			)
			add(
				{ label = "shaded", value = true, current = now.shaded },
				own.tint,
				{ shape = own.shape, shading = true }
			)
		end
	end,
	pick = function(cx: WindowCx, opts: any, bots: { Bot }, done: (any, WindowCx) -> ())
		local rules = {}
		for i, bot in ipairs(bots) do
			local row = base.pick_row(i, #bots)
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
		base.pick(cx, opts, rules, done)
	end,
	shade = function(cx: WindowCx, redraw: (WindowCx?) -> ())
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
			redraw(cx2)
		end)
	end,
}

return { chat = chat, tabs = tabs, phone = phone, event = event, menu = menu, off = off }
