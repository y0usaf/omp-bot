local base = require("./base")
local ROOT = ":root:not(#bot):not(#mk):not(#mk2):not(#mk3):not(#mk4)"
local PHONE = ":root.tn-phone:not(#bot):not(#mk):not(#mk2):not(#mk3):not(#mk4)"

local function css(root: string, bots: { Bot }): { string }
	local rules = { (tern.fs.read(tern.plugin.dir .. "/plain.css"):gsub("%%ROOT%%", root):gsub("%%PHONE%%", PHONE)) }
	for _, bot in ipairs(bots) do
		local hue = base.tint(bot)
		local name = { base.legible(hue.text[1], "#f8f9fa", 0), base.legible(hue.text[2], "#15171c", 1) }
		rules[#rules + 1] = base.named(root .. " ", bot.name)
		rules[#rules + 1] = root
			.. " "
			.. base.top_dock(bot.name)
			.. " ~ .tv-layer::before { color: "
			.. base.pair(name)
			.. "; }"
		rules[#rules + 1] = root
			.. " "
			.. base.chat_of(bot.name)
			.. " { --bot-send: "
			.. base.pair(hue.primary)
			.. "; --bot-send-ink: "
			.. base.on(hue.primary)
			.. "; }"
		rules[#rules + 1] = root
			.. " .sf-col[data-role='omp.bot.said/"
			.. bot.name
			.. "'] { --bubble-ink: "
			.. base.pair(name)
			.. "; }"
	end
	return rules
end

local function chat(bots: { Bot })
	tern.css("plain", table.concat(css(ROOT, bots), "\n"))
end

local function phone(bots: { Bot }): ({ string }, (() -> boolean, ({ [string]: string }) -> ()) -> ())
	return css(PHONE, bots), function(_live, done)
		done({})
	end
end

local menu = {
	id = "colour",
	title = "Bots: Change colour",
	noun = "colour",
	parts = { "tint" },
	none = "There are no bots yet",
	available = function(): boolean
		return true
	end,
	can = function(_bot: Bot): boolean
		return true
	end,
	start = function(bot: Bot): { [string]: any }
		return { tint = bot.tint }
	end,
	pick = function(cx: WindowCx, opts: any, bots: { Bot }, done: (any, WindowCx) -> ())
		local rules = {}
		for i, bot in ipairs(bots) do
			local icon = base.pick_row(i, #bots) .. " .ck-ic"
			rules[#rules + 1] = icon .. " > .ico { display: none; }"
			rules[#rules + 1] = icon
				.. " { width: 14px; height: 14px; margin: 0 7px; border-radius: 50%; background: "
				.. base.pair(base.tint(bot).primary)
				.. "; }"
		end
		base.pick(cx, opts, rules, done)
	end,
}

return {
	chat = chat,
	tabs = function() end,
	phone = phone,
	event = function(): boolean
		return false
	end,
	menu = menu,
	off = function()
		tern.css("plain", "")
	end,
}
