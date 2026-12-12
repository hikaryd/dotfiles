return {
  'nvim-treesitter/nvim-treesitter',
  event = 'VeryLazy',
  cmd = { 'TSInstall', 'TSUpdate', 'TSUninstall', 'TSLog' },
  build = ':TSUpdate',
  dependencies = {
    'nvim-treesitter/nvim-treesitter-textobjects',
  },
  config = function()
    local ts = require('nvim-treesitter')
    ts.setup()

    if vim.fn.executable('tree-sitter') == 1 then
      local wanted = {
        'vim', 'lua', 'vimdoc', 'html', 'css', 'python', 'hurl',
        'javascript', 'typescript', 'rust', 'go', 'bash',
        'markdown', 'markdown_inline', 'dockerfile',
      }
      local installed = {}
      for _, lang in ipairs(ts.get_installed() or {}) do
        installed[lang] = true
      end
      local missing = vim.tbl_filter(function(lang)
        return not installed[lang]
      end, wanted)
      if #missing > 0 then
        pcall(ts.install, missing)
      end
    end

    local group = vim.api.nvim_create_augroup('DotsTreesitter', { clear = true })
    local function attach(buf)
      if not vim.api.nvim_buf_is_valid(buf) or vim.bo[buf].buftype ~= '' then
        return
      end
      if pcall(vim.treesitter.start, buf) then
        local lang = vim.treesitter.language.get_lang(vim.bo[buf].filetype)
        if lang and vim.treesitter.query.get(lang, 'indents') ~= nil then
          vim.bo[buf].indentexpr = "v:lua.require'nvim-treesitter'.indentexpr()"
        end
      end
    end

    vim.api.nvim_create_autocmd('FileType', {
      group = group,
      callback = function(ev)
        attach(ev.buf)
      end,
    })
    for _, buf in ipairs(vim.api.nvim_list_bufs()) do
      if vim.api.nvim_buf_is_loaded(buf) then
        attach(buf)
      end
    end

    require('nvim-treesitter-textobjects').setup({
      select = { lookahead = true },
      move = { set_jumps = true },
    })

    local select = require('nvim-treesitter-textobjects.select')
    local move = require('nvim-treesitter-textobjects.move')
    for lhs, query in pairs({
      ['af'] = '@function.outer',
      ['if'] = '@function.inner',
      ['ac'] = '@class.outer',
      ['ic'] = '@class.inner',
      ['a='] = '@assignment.outer',
      ['i='] = '@assignment.inner',
    }) do
      vim.keymap.set({ 'x', 'o' }, lhs, function()
        select.select_textobject(query, 'textobjects')
      end, { desc = 'TS select ' .. query })
    end

    vim.keymap.set({ 'n', 'x', 'o' }, ']m', function()
      move.goto_next_start('@function.outer', 'textobjects')
    end, { desc = 'Next function start' })
    vim.keymap.set({ 'n', 'x', 'o' }, ']]', function()
      move.goto_next_start('@class.outer', 'textobjects')
    end, { desc = 'Next class start' })
    vim.keymap.set({ 'n', 'x', 'o' }, '[m', function()
      move.goto_previous_start('@function.outer', 'textobjects')
    end, { desc = 'Prev function start' })
    vim.keymap.set({ 'n', 'x', 'o' }, '[[', function()
      move.goto_previous_start('@class.outer', 'textobjects')
    end, { desc = 'Prev class start' })
  end,
}
