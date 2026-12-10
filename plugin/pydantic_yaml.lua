-- Loaded automatically by Neovim. Configuration is optional: see :help pydantic-yaml.
if vim.g.loaded_pydantic_yaml then
  return
end
vim.g.loaded_pydantic_yaml = 1

if vim.fn.has("nvim-0.10") ~= 1 then
  vim.notify("pydantic-yaml needs Neovim 0.10 or newer", vim.log.levels.WARN)
  return
end

local group = vim.api.nvim_create_augroup("pydantic_yaml", { clear = true })

vim.api.nvim_create_autocmd("FileType", {
  group = group,
  callback = function(args)
    if vim.g.pydantic_yaml_autostart ~= false then
      require("pydantic_yaml").attach(args.buf)
    end
  end,
})

vim.api.nvim_create_autocmd("BufWritePost", {
  group = group,
  pattern = { "*.py", "pixi.toml", "pixi.lock", "pyproject.toml", "settings.json" },
  callback = function(args)
    if package.loaded["pydantic_yaml.server"] then -- nothing to restart otherwise
      require("pydantic_yaml").on_project_file_written(vim.api.nvim_buf_get_name(args.buf))
    end
  end,
})

vim.api.nvim_create_autocmd("ColorScheme", {
  group = group,
  callback = function()
    require("pydantic_yaml").set_highlights()
  end,
})
require("pydantic_yaml").set_highlights()

local subcommands = {
  validate = function()
    require("pydantic_yaml").validate()
  end,
  restart = function()
    require("pydantic_yaml").restart()
  end,
  log = function()
    require("pydantic_yaml").show_log()
  end,
  info = function()
    require("pydantic_yaml").info()
  end,
  trust = function()
    require("pydantic_yaml").trust(true)
  end,
  untrust = function()
    require("pydantic_yaml").trust(false)
  end,
}

vim.api.nvim_create_user_command("PydanticYaml", function(cmd)
  local name = cmd.fargs[1] or "info"
  local fn = subcommands[name]
  if not fn then
    vim.notify("PydanticYaml: unknown subcommand '" .. name .. "'", vim.log.levels.ERROR)
    return
  end
  fn()
end, {
  nargs = "?",
  desc = "pydantic-yaml: validate | restart | log | info | trust | untrust",
  complete = function(lead)
    return vim.tbl_filter(function(s)
      return s:find(lead, 1, true) == 1
    end, vim.tbl_keys(subcommands))
  end,
})

-- Buffers opened before the plugin loaded (e.g. lazy-loaded on ft=yaml).
if vim.g.pydantic_yaml_autostart ~= false then
  vim.schedule(function()
    require("pydantic_yaml").attach_all()
  end)
end
