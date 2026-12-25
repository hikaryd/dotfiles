-- Минимальный нативный плагин-менеджер для Neovim.
-- Плагины хранятся в pack/dots/opt и загружаются только по заявленным триггерам.
local M = {}

local uv = vim.uv or vim.loop
local opt_dir = vim.fn.stdpath("data") .. "/site/pack/dots/opt"

local function guarded(what, fn, ...)
	local ok, err = pcall(fn, ...)
	if not ok then
		vim.notify("[pack] " .. what .. ": " .. tostring(err), vim.log.levels.ERROR)
	end
	return ok, err
end

local function repo_name(spec)
	local src = spec[1] or ""
	return ((src:match("([^/]+)$") or src):gsub("%.git$", ""))
end

local function plugin_path(name)
	return opt_dir .. "/" .. name
end

local function normalize(spec)
	return type(spec) == "string" and { spec } or spec
end

local function as_list(mod)
	if type(mod) ~= "table" then
		return {}
	end
	return type(mod[1]) == "string" and { mod } or mod
end

local function import_module(mod_path)
	local ok, mod = pcall(require, mod_path)
	if ok then
		return as_list(mod)
	end

	local files = vim.api.nvim_get_runtime_file("lua/" .. mod_path:gsub("%.", "/") .. "/*.lua", true)
	local specs = {}
	table.sort(files)
	for _, file in ipairs(files) do
		local name = file:match("([^/]+)%.lua$")
		if name and name ~= "init" then
			local loaded, value = guarded(name, require, mod_path .. "." .. name)
			if loaded then
				vim.list_extend(specs, as_list(value))
			end
		end
	end
	return specs
end

local function merge_spec(target, incoming)
	for k, v in pairs(incoming) do
		if k ~= "_dependency_names" and k ~= "_top_level" and k ~= "dependencies" then
			target[k] = v
		end
	end
end

local function collect(raw_specs)
	local specs, by_name = {}, {}
	local function visit(items, top_level)
		for _, raw in ipairs(items) do
			local spec = normalize(raw)
			if spec.import then
				visit(import_module(spec.import), true)
			elseif spec[1] then
				local name = repo_name(spec)
				local current = by_name[name]
				if not current then
					current = spec
					current._dependency_names = {}
					current._top_level = top_level
					by_name[name] = current
					table.insert(specs, current)
				elseif top_level then
					merge_spec(current, spec)
					current._top_level = true
				end
				for _, raw_dep in ipairs(spec.dependencies or {}) do
					local dep = normalize(raw_dep)
					if dep[1] then
						local dep_name = repo_name(dep)
						if not vim.tbl_contains(current._dependency_names, dep_name) then
							table.insert(current._dependency_names, dep_name)
						end
						visit({ dep }, false)
					end
				end
			end
		end
	end
	visit(raw_specs, true)
	return specs, by_name
end

local function clone(spec)
	local name = repo_name(spec)
	local destination = plugin_path(name)
	if uv.fs_stat(destination) then
		return false
	end
	vim.notify("[pack] installing " .. name, vim.log.levels.INFO)
	local cmd = { "git", "clone", "--filter=blob:none", "--depth=1" }
	if spec.branch then
		vim.list_extend(cmd, { "-b", spec.branch })
	end
	vim.list_extend(cmd, { "https://github.com/" .. spec[1] .. ".git", destination })
	local output = vim.fn.system(cmd)
	if vim.v.shell_error ~= 0 then
		vim.notify("[pack] failed to clone " .. name .. ": " .. output, vim.log.levels.ERROR)
		return false
	end
	return true
end

local function run_build(command, directory)
	if type(command) == "function" then
		command()
	elseif command:sub(1, 1) == ":" then
		vim.cmd(command:sub(2))
	else
		local output = vim.fn.system("cd " .. vim.fn.shellescape(directory) .. " && " .. command)
		if vim.v.shell_error ~= 0 then
			error("build failed: " .. output)
		end
	end
end

local function head_commit(directory)
	local output = vim.trim(vim.fn.system({ "git", "-C", directory, "rev-parse", "HEAD" }))
	return vim.v.shell_error == 0 and output or nil
end

local function build_marker(name)
	return plugin_path(name) .. "/.git/dots-built"
end

-- Отметка с коммитом ставится только после удачной сборки, поэтому PackUpdate повторит пропущенную или упавшую.
local function build(spec)
	local name = repo_name(spec)
	guarded(name, function()
		for _, dependency in ipairs(spec._dependency_names) do
			vim.cmd("packadd " .. vim.fn.fnameescape(dependency))
		end
		vim.cmd("packadd " .. vim.fn.fnameescape(name))
		run_build(spec.build, plugin_path(name))
		vim.fn.writefile({ head_commit(plugin_path(name)) or "" }, build_marker(name))
	end)
end

local function needs_build(spec)
	local marker = build_marker(repo_name(spec))
	local built = vim.fn.filereadable(marker) == 1 and vim.fn.readfile(marker)[1] or nil
	return built == nil or built ~= head_commit(plugin_path(repo_name(spec)))
end

local function module_name(spec)
	if spec.main then
		return spec.main
	end
	return repo_name(spec):gsub("%.nvim$", ""):gsub("%.lua$", "")
end

local function configure(spec)
	local opts = spec.opts or {}
	if type(opts) == "function" then
		local defaults = {}
		opts = opts(spec, defaults) or defaults
	end
	for _, key in ipairs(spec.keys or {}) do
		if type(key) == "table" and key[1] and key[2] ~= nil then
			vim.keymap.set(key.mode or "n", key[1], key[2], {
				desc = key.desc,
				silent = key.silent ~= false,
				noremap = key.noremap ~= false,
				expr = key.expr,
				nowait = key.nowait,
			})
		end
	end
	if type(spec.config) == "function" then
		guarded(repo_name(spec), spec.config, spec, opts)
	elseif spec.opts ~= nil or spec.config == true then
		local ok, mod = guarded(repo_name(spec), require, module_name(spec))
		if ok and type(mod.setup) == "function" then
			guarded(repo_name(spec), mod.setup, opts)
		end
	end
end

local function is_lazy(spec)
	if spec.lazy == false then
		return false
	end
	return spec.event ~= nil or spec.ft ~= nil or spec.cmd ~= nil or not spec._top_level
end

local function values(value)
	if value == nil then
		return {}
	end
	return type(value) == "table" and value or { value }
end

function M.setup(raw_specs)
	vim.fn.mkdir(opt_dir, "p")

	local specs, by_name = collect(raw_specs)
	M._plugins, M._by_name, M._loaded = specs, by_name, {}
	local fresh = {}
	for _, spec in ipairs(specs) do
		fresh[repo_name(spec)] = clone(spec)
	end

	local function load(name)
		if M._loaded[name] then
			return
		end
		local spec = by_name[name]
		if not spec then
			return
		end
		M._loaded[name] = true
		for _, dependency in ipairs(spec._dependency_names) do
			load(dependency)
		end
		vim.cmd("packadd " .. vim.fn.fnameescape(name))
		if fresh[name] and spec.build then
			fresh[name] = nil
			build(spec)
		end
		configure(spec)
	end
	M.load = load

	table.sort(specs, function(a, b)
		return (a.priority or 50) > (b.priority or 50)
	end)
	local group = vim.api.nvim_create_augroup("DotsPluginLoader", { clear = true })

	for _, spec in ipairs(specs) do
		local name = repo_name(spec)
		if type(spec.init) == "function" then
			guarded(name, spec.init, spec)
		end
		if not is_lazy(spec) then
			load(name)
		else
			for _, event in ipairs(values(spec.event)) do
				if event == "VeryLazy" then
					vim.api.nvim_create_autocmd("User", {
						group = group,
						pattern = "VeryLazy",
						once = true,
						callback = function()
							load(name)
						end,
					})
				else
					vim.api.nvim_create_autocmd(event, {
						group = group,
						once = true,
						callback = function()
							load(name)
						end,
					})
				end
			end
			if spec.ft then
				vim.api.nvim_create_autocmd("FileType", {
					group = group,
					pattern = values(spec.ft),
					once = true,
					callback = function()
						load(name)
					end,
				})
			end
			for _, command in ipairs(values(spec.cmd)) do
				vim.api.nvim_create_user_command(command, function(ctx)
					pcall(vim.api.nvim_del_user_command, command)
					load(name)
					local range = ctx.range > 0 and (ctx.line1 .. "," .. ctx.line2) or ""
					vim.cmd(ctx.mods .. " " .. range .. command .. (ctx.bang and "!" or "") .. " " .. ctx.args)
				end, { bang = true, nargs = "*", range = true })
			end
		end
	end

	for _, spec in ipairs(specs) do
		local name = repo_name(spec)
		if fresh[name] and spec.build then
			fresh[name] = nil
			build(spec)
		end
	end

	vim.schedule(function()
		vim.api.nvim_exec_autocmds("User", { pattern = "VeryLazy", modeline = false })
	end)
end

function M.update()
	local count = 0
	for _, spec in ipairs(M._plugins or {}) do
		local path = plugin_path(repo_name(spec))
		if uv.fs_stat(path) then
			vim.fn.system({ "git", "-C", path, "pull", "--ff-only" })
			count = count + 1
		end
	end
	-- После обновления всех зависимостей.
	for _, spec in ipairs(M._plugins or {}) do
		if spec.build and uv.fs_stat(plugin_path(repo_name(spec))) and needs_build(spec) then
			build(spec)
		end
	end
	vim.notify("[pack] updated " .. count .. " plugins", vim.log.levels.INFO)
end

function M.list()
	local lines = {}
	for _, spec in ipairs(M._plugins or {}) do
		local name = repo_name(spec)
		table.insert(lines, ("  %s  [%s]"):format(name, M._loaded[name] and "loaded" or "lazy"))
	end
	vim.notify(table.concat(lines, "\n"), vim.log.levels.INFO)
end

vim.api.nvim_create_user_command("PackUpdate", M.update, { desc = "Update all plugins" })
vim.api.nvim_create_user_command("PackList", M.list, { desc = "List installed plugins" })

return M
