local M = {}

function M.setup()
  require('core.dots_style').setup()
  local api = vim.api

  vim.o.updatetime = 100

  local GENERAL = api.nvim_create_augroup('UserGeneral', { clear = true })

  -- Подсветка yank'а
  api.nvim_create_autocmd('TextYankPost', {
    group = GENERAL,
    callback = function()
      (vim.hl or vim.highlight).on_yank { higroup = 'IncSearch', timeout = 100 }
    end,
  })

  -- Быстрые буферы, закрываемые на 'q'
  api.nvim_create_autocmd('FileType', {
    group = GENERAL,
    pattern = {
      'qf',
      'help',
      'man',
      'lspinfo',
      'startuptime',
    },
    callback = function(ev)
      vim.bo[ev.buf].buflisted = false
      vim.keymap.set('n', 'q', '<cmd>close<CR>', { buffer = ev.buf, silent = true })
    end,
  })
end

return M
