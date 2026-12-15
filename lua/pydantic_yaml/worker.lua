-- Client for python/pydantic_yaml_worker.py: one JSON object per line each way.
-- A Lua port of src/worker.ts. Callbacks always run on the main loop.

local log = require("pydantic_yaml.log")

local uv = vim.uv or vim.loop

---@class pydantic_yaml.WorkerOptions
---@field python string
---@field script string
---@field extra_paths string[]
---@field cwd string
---@field env table<string, string>
---@field timeout_ms integer
---@field name string label for the log

---@class pydantic_yaml.Worker
---@field opts pydantic_yaml.WorkerOptions
---@field ready_info? { python: string, pydantic: string?, pyyaml: string? }
local Worker = {}
Worker.__index = Worker

---@param opts pydantic_yaml.WorkerOptions
---@return pydantic_yaml.Worker
function Worker.new(opts)
  return setmetatable({
    opts = opts,
    state = "idle", -- idle | starting | ready
    pending = {}, -- id -> { cb, timer }
    queue = {}, -- requests waiting for the worker to start
    next_id = 1,
  }, Worker)
end

local function after(ms, fn)
  local timer = uv.new_timer()
  timer:start(ms, 0, function()
    timer:close()
    vim.schedule(fn)
  end)
  return timer
end

local function cancel(timer)
  if timer and not timer:is_closing() then
    timer:stop()
    timer:close()
  end
end

function Worker:log(msg)
  log.write(("%s: %s"):format(self.opts.name, msg))
end

--- Starts the worker process if it is not running.
function Worker:start()
  if self.state ~= "idle" then
    return
  end
  self.state = "starting"
  local o = self.opts
  local gen = {} -- identifies this process; callbacks from an old one are ignored
  self.gen = gen

  local cmd = { o.python, "-u", o.script }
  vim.list_extend(cmd, o.extra_paths)
  local env = vim.deepcopy(o.env)
  env.PYTHONUNBUFFERED = "1"
  self:log("starting worker: " .. table.concat(cmd, " "))

  local parts = {}
  local ok, proc = pcall(vim.system, cmd, {
    cwd = o.cwd,
    env = env,
    clear_env = true,
    stdin = true,
    text = true,
    stdout = function(_, data)
      if not data then
        return
      end
      local start = 1
      while true do
        local nl = data:find("\n", start, true)
        if not nl then
          parts[#parts + 1] = data:sub(start)
          break
        end
        parts[#parts + 1] = data:sub(start, nl - 1)
        local line = table.concat(parts)
        parts = {}
        start = nl + 1
        vim.schedule(function()
          if self.gen == gen then
            self:on_line(line)
          end
        end)
      end
    end,
    stderr = function(_, data)
      if data then
        vim.schedule(function()
          for line in data:gmatch("[^\r\n]+") do
            if vim.trim(line) ~= "" then
              self:log("[worker] " .. line)
            end
          end
        end)
      end
    end,
  }, function(res)
    vim.schedule(function()
      if self.gen == gen then
        self:on_exit(("exited (code=%s, signal=%s)"):format(res.code, res.signal))
      end
    end)
  end)

  if not ok then
    self.gen = nil
    self.state = "idle"
    self:fail_all(("could not run '%s': %s"):format(o.python, proc))
    return
  end
  self.proc = proc
  self.start_timer = after(o.timeout_ms, function()
    if self.gen == gen and self.state == "starting" then
      self:kill(("worker did not start within %d ms"):format(o.timeout_ms))
    end
  end)
end

function Worker:on_line(line)
  local ok, msg = pcall(vim.json.decode, line, { luanil = { object = true, array = true } })
  if not ok or type(msg) ~= "table" then
    self:log("[worker stdout] " .. line)
    return
  end
  if msg.type == "ready" then
    cancel(self.start_timer)
    self.state = "ready"
    self.ready_info = { python = msg.python, pydantic = msg.pydantic, pyyaml = msg.pyyaml }
    self:log(("worker ready: python=%s pydantic=%s pyyaml=%s"):format(
      tostring(msg.python), tostring(msg.pydantic), tostring(msg.pyyaml)))
    local queue = self.queue
    self.queue = {}
    for _, req in ipairs(queue) do
      self:send(req.body, req.cb)
    end
    return
  end
  local p = msg.id and self.pending[msg.id]
  if not p then
    return
  end
  self.pending[msg.id] = nil
  cancel(p.timer)
  if msg.error then
    p.cb(tostring(msg.error))
  else
    p.cb(nil, msg)
  end
end

function Worker:send(body, cb)
  local id = self.next_id
  self.next_id = id + 1
  local timer = after(self.opts.timeout_ms, function()
    if self.pending[id] then
      self.pending[id] = nil
      cb(("validation timed out after %d ms; worker restarted"):format(self.opts.timeout_ms))
      self:kill("timed out")
    end
  end)
  self.pending[id] = { cb = cb, timer = timer }
  local payload = vim.tbl_extend("force", { id = id }, body)
  local ok, err = pcall(self.proc.write, self.proc, vim.json.encode(payload) .. "\n")
  if not ok then
    self.pending[id] = nil
    cancel(timer)
    cb("worker is not running: " .. tostring(err))
  end
end

--- Sends a request; `cb(err, response)` runs on the main loop.
---@param body table e.g. { op = "validate", text = ..., model = ... }
---@param cb fun(err: string?, res: table?)
function Worker:request(body, cb)
  if self.state == "ready" then
    return self:send(body, cb)
  end
  table.insert(self.queue, { body = body, cb = cb })
  self:start()
end

function Worker:fail_all(reason)
  local pending, queue = self.pending, self.queue
  self.pending, self.queue = {}, {}
  for _, p in pairs(pending) do
    cancel(p.timer)
    p.cb("worker " .. reason)
  end
  for _, req in ipairs(queue) do
    req.cb("worker " .. reason)
  end
end

function Worker:on_exit(reason)
  self:log("worker " .. reason)
  cancel(self.start_timer)
  self.gen = nil
  self.proc = nil
  self.state = "idle" -- the next request starts a fresh worker
  self:fail_all(reason)
end

--- Stops the process; pending requests fail with `reason`.
---@param reason? string
function Worker:kill(reason)
  local proc = self.proc
  if self.gen then
    self:on_exit(reason or "stopped")
  end
  if proc then
    pcall(proc.kill, proc, 15)
  end
end

function Worker:is_running()
  return self.state ~= "idle"
end

return Worker
