-- pydantic-yaml: validate YAML files against Pydantic models in Neovim.
-- See :help pydantic-yaml.

local config = require("pydantic_yaml.config")
local log = require("pydantic_yaml.log")
local server = require("pydantic_yaml.server")
local trust = require("pydantic_yaml.trust")
local util = require("pydantic_yaml.util")

local M = {}

--- Configure the plugin. Optional: without it, the defaults apply.
---@param opts? pydantic_yaml.Options
function M.setup(opts)
  config.setup(opts)
  for _, s in pairs(server.servers) do
    s:restart("setup() called")
  end
  M.attach_all()
end

local function is_candidate(bufnr)
  return vim.api.nvim_buf_is_valid(bufnr)
    and vim.bo[bufnr].buftype == ""
    and vim.tbl_contains(config.options.filetypes, vim.bo[bufnr].filetype)
    and vim.api.nvim_buf_get_name(bufnr) ~= ""
end

--- Attach the in-process language server to a buffer (one server per project root).
---@param bufnr? integer
---@return integer? client_id
function M.attach(bufnr)
  bufnr = (bufnr == nil or bufnr == 0) and vim.api.nvim_get_current_buf() or bufnr
  if not is_candidate(bufnr) then
    return nil
  end
  local root = config.root_for(vim.api.nvim_buf_get_name(bufnr))
  return vim.lsp.start({
    name = server.NAME,
    cmd = server.cmd(root),
    root_dir = root,
  }, { bufnr = bufnr })
end

function M.attach_all()
  for _, bufnr in ipairs(vim.api.nvim_list_bufs()) do
    if vim.api.nvim_buf_is_loaded(bufnr) then
      M.attach(bufnr)
    end
  end
end

--- The server and document for a buffer, if it is attached.
---@return pydantic_yaml.Server?, pydantic_yaml.Doc?, string?
local function server_for(bufnr)
  bufnr = (bufnr == nil or bufnr == 0) and vim.api.nvim_get_current_buf() or bufnr
  local uri = vim.uri_from_bufnr(bufnr)
  for _, s in pairs(server.servers) do
    if s.docs[uri] then
      return s, s:doc(uri), uri
    end
  end
  return nil
end

--- The model a buffer is validated against, as { model, source }, or nil.
---@param bufnr? integer
---@return { model: string, source: string }?
function M.binding(bufnr)
  local _, doc = server_for(bufnr)
  return doc and doc.binding or nil
end

--- Short model name for a statusline ("TrainConfig"), or "" when none applies.
---@param bufnr? integer
---@return string
function M.status(bufnr)
  local b = M.binding(bufnr)
  return b and util.short_model_name(b.model) or ""
end

--- Restart every worker (reload models and settings).
---@param reason? string
function M.restart(reason)
  for _, s in pairs(server.servers) do
    s:restart(reason or "restart command")
  end
end

--- Validate the current buffer now.
function M.validate()
  local s, _, uri = server_for(0)
  if not s then
    vim.notify("pydantic-yaml: this buffer is not attached (not a YAML file with a name?)", vim.log.levels.INFO)
    return
  end
  s:validate(uri, function()
    vim.notify(
      "pydantic-yaml: no Pydantic model for this file. Add '# pydantic-model: package.module:ClassName' near "
        .. "the top, or map a glob in `pydanticYaml.models` (.vscode/settings.json) or setup({ settings = { models } }).",
      vim.log.levels.INFO
    )
  end)
end

--- Print what applies to the current buffer.
function M.info()
  local bufnr = vim.api.nvim_get_current_buf()
  local s, doc = server_for(bufnr)
  local root = s and s.root or (vim.api.nvim_buf_get_name(bufnr) ~= "" and config.root_for(vim.api.nvim_buf_get_name(bufnr)))
  local lines = {
    "root:      " .. tostring(root or "-"),
    "attached:  " .. tostring(s ~= nil),
    "model:     " .. (doc and doc.binding and ("%s (from %s)"):format(doc.binding.model, doc.binding.source) or "-"),
    "settings:  " .. tostring(s and s.settings_file or "(setup() only)"),
    "trusted:   " .. tostring(root and trust.is_trusted(root)),
    "python:    " .. tostring(s and s.python or "(starts on first validation)"),
  }
  local w = s and s.worker
  if w and w.ready_info then
    lines[#lines + 1] = ("worker:    python=%s pydantic=%s pyyaml=%s"):format(
      tostring(w.ready_info.python), tostring(w.ready_info.pydantic), tostring(w.ready_info.pyyaml))
  end
  vim.notify(table.concat(lines, "\n"), vim.log.levels.INFO, { title = "pydantic-yaml" })
end

function M.show_log()
  log.show()
end

--- Trust (or stop trusting) the current buffer's project root.
---@param trusted boolean
function M.trust(trusted)
  local name = vim.api.nvim_buf_get_name(0)
  local root = name ~= "" and config.root_for(name) or vim.fn.getcwd()
  trust.set(root, trusted)
  vim.notify(("pydantic-yaml: %s %s"):format(trusted and "trusted" or "no longer trusting", root), vim.log.levels.INFO)
  local s = server.servers[root]
  if s then
    s:restart(trusted and "trusted" or "untrusted")
  end
end

-- --------------------------------------------------------------------------- --
-- Restart when model code or the environment changes (files written in Neovim)
-- --------------------------------------------------------------------------- --

local restart_timer
--- Called on BufWritePost of *.py, pixi.toml, pixi.lock, pyproject.toml and settings.json.
---@param path string
function M.on_project_file_written(path)
  local is_settings = path:match("[\\/]%.vscode[\\/]settings%.json$") ~= nil
  local due = {}
  for root, s in pairs(server.servers) do
    if config.relative(root, path) and (is_settings or s.settings.restartOnPythonChange ~= false) then
      due[#due + 1] = s
    end
  end
  if #due == 0 then
    return
  end
  if restart_timer then
    restart_timer:stop()
    restart_timer:close()
  end
  restart_timer = (vim.uv or vim.loop).new_timer()
  restart_timer:start(300, 0, vim.schedule_wrap(function()
    restart_timer:close()
    restart_timer = nil
    for _, s in ipairs(due) do
      s:restart(vim.fn.fnamemodify(path, ":~:.") .. " changed")
    end
  end))
end

-- --------------------------------------------------------------------------- --
-- Highlights for type highlighting (semantic tokens)
-- --------------------------------------------------------------------------- --

M.HIGHLIGHT_LINKS = {
  ["@lsp.type.pydanticString"] = "@string",
  ["@lsp.type.pydanticInteger"] = "@number",
  ["@lsp.type.pydanticFloat"] = "@number.float",
  ["@lsp.type.pydanticBoolean"] = "@boolean",
  ["@lsp.type.pydanticNull"] = "@constant.builtin",
  ["@lsp.type.pydanticEnum"] = "@lsp.type.enumMember",
}

--- Default links; a colorscheme or the user can override any of these groups.
function M.set_highlights()
  for group, link in pairs(M.HIGHLIGHT_LINKS) do
    vim.api.nvim_set_hl(0, group, { link = link, default = true })
  end
end

return M
