local count = 0

local function draw(ui, rows)
	for i = 1, count do
		ui.remove("r" .. i)
	end
	count = #rows
	for i, row in rows do
		local key = "r" .. i
		ui.el(key, "list", "li")
		ui.classes(key, "ws-" .. row.state)
		ui.el(key .. "n", key, "b")
		ui.text(key .. "n", row.name)
		ui.el(key .. "s", key, "span")
		ui.text(key .. "s", row.reason)
	end
end

return {
	mount = function(ui, rows)
		ui.el("list", "", "ul")
		ui.classes("list", "ws")
		draw(ui, rows)
	end,
	update = draw,
}
