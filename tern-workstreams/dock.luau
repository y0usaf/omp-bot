local count = 0

local function draw(ui, rows)
	ui.remove("label")
	ui.remove("more")
	ui.el("more", "dock", "div")
	ui.classes("more", "ws-more")
	for i = 1, count do
		ui.remove("r" .. i)
	end
	count = #rows
	if count > 0 and rows[1].state == "waiting" then
		ui.el("label", "list", "li")
		ui.classes("label", "ws-label")
		ui.text("label", "Waiting on you")
		ui.el("m0", "more", "p")
	end
	for i, row in rows do
		local key = "r" .. i
		ui.el(key, "list", "li")
		ui.classes(key, "ws-" .. row.state)
		ui.el(key .. "n", key, "b")
		ui.text(key .. "n", row.name)
		ui.el(key .. "s", key, "span")
		ui.text(key .. "s", row.reason)
		if i < count then
			ui.el("m" .. i, "more", "p")
			ui.text("m" .. i, count - i + 1 .. " more")
		end
	end
end

return {
	mount = function(ui, rows)
		ui.el("dock", "", "div")
		ui.classes("dock", "ws")
		ui.el("list", "dock", "ul")
		draw(ui, rows)
	end,
	update = draw,
}
