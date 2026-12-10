-- Which Python runs the worker, and with which environment variables.
-- Mirrors src/environment.ts and the interpreter discovery in src/extension.ts.

local config = require("pydantic_yaml.config")
local log = require("pydantic_yaml.log")
local util = require("pydantic_yaml.util")

local M = {}

local is_win = vim.fn.has("win32") == 1

local function executable(path)
  return path and path ~= "" and vim.fn.executable(path) == 1
end

local function venv_python(prefix)
  return prefix .. (is_win and "/Scripts/python.exe" or "/bin/python")
end

--- The interpreter for a project, in order: setup() `python`, `pythonPath`,
--- an activated virtualenv ($VIRTUAL_ENV), .pixi/envs/default, .venv, python3.
---@param root string
---@param settings pydantic_yaml.Settings
---@return string python, string source
function M.resolve_python(root, settings)
  local opt = config.options.python
  if type(opt) == "function" then
    opt = opt(root)
  end
  if type(opt) == "string" and opt ~= "" then
    return util.expand_vars(opt, root, os.getenv), "setup({ python })"
  end
  local configured = vim.trim(settings.pythonPath or "")
  if configured ~= "" then
    return util.expand_vars(configured, root, os.getenv), "pythonPath"
  end
  local venv = os.getenv("VIRTUAL_ENV")
  if venv and venv ~= "" and executable(venv_python(venv)) then
    return venv_python(venv), "$VIRTUAL_ENV"
  end
  local pixi_default = root .. (is_win and "/.pixi/envs/default/python.exe" or "/.pixi/envs/default/bin/python")
  if executable(pixi_default) then
    return pixi_default, ".pixi/envs/default"
  end
  if executable(venv_python(root .. "/.venv")) then
    return venv_python(root .. "/.venv"), ".venv"
  end
  return is_win and "python" or "python3", "PATH"
end

--- The pixi executable: `pixiPath`, then PATH, then $PIXI_HOME/bin or ~/.pixi/bin.
---@param configured string?
---@return string?
function M.find_pixi(configured)
  if configured and configured ~= "" then
    return configured
  end
  local exe = is_win and "pixi.exe" or "pixi"
  local on_path = vim.fn.exepath(exe)
  if on_path ~= "" then
    return on_path
  end
  local home = os.getenv("PIXI_HOME") or (vim.fn.expand("~") .. "/.pixi")
  local fallback = home .. "/bin/" .. exe
  return executable(fallback) and fallback or nil
end

--- Runs `pixi shell-hook --json` and passes the variables pixi activation sets to `cb`.
--- `--frozen` keeps pixi from rewriting pixi.lock on the user's behalf.
local function pixi_activation(pixi, project_root, env_name, base_env, timeout_ms, cb)
  local args = { pixi, "shell-hook", "--json", "--frozen", "--manifest-path", project_root, "--environment", env_name }
  local ok, err = pcall(vim.system, args, {
    cwd = project_root,
    env = base_env,
    clear_env = true,
    text = true,
    timeout = timeout_ms,
  }, function(res)
    vim.schedule(function()
      if res.code ~= 0 then
        return cb(nil, ("'%s' failed: %s"):format(table.concat(args, " "), vim.trim(res.stderr or "")))
      end
      local decoded, data = pcall(vim.json.decode, res.stdout or "")
      local vars = decoded and type(data) == "table" and data.environment_variables
      if type(vars) ~= "table" then
        return cb(nil, "could not parse pixi shell-hook output")
      end
      cb(vars)
    end)
  end)
  if not ok then
    cb(nil, tostring(err))
  end
end

--- Builds the worker's environment: Neovim's environment, then pixi activation
--- (for a pixi interpreter), then the `env` setting.
---@param python string
---@param root string
---@param settings pydantic_yaml.Settings
---@param cb fun(env: table<string, string>)
function M.build(python, root, settings, cb)
  local env = vim.fn.environ()

  local function finish()
    local user_env = settings.env
    if type(user_env) == "table" and next(user_env) then
      local names = {}
      for _, name in ipairs(util.keys(user_env)) do
        local value = user_env[name]
        if value == vim.NIL or value == false then
          env[name] = nil
        else
          env[name] = util.expand_vars(tostring(value), root, function(n)
            return env[n]
          end)
        end
        names[#names + 1] = name
      end
      log.write("env setting set: " .. table.concat(names, ", "))
    end
    cb(env)
  end

  local pixi_env = util.pixi_env_of(python)
  if not pixi_env or settings.activatePixi == false then
    return finish()
  end
  local pixi = M.find_pixi(vim.trim(settings.pixiPath or ""))
  if not pixi then
    log.warn_once(
      "pixi-missing",
      "pydantic-yaml: the interpreter is a pixi environment but the pixi executable was not found, "
        .. "so pixi activation variables are not set. Set `pixiPath`."
    )
    return finish()
  end
  pixi_activation(pixi, pixi_env.project_root, pixi_env.env_name, env, settings.timeoutMs, function(vars, err)
    if not vars then
      log.warn_once("pixi-failed", "pydantic-yaml: pixi activation failed, continuing without it. " .. err)
      return finish()
    end
    local changed = {}
    for name, value in pairs(vars) do
      if env[name] ~= value then
        changed[#changed + 1] = name
      end
      env[name] = value
    end
    table.sort(changed)
    -- names only: values can hold secrets
    log.write(("pixi activation (%s) set %d variables: %s"):format(pixi_env.env_name, #changed, table.concat(changed, ", ")))
    finish()
  end)
end

--- `sys.path` entries for the worker: the root, root/src, then `extraPaths`.
---@param root string
---@param settings pydantic_yaml.Settings
---@return string[]
function M.extra_paths(root, settings)
  local paths = { root }
  if vim.fn.isdirectory(root .. "/src") == 1 then
    paths[#paths + 1] = root .. "/src"
  end
  for _, p in ipairs(settings.extraPaths or {}) do
    local is_abs = p:match("^/") or p:match("^%a:[\\/]")
    paths[#paths + 1] = vim.fs.normalize(is_abs and p or (root .. "/" .. p))
  end
  return paths
end

return M
