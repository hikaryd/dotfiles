-- Просмотр истории панели Tern (ctrl+a v). Обычный init.lua с плагинами заметно задерживает открытие.
local p = require("core.palette")

vim.g.mapleader = " "
vim.o.termguicolors = true
vim.o.number = true
vim.o.relativenumber = true
vim.o.cursorline = true
vim.o.wrap = false
vim.o.ignorecase = true
vim.o.smartcase = true
vim.o.scrolloff = 5
vim.o.laststatus = 0
vim.o.showmode = false
vim.o.swapfile = false
vim.o.modeline = false
vim.o.mouse = "a"
vim.o.clipboard = "unnamedplus"
vim.opt.shortmess:append("FI")
if vim.fn.has("mac") == 1 then
	vim.g.clipboard = {
		name = "pbcopy",
		copy = { ["+"] = "pbcopy", ["*"] = "pbcopy" },
		paste = { ["+"] = "pbpaste", ["*"] = "pbpaste" },
		cache_enabled = 0,
	}
end

for group, style in pairs({
	Normal = { fg = p.fg },
	LineNr = { fg = p.muted },
	CursorLine = { bg = p.line },
	CursorLineNr = { fg = p.accent, bold = true },
	Visual = { bg = p.selection },
	Search = { fg = p.accent, bg = p.selection },
	CurSearch = { fg = p.bg, bg = p.accent, bold = true },
	IncSearch = { fg = p.bg, bg = p.accent, bold = true },
	EndOfBuffer = { fg = p.border },
	NonText = { fg = p.border },
	ErrorMsg = { fg = p.error },
	WarningMsg = { fg = p.warning },
}) do
	vim.api.nvim_set_hl(0, group, style)
end

for _, key in ipairs({ "q", "й" }) do
	vim.keymap.set("n", key, "<cmd>qa!<CR>", { nowait = true })
end
vim.keymap.set("n", "<Esc>", "<cmd>nohlsearch<CR>")
