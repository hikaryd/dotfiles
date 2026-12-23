return {
  'lambdalisue/vim-suda',
  event = 'VeryLazy',
  config = function()
    vim.cmd [[cab ss SudaWrite]]
  end,
}
