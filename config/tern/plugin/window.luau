local HOME = tern.getenv("HOME") or ""
local DOTS = HOME .. "/.local/bin/dots"
local SCRATCH = "scratch"
local RATIOS = tern.plugin.data .. "/ratios.json"

local current_pane: { [number]: number } = {}
local previous_pane: { [number]: number } = {}
local current_session: number? = nil
local previous_session: number? = nil
local popup_owner: { [number]: number } = {}

local function set_ratios(cx, saved)
	for _, entry in saved do
		local tab = cx.session:tab_of(entry.pane)
		local layout = tab and cx.session:layout(tab)
		local function walk(node, want)
			if type(want) ~= "table" or not node[1] then
				return
			end
			cx.layout:set_ratio(tab, node.id, want.ratio)
			walk(node[1], want.a)
			walk(node[2], want.b)
		end
		if layout then
			walk(layout.root, entry.tree)
		end
	end
end

local function apply_ratios(cx)
	if not tern.fs.exists(RATIOS) then
		return
	end
	local ok, saved = pcall(function()
		return tern.json.decode(tern.fs.read(RATIOS))
	end)
	tern.fs.remove(RATIOS)
	if not ok or type(saved) ~= "table" then
		cx:toast("error", "Размеры панелей из tmux не прочитаны")
		return
	end
	set_ratios(cx, saved)
	-- Первые события приходят раньше, чем окно получает все новые вкладки от демона.
	for _, delay in { 700, 2000 } do
		tern.timer(delay, function(later)
			set_ratios(later, saved)
		end)
	end
end

local function note_session(cx)
	local session = cx.sessions:current()
	if session and session.id ~= current_session then
		previous_session = current_session
		current_session = session.id
	end
end

tern.on("window_start", function(cx)
	note_session(cx)
	apply_ratios(cx)
end)

tern.on("focus", function(ev, cx)
	if ev.tab and ev.pane and current_pane[ev.tab] ~= ev.pane then
		previous_pane[ev.tab] = current_pane[ev.tab]
		current_pane[ev.tab] = ev.pane
	end
	note_session(cx)
	apply_ratios(cx)
end)

tern.on("pane_closed", function(ev, cx)
	local owner = popup_owner[ev.pane]
	popup_owner[ev.pane] = nil
	if owner and cx.session:pane(owner) then
		cx.layout:focus(owner)
	end
end)

local function popup(cx, command: string)
	local owner = cx.session:focused()
	if not owner then
		return
	end
	local pane = cx.layout:split(owner, "right", { command = command })
	if pane then
		popup_owner[pane] = owner
		cx:command("zoom")
	end
end

local function leaves(node, out: { number })
	if node[1] then
		leaves(node[1], out)
		leaves(node[2], out)
	else
		table.insert(out, node.pane)
	end
	return out
end

local function swap(cx, step: number)
	local pane = cx.session:focused()
	local tab = pane and cx.session:tab_of(pane)
	local layout = tab and cx.session:layout(tab)
	if not layout then
		return
	end
	local panes = leaves(layout.root, {})
	local at = table.find(panes, pane)
	if at and #panes > 1 then
		cx.layout:move(pane, panes[(at - 1 + step) % #panes + 1], "swap")
	end
end

local function step_session(cx, step: number)
	local sessions = cx.sessions:list()
	for at, session in sessions do
		if session.current then
			cx.sessions:switch(sessions[(at - 1 + step) % #sessions + 1].id)
			return
		end
	end
end

local function find_session(cx, name: string)
	for _, session in cx.sessions:list() do
		if session.name == name then
			return session
		end
	end
	return nil
end

local function last_session(cx)
	for _, session in cx.sessions:list() do
		if session.id == previous_session then
			cx.sessions:switch(session.id)
			return
		end
	end
	step_session(cx, -1)
end

local function open_session(cx, name: string, cwd: string)
	local session = find_session(cx, name)
	if session then
		cx.sessions:switch(session.id)
	else
		cx.sessions:create({ name = name, cwd = cwd })
	end
end

local function command(id: string, title: string, icon: string, run)
	tern.command({ id = id, title = title, icon = icon, run = run })
end

command("last_pane", "Предыдущая панель", "history", function(cx)
	local pane = cx.session:focused()
	local tab = pane and cx.session:tab_of(pane)
	local previous = tab and previous_pane[tab]
	if previous and cx.session:tab_of(previous) == tab then
		cx.layout:focus(previous)
	else
		cx:command("next_pane")
	end
end)
command("swap_previous", "Поменять с предыдущей панелью", "terminal", function(cx)
	swap(cx, -1)
end)
command("swap_next", "Поменять со следующей панелью", "terminal", function(cx)
	swap(cx, 1)
end)
command("previous_session", "Предыдущая сессия по списку", "layers", function(cx)
	step_session(cx, -1)
end)
command("next_session", "Следующая сессия по списку", "layers", function(cx)
	step_session(cx, 1)
end)
command("last_session", "Последняя сессия", "history", last_session)
command("close_session", "Закрыть сессию…", "layers", function(cx)
	local session = cx.sessions:current()
	cx:pick({
		placeholder = "Закрыть сессию " .. session.name .. "?",
		items = {
			{ label = "Оставить", close = false },
			{ label = "Закрыть " .. session.name, detail = "программы завершатся", close = true },
		},
	}):next(function(answer, _err, cx)
		if answer and answer.close and cx then
			cx.sessions:close(session.id)
		end
	end)
end)
command("scratch", "Scratch", "terminal", function(cx)
	local session = cx.sessions:current()
	if session and session.name == SCRATCH then
		last_session(cx)
	else
		local pane = cx.session:focused()
		local info = pane and cx.session:pane(pane)
		open_session(cx, SCRATCH, if info and info.cwd and info.cwd ~= "" then info.cwd else HOME)
	end
end)
command("projects", "Проекты…", "folder", function(cx)
	tern.process.run({ DOTS, "projects", "list", "--json" }, { timeout_ms = 15000 }, function(result, cx)
		local ok, projects = pcall(tern.json.decode, result.stdout)
		if result.status ~= 0 or not ok or type(projects) ~= "table" then
			cx:toast("error", "dots projects не ответил", result.stderr:sub(1, 200))
			return
		end
		if #projects == 0 then
			cx:toast("info", "Проектов пока нет", "dots projects refresh")
			return
		end
		local items = {}
		for _, project in projects do
			table.insert(items, { label = project.name, detail = project.path, path = project.path })
		end
		cx:pick({ placeholder = "Проект", icon = "folder", action = "открыть", items = items }):next(function(item, _err, cx)
			if item and cx then
				open_session(cx, item.label, item.path)
			end
		end)
	end)
end)
local function save_text(cx, lines: number): string?
	local pane = cx.session:focused()
	local text = pane and cx.session:read(pane, { as = "text", lines = lines, max_chars = 64000 })
	if type(text) ~= "string" then
		cx:toast("warning", "В этой панели нет текста терминала")
		return nil
	end
	local file = tern.plugin.data .. "/screen.txt"
	tern.fs.write(file, text)
	return file
end

-- Команды popup разбирает nu: внутри одинарных кавычек экранирования в нём нет.
command("refs", "Ссылки на экране…", "link", function(cx)
	local file = save_text(cx, 200)
	if file then
		popup(cx, "sh -c 'dots refs --stdin < \"" .. file .. "\"'")
	end
end)
-- Начало "exec nvim -u " узнаёт config/tern/bin/nu и запускает команду без nu.
command("copy_mode", "История панели в nvim", "file", function(cx)
	local file = save_text(cx, 2000)
	if file then
		popup(cx, "exec nvim -u '" .. HOME .. "/.config/nvim/history.lua' --noplugin -n -i NONE -R '+$' '" .. file .. "'")
	end
end)
command("gitui", "gitui", "branch", function(cx)
	popup(cx, "gitui")
end)
command("menu", "Меню dots", "terminal", function(cx)
	popup(cx, "dots menu")
end)
command("clip", "Буфер обмена dots", "copy", function(cx)
	popup(cx, "dots clip")
end)
command("status", "Состояние проекта", "terminal", function(cx)
	popup(cx, "dots status --interactive")
end)
command("tmux_sizes", "Применить размеры панелей из tmux", "terminal", apply_ratios)
