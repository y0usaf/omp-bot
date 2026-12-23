local blocks = { { "waiting", "Waiting on you" }, { "running", "Workstreams" } }

local function draw(ui, rows)
	for _, block in blocks do
		local state, title = block[1], block[2]
		ui.remove(state)
		local mine = {}
		for _, row in rows do
			if row.state == state then
				table.insert(mine, row)
			end
		end
		if #mine > 0 then
			local list, more = state .. "l", state .. "m"
			ui.el(state, "dock", "div")
			ui.classes(state, "ws-block ws-" .. state)
			ui.el(list, state, "ul")
			ui.el(more, state, "div")
			ui.classes(more, "ws-more")
			ui.el(list .. "0", list, "li")
			ui.classes(list .. "0", "ws-label")
			ui.text(list .. "0", title)
			ui.el(more .. "0", more, "p")
			for i, row in mine do
				local key = list .. i
				ui.el(key, list, "li")
				ui.el(key .. "n", key, "b")
				ui.text(key .. "n", row.name)
				ui.el(key .. "s", key, "span")
				ui.text(key .. "s", row.reason)
				ui.el(more .. i, more, "p")
				if i < #mine then
					ui.text(more .. i, #mine - i + 1 .. " more")
				end
			end
		end
	end
end

return {
	mount = function(ui, rows)
		ui.el("dock", "", "div")
		ui.classes("dock", "ws")
		draw(ui, rows)
	end,
	update = draw,
}
