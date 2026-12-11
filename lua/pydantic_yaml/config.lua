-- Options from setup(), and per-project settings from .vscode/settings.json.

local log = require("pydantic_yaml.log")
local util = require("pydantic_yaml.util")

local M = {}

---@class pydantic_yaml.Settings
--- Same names and meaning as the `pydanticYaml.*` VS Code settings.
local DEFAULT_SETTINGS = {
  enable = true,
  models = {},
  pythonPath = "",
  env = {},
  activatePixi = true,
  pixiPath = "",
  extraPaths = {},
  yamlLoader = "yaml:SafeLoader",
  validateOn = "change",
  debounceMs = 400,
  restartOnPythonChange = true,
  timeoutMs = 60000,
  typeHighlighting = true,
  completion = true,
}

---@class pydantic_yaml.Options
M.defaults = {
  --- Attach to buffers of these filetypes.
  filetypes = { "yaml" },
  --- Python interpreter: a path, or a function(root) returning a path or nil.
  --- Takes precedence over `pythonPath` in .vscode/settings.json.
  ---@type string|fun(root: string): string?|nil
  python = nil,
  --- Read `pydanticYaml.*` from <root>/.vscode/settings.json (overrides `settings`).
  read_vscode_settings = true,
  --- Ask before importing a project's Python code for the first time.
  require_trust = true,
  --- Project root for a file: a function(path) returning a folder, or nil for the
  --- default (nearest folder with .vscode/settings.json, else the git root).
  ---@type fun(path: string): string?|nil
  root_dir = nil,
  --- Defaults for every project; .vscode/settings.json overrides them key by key.
  settings = DEFAULT_SETTINGS,
}

M.options = vim.deepcopy(M.defaults)

---@param opts? pydantic_yaml.Options
function M.setup(opts)
  opts = opts or {}
  local merged = vim.tbl_extend("force", vim.deepcopy(M.defaults), opts)
  -- Shallow merge for settings: a `models` or `env` table replaces the default,
  -- as a workspace setting replaces a user setting in VS Code.
  merged.settings = vim.tbl_extend("force", vim.deepcopy(DEFAULT_SETTINGS), opts.settings or {})
  M.options = merged
end

local function exists(path)
  return (vim.uv or vim.loop).fs_stat(path) ~= nil
end

local function realpath(path)
  return (vim.uv or vim.loop).fs_realpath(path) or path
end

--- The project root for a file (the equivalent of the VS Code workspace folder).
---@param path string absolute path of the file
---@return string
function M.root_for(path)
  if M.options.root_dir then
    local custom = M.options.root_dir(path)
    if custom then
      return realpath(custom)
    end
  end
  for dir in vim.fs.parents(path) do
    if exists(dir .. "/.vscode/settings.json") or exists(dir .. "/.git") then
      return realpath(dir)
    end
  end
  return realpath(vim.fs.root(path, { "pixi.toml", "pyproject.toml" }) or vim.fs.dirname(path))
end

--- `path` relative to `root` with `/` separators, or nil if it is outside the root.
---@param root string
---@param path string
---@return string?
function M.relative(root, path)
  path = realpath(path)
  root = root:gsub("[\\/]+$", "")
  local prefix = root .. "/"
  path = path:gsub("\\", "/")
  prefix = prefix:gsub("\\", "/")
  if path:sub(1, #prefix) == prefix then
    return path:sub(#prefix + 1)
  end
  return nil
end

--- Settings for a project: setup() `settings`, overridden by .vscode/settings.json.
---@param root string
---@return pydantic_yaml.Settings, string? # settings, and the settings file used
function M.project_settings(root)
  local settings = vim.deepcopy(M.options.settings)
  if not M.options.read_vscode_settings then
    return settings, nil
  end
  local file = root .. "/.vscode/settings.json"
  local fd = io.open(file, "r")
  if not fd then
    return settings, nil
  end
  local text = fd:read("*a")
  fd:close()
  local ok, parsed = pcall(util.parse_jsonc, text, vim.NIL)
  if not ok or type(parsed) ~= "table" then
    log.warn_once("settings:" .. file, ("pydantic-yaml: could not read %s: %s"):format(file, parsed))
    return settings, nil
  end
  -- Both the flat ("pydanticYaml.models") and the nested ({"pydanticYaml": {...}}) form.
  local nested = type(parsed.pydanticYaml) == "table" and parsed.pydanticYaml or {}
  for key in pairs(DEFAULT_SETTINGS) do
    local value = parsed["pydanticYaml." .. key]
    if value == nil then
      value = nested[key]
    end
    if value ~= nil and value ~= vim.NIL then
      settings[key] = value
    end
  end
  return settings, file
end

return M
