-- In-memory log, shown by `:PydanticYaml log`.

local M = {}

local MAX_LINES = 2000
local lines = {}
local warned = {}

---@param msg string
function M.write(msg)
  local stamp = os.date("%H:%M:%S")
  for line in tostring(msg):gmatch("[^\r\n]+") do
    lines[#lines + 1] = ("[%s] %s"):format(stamp, line)
  end
  if #lines > MAX_LINES then
    lines = vim.list_slice(lines, #lines - MAX_LINES + 1)
  end
end

--- Logs `msg` and shows it once per `key` with vim.notify.
---@param key string
---@param msg string
---@param level? integer
function M.warn_once(key, msg, level)
  M.write(msg)
  if not warned[key] then
    warned[key] = true
    vim.schedule(function()
      vim.notify(msg, level or vim.log.levels.WARN, { title = "pydantic-yaml" })
    end)
  end
end

---@return string[]
function M.lines()
  return lines
end

--- Opens the log in a scratch split.
function M.show()
  local buf = vim.api.nvim_create_buf(false, true)
  vim.api.nvim_buf_set_name(buf, ("pydantic-yaml://log/%d"):format(buf))
  vim.api.nvim_buf_set_lines(buf, 0, -1, false, #lines > 0 and lines or { "(no log entries yet)" })
  vim.bo[buf].modifiable = false
  vim.bo[buf].bufhidden = "wipe"
  vim.cmd("botright split")
  vim.api.nvim_win_set_buf(0, buf)
  vim.cmd("normal! G")
end

return M
