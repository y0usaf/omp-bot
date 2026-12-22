local PLUGIN_DIR = (tern.plugin.dir:gsub("\\", "/"))
local IS_WINDOWS = tern.getenv("OS") == "Windows_NT" or tern.plugin.dir:find("\\", 1, true) ~= nil
local HOME = tern.getenv("HOME") or tern.getenv("USERPROFILE") or ""
local STATE_BASE = tern.getenv("XDG_STATE_HOME") or (HOME ~= "" and (HOME .. "/.local/state") or "")
local STATE = tern.getenv("OMP_BOT_STATE") or (STATE_BASE ~= "" and (STATE_BASE .. "/omp-bot") or "")
local CONFIG = tern.getenv("XDG_CONFIG_HOME") or (HOME ~= "" and (HOME .. "/.config") or "")
local HOST = tern.context == "host"
local PHONE = ":root.tn-phone:not(#bot):not(#mk) "
local TOP_DOCK = ".tv-dock:has(> .sf-dock > .sf-col > .sf-col[data-role^='omp.bot.top/'])"

type Hue = { bubble: { string }, primary: { string }, text: { string } }

local HUES: { [string]: Hue } = {
	red = { bubble = { "#c82532", "#cf2b35" }, primary = { "#e72e3b", "#cf2b35" }, text = { "#cd2834", "#ff6463" } },
	orange = { bubble = { "#d2550a", "#cd5309" }, primary = { "#ee620d", "#cd5309" }, text = { "#c14c00", "#fe6600" } },
	yellow = { bubble = { "#c2730b", "#c8770c" }, primary = { "#da830e", "#c8770c" }, text = { "#aa6300", "#e28600" } },
	green = { bubble = { "#0d9655", "#0e9f5a" }, primary = { "#10ab61", "#0e9f5a" }, text = { "#00854a", "#00ba69" } },
	teal = { bubble = { "#0d9381", "#0e9886" }, primary = { "#10a693", "#0e9886" }, text = { "#008273", "#00b7a2" } },
	blue = { bubble = { "#126fd4", "#116dd2" }, primary = { "#1680f3", "#116dd2" }, text = { "#0b6dd3", "#4d9bff" } },
	purple = { bubble = { "#7442d1", "#7845d7" }, primary = { "#8351e4", "#7845d7" }, text = { "#7547d0", "#a582ff" } },
	pink = { bubble = { "#c82779", "#cf297e" }, primary = { "#e52f8b", "#cf297e" }, text = { "#c62378", "#ff55a4" } },
}

local function tint(bot: Bot): Hue
	local t = type(bot.tint) == "string" and bot.tint or ""
	if t:match("^#%x%x%x%x%x%x$") then
		local c = { t, t }
		return { bubble = c, primary = c, text = c }
	end
	if not HUES[t] then
		print("omp bots: " .. bot.name .. " has no colour " .. tostring(bot.tint) .. ", so it is drawn in blue")
		t = "blue"
	end
	return HUES[t]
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

local function css_str(s: string): string
	return "'" .. s:gsub("\\", "\\\\"):gsub("'", "\\'") .. "'"
end

local function top_sels(root: string, dock: string, tail: string): string
	return root .. dock .. " ~ .tv-layer" .. tail .. ", " .. root .. dock .. " ~ .tv-fx" .. tail
end

local function top_dock(name: string): string
	return ".tv-dock:has(> .sf-dock > .sf-col > .sf-col[data-role='omp.bot.top/" .. name .. "'])"
end

local function chat_of(name: string): string
	return ".tv:has(> .tv-dock > .sf-dock > .sf-col > .sf-col[data-role='omp.bot.top/" .. name .. "']) .sf-chat-reader"
end

local function named(root: string, name: string): string
	return top_sels(root, top_dock(name), "::before") .. " { content: " .. css_str(name) .. "; }"
end

local function pick_row(i: number, n: number): string
	return "#pick .ck-item:nth-child(" .. i .. " of .ck-item):nth-last-child(" .. (n - i + 1) .. " of .ck-item)"
end

local function pick(cx: WindowCx, opts: any, rules: { string }, done: (any, WindowCx) -> ())
	tern.css("pick", table.concat(rules, "\n"))
	cx:pick(opts):next(function(item, _, cx2)
		tern.css("pick", "")
		if item and cx2 then
			done(item, cx2)
		end
	end)
end

return {
	PLUGIN_DIR = PLUGIN_DIR,
	IS_WINDOWS = IS_WINDOWS,
	HOST = HOST,
	STATE = STATE,
	CONFIG = CONFIG,
	PHONE = PHONE,
	TOP_DOCK = TOP_DOCK,
	HUES = HUES,
	tint = tint,
	rgb = rgb,
	toward = toward,
	pair = pair,
	ratio = ratio,
	legible = legible,
	on = on,
	css_str = css_str,
	top_sels = top_sels,
	top_dock = top_dock,
	chat_of = chat_of,
	named = named,
	pick_row = pick_row,
	pick = pick,
}
