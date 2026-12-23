return {
  'stevearc/conform.nvim',
  event = 'VeryLazy',
  config = function()
    local conform = require 'conform'

    conform.setup {
      formatters_by_ft = {
        lua = { 'stylua' },
        python = { 'ruff_organize_imports', 'ruff_format', 'ruff_fix' },
        go = { 'gofumpt', 'golines' },
        json = { 'jq' },
        sh = { 'shfmt' },
        yaml = { 'yamlfmt' },
        markdown = { 'cbfmt' },
        toml = { 'taplo' },
      },
      format_on_save = {
        timeout_ms = 500,
        lsp_format = 'fallback',
      },
    }
  end,
}
