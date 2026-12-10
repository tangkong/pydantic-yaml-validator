-- Validation imports and runs the project's Python code (and may run pixi
-- activation scripts), so it is gated per project root, as VS Code gates it on
-- workspace trust. Decisions are stored in stdpath("state")/pydantic_yaml/trust.json.

local config = require("pydantic_yaml.config")
local log = require("pydantic_yaml.log")

local M = {}

local declined = {} -- roots declined in this session: not asked again until :PydanticYaml trust
local asking = {} -- root -> callbacks waiting on an open prompt

local function store_path()
  return vim.fn.stdpath("state") .. "/pydantic_yaml/trust.json"
end

local function load()
  local fd = io.open(store_path(), "r")
  if not fd then
    return {}
  end
  local ok, data = pcall(vim.json.decode, fd:read("*a"))
  fd:close()
  return (ok and type(data) == "table") and data or {}
end

local function save(data)
  vim.fn.mkdir(vim.fs.dirname(store_path()), "p")
  local fd = assert(io.open(store_path(), "w"))
  fd:write(vim.json.encode(data))
  fd:close()
end

---@param root string
---@return boolean
function M.is_trusted(root)
  return not config.options.require_trust or load()[root] == true
end

---@param root string
---@param trusted boolean
function M.set(root, trusted)
  local data = load()
  data[root] = trusted or nil
  if next(data) == nil then
    data = vim.empty_dict()
  end
  save(data)
  declined[root] = nil
  log.write(("%s %s"):format(trusted and "trusted" or "untrusted", root))
end

--- Calls `cb(true)` if the root is trusted, asking the user the first time.
---@param root string
---@param cb fun(trusted: boolean)
function M.ensure(root, cb)
  if M.is_trusted(root) then
    return cb(true)
  end
  if declined[root] then
    return cb(false)
  end
  if asking[root] then
    table.insert(asking[root], cb)
    return
  end
  asking[root] = { cb }
  local function finish(trusted)
    local waiting = asking[root] or {}
    asking[root] = nil
    if trusted then
      M.set(root, true)
    else
      declined[root] = true
      log.warn_once(
        "untrusted:" .. root,
        ("pydantic-yaml: not validating in %s. Run :PydanticYaml trust to allow it."):format(root),
        vim.log.levels.INFO
      )
    end
    for _, waiter in ipairs(waiting) do
      waiter(trusted)
    end
  end
  vim.schedule(function()
    vim.ui.select({ "Trust this folder", "Not now" }, {
      prompt = ("pydantic-yaml validates YAML by importing the Python code in %s. Trust it?"):format(root),
    }, function(choice)
      finish(choice == "Trust this folder")
    end)
  end)
end

return M
